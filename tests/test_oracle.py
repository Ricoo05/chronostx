"""The oracle is only useful if it is right, so check it against cases worked out by hand."""

import ast
import sys
from pathlib import Path

import pytest

from tests import brute_force_oracle as oracle
from tests import oracle_independent


def refund(amount, order="A", **extra):
    args = {"order_id": order, "account_id": "m1", "amount_cents": amount}
    return {"tool": "issue_refund", "args": args, **extra}


def read(table):
    return {"tool": "read_record", "args": {"table": table, "key": "k"}}


HOOK = {"tool": "send_webhook", "args": {"url": "https://example.test", "message": "hi"}}
RICH = {"m1": 10**9}
CUSTOMERS = {"A": "ann", "B": "ben", "A2": "ann"}


def imports_of(module):
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    return {
        name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for name in ([node.module] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names])
    }


def test_imports_nothing_from_the_project_or_z3():
    assert imports_of(oracle) == {"itertools"}


def test_the_independent_oracle_imports_only_the_standard_library():
    """So nothing from chronostx, nothing from Z3, and nothing from the first oracle."""
    imported = imports_of(oracle_independent)
    assert imported == {"collections.abc", "itertools"}
    assert {name.split(".")[0] for name in imported} <= sys.stdlib_module_names


def broken(steps, money=RICH):
    return oracle.broken_rules({"steps": steps}, {}, money, CUSTOMERS)


@pytest.mark.parametrize("amount, rules", [(24_999, set()), (25_000, set()), (25_001, {"budget"})])
def test_cap_edges(amount, rules):
    assert broken([refund(25_000, "A"), refund(amount, "B")]) == rules


@pytest.mark.parametrize("amount, rules", [(9_999, set()), (10_000, set()), (10_001, {"customer"})])
def test_customer_cap_edges_over_two_orders(amount, rules):
    assert broken([refund(20_000, "A"), refund(amount, "A2")]) == rules


def test_what_happened_before_the_plan_counts():
    plan = {"steps": [refund(1)]}
    assert oracle.broken_rules(plan, {}, RICH, CUSTOMERS, 50_000) == {"budget"}
    assert oracle.broken_rules(plan, {}, RICH, CUSTOMERS, 0, False, {"ann": 30_000}) == {"customer"}
    assert oracle.broken_rules(plan, {}, RICH, CUSTOMERS, 0, False, {"ben": 30_000}) == set()


def test_domain_has_the_grid_the_cap_edges_and_the_bounds():
    values = oracle.domain({"name": "x", "type": "int", "lo": 0, "hi": 50_001})
    assert {0, 1, 5_000, 45_000, 29_999, 30_000, 30_001, 39_999, 40_000, 40_001, 49_999, 50_000, 50_001} <= set(values)
    assert oracle.domain({"name": "x", "type": "int", "lo": 7, "hi": 12_345}) == [7, 5_000, 10_000, 12_345]


def test_balance_must_not_go_negative():
    assert broken([refund(300), refund(300)], {"m1": 600}) == set()
    assert broken([refund(300), refund(300)], {"m1": 599}) == {"budget"}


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
    assert (oracle.find_violation({"steps": steps}, RICH, CUSTOMERS) is None) == safe


def test_guard_opposite_branches_are_safe_and_same_branch_is_not():
    def plan(webhook_when):
        return {
            "variables": [{"name": "vip", "type": "bool"}],
            "steps": [
                read("customer_pii") | {"guard": {"var": "vip", "equals": True}},
                HOOK | {"guard": {"var": "vip", "equals": webhook_when}},
            ],
        }

    assert oracle.find_violation(plan(False), RICH, CUSTOMERS) is None
    assert oracle.find_violation(plan(True), RICH, CUSTOMERS) == {"vip": True}
