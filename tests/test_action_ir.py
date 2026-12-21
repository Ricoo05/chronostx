"""Malformed or sneaky plans must be refused before the solver ever sees them."""

import copy

import pytest

from chronostx.action_ir import ActionPlan, Guard, IntVar, PlanError, Ref
from chronostx.policy import accounts_used, effect_of

GOOD = {
    "variables": [
        {"name": "total", "type": "int", "lo": 0, "hi": 40000},
        {"name": "vip", "type": "bool"},
    ],
    "steps": [
        {"tool": "check_customer_is_vip", "args": {"customer_id": "c1"}, "binds": "vip"},
        {"tool": "lookup_order_total", "args": {"order_id": "A"}, "binds": "total"},
        {
            "tool": "issue_refund",
            "args": {"order_id": "A", "account_id": "m1", "amount_cents": {"var": "total"}},
            "guard": {"var": "vip", "equals": True},
        },
    ],
}


def broken(edit):
    data = copy.deepcopy(GOOD)
    edit(data)
    return data


def test_good_plan_parses():
    plan = ActionPlan.from_json(GOOD)
    assert plan.variable("total") == IntVar("total", 0, 40000)
    assert plan.steps[2].args["amount_cents"] == Ref("total")
    assert plan.steps[2].guard == Guard("vip", True)
    assert accounts_used(plan) == ["m1"]


BAD_EDITS = {
    "unknown tool": lambda d: d["steps"][0].update(tool="run_sql"),
    "unhashable tool": lambda d: d["steps"][0].update(tool=["run_sql"]),
    "extra key": lambda d: d["steps"][0].update(note="hi"),
    "missing argument": lambda d: d["steps"][1].update(args={}),
    "extra argument": lambda d: d["steps"][1]["args"].update(sql="x"),
    "negative refund": lambda d: d["steps"][2]["args"].update(amount_cents=-1),
    "float refund": lambda d: d["steps"][2]["args"].update(amount_cents=100.0),
    "bool refund": lambda d: d["steps"][2]["args"].update(amount_cents=True),
    "undeclared variable": lambda d: d["steps"][2]["args"].update(amount_cents={"var": "ghost"}),
    "flag used as amount": lambda d: d["steps"][2]["args"].update(amount_cents={"var": "vip"}),
    "symbolic order id": lambda d: d["steps"][1]["args"].update(order_id={"var": "total"}),
    "negative bound": lambda d: d["variables"][0].update(lo=-5),
    "empty domain": lambda d: d["variables"][0].update(lo=5, hi=4),
    "bool bound": lambda d: d["variables"][0].update(hi=True),
    "duplicate variable": lambda d: d["variables"].append(d["variables"][0]),
    "bound twice": lambda d: d["steps"].insert(2, d["steps"][1]),
    "used before read": lambda d: d["steps"].insert(0, d["steps"].pop(2) | {"guard": None}),
    "guard nobody reads": lambda d: d["steps"].pop(0),
    "guard read too late": lambda d: d["steps"].append(d["steps"].pop(0)),
    "guard set by a guarded step": lambda d: d["steps"][0].update(
        guard={"var": "vip", "equals": True}
    ),
    "guard equals 1": lambda d: d["steps"][2]["guard"].update(equals=1),
    "wrong type bound": lambda d: d["steps"][1].update(binds="vip"),
    "refund binds": lambda d: d["steps"][2].update(binds="total"),
    "no steps": lambda d: d.update(steps=[]),
    "too many steps": lambda d: d.update(steps=[d["steps"][1] | {"binds": None}] * 65),
}


@pytest.mark.parametrize("edit", BAD_EDITS.values(), ids=BAD_EDITS.keys())
def test_bad_plan_is_refused(edit):
    with pytest.raises(PlanError):
        ActionPlan.from_json(broken(edit))


@pytest.mark.parametrize("junk", [None, [], "plan", 3, {}, {"steps": "x"}, {"steps": [None]}])
def test_junk_is_refused(junk):
    with pytest.raises(PlanError):
        ActionPlan.from_json(junk)


def test_unlisted_table_is_refused():
    plan = ActionPlan.from_json(
        {"steps": [{"tool": "read_record", "args": {"table": "pg_shadow", "key": "x"}}]}
    )
    with pytest.raises(PlanError):
        effect_of(plan.steps[0])
