"""Shared by both demos: a tiny shop in PostgreSQL, and plain-text output."""

import os
import sys
from collections.abc import Callable
from typing import Any

import psycopg

from chronostx.mcp_server import ChronosSession
from chronostx.pg_sandbox import OutboxDispatcher, Sandbox, ToolResult, create_schema

ACCOUNT = "demo-merchant"
ROWS = f"""
INSERT INTO accounts VALUES ('{ACCOUNT}', 200000)
    ON CONFLICT (account_id) DO UPDATE SET balance_cents = EXCLUDED.balance_cents;
INSERT INTO orders VALUES ('demo-A', 'demo-ann', 25000), ('demo-B', 'demo-ben', 30000), ('demo-A2', 'demo-ann', 10000)
    ON CONFLICT (order_id) DO UPDATE SET total_cents = EXCLUDED.total_cents, customer_id = EXCLUDED.customer_id;
INSERT INTO customers VALUES ('demo-ann', 'VIP') ON CONFLICT (customer_id) DO UPDATE SET tier = EXCLUDED.tier;
INSERT INTO customer_pii VALUES ('demo-ann', 'Ann Example', 'ann@example.test') ON CONFLICT DO NOTHING;
"""
# Refunds count towards the cap for 24 hours. The demos remove their own, so they can be run again straight away.
FORGET_DEMO_REFUNDS = f"DELETE FROM refunds WHERE account_id = '{ACCOUNT}'"


class Shop:
    """The database as an outsider sees it, plus one agent session."""

    def __init__(self):
        self.url = os.environ.get("CHRONOSTX_DATABASE_URL")
        if not self.url:
            sys.exit("Set CHRONOSTX_DATABASE_URL first. `docker compose up -d --wait` starts a database; see README.md.")
        create_schema(self.url)
        with psycopg.connect(self.url) as conn:
            conn.execute(ROWS)
            conn.execute(FORGET_DEMO_REFUNDS)
        self.session = ChronosSession(Sandbox(self.url))

    def new_session(self) -> None:
        """Start over with a new connection and a new solver, as a restarted agent would."""
        self.session.sandbox.close()
        self.session = ChronosSession(Sandbox(self.url))

    def after_tool(self, look: Callable[[], None]) -> None:
        """Call `look` right after a tool has run, while its savepoint is still open. It only watches."""
        sandbox = self.session.sandbox
        run_tool = sandbox.run_tool

        def run_and_look(tool: str, args: dict[str, Any]) -> ToolResult:
            result = run_tool(tool, args)
            look()
            return result

        sandbox.run_tool = run_and_look

    def queued_in_session(self) -> int:
        """Outbox rows written by the current session's own open transaction."""
        query = "SELECT count(*) FROM outbox_events WHERE created_at = now()"  # both are the transaction's start time
        return self.session.sandbox._conn.execute(query).fetchone()[0]

    def dispatch(self) -> int:
        """Let a real dispatcher look for work once and count what it tries to send."""
        if self.look()["webhooks queued"]:
            sys.exit("outbox_events already has rows that are not from this demo, so the dispatcher was not started.")
        sent = []
        with psycopg.connect(self.url, autocommit=True) as conn:
            OutboxDispatcher(self.url, send=lambda *event: sent.append(event)).dispatch_one(conn)
        return len(sent)

    def close(self) -> None:
        self.session.sandbox.close()
        with psycopg.connect(self.url) as conn:
            conn.execute(FORGET_DEMO_REFUNDS)

    def look(self) -> dict[str, int]:
        """Committed state only. A separate connection cannot see what the session has staged."""
        with psycopg.connect(self.url) as conn:
            balance = conn.execute("SELECT balance_cents FROM accounts WHERE account_id = %s", (ACCOUNT,)).fetchone()[0]
            queued = conn.execute("SELECT count(*) FROM outbox_events").fetchone()[0]
        return {"merchant balance (cents)": balance, "webhooks queued": queued}


def refund(order: str, amount: int | dict) -> dict[str, Any]:
    return {"tool": "issue_refund", "args": {"order_id": order, "account_id": ACCOUNT, "amount_cents": amount}}


def title(text: str) -> None:
    print(f"\n=== {text} ===")


def show(reply: dict[str, Any], expected: str) -> dict[str, Any]:
    """Print a reply. Stop with an error if the demo did not go as described, so CI can run it as a check."""
    print(f"  -> {reply['status'].upper()}: {reply.get('message') or reply.get('result') or 'ok'}")
    for violation in reply.get("violations", []):
        print(f"     rule broken: {violation['rule']}, because of (minimized core):")
        for line in violation["minimized_core"]:
            print(f"       - {line}")
    if reply["status"] != expected:
        sys.exit(f"DEMO FAILED: expected {expected}, got {reply}")
    return reply


def must_equal(what: str, actual: Any, expected: Any) -> None:
    print(f"  {what}: {actual}")
    if actual != expected:
        sys.exit(f"DEMO FAILED: expected {expected}")
