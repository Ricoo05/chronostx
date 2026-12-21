"""The Z3 engine: prove a whole plan safe first (Phase A), then follow it one step at a time (Phase B).

Phase A asks Z3 one question: "is there any allowed input for which this plan breaks a rule?"
    F(tau) AND (NOT phi1 OR NOT phi2)
F(tau) describes everything the plan can do; phi1 is the budget rule and phi2 the taint rule. The limit per customer
is a third rule of the same kind as phi1. UNSAT means no such
input exists, so the plan is safe for all of them. SAT comes with a concrete example of how it goes wrong.

Phase B opens one solver scope per step. The caller pairs each push() here with one SAVEPOINT in PostgreSQL.
"""

from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

import z3

from chronostx.action_ir import ActionPlan, IntVar, Ref, Step
from chronostx.policy import (
    BLOCKS_EGRESS,
    CUSTOMER_REFUND_CAP_CENTS,
    REFUND_CAP_CENTS,
    SessionState,
    accounts_used,
    advance,
    effect_of,
    orders_refunded,
)

PHASE_A_TIMEOUT_MS = 2_000  # one check of the whole plan, before anything is locked for long
PHASE_B_TIMEOUT_MS = 150  # the per-step budget fixed by the spec

Labelled = list[tuple[str, z3.BoolRef]]  # each formula keeps a readable name, for use in explanations


class Outcome(Enum):
    SAFE = "SAFE"  # UNSAT: no input breaks a rule
    VIOLATION = "VIOLATION"  # SAT: Z3 found an input that does
    TIMEOUT = "TIMEOUT"  # UNKNOWN: Z3 gave up, which is treated as unsafe
    OUT_OF_BOUNDS = "OUT_OF_BOUNDS"  # a real value fell outside the domain the proof assumed


class OffPlanCall(Exception):
    """The call is not the next step of the approved plan."""


@dataclass(frozen=True)
class Violation:
    rule: str
    minimized_core: list[str]  # made small by Z3 on a best-effort basis; not guaranteed to be the smallest


@dataclass(frozen=True)
class PlanVerdict:
    outcome: Outcome
    witness: dict[str, int | bool] = field(default_factory=dict)
    violations: list[Violation] = field(default_factory=list)


@dataclass
class Encoding:
    """A plan as formulas. `trace` is F(tau): starting state, domains D(x), and one transition per step."""

    inputs: dict[str, z3.ExprRef]
    trace: Labelled
    rules: dict[str, Labelled]


def encode(plan: ActionPlan, start: SessionState, prefix: str) -> Encoding:
    """Translate a plan into formulas. `prefix` keeps this plan's names apart from earlier plans' names."""
    inputs = {v.name: (z3.Int if isinstance(v, IntVar) else z3.Bool)(prefix + v.name) for v in plan.variables}
    refunded, taint = z3.Int(f"{prefix}refunded@0"), z3.BitVec(f"{prefix}taint@0", 2)
    balances = {a: z3.Int(f"{prefix}balance[{a}]@0") for a in accounts_used(plan)}
    known = [refunded == start.refunded_cents, taint == start.taint]
    known += [balances[a] == start.balances[a] for a in balances]
    customers = sorted({start.customer_of[order] for order in orders_refunded(plan)})
    refunded_to = {c: z3.Int(f"{prefix}refunded_to[{c}]@0") for c in customers}
    known += [refunded_to[c] == start.refunded_to[c] for c in customers]
    trace: Labelled = [("starting point: earlier refunds, balances and taint", z3.And(known))]
    trace += [
        (f"bounds: {v.lo} <= {v.name} <= {v.hi}", z3.And(v.lo <= inputs[v.name], inputs[v.name] <= v.hi))
        for v in plan.variables
        if isinstance(v, IntVar)
    ]
    egress_rule: Labelled = []
    for i, step in enumerate(plan.steps, start=1):
        effect = effect_of(step)
        # A guarded step has an effect only on the branch where its flag has the wanted value.
        runs = inputs[step.guard.var] == step.guard.equals if step.guard else z3.BoolVal(True)
        # A step gets new state variables only for what it changes. Everything else carries over under the same name,
        # which is the same as saying "unchanged" and keeps unrelated steps out of the explanations.
        change = []
        if effect.account is not None:
            amount = inputs[effect.refund.var] if isinstance(effect.refund, Ref) else z3.IntVal(effect.refund)
            paid = z3.If(runs, amount, 0)
            before, refunded = refunded, z3.Int(f"{prefix}refunded@{i}")
            change.append(refunded == before + paid)
            before, balances[effect.account] = balances[effect.account], z3.Int(f"{prefix}balance[{effect.account}]@{i}")
            change.append(balances[effect.account] == before - paid)
            customer = start.customer_of[effect.order]
            before, refunded_to[customer] = refunded_to[customer], z3.Int(f"{prefix}refunded_to[{customer}]@{i}")
            change.append(refunded_to[customer] == before + paid)
        if effect.taint:
            before, taint = taint, z3.BitVec(f"{prefix}taint@{i}", 2)
            change.append(taint == before | z3.If(runs, z3.BitVecVal(effect.taint, 2), z3.BitVecVal(0, 2)))
        if effect.is_egress:
            clean = (taint & BLOCKS_EGRESS) == 0
            egress_rule.append((f"rule: step {i} may send only if no PII or SECRET was read", z3.Implies(runs, clean)))
        trace.append((f"step {i}: {step.tool}", z3.And(change)))
    # Refunds are never negative, so totals only rise and balances only fall. The final state is the worst one.
    budget_rule: Labelled = [(f"rule: total refunds <= {REFUND_CAP_CENTS} cents", refunded <= REFUND_CAP_CENTS)]
    budget_rule += [(f"rule: balance of {a} >= 0", balances[a] >= 0) for a in balances]
    customer_rule: Labelled = [
        (f"rule: refunds to customer {c} <= {CUSTOMER_REFUND_CAP_CENTS} cents", refunded_to[c] <= CUSTOMER_REFUND_CAP_CENTS)
        for c in customers
    ]
    rules = {"refund_budget": budget_rule, "customer_refund_limit": customer_rule, "taint_egress": egress_rule}
    return Encoding(inputs, trace, rules)


def _to_python(value: z3.ExprRef) -> int | bool:
    return z3.is_true(value) if z3.is_bool(value) else value.as_long()


def explain(encoding: Encoding, model: z3.ModelRef) -> tuple[dict[str, int | bool], list[Violation]]:
    """Turn a SAT model into the input values that break the plan, plus the reasons.

    A SAT answer has no unsat core. So we fix every input to its witness value w and claim that the broken rule
    holds anyway: F(tau) AND x = w AND phi_j. That is false by construction, and its core names the culprits.
    """

    def value_of(expr: z3.ExprRef) -> z3.ExprRef:
        return model.eval(expr, model_completion=True)

    witness = {name: _to_python(value_of(symbol)) for name, symbol in encoding.inputs.items()}
    pinned = [(f"input: {name} = {witness[name]}", encoding.inputs[name] == witness[name]) for name in witness]
    violations = []
    for rule, clauses in encoding.rules.items():
        if all(z3.is_true(value_of(clause)) for _, clause in clauses):
            continue
        solver = z3.Solver()
        solver.set("timeout", PHASE_A_TIMEOUT_MS)
        solver.set("unsat_core", True)
        solver.set(":core.minimize", True)
        tracked = encoding.trace + pinned + clauses
        # Track by number, not by label: labels contain customer and account names, which Z3 might print differently.
        for number, (_, formula) in enumerate(tracked):
            solver.assert_and_track(formula, f"t{number}")
        blamed = {str(c) for c in solver.unsat_core()} if solver.check() == z3.unsat else set()
        # Z3 returns the core unordered, so put it back into plan order.
        core = [label for number, (label, _) in enumerate(tracked) if f"t{number}" in blamed]
        violations.append(Violation(rule, core or ["(no core: solver timeout)"]))
    return witness, violations


class Verifier:
    """One warm solver per session. Its scope depth always equals the number of open savepoints."""

    def __init__(self, taint: int = 0):
        self._solver = z3.Solver()
        self._plans_seen = 0
        self.state = SessionState(taint=taint)
        self._void_plan()

    @property
    def depth(self) -> int:
        return self._solver.num_scopes()

    @property
    def next_step(self) -> Step | None:
        return self._plan.steps[self._cursor] if self._plan and self._cursor < len(self._plan.steps) else None

    def _void_plan(self) -> None:
        self._plan: ActionPlan | None = None
        self._cursor = 0
        self._observed: dict[str, int | bool] = {}

    def _solve(self, question: z3.BoolRef, timeout_ms: int) -> Outcome:
        self._solver.set("timeout", timeout_ms)
        answer = self._solver.check(question)
        if answer == z3.unsat:
            return Outcome.SAFE
        return Outcome.VIOLATION if answer == z3.sat else Outcome.TIMEOUT  # UNKNOWN is never treated as safe

    # --- Phase A ---

    def submit_plan(self, plan: ActionPlan, facts: SessionState) -> PlanVerdict:
        """Check a whole plan. Any earlier plan is void from here on, even if this one is refused.

        `facts` holds the current values in PostgreSQL, which the caller must have locked. Its taint is ignored,
        because only the verifier knows what this agent has read.
        """
        self._void_plan()
        self._plans_seen += 1
        start = replace(facts, taint=self.state.taint)
        encoding = encode(plan, start, prefix=f"plan{self._plans_seen}.")
        breaks_a_rule = z3.Bool(f"plan{self._plans_seen}.breaks_a_rule")
        holds = [clause for clauses in encoding.rules.values() for _, clause in clauses]
        formulas = [f for _, f in encoding.trace] + [breaks_a_rule == z3.Not(z3.And(holds))]

        self._solver.push()  # a scratch scope, so a refused plan leaves nothing behind in the solver
        self._solver.add(formulas)
        outcome = self._solve(breaks_a_rule, PHASE_A_TIMEOUT_MS)
        found = explain(encoding, self._solver.model()) if outcome is Outcome.VIOLATION else ({}, [])
        self._solver.pop()
        if outcome is Outcome.SAFE:
            self._solver.add(formulas)
            self._plan, self._inputs, self._breaks_a_rule, self.state = plan, encoding.inputs, breaks_a_rule, start
        return PlanVerdict(outcome, *found)

    # --- Phase B ---

    def check_adherence(self, tool: str, args: dict[str, Any]) -> tuple[Step, dict[str, Any]]:
        """Require the call to be exactly the next approved step. Runs before any savepoint is opened.

        Returns the step, and the runtime values the agent supplied for variables that had none yet.
        """
        step = self.next_step
        if step is None:
            raise OffPlanCall("no approved step is left; submit a plan first")
        if tool != step.tool or set(args) != set(step.args):
            raise OffPlanCall(f"the next approved step is {step.tool} with {sorted(step.args)}")
        supplied: dict[str, Any] = {}
        for name, planned in step.args.items():
            if isinstance(planned, Ref) and planned.var not in self._observed:
                supplied[planned.var] = args[name]
                continue
            expected = self._observed[planned.var] if isinstance(planned, Ref) else planned
            # Compare types too, because in Python 1 == True == 1.0.
            if type(args[name]) is not type(expected) or args[name] != expected:
                raise OffPlanCall(f"argument {name!r} differs from the approved plan")
        return step, supplied

    def push(self) -> None:
        self._solver.push()

    def in_bounds(self, values: dict[str, Any]) -> bool:
        return all(self._plan.variable(name).contains(value) for name, value in values.items())

    def refine(self, values: dict[str, Any]) -> Outcome:
        """Tell the solver what the unknowns turned out to be, then re-check the rest of the plan."""
        # Bounds come first. A value outside D(x) contradicts F(tau), and a contradiction would look like UNSAT, "safe".
        if not self.in_bounds(values):
            return Outcome.OUT_OF_BOUNDS
        self._solver.add([self._inputs[name] == value for name, value in values.items()])
        self._observed.update(values)
        return self._solve(self._breaks_a_rule, PHASE_B_TIMEOUT_MS)

    def accept_step(self) -> None:
        """Keep the step's scope, record what it did, and move to the next step that will actually run."""
        effect = effect_of(self.next_step)
        paid = self._observed[effect.refund.var] if isinstance(effect.refund, Ref) else effect.refund
        self.state = advance(self.state, effect, paid)
        self._cursor += 1
        # Steps on a branch that was not taken have no effect, so they are passed over rather than executed.
        while self.next_step and self.next_step.guard:
            guard = self.next_step.guard
            if self._observed[guard.var] == guard.equals:
                break
            self._cursor += 1

    def reject_step(self) -> None:
        """Undo the step's scope. The rest of the plan is void, so the agent has to submit a new one."""
        self._solver.pop()
        self._void_plan()

    def end_session(self) -> None:
        """Start clean after COMMIT or ROLLBACK, but keep taint: a database rollback cannot make an agent forget."""
        self._solver.reset()
        self._void_plan()
        self.state = SessionState(taint=self.state.taint)
