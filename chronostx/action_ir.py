"""The plan language: what an agent may propose, as plain immutable data.

An ActionPlan is a list of tool calls (Steps) plus the symbolic variables they use. A symbolic variable stands for
a value nobody knows yet, such as an order total that will only be read from PostgreSQL later. All we know up
front is its domain D(x), for example "between 0 and 40000 cents".

Everything here is checked when it is built. The verifier can therefore assume that any plan it is given is well formed.
"""

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any

# PostgreSQL BIGINT is 64-bit. Staying far below it means no sum in a plan can overflow a column.
MAX_CENTS = 10**12
# Keeps solver work bounded: an agent cannot stall the proxy with an enormous plan.
MAX_STEPS = 64
MAX_VARIABLES = 64
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,62}")


class PlanError(ValueError):
    """The plan is malformed. It is rejected before the solver sees it."""


class ToolKind(Enum):
    DB_READ = "DB_READ"
    DB_MUTATION = "DB_MUTATION"
    EXTERNAL_EGRESS = "EXTERNAL_EGRESS"


@dataclass(frozen=True)
class ToolSpec:
    """The shape of one tool the proxy understands."""

    kind: ToolKind
    params: dict[str, type]  # parameter name -> int or str
    observes: type | None = None  # type of the value the tool can bind to a variable, if any


# Deny by default: a tool that is not listed here cannot appear in a plan, so it can never run.
# There is deliberately no "run this SQL" or "run this command" tool.
TOOLS: dict[str, ToolSpec] = {
    "lookup_order_total": ToolSpec(ToolKind.DB_READ, {"order_id": str}, observes=int),
    "check_customer_is_vip": ToolSpec(ToolKind.DB_READ, {"customer_id": str}, observes=bool),
    "read_record": ToolSpec(ToolKind.DB_READ, {"table": str, "key": str}),
    "issue_refund": ToolSpec(
        ToolKind.DB_MUTATION, {"order_id": str, "account_id": str, "amount_cents": int}
    ),
    "send_webhook": ToolSpec(ToolKind.EXTERNAL_EGRESS, {"url": str, "message": str}),
}


@dataclass(frozen=True)
class IntVar:
    """An unknown whole number of cents with lo <= value <= hi. The range is its domain D(x)."""

    name: str
    lo: int
    hi: int

    def __post_init__(self):
        _check_name(self.name)
        # `type(x) is int` and not isinstance: in Python, True is also an int.
        if type(self.lo) is not int or type(self.hi) is not int:
            raise PlanError(f"{self.name}: bounds must be whole cents")
        # Amounts are never negative. A negative refund would lower the running total and hide a later one.
        if not 0 <= self.lo <= self.hi <= MAX_CENTS:
            raise PlanError(f"{self.name}: bounds must satisfy 0 <= lo <= hi <= {MAX_CENTS}")

    def contains(self, value: Any) -> bool:
        return type(value) is int and self.lo <= value <= self.hi


@dataclass(frozen=True)
class BoolVar:
    """An unknown yes/no value that decides which branch runs."""

    name: str

    def __post_init__(self):
        _check_name(self.name)

    def contains(self, value: Any) -> bool:
        return type(value) is bool


@dataclass(frozen=True)
class Ref:
    """Use of a symbolic variable as a tool argument."""

    var: str


@dataclass(frozen=True)
class Guard:
    """The step runs only if the yes/no variable `var` turns out to equal `equals`."""

    var: str
    equals: bool


@dataclass(frozen=True)
class Step:
    """One planned tool call."""

    tool: str
    args: dict[str, int | str | Ref]
    binds: str | None = None  # variable that receives the value this tool observes
    guard: Guard | None = None


@dataclass(frozen=True)
class ActionPlan:
    variables: tuple[IntVar | BoolVar, ...]
    steps: tuple[Step, ...]

    def __post_init__(self):
        _validate(self)

    def variable(self, name: str) -> IntVar | BoolVar:
        return next(v for v in self.variables if v.name == name)

    @staticmethod
    def from_json(data: Any) -> "ActionPlan":
        """Build a plan from the JSON an agent sends. Unknown keys are errors, so a typo is never ignored."""
        _check_keys(data, "plan", required={"steps"}, optional={"variables"})
        variables = tuple(_parse_variable(v) for v in _as_list(data.get("variables", []), "variables"))
        steps = tuple(_parse_step(s) for s in _as_list(data["steps"], "steps"))
        return ActionPlan(variables, steps)


# --- Validation -------------------------------------------------------------------------------------------------


def _check_name(name: Any) -> None:
    if type(name) is not str or not _NAME.fullmatch(name):
        raise PlanError(f"bad variable name: {name!r}")


def _validate(plan: ActionPlan) -> None:
    if not 1 <= len(plan.steps) <= MAX_STEPS:
        raise PlanError(f"a plan needs 1 to {MAX_STEPS} steps")
    if len(plan.variables) > MAX_VARIABLES:
        raise PlanError(f"a plan may use at most {MAX_VARIABLES} variables")
    types = {v.name: (int if isinstance(v, IntVar) else bool) for v in plan.variables}
    if len(types) != len(plan.variables):
        raise PlanError("variable names must be unique")
    for number, step in enumerate(plan.steps, start=1):
        _validate_call(number, step, types)
    _validate_binding_order(plan)


def _validate_call(number: int, step: Step, types: dict[str, type]) -> None:
    """Check one step against the allowlist: known tool, exact parameters, right types."""
    spec = TOOLS.get(step.tool) if type(step.tool) is str else None
    if spec is None:
        raise PlanError(f"step {number}: unknown tool {step.tool!r}")
    if type(step.args) is not dict or set(step.args) != set(spec.params):
        raise PlanError(f"step {number}: {step.tool} takes exactly {sorted(spec.params)}")
    for name, wanted in spec.params.items():
        value = step.args[name]
        if isinstance(value, Ref):
            # Only amounts may be symbolic. Table names and URLs must be known when the plan is checked.
            if wanted is not int or types.get(value.var) is not int:
                raise PlanError(f"step {number}: {name} cannot use variable {value.var!r}")
        elif type(value) is not wanted:
            raise PlanError(f"step {number}: {name} must be {wanted.__name__}")
        elif wanted is int and not 0 <= value <= MAX_CENTS:
            raise PlanError(f"step {number}: {name} must be between 0 and {MAX_CENTS}")
    if step.binds is not None and (spec.observes is None or types.get(step.binds) is not spec.observes):
        raise PlanError(f"step {number}: {step.tool} cannot bind {step.binds!r}")
    if step.guard is not None and (
        types.get(step.guard.var) is not bool or type(step.guard.equals) is not bool
    ):
        raise PlanError(f"step {number}: a guard needs a yes/no variable and true or false")


def _validate_binding_order(plan: ActionPlan) -> None:
    """Each variable gets exactly one value, and no step uses it before that value arrives.

    This matters for soundness. If x could be 5 in one place and 6 in another, the solver would hold x = 5 and
    x = 6 together. That is a contradiction, every later check would come back UNSAT, and UNSAT means "safe".
    """
    bound_at: dict[str, int] = {}
    for index, step in enumerate(plan.steps):
        if step.binds is not None:
            if step.binds in bound_at:
                raise PlanError(f"variable {step.binds!r} is bound twice")
            bound_at[step.binds] = index
    for index, step in enumerate(plan.steps):
        for value in step.args.values():
            if isinstance(value, Ref) and bound_at.get(value.var, -1) >= index:
                raise PlanError(f"step {index + 1} uses {value.var!r} before it is read")
        if step.guard is not None:
            source = bound_at.get(step.guard.var)
            # The branch must be decided by a database read that always runs, never by the agent's own say-so.
            if source is None or source >= index or plan.steps[source].guard is not None:
                raise PlanError(
                    f"step {index + 1}: guard {step.guard.var!r} must be read by an earlier unguarded step"
                )


# --- JSON parsing -----------------------------------------------------------------------------------------------


def _as_list(data: Any, what: str) -> list:
    if type(data) is not list:
        raise PlanError(f"{what} must be a list")
    return data


def _check_keys(data: Any, what: str, required: set[str], optional: set[str] = frozenset()) -> None:
    if type(data) is not dict:
        raise PlanError(f"{what} must be an object")
    if not required <= set(data) <= required | optional:
        raise PlanError(f"{what} needs {sorted(required)} and may have {sorted(optional)}")


def _parse_variable(data: Any) -> IntVar | BoolVar:
    if type(data) is dict and data.get("type") == "bool":
        _check_keys(data, "bool variable", {"name", "type"})
        return BoolVar(data["name"])
    _check_keys(data, "int variable", {"name", "type", "lo", "hi"})
    if data["type"] != "int":
        raise PlanError("variable type must be 'int' or 'bool'")
    return IntVar(data["name"], data["lo"], data["hi"])


def _parse_step(data: Any) -> Step:
    _check_keys(data, "step", {"tool", "args"}, {"binds", "guard"})
    if type(data["args"]) is not dict:
        raise PlanError("args must be an object")
    args = {name: _parse_arg(value) for name, value in data["args"].items()}
    guard = data.get("guard")
    if guard is not None:
        _check_keys(guard, "guard", {"var", "equals"})
        guard = Guard(_parse_var_name(guard["var"]), guard["equals"])
    binds = data.get("binds")
    return Step(data["tool"], args, None if binds is None else _parse_var_name(binds), guard)


def _parse_arg(value: Any) -> Any:
    """{"var": "x"} means "whatever x turns out to be". Anything else is a concrete value."""
    if type(value) is dict:
        _check_keys(value, "symbolic argument", {"var"})
        return Ref(_parse_var_name(value["var"]))
    return value


def _parse_var_name(name: Any) -> str:
    _check_name(name)
    return name
