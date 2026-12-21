"""Against a real PostgreSQL 16: rollback leaves no trace, the outbox survives crashes, delivery is at-least-once."""

import subprocess
import sys
import textwrap
import threading
import time

import psycopg
import pytest

from chronostx.mcp_server import ChronosSession
from chronostx.pg_sandbox import (
    OutboxDispatcher,
    PermanentFailure,
    Sandbox,
    TransientFailure,
    post_webhook,
)
from chronostx.z3_verifier import Outcome

pytestmark = pytest.mark.postgres

TABLES = ("orders", "customers", "customer_pii", "api_secrets", "accounts", "refunds", "outbox_events")


def snapshot(url):
    """Every row of every table, as seen by somebody outside the session."""
    with psycopg.connect(url) as conn:
        return {t: conn.execute(f"SELECT to_jsonb(t) FROM {t} t ORDER BY to_jsonb(t)::text").fetchall() for t in TABLES}


def refund(amount, order="A", account="m1"):
    return "issue_refund", {"order_id": order, "account_id": account, "amount_cents": amount}


REFUSED_REFUND = refund(666)  # see test_fault in conftest.py
WHOLE_CAP = (refund(25_000, "A"), refund(25_000, "B"))  # two customers, each below their own limit


def webhook(url="http://127.0.0.1:9/hook", message="hi"):
    return "send_webhook", {"url": url, "message": message}


def as_step(call):
    return {"tool": call[0], "args": call[1]}


@pytest.fixture
def session(database_url):
    session = ChronosSession(Sandbox(database_url))
    yield session
    session.sandbox.close()


def run(session, *calls):
    """Submit the calls as one plan and execute them all."""
    assert session.submit_plan({"steps": [as_step(c) for c in calls]})["status"] == "approved"
    return [session.execute_step(*call) for call in calls]


def queue_events(url, *messages, target="http://127.0.0.1:9/hook"):
    session = ChronosSession(Sandbox(url))
    run(session, *(webhook(target, m) for m in messages))
    assert session.commit_session()["status"] == "committed"
    session.sandbox.close()


def outbox(url):
    with psycopg.connect(url) as conn:
        return conn.execute("SELECT status, retry_count FROM outbox_events ORDER BY event_id").fetchall()


# --- Savepoints and transactions ---


def test_commit_makes_state_and_outbox_visible_together(session, database_url):
    before = snapshot(database_url)
    run(session, refund(30_000), webhook())
    assert snapshot(database_url) == before  # nobody outside sees anything yet
    assert session.commit_session()["status"] == "committed"
    after = snapshot(database_url)
    assert after["accounts"] == [({"account_id": "m1", "balance_cents": 70_000},)]
    assert len(after["refunds"]) == len(after["outbox_events"]) == 1


def test_blocked_first_step_leaves_postgres_unchanged(session, database_url):
    before = snapshot(database_url)
    [reply] = run(session, REFUSED_REFUND)  # fails after the balance was changed
    assert (reply["reason"], session.sandbox.depth, session.verifier.depth) == ("database_error", 0, 0)
    assert session.abort_session()["status"] == "aborted"
    assert snapshot(database_url) == before


def test_only_the_bad_step_is_undone_and_a_new_plan_can_finish(session, database_url):
    calls = [refund(1_000), webhook(message="kept"), REFUSED_REFUND]
    assert [r["status"] for r in run(session, *calls)] == ["executed", "executed", "blocked"]
    assert session.execute_step(*calls[2])["reason"] == "off_plan"
    assert run(session, refund(3_000))[0]["status"] == "executed"
    assert session.commit_session() == {"status": "committed", "steps": 3}
    after = snapshot(database_url)
    assert after["accounts"][0][0]["balance_cents"] == 96_000
    assert [r[0]["amount_cents"] for r in after["refunds"]] == [1_000, 3_000]
    assert len(after["outbox_events"]) == 1


def test_order_total_above_the_assumed_bound_is_blocked(session, database_url):
    before = snapshot(database_url)
    plan = {
        "variables": [{"name": "total", "type": "int", "lo": 0, "hi": 40_000}],
        "steps": [{"tool": "lookup_order_total", "args": {"order_id": "B"}, "binds": "total"}],  # really 45000
    }
    assert session.submit_plan(plan)["status"] == "approved"
    assert session.execute_step("lookup_order_total", {"order_id": "B"})["reason"] == "out_of_bounds"
    session.abort_session()
    assert snapshot(database_url) == before


def test_queued_webhook_disappears_with_its_step(session, database_url, monkeypatch):
    """The step wrote its outbox row and was then rejected, so the row must be gone after the commit."""
    session.submit_plan({"steps": [as_step(refund(1)), as_step(webhook())]})
    session.execute_step(*refund(1))
    monkeypatch.setattr(session.verifier, "refine", lambda values: Outcome.TIMEOUT)
    assert session.execute_step(*webhook())["reason"] == "timeout"
    assert session.commit_session()["status"] == "committed"
    assert outbox(database_url) == []


def test_postgres_and_solver_agree_on_open_savepoints(session):
    """Ask PostgreSQL itself: after an undo sp_2 must still exist and sp_3 must be gone."""
    run(session, refund(1), refund(2), REFUSED_REFUND)
    assert session.verifier.depth == session.sandbox.depth == 2
    conn = session.sandbox._conn
    conn.execute("ROLLBACK TO SAVEPOINT sp_2")
    with pytest.raises(psycopg.errors.InvalidSavepointSpecification):
        conn.execute("ROLLBACK TO SAVEPOINT sp_3")


def test_balance_rule_uses_the_real_balance_and_locks_it(session, database_url):
    with psycopg.connect(database_url) as conn:
        conn.execute("UPDATE accounts SET balance_cents = 20000")
    reply = session.submit_plan({"steps": [as_step(refund(20_001))]})
    assert reply["violations"][0]["rule"] == "refund_budget"
    # The refused plan holds no locks; the approved one does.
    lock = "SELECT 1 FROM accounts FOR UPDATE NOWAIT"
    with psycopg.connect(database_url) as conn:
        conn.execute(lock)
    assert session.submit_plan({"steps": [as_step(refund(20_000))]})["status"] == "approved"
    with psycopg.connect(database_url) as conn, pytest.raises(psycopg.errors.LockNotAvailable):
        conn.execute(lock)


# --- The cap holds across sessions ---


@pytest.fixture
def second_session(database_url):
    session = ChronosSession(Sandbox(database_url))
    yield session
    session.sandbox.close()


def test_refunds_of_earlier_sessions_count(session, second_session):
    run(session, refund(30_000))
    session.commit_session()
    for later in (session, second_session):  # the same agent after a commit, and a different process
        assert later.submit_plan({"steps": [as_step(refund(20_001, "B"))]})["violations"][0]["rule"] == "refund_budget"
    assert run(second_session, refund(20_000, "B"))[0]["status"] == "executed"
    second_session.commit_session()
    assert session.submit_plan({"steps": [as_step(refund(1))]})["status"] == "blocked"


def test_customer_limit_holds_across_orders_and_sessions(session, second_session):
    run(session, refund(20_000, "A"))
    session.commit_session()
    [violation] = second_session.submit_plan({"steps": [as_step(refund(10_001, "A2"))]})["violations"]
    assert violation["rule"] == "customer_refund_limit"
    replies = run(second_session, refund(10_000, "A2"), refund(20_000, "B"))
    assert [r["status"] for r in replies] == ["executed", "executed"]


def test_an_order_cannot_change_customer_while_a_plan_depends_on_it(session, database_url):
    session.submit_plan({"steps": [as_step(refund(1, "A"))]})
    with psycopg.connect(database_url) as conn, pytest.raises(psycopg.errors.LockNotAvailable):
        conn.execute("SELECT 1 FROM orders WHERE order_id = 'A' FOR UPDATE NOWAIT")


@pytest.mark.parametrize("bad", [refund(1, order="ghost"), refund(1, account="ghost")])
def test_unknown_order_or_account_is_refused_before_anything_runs(session, bad):
    reply = session.submit_plan({"steps": [as_step(bad)]})
    assert (reply["status"], reply["message"][:7]) == ("rejected", "unknown")
    assert session.sandbox.depth == 0


def test_aborted_refunds_do_not_count(session, second_session):
    run(session, *WHOLE_CAP)
    session.abort_session()
    assert run(second_session, *WHOLE_CAP)[1]["status"] == "executed"


@pytest.mark.parametrize("age, allowed", [("23 hours 59 minutes", False), ("24 hours 1 minute", True)])
def test_refunds_leave_the_count_after_24_hours(session, database_url, age, allowed):
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "INSERT INTO refunds (session_id, order_id, account_id, amount_cents, created_at) "
            "VALUES ('old', 'A', 'm1', 50000, now() - %s::interval)",
            (age,),
        )
    assert (session.submit_plan({"steps": [as_step(refund(1))]})["status"] == "approved") == allowed


def test_two_sessions_at_once_cannot_both_spend_the_cap(session, second_session, database_url):
    """The second session has to wait for the first, and then sees what the first one spent."""
    run(session, *WHOLE_CAP)  # not committed yet, so nobody else can see it
    replies = []
    plan = {"steps": [as_step(c) for c in WHOLE_CAP]}
    waiting = threading.Thread(target=lambda: replies.append(second_session.submit_plan(plan)))
    waiting.start()
    waiting.join(timeout=0.5)
    assert waiting.is_alive() and replies == []
    assert session.commit_session()["status"] == "committed"
    waiting.join(timeout=10)
    assert replies[0]["status"] == "blocked"
    with psycopg.connect(database_url) as conn:
        assert conn.execute("SELECT sum(amount_cents) FROM refunds").fetchone() == (50_000,)


def test_waiting_for_the_refund_lock_has_a_limit(session, second_session, monkeypatch):
    monkeypatch.setattr("chronostx.pg_sandbox.LOCK_TIMEOUT", "100ms")
    run(session, refund(1))
    reply = second_session.submit_plan({"steps": [as_step(refund(1))]})
    assert (reply["status"], reply["reason"]) == ("session_lost", "LockNotAvailable")
    # A plan without refunds does not need the lock.
    read = ("read_record", {"table": "orders", "key": "A"})
    assert run(second_session, read)[0]["status"] == "executed"


def test_an_idle_session_is_ended_and_frees_the_lock(session, second_session, database_url, monkeypatch):
    before = snapshot(database_url)
    monkeypatch.setattr("chronostx.pg_sandbox.IDLE_TIMEOUT", "200ms")
    session.submit_plan({"steps": [as_step(refund(1)), as_step(refund(2))]})
    session.execute_step(*refund(1))
    time.sleep(0.6)
    assert run(second_session, refund(30_000))[0]["status"] == "executed"
    assert session.execute_step(*refund(2))["status"] == "session_lost"
    assert snapshot(database_url) == before


def test_missing_pii_row_still_taints_the_session(session):
    [reply] = run(session, ("read_record", {"table": "customer_pii", "key": "nobody"}))
    assert reply["result"] == {"record": None}
    assert session.submit_plan({"steps": [as_step(webhook())]})["status"] == "blocked"


def test_lost_connection_drops_the_whole_session(session, database_url):
    before = snapshot(database_url)
    session.submit_plan({"steps": [as_step(refund(1)), as_step(refund(2))]})
    session.execute_step(*refund(1))
    with psycopg.connect(database_url, autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(%s)", (session.sandbox._conn.info.backend_pid,))
    assert session.execute_step(*refund(2))["status"] == "session_lost"
    assert (session.sandbox.depth, session.verifier.depth) == (0, 0)
    assert snapshot(database_url) == before
    assert run(session, refund(5))[0]["status"] == "executed"  # the session reconnects by itself


# --- Crashes, using real processes that die without any cleanup ---


def run_and_crash(code, *args):
    command = [sys.executable, "-c", textwrap.dedent(code), *args]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert result.returncode == 9, result.stderr


CRASHING_SESSION = """
    import os, sys
    from chronostx.mcp_server import ChronosSession
    from chronostx.pg_sandbox import Sandbox
    session = ChronosSession(Sandbox(sys.argv[1]))
    call = ("send_webhook", {"url": "http://127.0.0.1:9/hook", "message": "x"})
    session.submit_plan({"steps": [{"tool": call[0], "args": call[1]}]})
    assert session.execute_step(*call)["status"] == "executed"
    if sys.argv[2] == "after-commit":
        assert session.commit_session()["status"] == "committed"
    os._exit(9)
"""


@pytest.mark.parametrize("moment, rows", [("before-commit", []), ("after-commit", [("PENDING", 0)])])
def test_crash_around_commit_keeps_all_or_nothing(database_url, moment, rows):
    run_and_crash(CRASHING_SESSION, database_url, moment)
    assert outbox(database_url) == rows


CRASHING_DISPATCHER = """
    import os, sys, psycopg
    from chronostx.pg_sandbox import OutboxDispatcher, post_webhook
    def deliver_then_die(url, key, body):
        post_webhook(url, key, body)
        os._exit(9)  # the receiver has it, but the row was never marked SENT
    with psycopg.connect(sys.argv[1], autocommit=True) as conn:
        OutboxDispatcher(sys.argv[1], send=deliver_then_die).dispatch_one(conn)
"""


def wait_until(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert condition()


def test_crash_between_delivery_and_marking_sent_delivers_twice_with_one_key(database_url, webhook_receiver):
    queue_events(database_url, "hello", target=webhook_receiver.url)
    run_and_crash(CRASHING_DISPATCHER, database_url)
    assert outbox(database_url) == [("PENDING", 0)]
    with psycopg.connect(database_url, autocommit=True) as conn:
        dispatcher = OutboxDispatcher(database_url)
        # PostgreSQL may need a moment to notice the dead process and release its row lock.
        wait_until(lambda: dispatcher.dispatch_one(conn) or outbox(database_url) == [("SENT", 0)])
    assert outbox(database_url) == [("SENT", 0)]
    (first_key, body), (second_key, _) = webhook_receiver.received
    assert first_key == second_key and body == {"message": "hello"}


# --- Dispatcher ---


def test_transient_failures_are_retried_until_sent(database_url, webhook_receiver):
    webhook_receiver.answers += [503, 429]
    queue_events(database_url, "hello", target=webhook_receiver.url)
    dispatcher, stop = OutboxDispatcher(database_url, base_delay_s=0.01), threading.Event()
    thread = threading.Thread(target=dispatcher.run, args=(stop, 0.01))
    thread.start()
    try:
        wait_until(lambda: outbox(database_url) == [("SENT", 2)])
    finally:
        stop.set()
        thread.join()
    assert len({key for key, _ in webhook_receiver.received}) == 1 and len(webhook_receiver.received) == 3


def failing(error):
    def send(*_):
        raise error

    return send


def test_permanent_failure_is_not_retried(database_url):
    queue_events(database_url, "x")
    with psycopg.connect(database_url, autocommit=True) as conn:
        dispatcher = OutboxDispatcher(database_url, send=failing(PermanentFailure("404")))
        assert dispatcher.dispatch_one(conn) and not dispatcher.dispatch_one(conn)
    assert outbox(database_url) == [("FAILED", 0)]


def test_gives_up_after_the_attempt_limit(database_url):
    queue_events(database_url, "x")
    dispatcher = OutboxDispatcher(database_url, send=failing(TransientFailure("503")), max_attempts=3, base_delay_s=0)
    with psycopg.connect(database_url, autocommit=True) as conn:
        for _ in range(3):
            assert dispatcher.dispatch_one(conn)
        assert not dispatcher.dispatch_one(conn)
    assert outbox(database_url) == [("FAILED", 3)]


def test_backoff_doubles_and_does_not_hold_up_other_events(database_url):
    queue_events(database_url, "bad", "good")
    sent = []

    def send(url, key, body):
        if body["message"] == "bad":
            raise TransientFailure("503")
        sent.append(body["message"])

    dispatcher = OutboxDispatcher(database_url, send=send, base_delay_s=30, max_delay_s=200)
    assert [dispatcher.delay_after(n) for n in (1, 2, 3, 4, 20)] == [30, 60, 120, 200, 200]
    with psycopg.connect(database_url, autocommit=True) as conn:
        assert dispatcher.dispatch_one(conn) and dispatcher.dispatch_one(conn)
        assert not dispatcher.dispatch_one(conn)  # "bad" is waiting for its next turn
        restarted = OutboxDispatcher(database_url, send=send)
        assert not restarted.dispatch_one(conn)  # the wait is stored, so a restart does not cut it short
    assert sent == ["good"] and outbox(database_url) == [("PENDING", 1), ("SENT", 0)]


def test_two_dispatchers_never_take_the_same_row(database_url):
    queue_events(database_url, "first", "second")
    sent = []

    def record(url, key, body):
        sent.append(body["message"])

    def send_while_another_dispatcher_runs(url, key, body):
        with psycopg.connect(database_url, autocommit=True) as other:
            other_dispatcher = OutboxDispatcher(database_url, send=record)
            assert other_dispatcher.dispatch_one(other)  # skips the locked row and takes the next one
            assert not other_dispatcher.dispatch_one(other)
        record(url, key, body)

    with psycopg.connect(database_url, autocommit=True) as conn:
        OutboxDispatcher(database_url, send=send_while_another_dispatcher_runs).dispatch_one(conn)
    assert sent == ["second", "first"]
    assert outbox(database_url) == [("SENT", 0), ("SENT", 0)]


@pytest.mark.parametrize("code, error", [(500, TransientFailure), (404, PermanentFailure), (302, PermanentFailure)])
def test_http_status_decides_whether_to_retry(webhook_receiver, code, error):
    webhook_receiver.answers.append(code)
    with pytest.raises(error):
        post_webhook(webhook_receiver.url, "key", {})
