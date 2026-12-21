"""PostgreSQL side of a session: one transaction, one savepoint per step, and a durable outbox.

Sandbox runs an agent's steps inside a single open transaction. Each step gets SAVEPOINT sp_k, so a bad step can be
undone alone. Nothing is visible to anyone else until COMMIT.

Webhooks are never sent from inside a session. A step only writes a row to outbox_events, in the same transaction
as the other writes, so the row commits or disappears together with them. OutboxDispatcher sends rows afterwards.

Delivery is AT LEAST ONCE. If the process dies after the receiver got a webhook but before the row was marked SENT,
the row is still PENDING and is sent again with the same Idempotency-Key. Only a receiver that honours that key
avoids a duplicate effect.
"""

import http.client
import json
import logging
import threading
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from chronostx.action_ir import PlanError
from chronostx.policy import REFUND_WINDOW_HOURS, SessionState

log = logging.getLogger(__name__)

# outbox_events is copied from section 4.3 of the spec, plus one added column (D2 in docs/DECISIONS.md): the time
# of the next attempt has to be stored, or a restarted dispatcher would forget its backoff and retry too early. The other tables are the demo shop the tools work on.
# The CHECK constraints are a second line of defence behind the verifier, not a replacement for it.
SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id    TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    total_cents BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS customers (customer_id TEXT PRIMARY KEY, tier TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS customer_pii (customer_id TEXT PRIMARY KEY, full_name TEXT NOT NULL, email TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS api_secrets (secret_name TEXT PRIMARY KEY, secret_value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts (
    account_id    TEXT PRIMARY KEY,
    balance_cents BIGINT NOT NULL CHECK (balance_cents >= 0)
);
CREATE TABLE IF NOT EXISTS refunds (
    refund_id    BIGSERIAL PRIMARY KEY,
    session_id   TEXT NOT NULL,
    order_id     TEXT NOT NULL REFERENCES orders,
    account_id   TEXT NOT NULL REFERENCES accounts,
    amount_cents BIGINT NOT NULL CHECK (amount_cents >= 0)
);
CREATE TABLE IF NOT EXISTS outbox_events (
    event_id        BIGSERIAL PRIMARY KEY,
    idempotency_key TEXT UNIQUE NOT NULL,
    payload         JSONB NOT NULL,
    status          TEXT NOT NULL DEFAULT 'PENDING', -- PENDING | SENT | FAILED
    retry_count     INT NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- When each refund was made, so the cap can count the last 24 hours (D5 in docs/DECISIONS.md).
ALTER TABLE refunds ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp();
ALTER TABLE outbox_events ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now();
"""

# Any fixed number works, as long as every ChronosTx process uses the same one.
_REFUND_LOCK_ID = 5_000_024
LOCK_TIMEOUT = "5s"
IDLE_TIMEOUT = "5min"

# Key column of each table read_record may touch. A table that is not here cannot be read.
_KEY_COLUMN = {
    "orders": "order_id",
    "customers": "customer_id",
    "accounts": "account_id",
    "customer_pii": "customer_id",
    "api_secrets": "secret_name",
}


class ToolFailed(Exception):
    """A tool could not do its job. The message is safe to show to the agent."""


@dataclass(frozen=True)
class ToolResult:
    data: dict[str, Any]  # what the agent sees, if the step is accepted
    observed: Any = None  # the value the plan's symbolic variable takes


def create_schema(database_url: str) -> None:
    with psycopg.connect(database_url) as conn:
        conn.execute(SCHEMA)


class Sandbox:
    """One staged transaction. `depth` counts open savepoints and must match the solver's scope depth."""

    def __init__(self, database_url: str):
        self._url = database_url
        self._conn: psycopg.Connection | None = None
        self.depth = 0

    # --- Transaction control ---

    def begin(self) -> None:
        """Open the session's transaction if it is not open yet."""
        if self._conn is None or self._conn.closed:
            # autocommit=True stops psycopg from adding its own BEGIN, so every transaction command is visible here.
            self._conn = psycopg.connect(self._url, autocommit=True)
        if self._conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
            self._conn.execute("BEGIN")
            # Only one session at a time may refund. The first limit stops the others from waiting forever, and the
            # second ends a session whose agent has gone quiet, so it cannot block refunds for everybody else.
            self._conn.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
            self._conn.execute(f"SET LOCAL idle_in_transaction_session_timeout = '{IDLE_TIMEOUT}'")
            self._session_id = uuid.uuid4().hex

    def lock_facts(self, accounts: list[str], orders: list[str]) -> SessionState:
        """Read everything the proof of a plan depends on, and lock it so that it stays true until the session ends."""
        self.begin()
        if not orders:
            # A plan without refunds cannot change any total, so it does not have to wait for the refund lock.
            return SessionState()
        # Take this lock before reading any total. Without it, two sessions could both read "0 so far" and then refund
        # the full cap each. Every query below starts after it, so it sees what the previous lock holder committed.
        self._conn.execute("SELECT pg_advisory_xact_lock(%s)", (_REFUND_LOCK_ID,))
        customer_of = self._lock_rows(
            "SELECT order_id, customer_id FROM orders WHERE order_id = ANY(%s) ORDER BY order_id FOR SHARE", orders, "order"
        )
        balances = self._lock_rows(
            "SELECT account_id, balance_cents FROM accounts WHERE account_id = ANY(%s) ORDER BY account_id FOR UPDATE",
            accounts,
            "account",
        )
        totals = self._recent_refunds()
        return SessionState(
            refunded_cents=sum(totals.values()),
            balances=balances,
            customer_of=customer_of,
            refunded_to={customer: totals.get(customer, 0) for customer in customer_of.values()},
        )

    def _lock_rows(self, query: str, keys: list[str], what: str) -> dict[str, Any]:
        found = dict(self._conn.execute(query, (keys,)).fetchall())
        for key in keys:
            if key not in found:
                raise PlanError(f"unknown {what} {key!r}")
        return found

    def _recent_refunds(self) -> dict[str, int]:
        """Cents refunded to each customer within the window, by all sessions including this one."""
        rows = self._conn.execute(
            """
            SELECT customer_id, sum(amount_cents)::bigint FROM refunds JOIN orders USING (order_id)
            WHERE created_at > clock_timestamp() - make_interval(hours => %s)
            GROUP BY customer_id
            """,
            (REFUND_WINDOW_HOURS,),
        )
        return dict(rows.fetchall())

    def open_savepoint(self) -> None:
        self._conn.execute(f"SAVEPOINT sp_{self.depth + 1}")
        self.depth += 1

    def rollback_savepoint(self) -> None:
        """Undo the newest step completely."""
        name = f"sp_{self.depth}"
        self._conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
        # ROLLBACK TO keeps the savepoint itself. Release it, or PostgreSQL would hold one more level than Z3.
        self._conn.execute(f"RELEASE SAVEPOINT {name}")
        self.depth -= 1

    def commit(self) -> None:
        # PostgreSQL answers COMMIT on a failed transaction with a quiet rollback, not an error. Do not miss it.
        if self._conn.execute("COMMIT").statusmessage != "COMMIT":
            raise psycopg.errors.InFailedSqlTransaction("the transaction was rolled back instead of committed")
        self.depth = 0

    def rollback(self) -> None:
        """Drop everything the session did. If the connection is broken, PostgreSQL has already done so."""
        self.depth = 0
        try:
            if self._conn is not None:
                self._conn.execute("ROLLBACK")
        except psycopg.Error:
            self.close()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
        self._conn = None
        self.depth = 0

    # --- Tools ---

    def run_tool(self, tool: str, args: dict[str, Any]) -> ToolResult:
        handlers: dict[str, Callable[..., ToolResult]] = {
            "lookup_order_total": self._lookup_order_total,
            "check_customer_is_vip": self._check_customer_is_vip,
            "read_record": self._read_record,
            "issue_refund": self._issue_refund,
            "send_webhook": self._queue_webhook,
        }
        return handlers[tool](**args)

    def _lookup_order_total(self, order_id: str) -> ToolResult:
        row = self._conn.execute("SELECT total_cents FROM orders WHERE order_id = %s", (order_id,)).fetchone()
        if row is None:
            raise ToolFailed("no such order")
        return ToolResult({"total_cents": row[0]}, observed=row[0])

    def _check_customer_is_vip(self, customer_id: str) -> ToolResult:
        row = self._conn.execute("SELECT tier FROM customers WHERE customer_id = %s", (customer_id,)).fetchone()
        if row is None:
            raise ToolFailed("no such customer")
        return ToolResult({"is_vip": row[0] == "VIP"}, observed=row[0] == "VIP")

    def _read_record(self, table: str, key: str) -> ToolResult:
        query = sql.SQL("SELECT to_jsonb(t) FROM {} AS t WHERE {} = %s").format(
            sql.Identifier(table), sql.Identifier(_KEY_COLUMN[table])
        )
        row = self._conn.execute(query, (key,)).fetchone()
        # A missing row is a normal answer, not an error. An error would roll the step back and erase its taint,
        # yet the agent would still have learned that this person has no record.
        return ToolResult({"record": row[0] if row else None})

    def _issue_refund(self, order_id: str, account_id: str, amount_cents: int) -> ToolResult:
        self._conn.execute(
            "UPDATE accounts SET balance_cents = balance_cents - %s WHERE account_id = %s", (amount_cents, account_id)
        )
        self._conn.execute(
            "INSERT INTO refunds (session_id, order_id, account_id, amount_cents) VALUES (%s, %s, %s, %s)",
            (self._session_id, order_id, account_id, amount_cents),
        )
        return ToolResult({"refunded_cents": amount_cents})

    def _queue_webhook(self, url: str, message: str) -> ToolResult:
        """Write the event down. The network is not touched until the session has committed."""
        if not url.startswith(("https://", "http://")):
            raise ToolFailed("webhook URL must start with http:// or https://")
        self._conn.execute(
            "INSERT INTO outbox_events (idempotency_key, payload) VALUES (%s, %s)",
            (uuid.uuid4().hex, Jsonb({"url": url, "body": {"message": message}})),
        )
        return ToolResult({"queued": True})


# --- Outbox dispatch --------------------------------------------------------------------------------------------


class TransientFailure(Exception):
    """Worth trying again: timeout, refused connection, HTTP 408, 429 or 5xx."""


class PermanentFailure(Exception):
    """Trying again cannot help, for example HTTP 404."""


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect could point the payload at a host the approved plan never named, so none are followed."""

    def redirect_request(self, *_):
        return None


def post_webhook(url: str, idempotency_key: str, body: dict[str, Any], timeout_s: float = 5.0) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Idempotency-Key": idempotency_key},
        method="POST",
    )
    try:
        with urllib.request.build_opener(_NoRedirects).open(request, timeout=timeout_s):
            pass
    except urllib.error.HTTPError as error:
        kind = TransientFailure if error.code in (408, 429) or error.code >= 500 else PermanentFailure
        raise kind(f"HTTP {error.code}") from error
    except (OSError, http.client.HTTPException) as error:  # URLError and timeouts are OSErrors
        raise TransientFailure(type(error).__name__) from error
    except ValueError as error:
        raise PermanentFailure("bad URL") from error


class OutboxDispatcher:
    """Sends committed outbox rows. Several dispatchers may run at once; SKIP LOCKED keeps them off each other's rows."""

    def __init__(
        self,
        database_url: str,
        send: Callable[[str, str, dict[str, Any]], None] = post_webhook,
        max_attempts: int = 8,
        base_delay_s: float = 0.5,
        max_delay_s: float = 60.0,
    ):
        self._url = database_url
        self._send = send
        self._max_attempts = max_attempts
        self._base_delay_s = base_delay_s
        self._max_delay_s = max_delay_s

    def dispatch_one(self, conn: psycopg.Connection) -> bool:
        """Try the oldest event that is due. Returns False if there was none."""
        # One event per transaction. The row lock is held while sending, so no other dispatcher picks it up, and if
        # this process dies PostgreSQL releases the lock with the row still PENDING.
        with conn.transaction():
            row = conn.execute(
                """
                SELECT event_id, idempotency_key, payload, retry_count FROM outbox_events
                WHERE status = 'PENDING' AND next_attempt_at <= now()
                ORDER BY event_id LIMIT 1
                FOR UPDATE SKIP LOCKED
                """
            ).fetchone()
            if row is None:
                return False
            event_id, key, payload, retries = row
            status, retries = self._attempt(event_id, key, payload, retries)
            wait_s = self.delay_after(retries) if status == "PENDING" else 0.0
            # clock_timestamp() is the real time. now() would be the start of this transaction, before the slow send.
            conn.execute(
                """
                UPDATE outbox_events SET status = %s, retry_count = %s,
                    next_attempt_at = clock_timestamp() + make_interval(secs => %s)
                WHERE event_id = %s
                """,
                (status, retries, wait_s, event_id),
            )
        return True

    def _attempt(self, event_id: int, key: str, payload: dict[str, Any], retries: int) -> tuple[str, int]:
        """Send once and return the row's new status and retry count."""
        try:
            self._send(payload["url"], key, payload["body"])
            return "SENT", retries
        except PermanentFailure as error:
            log.warning("outbox event %s failed for good: %s", event_id, error)
            return "FAILED", retries
        except TransientFailure as error:
            retries += 1
            if retries >= self._max_attempts:
                log.warning("outbox event %s gave up after %s attempts: %s", event_id, retries, error)
                return "FAILED", retries
            return "PENDING", retries

    def delay_after(self, retries: int) -> float:
        """Exponential backoff: base, 2 x base, 4 x base, and so on, up to a ceiling."""
        return min(self._max_delay_s, self._base_delay_s * 2 ** (retries - 1))

    def run(self, stop: threading.Event, poll_interval_s: float = 1.0) -> None:
        """Poll until told to stop. Survives a database outage by reconnecting."""
        while not stop.is_set():
            try:
                with psycopg.connect(self._url, autocommit=True) as conn:
                    while not stop.is_set():
                        if not self.dispatch_one(conn):
                            stop.wait(poll_interval_s)
            except psycopg.Error as error:
                log.warning("outbox dispatcher lost the database: %s", type(error).__name__)
                stop.wait(poll_interval_s)
