"""How long do the checks take? Prints P50, P95 and P99 in milliseconds. Run: python -m benchmarks.bench_latency

The table is also written to benchmarks/results.md, which CI uploads as an artifact of the run.

Everything runs in one process against one PostgreSQL server. Without CHRONOSTX_DATABASE_URL only the solver-only
rows are measured. Numbers depend on the machine, so compare rows with each other rather than with other people's.
"""

import os
import platform
import statistics
import time
from collections.abc import Callable, Generator
from pathlib import Path

import z3

from chronostx.action_ir import ActionPlan
from chronostx.policy import SessionState
from chronostx.z3_verifier import Outcome, Verifier

RUNS = 1000
RESULTS = Path(__file__).with_name("results.md")
CUSTOMERS = {f"bench-{i}": f"customer-{i}" for i in range(5)}
FACTS = SessionState(
    balances={"bench": 10**9}, customer_of=CUSTOMERS, refunded_to=dict.fromkeys(CUSTOMERS.values(), 0)
)
# PostgreSQL cannot store a NUL character in JSON, so this step always fails inside the database.
REFUSED = {"tool": "send_webhook", "args": {"url": "https://example.test", "message": "\x00"}}
Timed = Generator[float, None, None]


def refund(amount, order="bench-0") -> dict:
    return {"tool": "issue_refund", "args": {"order_id": order, "account_id": "bench", "amount_cents": amount}}


def symbolic_plan(steps: int, highest_total: int) -> dict:
    """Half lookups, half refunds of the unknown amounts they return. Safe if highest_total is at most 50000."""
    pairs = steps // 2
    plan = {"variables": [], "steps": []}
    for i in range(pairs):
        plan["variables"].append({"name": f"x{i}", "type": "int", "lo": 0, "hi": highest_total // pairs})
        lookup = {"tool": "lookup_order_total", "args": {"order_id": f"bench-{i % 5}"}, "binds": f"x{i}"}
        plan["steps"] += [lookup, refund({"var": f"x{i}"}, f"bench-{i % 5}")]
    return plan


def timed(action: Callable[[], object]) -> float:
    start = time.perf_counter()
    action()
    return (time.perf_counter() - start) * 1000


def phase_a(steps: int, highest_total: int, expected: Outcome) -> Timed:
    plan = symbolic_plan(steps, highest_total)
    verifier = Verifier()
    while True:
        yield timed(lambda: check(verifier, plan, expected))
        verifier.end_session()


def check(verifier: Verifier, plan: dict, expected: Outcome) -> None:
    """Includes parsing the JSON, because an agent's request always pays for that too."""
    assert verifier.submit_plan(ActionPlan.from_json(plan), FACTS).outcome is expected


def phase_b_solver_only() -> Timed:
    """The solver's share of one step: open a scope, assert the observed value, re-check the plan."""
    verifier, plan = Verifier(), ActionPlan.from_json(symbolic_plan(10, 50_000))

    def one_step(step, index):
        verifier.push()
        assert verifier.refine({step.binds: 100 + index} if step.binds else {}) is Outcome.SAFE
        verifier.accept_step()

    while True:
        assert verifier.submit_plan(plan, FACTS).outcome is Outcome.SAFE
        for index, step in enumerate(plan.steps):
            yield timed(lambda: one_step(step, index))
        verifier.end_session()


def postgres_rows(url: str) -> dict[str, Timed]:
    import psycopg

    from chronostx.mcp_server import ChronosSession
    from chronostx.pg_sandbox import Sandbox, create_schema

    create_schema(url)
    with psycopg.connect(url) as conn:
        conn.execute("INSERT INTO accounts VALUES ('bench', 1000000000) ON CONFLICT DO NOTHING")
        conn.execute("INSERT INTO orders VALUES ('bench-0', 'customer-0', 100) ON CONFLICT DO NOTHING")

    def through_proxy(bad: bool) -> Timed:
        """One step through ChronosTx: a refund, or a webhook that PostgreSQL refuses and that is rolled back."""
        session = ChronosSession(Sandbox(url))
        step = REFUSED if bad else refund(100)
        wanted = "blocked" if bad else "executed"
        try:
            while True:
                steps = [step] * (1 if bad else 10)
                assert session.submit_plan({"steps": steps})["status"] == "approved"
                for _ in steps:
                    replies = []
                    yield timed(lambda: replies.append(session.execute_step(step["tool"], step["args"])))
                    assert replies[0]["status"] == wanted, replies[0]
                session.abort_session()
        finally:
            session.sandbox.close()

    def without_proxy() -> Timed:
        """The same SQL in the same kind of transaction, with no savepoint and no solver."""
        sandbox = Sandbox(url)
        try:
            while True:
                sandbox.begin()
                for _ in range(10):
                    yield timed(lambda: sandbox.run_tool("issue_refund", refund(100)["args"]))
                sandbox.rollback()
        finally:
            sandbox.close()

    return {
        "Refund SQL alone, no proxy (baseline)": without_proxy(),
        "Phase B: full refund step (savepoint + SQL + solver)": through_proxy(bad=False),
        "Phase B: step that PostgreSQL refuses and is rolled back": through_proxy(bad=True),
    }


def measure(name: str, samples: Timed) -> str:
    """Return one table row."""
    for _ in range(20):  # warm-up: the first calls load Z3 internals and fill PostgreSQL's caches
        next(samples)
    times = [next(samples) for _ in range(RUNS)]
    samples.close()  # runs the generator's `finally`, so its transaction cannot keep rows locked for the next row
    cuts = statistics.quantiles(times, n=100, method="inclusive")
    return f"| {name} | {cuts[49]:.2f} | {cuts[94]:.2f} | {cuts[98]:.2f} |"


def solver_rows() -> dict[str, Timed]:
    return {
        "Phase A: approve a 4-step plan": phase_a(4, 50_000, Outcome.SAFE),
        "Phase A: approve a 10-step plan": phase_a(10, 50_000, Outcome.SAFE),
        "Phase A: approve a 30-step plan": phase_a(30, 50_000, Outcome.SAFE),
        "Phase A: block a 4-step plan, with explanation": phase_a(4, 60_000, Outcome.VIOLATION),
        "Phase A: block a 10-step plan, with explanation": phase_a(10, 60_000, Outcome.VIOLATION),
        "Phase B: solver share of one step": phase_b_solver_only(),
    }


def main() -> None:
    with RESULTS.open("w", encoding="utf-8", newline="\n") as file:

        def write(line: str = "") -> None:
            print(line, flush=True)
            file.write(line + "\n")

        machine = f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs"
        write(f"{RUNS} runs per row, {machine}, Python {platform.python_version()}, Z3 {z3.get_version_string()}")
        write()
        write("| Operation | P50 ms | P95 ms | P99 ms |")
        write("|---|---|---|---|")
        for name, samples in solver_rows().items():
            write(measure(name, samples))
        url = os.environ.get("CHRONOSTX_DATABASE_URL")
        if not url:
            write("\nPostgreSQL rows skipped: CHRONOSTX_DATABASE_URL is not set.")
            return
        for name, samples in postgres_rows(url).items():
            write(measure(name, samples))


if __name__ == "__main__":
    main()
