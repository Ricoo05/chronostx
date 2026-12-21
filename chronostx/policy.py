"""The rules, and what each tool does to the state those rules talk about.

Rule 1 (budget):   refunds total at most 50000 cents in any 24 hours, counting every session, and no account balance
                   goes below zero.
Rule 1b (customer): refunds to one customer total at most 30000 cents in any 24 hours, over all their orders.
Rule 2 (taint):    once the session has read a PII or SECRET table, no external egress may happen.

This file says what a step *means*. z3_verifier.py turns that meaning into formulas. Nothing here imports Z3.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from chronostx.action_ir import TOOLS, ActionPlan, PlanError, Ref, Step, ToolKind

REFUND_CAP_CENTS = 50_000
# Not in the spec (D8 in docs/DECISIONS.md). It has to be below the shared cap to have any effect.
CUSTOMER_REFUND_CAP_CENTS = 30_000
# Both caps count refunds from all sessions in this window, so opening a new session does not reset them.
REFUND_WINDOW_HOURS = 24

# Sensitivity labels are bits, so combining two labels is a bitwise OR and taint can only grow.
PUBLIC = 0
PII = 1
SECRET = 2
BLOCKS_EGRESS = PII | SECRET

# Deny by default: a table missing from this map cannot be read at all.
TABLE_SENSITIVITY: dict[str, int] = {
    "orders": PUBLIC,
    "customers": PUBLIC,
    "accounts": PUBLIC,
    "customer_pii": PII,
    "api_secrets": SECRET,
}

# Tables behind the tools that do not take a table name as an argument.
_FIXED_TABLE = {"lookup_order_total": "orders", "check_customer_is_vip": "customers"}


@dataclass(frozen=True)
class SessionState:
    """The part of the state the rules care about. The refund totals include refunds made by other sessions."""

    refunded_cents: int = 0
    taint: int = PUBLIC
    balances: Mapping[str, int] = field(default_factory=dict)
    customer_of: Mapping[str, str] = field(default_factory=dict)  # order -> customer, as PostgreSQL says
    refunded_to: Mapping[str, int] = field(default_factory=dict)  # customer -> cents


@dataclass(frozen=True)
class Effect:
    """What one step does to SessionState if it runs. `refund` may still be symbolic."""

    refund: int | Ref = 0
    account: str | None = None  # set for refunds only, like `order`
    order: str | None = None
    taint: int = PUBLIC
    is_egress: bool = False


def effect_of(step: Step) -> Effect:
    kind = TOOLS[step.tool].kind
    if kind is ToolKind.DB_READ:
        table = _FIXED_TABLE.get(step.tool) or step.args["table"]
        if table not in TABLE_SENSITIVITY:
            raise PlanError(f"unknown table {table!r}")
        return Effect(taint=TABLE_SENSITIVITY[table])
    if kind is ToolKind.DB_MUTATION:
        return Effect(refund=step.args["amount_cents"], account=step.args["account_id"], order=step.args["order_id"])
    return Effect(is_egress=True)


def accounts_used(plan: ActionPlan) -> list[str]:
    """Accounts the plan takes money from, sorted so two sessions always lock them in the same order."""
    return sorted({e.account for e in map(effect_of, plan.steps) if e.account is not None})


def orders_refunded(plan: ActionPlan) -> list[str]:
    """Orders the plan refunds, sorted for the same reason."""
    return sorted({e.order for e in map(effect_of, plan.steps) if e.order is not None})


def advance(state: SessionState, effect: Effect, refund_cents: int) -> SessionState:
    """The state after a step has really run. `refund_cents` is the amount that was actually paid."""
    balances, refunded_to = dict(state.balances), dict(state.refunded_to)
    if effect.account is not None:
        balances[effect.account] -= refund_cents
        refunded_to[state.customer_of[effect.order]] += refund_cents
    return replace(
        state,
        refunded_cents=state.refunded_cents + refund_cents,
        taint=state.taint | effect.taint,
        balances=balances,
        refunded_to=refunded_to,
    )
