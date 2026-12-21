"""A brute-force plan checker, written only from docs/RULES.md and a list of function signatures.

Its author did not see any other implementation of the rules. It replays the plan step by step for every combination
of the values listed under "The finite domain" in RULES.md and reports which rules break.
"""

from collections.abc import Iterator
from itertools import product

TOTAL_REFUND_LIMIT = 50_000
CUSTOMER_REFUND_LIMIT = 30_000

TABLE_LABELS = {
    "orders": "PUBLIC",
    "customers": "PUBLIC",
    "accounts": "PUBLIC",
    "customer_pii": "PII",
    "api_secrets": "SECRET",
}
TAINTING_LABELS = {"PII", "SECRET"}

GRID = range(0, 50_001, 5_000)
VALUES_AROUND_LIMITS = (1, 29_999, 30_000, 30_001, 39_999, 40_000, 40_001, 49_999, 50_000, 50_001)


def domain(variable: dict) -> list:
    """The sorted values to try for one entry of the plan's `variables`."""
    if variable["type"] == "bool":
        return [False, True]
    if variable["type"] != "int":
        raise ValueError(f"unknown variable type: {variable['type']!r}")
    lowest, highest = variable["lo"], variable["hi"]
    candidates = {*GRID, *VALUES_AROUND_LIMITS, lowest, highest}
    return sorted(value for value in candidates if lowest <= value <= highest)


def broken_rules(
    plan: dict,
    values: dict,
    balances: dict,
    customers: dict,
    refunded: int = 0,
    tainted: bool = False,
    received: dict | None = None,
) -> set[str]:
    """The rules ("budget", "taint", "customer") that the plan breaks when the variables have the given values."""
    return set(_violations(plan, values, balances, customers, refunded, tainted, received))


def find_violation(
    plan: dict,
    balances: dict,
    customers: dict,
    refunded: int = 0,
    tainted: bool = False,
    received: dict | None = None,
) -> dict | None:
    """Some assignment of values that breaks a rule, or None if no combination does."""
    variables = plan.get("variables") or []
    names = [variable["name"] for variable in variables]
    # Any order is correct. Starting with the largest amounts tends to reach a violation sooner.
    domains = [reversed(domain(variable)) for variable in variables]
    # Without variables, product() gives one empty combination, so the plan is still checked once.
    for combination in product(*domains):
        values = dict(zip(names, combination, strict=True))
        for _ in _violations(plan, values, balances, customers, refunded, tainted, received):
            return values
    return None


def _violations(
    plan: dict,
    values: dict,
    balances: dict,
    customers: dict,
    refunded: int,
    tainted: bool,
    received: dict | None,
) -> Iterator[str]:
    """Run the steps in order and yield a rule's name each time a step breaks it (possibly more than once).

    The run goes on after a violation, because one plan can break several rules. An unknown tool, table, account or
    order in a step that runs raises an error: RULES.md gives those no meaning, so guessing one could hide a mistake.
    """
    balances = dict(balances)  # copies, so that the caller's dictionaries stay as they were
    received = dict(received or {})

    for step in plan["steps"]:
        if not _runs(step, values):
            continue
        tool, args = step["tool"], step["args"]

        if tool == "issue_refund":
            amount = _amount(args["amount_cents"], values)
            account = args["account_id"]
            customer = customers[args["order_id"]]
            refunded += amount
            balances[account] -= amount
            received[customer] = received.get(customer, 0) + amount
            if refunded > TOTAL_REFUND_LIMIT or balances[account] < 0:
                yield "budget"
            if received[customer] > CUSTOMER_REFUND_LIMIT:
                yield "customer"
        elif tool == "send_webhook":
            if tainted:
                yield "taint"
        elif TABLE_LABELS[_table_read(tool, args)] in TAINTING_LABELS:
            tainted = True


def _runs(step: dict, values: dict) -> bool:
    """Whether the step's guard, if it has one, lets it run."""
    guard = step.get("guard")
    return guard is None or values[guard["var"]] == guard["equals"]


def _amount(amount_cents: int | dict, values: dict) -> int:
    """The refund in cents, looking up the variable if the amount is not a fixed number."""
    if isinstance(amount_cents, dict):
        return values[amount_cents["var"]]
    return amount_cents


def _table_read(tool: str, args: dict) -> str:
    """The table that a reading tool reads."""
    if tool == "lookup_order_total":
        return "orders"
    if tool == "check_customer_is_vip":
        return "customers"
    if tool == "read_record":
        return args["table"]
    raise ValueError(f"unknown tool: {tool!r}")
