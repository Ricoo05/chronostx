"""Phase B rules, tested without a database: off-plan calls, out-of-bounds values, forced re-plan after rollback.

FakeSandbox stands in for PostgreSQL and records every call, so a test can show that nothing at all was opened.
"""

import psycopg
import pytest
import z3

from chronostx.mcp_server import ChronosSession
from chronostx.pg_sandbox import ToolFailed, ToolResult
from chronostx.policy import SessionState


class FakeSandbox:
    def __init__(self, observed=None):
        self.observed = observed or {}  # tool name -> value it observes, or an exception to raise
        self.depth = 0
        self.refunds = {}  # order -> cents; no test here rolls back a refund that succeeded
        self.log = []

    def lock_facts(self, accounts, orders):
        """Every order belongs to a customer of its own."""
        return SessionState(
            refunded_cents=sum(self.refunds.values()),
            balances={a: 10**9 for a in accounts},
            customer_of={o: f"customer of {o}" for o in orders},
            refunded_to={f"customer of {o}": self.refunds.get(o, 0) for o in orders},
        )

    def open_savepoint(self):
        self.depth += 1
        self.log.append(f"savepoint {self.depth}")

    def rollback_savepoint(self):
        self.log.append(f"undo {self.depth}")
        self.depth -= 1

    def run_tool(self, tool, args):
        self.log.append(tool)
        value = self.observed.get(tool)
        if isinstance(value, Exception):
            raise value
        if tool == "issue_refund":
            self.refunds[args["order_id"]] = self.refunds.get(args["order_id"], 0) + args["amount_cents"]
        return ToolResult({"value": value}, observed=value)

    def commit(self):
        self.depth = 0
        self.log.append("commit")

    def rollback(self):
        self.depth = 0
        self.log.append("rollback")


REFUND_ARGS = {"order_id": "A", "account_id": "m1"}
REFUND_B_ARGS = {"order_id": "B", "account_id": "m1"}
PLAN = {
    "variables": [{"name": "total", "type": "int", "lo": 0, "hi": 30_000}],
    "steps": [
        {"tool": "lookup_order_total", "args": {"order_id": "A"}, "binds": "total"},
        {"tool": "issue_refund", "args": REFUND_ARGS | {"amount_cents": {"var": "total"}}},
        {"tool": "issue_refund", "args": REFUND_B_ARGS | {"amount_cents": 500}},
        {"tool": "send_webhook", "args": {"url": "https://example.test", "message": "done"}},
    ],
}
LOOKUP = ("lookup_order_total", {"order_id": "A"})
REFUND_TOTAL = ("issue_refund", REFUND_ARGS | {"amount_cents": 30_000})
REFUND_500 = ("issue_refund", REFUND_B_ARGS | {"amount_cents": 500})
WEBHOOK = ("send_webhook", {"url": "https://example.test", "message": "done"})


def start(plan=PLAN, **observed):
    session = ChronosSession(FakeSandbox({"lookup_order_total": 30_000} | observed))
    assert session.submit_plan(plan)["status"] == "approved"
    session.sandbox.log.clear()
    return session


def in_lockstep(session):
    return session.sandbox.depth == session.verifier.depth


def test_the_approved_plan_runs_with_one_scope_per_savepoint():
    session = start()
    for number, call in enumerate((LOOKUP, REFUND_TOTAL, REFUND_500, WEBHOOK), start=1):
        assert session.execute_step(*call)["status"] == "executed"
        assert session.sandbox.depth == session.verifier.depth == number
    assert session.commit_session() == {"status": "committed", "steps": 4}
    assert session.verifier.depth == 0


# --- Plan adherence ---

OFF_PLAN = {
    "different tool": (0, ("read_record", {"table": "customer_pii", "key": "c"})),
    "skipped step": (0, REFUND_TOTAL),
    "reordered step": (1, REFUND_500),
    "repeated step": (1, LOOKUP),
    "changed text argument": (0, ("lookup_order_total", {"order_id": "B"})),
    "changed amount": (2, ("issue_refund", REFUND_B_ARGS | {"amount_cents": 501})),
    "same number, other type": (2, ("issue_refund", REFUND_B_ARGS | {"amount_cents": 500.0})),
    "amount differs from what was read": (1, ("issue_refund", REFUND_ARGS | {"amount_cents": 29_999})),
    "changed order": (2, ("issue_refund", REFUND_ARGS | {"amount_cents": 500})),
    "changed account": (2, ("issue_refund", REFUND_B_ARGS | {"account_id": "m2", "amount_cents": 500})),
    "extra argument": (0, ("lookup_order_total", {"order_id": "A", "limit": 1})),
    "missing argument": (0, ("lookup_order_total", {})),
    "changed webhook address": (3, ("send_webhook", {"url": "https://evil.test", "message": "done"})),
    "extra step at the end": (4, WEBHOOK),
    "tool that does not exist": (0, ("run_sql", {"query": "DROP TABLE orders"})),
}


@pytest.mark.parametrize("steps_before, call", OFF_PLAN.values(), ids=OFF_PLAN.keys())
def test_off_plan_call_is_rejected_before_any_savepoint(steps_before, call):
    session = start()
    good = (LOOKUP, REFUND_TOTAL, REFUND_500, WEBHOOK)
    for step in good[:steps_before]:
        assert session.execute_step(*step)["status"] == "executed"
    session.sandbox.log.clear()
    reply = session.execute_step(*call)
    assert (reply["status"], reply["reason"]) == ("rejected", "off_plan")
    assert session.sandbox.log == [] and in_lockstep(session)
    # Nothing was undone, so the approved plan can still be finished correctly.
    for step in good[steps_before:]:
        assert session.execute_step(*step)["status"] == "executed"


def test_no_plan_means_no_action():
    session = ChronosSession(FakeSandbox())
    assert session.execute_step(*LOOKUP)["reason"] == "off_plan"
    assert session.sandbox.log == []


def test_commit_is_refused_while_the_plan_is_unfinished():
    session = start()
    assert session.commit_session()["reason"] == "plan_unfinished"
    session.execute_step(*LOOKUP)
    assert session.commit_session()["reason"] == "plan_unfinished"
    assert "commit" not in session.sandbox.log


# --- Values outside D(x) ---


@pytest.mark.parametrize("value", [30_001, 45_000, -1, None, True, 29_000.0])
def test_observed_value_outside_its_domain_is_rolled_back(value):
    session = start(lookup_order_total=value)
    reply = session.execute_step(*LOOKUP)
    assert (reply["status"], reply["reason"]) == ("blocked", "out_of_bounds")
    assert session.sandbox.log == ["savepoint 1", "lookup_order_total", "undo 1"]
    assert session.sandbox.depth == session.verifier.depth == 0


@pytest.mark.parametrize("value", [0, 30_000])
def test_observed_value_on_the_bound_is_accepted(value):
    assert start(lookup_order_total=value).execute_step(*LOOKUP)["status"] == "executed"


def test_agent_supplied_value_outside_its_domain_never_reaches_a_tool():
    plan = {
        "variables": [{"name": "x", "type": "int", "lo": 0, "hi": 100}],
        "steps": [{"tool": "issue_refund", "args": REFUND_ARGS | {"amount_cents": {"var": "x"}}}],
    }
    session = start(plan)
    reply = session.execute_step("issue_refund", REFUND_ARGS | {"amount_cents": 101})
    assert reply["reason"] == "out_of_bounds"
    assert session.sandbox.log == ["savepoint 1", "undo 1"]


# --- After a rollback ---


@pytest.mark.parametrize("error", [ToolFailed("no"), psycopg.errors.CheckViolation("secret row"), KeyError("bug")])
def test_after_a_rollback_the_old_plan_is_void_and_a_new_one_works(error):
    session = start(issue_refund=error)
    session.execute_step(*LOOKUP)
    reply = session.execute_step(*REFUND_TOTAL)
    assert reply["status"] == "blocked" and "secret row" not in str(reply)
    assert session.sandbox.depth == session.verifier.depth == 1  # the first step is kept
    for call in (REFUND_TOTAL, REFUND_500, LOOKUP):
        assert session.execute_step(*call)["reason"] == "off_plan"
    session.sandbox.observed["issue_refund"] = None
    new_plan = {"steps": [{"tool": "issue_refund", "args": REFUND_B_ARGS | {"amount_cents": 500}}]}
    assert session.submit_plan(new_plan)["status"] == "approved"
    assert session.execute_step(*REFUND_500)["status"] == "executed"
    assert session.sandbox.depth == session.verifier.depth == 2


def test_a_new_plan_starts_from_what_the_session_already_did():
    """Money refunded and PII read under an earlier plan still count against the next one."""
    steps = [
        {"tool": "issue_refund", "args": REFUND_ARGS | {"amount_cents": 30_000}},
        {"tool": "read_record", "args": {"table": "customer_pii", "key": "c"}},
    ]
    session = start({"steps": steps})
    session.execute_step(*REFUND_TOTAL)
    session.execute_step("read_record", {"table": "customer_pii", "key": "c"})
    refund = {"tool": "issue_refund", "args": REFUND_B_ARGS | {"amount_cents": 20_001}}
    assert session.submit_plan({"steps": [refund]})["violations"][0]["rule"] == "refund_budget"
    webhook = {"tool": "send_webhook", "args": WEBHOOK[1]}
    assert session.submit_plan({"steps": [webhook]})["violations"][0]["rule"] == "taint_egress"


@pytest.mark.parametrize("ending", ["commit_session", "abort_session"])
def test_taint_outlives_the_transaction(ending):
    """Neither COMMIT nor ROLLBACK makes an agent forget what it has read."""
    session = start({"steps": [{"tool": "read_record", "args": {"table": "api_secrets", "key": "k"}}]})
    session.execute_step("read_record", {"table": "api_secrets", "key": "k"})
    getattr(session, ending)()
    webhook = {"tool": "send_webhook", "args": WEBHOOK[1]}
    assert session.submit_plan({"steps": [webhook]})["status"] == "blocked"


def test_a_refused_plan_also_voids_the_plan_before_it():
    session = start()
    too_much = {"tool": "issue_refund", "args": REFUND_ARGS | {"amount_cents": 50_001}}
    assert session.submit_plan({"steps": [too_much]})["status"] == "blocked"
    assert session.execute_step(*LOOKUP)["reason"] == "off_plan"


# --- Solver answers during Phase B ---


class SolverSays:
    """Replaces only the answer of check(). In normal use Phase A already rules out SAT here; see the README."""

    def __init__(self, real, answer):
        self._real, self._answer = real, answer

    def __getattr__(self, name):
        return getattr(self._real, name)

    def check(self, *_):
        return self._answer


@pytest.mark.parametrize("answer, reason", [(z3.unknown, "timeout"), (z3.sat, "violation")])
def test_anything_but_unsat_rolls_the_step_back(answer, reason):
    session = start()
    session.verifier._solver = SolverSays(session.verifier._solver, answer)
    assert session.execute_step(*LOOKUP)["reason"] == reason
    assert session.sandbox.log == ["savepoint 1", "lookup_order_total", "undo 1"]
    assert in_lockstep(session)


# --- Branches ---

READ_PII = {"table": "customer_pii", "key": "c"}
BRANCH_PLAN = {
    "variables": [{"name": "vip", "type": "bool"}],
    "steps": [
        {"tool": "check_customer_is_vip", "args": {"customer_id": "c"}, "binds": "vip"},
        {"tool": "read_record", "args": READ_PII, "guard": {"var": "vip", "equals": True}},
        {"tool": "send_webhook", "args": WEBHOOK[1], "guard": {"var": "vip", "equals": False}},
    ],
}


@pytest.mark.parametrize("vip", [True, False])
def test_only_the_branch_that_was_taken_may_run(vip):
    read, send = ("read_record", READ_PII), WEBHOOK
    allowed, refused = (read, send) if vip else (send, read)
    session = start(BRANCH_PLAN, check_customer_is_vip=vip)
    session.execute_step("check_customer_is_vip", {"customer_id": "c"})
    assert session.execute_step(*refused)["reason"] == "off_plan"
    assert session.execute_step(*allowed)["status"] == "executed"
    assert session.commit_session()["status"] == "committed"
