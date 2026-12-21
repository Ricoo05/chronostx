"""Z3 and two brute-force oracles must agree on every random plan.

They share no code. Z3 reasons about formulas, the oracles try values one by one. `oracle` was written by the author of
the verifier. `independent` was written from docs/RULES.md alone, without sight of the verifier or of `oracle`. If it
ever disagrees, find out which side is wrong; do not edit it until it agrees.
"""

from collections import Counter

import pytest
import z3
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from chronostx.action_ir import ActionPlan
from chronostx.policy import SessionState
from chronostx.z3_verifier import Outcome, Verifier
from tests import brute_force_oracle as oracle
from tests import oracle_independent as independent
from tests.plan_strategies import CUSTOMERS, balances, plans, starts

ORACLE_RULE = {"refund_budget": "budget", "customer_refund_limit": "customer", "taint_egress": "taint"}
relaxed = {"deadline": None, "suppress_health_check": list(HealthCheck)}


def judge(plan, money, start):
    """Run Phase A on a fresh session that starts in the given state."""
    refunded, taint, refunded_to = start
    verifier = Verifier(taint)
    facts = SessionState(refunded, balances=money, customer_of=CUSTOMERS, refunded_to=refunded_to)
    return verifier, verifier.submit_plan(ActionPlan.from_json(plan), facts)


def before(money, start):
    """The same starting point in the form the oracle takes."""
    refunded, taint, refunded_to = start
    return money, CUSTOMERS, refunded, bool(taint), refunded_to


def oracles_find_violation(plan, start):
    """Ask both oracles, insist that they agree, and return the first one's answer."""
    first, second = oracle.find_violation(plan, *start), independent.find_violation(plan, *start)
    assert (first is None) == (second is None)
    if second is not None:
        # They may pick different examples, but each must accept the other's.
        assert oracle.broken_rules(plan, second, *start) == independent.broken_rules(plan, second, *start) != set()
        assert oracle.broken_rules(plan, first, *start) == independent.broken_rules(plan, first, *start) != set()
    return first


# Independent seeds, so the four parts can run side by side: 4 x 1000 plans.
@pytest.mark.parametrize("part", range(4))
def test_z3_verdict_equals_oracle(part):
    seen = Counter()

    @seed(part)
    @settings(max_examples=1000, **relaxed)
    @given(plans(), balances, starts)
    def compare(plan, money, start):
        _, verdict = judge(plan, money, start)
        expected = oracles_find_violation(plan, before(money, start))
        assert verdict.outcome is (Outcome.SAFE if expected is None else Outcome.VIOLATION)
        if verdict.outcome is Outcome.VIOLATION:
            # The witness must really break the plan, and break exactly the rules Z3 named.
            broken = oracle.broken_rules(plan, verdict.witness, *before(money, start))
            assert broken == {ORACLE_RULE[v.rule] for v in verdict.violations}
            assert broken == independent.broken_rules(plan, verdict.witness, *before(money, start))
            if len(broken) == 1:
                seen[broken.pop()] += 1
        seen[verdict.outcome] += 1

    compare()
    # Guard against a test that agrees only because every plan looks the same.
    assert min(seen[Outcome.SAFE], seen[Outcome.VIOLATION]) > 100, seen
    # And each rule must often be the only one that is broken, or a missing rule could hide behind another.
    assert min(seen[rule] for rule in ORACLE_RULE.values()) > 20, seen


@settings(max_examples=1000, **relaxed)
@given(plans(), balances, starts, st.data())
def test_verdict_agrees_at_every_single_point(plan, money, start, data):
    """Pin each amount to one arbitrary value, also off the oracle's grid, and compare again."""
    for variable in plan["variables"]:
        if variable["type"] == "int":
            variable["lo"] = variable["hi"] = data.draw(st.integers(variable["lo"], variable["hi"]))
    _, verdict = judge(plan, money, start)
    expected = oracles_find_violation(plan, before(money, start))
    assert (verdict.outcome is Outcome.SAFE) == (expected is None)


@settings(max_examples=500, **relaxed)
@given(plans(), balances, starts, st.data())
def test_approved_plan_stays_safe_and_consistent_while_running(plan, money, start, data):
    """Walk through Phase B with random real values. Depth, state and safety must hold at every step."""
    verifier, verdict = judge(plan, money, start)
    if verdict.outcome is not Outcome.SAFE:
        return
    values = {}
    for v in plan["variables"]:
        choice = st.booleans() if v["type"] == "bool" else st.integers(v["lo"], v["hi"])
        values[v["name"]] = data.draw(choice)
    ran = 0
    while (step := verifier.next_step) is not None:
        args = {k: a if isinstance(a, (int, str)) else values[a.var] for k, a in step.args.items()}
        _, new_values = verifier.check_adherence(step.tool, args)
        if step.binds:
            new_values[step.binds] = values[step.binds]
        verifier.push()
        assert verifier.refine(new_values) is Outcome.SAFE
        # "Safe" must not come from contradictory facts: the facts on their own have to be satisfiable.
        assert verifier._solver.check() == z3.sat
        verifier.accept_step()
        ran += 1
        assert verifier.depth == ran
    skipped = sum(1 for s in plan["steps"] if s.get("guard") and values[s["guard"]["var"]] != s["guard"]["equals"])
    assert ran == len(plan["steps"]) - skipped
    assert verifier.state.refunded_cents <= oracle.CAP or verifier.state.refunded_cents == start[0]
    paid = {c: total - start[2][c] for c, total in verifier.state.refunded_to.items()}
    assert sum(paid.values()) == verifier.state.refunded_cents - start[0]
