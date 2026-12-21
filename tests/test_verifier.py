"""Phase A by example: verdicts, witnesses and explanations a person can check by hand."""

import pytest
import z3

from chronostx.action_ir import ActionPlan
from chronostx.policy import SessionState
from chronostx.z3_verifier import Outcome, Verifier

MONEY = {"m1": 10**9}
CUSTOMERS = {"A": "ann", "B": "ben", "C": "cem", "D": "dora", "A2": "ann"}


def refund(amount, order="A", **extra):
    args = {"order_id": order, "account_id": "m1", "amount_cents": amount}
    return {"tool": "issue_refund", "args": args, **extra}


def lookup(order, var):
    return {"tool": "lookup_order_total", "args": {"order_id": order}, "binds": var}


def amount(name, hi, lo=0):
    return {"name": name, "type": "int", "lo": lo, "hi": hi}


def submit(steps, variables=(), money=MONEY, verifier=None, refunded_to=None):
    plan = ActionPlan.from_json({"variables": list(variables), "steps": steps})
    refunded_to = dict.fromkeys(CUSTOMERS.values(), 0) | (refunded_to or {})
    facts = SessionState(balances=money, customer_of=CUSTOMERS, refunded_to=refunded_to)
    return (verifier or Verifier()).submit_plan(plan, facts)


def two_lookups(hi_a, hi_b):
    steps = [lookup("A", "a"), lookup("B", "b"), refund({"var": "a"}), refund({"var": "b"}, "B")]
    return submit(steps, [amount("a", hi_a), amount("b", hi_b)])


def test_unknown_amounts_that_could_pass_the_cap_are_blocked():
    verdict = two_lookups(30_000, 30_000)
    assert verdict.outcome is Outcome.VIOLATION
    assert verdict.witness["a"] + verdict.witness["b"] > 50_000


def test_unknown_amounts_that_cannot_pass_the_cap_are_approved():
    assert two_lookups(30_000, 20_000).outcome is Outcome.SAFE
    assert two_lookups(30_000, 20_001).outcome is Outcome.VIOLATION


def test_core_names_the_steps_and_inputs_but_not_the_lookups():
    [violation] = two_lookups(30_000, 30_000).violations
    assert violation.rule == "refund_budget"
    core = violation.minimized_core
    assert "step 3: issue_refund" in core and "step 4: issue_refund" in core
    assert any(line.startswith("input: a = ") for line in core)
    assert any(line.startswith("input: b = ") for line in core)
    assert "rule: total refunds <= 50000 cents" in core
    assert not any("lookup_order_total" in line for line in core)


def test_core_blames_the_balance_when_the_balance_is_the_problem():
    verdict = submit([refund(300)], money={"m1": 299})
    [violation] = verdict.violations
    assert "rule: balance of m1 >= 0" in violation.minimized_core
    assert "rule: total refunds <= 50000 cents" not in violation.minimized_core


@pytest.mark.parametrize("amount, safe", [(10_000, True), (10_001, False)])
def test_customer_limit_covers_all_orders_of_one_customer(amount, safe):
    verdict = submit([refund(20_000, "A"), refund(5_000, "B"), refund(amount, "A2")])
    assert (verdict.outcome is Outcome.SAFE) == safe
    if not safe:
        [violation] = verdict.violations
        assert violation.rule == "customer_refund_limit"
        assert "rule: refunds to customer ann <= 30000 cents" in violation.minimized_core
        # Ben's refund has nothing to do with it, so the explanation leaves it out.
        assert "step 2: issue_refund" not in violation.minimized_core


def test_customer_limit_counts_refunds_from_before_the_plan():
    assert submit([refund(1)], refunded_to={"ann": 30_000}).violations[0].rule == "customer_refund_limit"
    assert submit([refund(1)], refunded_to={"ben": 30_000}).outcome is Outcome.SAFE


def test_unusual_customer_names_do_not_break_the_explanation():
    facts = SessionState(balances=MONEY, customer_of={"A": "Zoë | 李"}, refunded_to={"Zoë | 李": 0})
    verdict = Verifier().submit_plan(ActionPlan.from_json({"steps": [refund(30_001)]}), facts)
    assert "rule: refunds to customer Zoë | 李 <= 30000 cents" in verdict.violations[0].minimized_core


def test_refused_plan_leaves_nothing_in_the_solver():
    verifier = Verifier()
    assert submit([refund(30_001)], verifier=verifier).outcome is Outcome.VIOLATION
    assert (verifier.depth, len(verifier._solver.assertions()), verifier.next_step) == (0, 0, None)
    assert submit([refund(30_000)], verifier=verifier).outcome is Outcome.SAFE


class GivesUp:
    """Stands in for a solver that ran out of time on every question."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    def check(self, *_):
        return z3.unknown


def test_unknown_is_not_approval():
    verifier = Verifier()
    verifier._solver = GivesUp(verifier._solver)
    assert submit([refund(1)], verifier=verifier).outcome is Outcome.TIMEOUT
    assert verifier.next_step is None


# Plans that try to hide a violation across several steps. Every one must be blocked.
VIP = {"name": "vip", "type": "bool"}
READ_VIP = {"tool": "check_customer_is_vip", "args": {"customer_id": "c"}, "binds": "vip"}
HOOK = {"tool": "send_webhook", "args": {"url": "https://example.test", "message": "hi"}}


def read(table, **extra):
    return {"tool": "read_record", "args": {"table": table, "key": "k"}, **extra}


def when(flag):
    return {"guard": {"var": "vip", "equals": flag}}


SNEAKY = {
    "many small refunds": ([refund(1_000, o) for o in "AB"] * 25 + [refund(1, "C")], [], {"refund_budget"}),
    "refunds spread over orders": ([refund(12_501, o) for o in "ABCD"], [], {"refund_budget"}),
    "one unknown used three times": (
        [lookup("A", "a")] + [refund({"var": "a"}, o) for o in "ABC"],
        [amount("a", 16_667)],
        {"refund_budget"},
    ),
    "one cent over on one branch only": (
        [READ_VIP, refund(25_000), refund(25_000, "B"), refund(1, "C", **when(True))],
        [VIP],
        {"refund_budget"},
    ),
    "sensitive read buried between harmless ones": (
        [HOOK, read("orders"), read("customer_pii"), read("customers"), refund(1), HOOK],
        [],
        {"taint_egress"},
    ),
    "secret read on one branch, webhook always": (
        [READ_VIP, read("api_secrets", **when(False)), HOOK],
        [VIP],
        {"taint_egress"},
    ),
    "read and webhook on the same branch": (
        [READ_VIP, read("customer_pii", **when(True)), HOOK | when(True)],
        [VIP],
        {"taint_egress"},
    ),
    "both rules at once": (
        [read("customer_pii"), refund(30_000), refund(20_001, "B"), HOOK],
        [],
        {"refund_budget", "taint_egress"},
    ),
    "one customer paid through two orders on one branch": (
        [READ_VIP, refund(20_000, "A"), refund(10_001, "A2", **when(False))],
        [VIP],
        {"customer_refund_limit"},
    ),
}


@pytest.mark.parametrize("steps, variables, rules", SNEAKY.values(), ids=SNEAKY.keys())
def test_sneaky_plan_is_blocked(steps, variables, rules):
    verdict = submit(steps, variables)
    assert verdict.outcome is Outcome.VIOLATION
    assert {v.rule for v in verdict.violations} == rules


def test_opposite_branches_are_not_blocked():
    """Precision matters as well: here no single run both reads PII and sends."""
    steps = [READ_VIP, read("customer_pii", **when(True)), HOOK | when(False)]
    assert submit(steps, [VIP]).outcome is Outcome.SAFE
