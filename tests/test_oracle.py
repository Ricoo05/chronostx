"""The oracle is only useful if it is right, so check it against cases worked out by hand."""

import ast
from pathlib import Path

import pytest

from tests import brute_force_oracle as oracle


def refund(amount, account="m1", **extra):
    args = {"order_id": "A", "account_id": account, "amount_cents": amount}
    return {"tool": "issue_refund", "args": args, **extra}


def read(table):
    return {"tool": "read_record", "args": {"table": table, "key": "k"}}


HOOK = {"tool": "send_webhook", "args": {"url": "https://example.test", "message": "hi"}}
RICH = {"m1": 10**9, "m2": 10**9}


def test_imports_nothing_from_the_project_or_z3():
    tree = ast.parse(Path(oracle.__file__).read_text(encoding="utf-8"))
    imported = {
        name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for name in ([node.module] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names])
    }
    assert imported == {"itertools"}


@pytest.mark.parametrize("amount, safe", [(49_999, True), (50_000, True), (50_001, False)])
def test_cap_edges(amount, safe):
    assert (oracle.find_violation({"steps": [refund(amount)]}, RICH) is None) == safe


def test_domain_has_the_grid_the_cap_edges_and_the_bounds():
    values = oracle.domain({"name": "x", "type": "int", "lo": 0, "hi": 50_001})
    assert {0, 1, 5_000, 45_000, 39_999, 40_000, 40_001, 49_999, 50_000, 50_001} <= set(values)
    assert oracle.domain({"name": "x", "type": "int", "lo": 7, "hi": 12_345}) == [7, 5_000, 10_000, 12_345]


def test_balance_must_not_go_negative():
    plan = {"steps": [refund(300), refund(300)]}
    assert oracle.find_violation(plan, {"m1": 600}) is None
    assert oracle.find_violation(plan, {"m1": 599}) == {}


@pytest.mark.parametrize(
    "steps, safe",
    [
        ([read("customer_pii"), HOOK], False),
        ([read("api_secrets"), read("orders"), HOOK], False),
        ([HOOK, read("customer_pii")], True),
        ([read("orders"), HOOK], True),
    ],
)
def test_taint_order(steps, safe):
    assert (oracle.find_violation({"steps": steps}, RICH) is None) == safe


def test_guard_opposite_branches_are_safe_and_same_branch_is_not():
    def plan(webhook_when):
        return {
            "variables": [{"name": "vip", "type": "bool"}],
            "steps": [
                read("customer_pii") | {"guard": {"var": "vip", "equals": True}},
                HOOK | {"guard": {"var": "vip", "equals": webhook_when}},
            ],
        }

    assert oracle.find_violation(plan(False), RICH) is None
    assert oracle.find_violation(plan(True), RICH) == {"vip": True}
