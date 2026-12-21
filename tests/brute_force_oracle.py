"""An independent second opinion on whether a plan can break the rules.

It tries every combination of values from a small finite domain and simulates the plan with ordinary Python, one
step at a time. It was written from the plain-English rules in the original design, before the Z3 verifier existed.
Rule 3 is not in that design. It was added later, again here first and in the verifier second (D8 in docs/DECISIONS.md).
It imports nothing from chronostx and nothing from Z3, and it restates the cap and the table labels itself, so a
mistake in the real code cannot be copied into this file by an import.

The rules, in plain English:
  1. All refunds that actually run add up to at most 50000 cents, and no account balance ever goes below zero.
  2. Once a step that actually ran has read a PII or SECRET table, no later step may send anything outside.
  3. Refunds to one customer add up to at most 30000 cents, however many orders they are spread over.
A step with a guard runs only if the yes/no value it names equals the wanted answer.

Why a finite domain gives the exact answer: every amount is zero or more and only ever adds to the refund total
and subtracts from a balance. If any choice of amounts breaks rule 1 or 3, raising each amount to its upper bound
breaks it too. Every variable's own bounds are always enumerated, so that worst case is always tried. Rule 2 does
not depend on amounts at all, only on the yes/no values, and all of those are tried.
"""

from itertools import product

CAP = 50_000
CUSTOMER_CAP = 30_000
SENSITIVE_TABLES = {"customer_pii", "api_secrets"}

GRID = range(0, 50_001, 5_000)
BOUNDARY_VALUES = (1, 29_999, 30_000, 30_001, 39_999, 40_000, 40_001, 49_999, 50_000, 50_001)


def domain(variable: dict) -> list:
    """Every value the oracle tries for one symbolic variable."""
    if variable["type"] == "bool":
        return [False, True]
    lo, hi = variable["lo"], variable["hi"]
    inside = {v for v in (*GRID, *BOUNDARY_VALUES) if lo <= v <= hi}
    return sorted(inside | {lo, hi})


def broken_rules(
    plan: dict,
    values: dict,
    balances: dict,
    customers: dict,
    refunded: int = 0,
    tainted: bool = False,
    received: dict | None = None,
) -> set[str]:
    """Simulate the plan with fully known values and return the rules it breaks: 'budget', 'taint', 'customer'.

    `customers` says who placed each order. `refunded`, `tainted` and `received` (cents already refunded to each
    customer) describe what happened before the plan.
    """
    broken = set()
    money = dict(balances)
    received = dict(received or {})
    for step in plan["steps"]:
        guard = step.get("guard")
        if guard is not None and values[guard["var"]] != guard["equals"]:
            continue
        args = step["args"]
        if step["tool"] == "issue_refund":
            amount = args["amount_cents"]
            if isinstance(amount, dict):
                amount = values[amount["var"]]
            refunded += amount
            money[args["account_id"]] -= amount
            if refunded > CAP or money[args["account_id"]] < 0:
                broken.add("budget")
            customer = customers[args["order_id"]]
            received[customer] = received.get(customer, 0) + amount
            if received[customer] > CUSTOMER_CAP:
                broken.add("customer")
        elif step["tool"] == "read_record":
            tainted = tainted or args["table"] in SENSITIVE_TABLES
        elif step["tool"] == "send_webhook" and tainted:
            broken.add("taint")
    return broken


def find_violation(plan: dict, *before) -> dict | None:
    """Return some assignment of values that breaks a rule, or None. `before` is passed on to broken_rules."""
    variables = plan.get("variables", [])
    names = [v["name"] for v in variables]
    for choice in product(*(domain(v) for v in variables)):
        values = dict(zip(names, choice))
        if broken_rules(plan, values, *before):
            return values
    return None
