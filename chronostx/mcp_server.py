"""The MCP proxy: the only door between an agent and the database.

ChronosSession joins the two halves. For every step it opens one PostgreSQL savepoint and one Z3 scope together, and
it closes them together. build_server() exposes the session to an agent as MCP tools.
"""

import logging
import os
import threading
from typing import Any

import psycopg
from mcp.server import MCPServer
from pydantic import StrictInt

from chronostx.action_ir import ActionPlan, PlanError, Step
from chronostx.pg_sandbox import OutboxDispatcher, Sandbox, ToolFailed, create_schema
from chronostx.policy import accounts_used
from chronostx.z3_verifier import OffPlanCall, Outcome, PlanVerdict, Verifier

log = logging.getLogger(__name__)

Reply = dict[str, Any]


class ChronosSession:
    """One agent's session. All methods return plain dicts, ready to be sent as JSON."""

    def __init__(self, sandbox: Sandbox):
        self.sandbox = sandbox
        self.verifier = Verifier()
        # The MCP SDK may run tool calls on several threads. A session is one ordered story, so calls take turns.
        self._lock = threading.Lock()

    # --- Phase A ---

    def submit_plan(self, data: Any) -> Reply:
        with self._lock:
            try:
                plan = ActionPlan.from_json(data)
                accounts = accounts_used(plan)
                # A plan without refunds cannot change the total, so it does not have to wait for the refund lock.
                refunded = self.sandbox.lock_refund_total() if accounts else 0
                balances = self.sandbox.lock_balances(accounts)
            except PlanError as error:
                self._release_if_unused()
                return {"status": "rejected", "reason": "malformed_plan", "message": str(error)}
            except psycopg.Error as error:
                return self._lose_session(error)
            verdict = self.verifier.submit_plan(plan, balances, refunded)
            if verdict.outcome is Outcome.SAFE:
                return {"status": "approved", "steps": len(plan.steps), "next_step": self._next_step()}
            self._release_if_unused()
            return _describe_refusal(verdict)

    def _release_if_unused(self) -> None:
        """A refused first plan must not leave accounts locked. Later in a session the kept steps still need them."""
        if self.sandbox.depth == 0:
            self.sandbox.rollback()

    # --- Phase B ---

    def execute_step(self, tool: str, args: dict[str, Any]) -> Reply:
        with self._lock:
            try:
                step, supplied = self.verifier.check_adherence(tool, args)
            except OffPlanCall as error:
                # Nothing was opened or written, so the approved plan is still good.
                return {"status": "rejected", "reason": "off_plan", "message": str(error)}
            try:
                self.sandbox.open_savepoint()
            except psycopg.Error as error:
                return self._lose_session(error)
            self.verifier.push()
            try:
                outcome, data = self._run(step, args, supplied)
            except ToolFailed as error:
                return self._undo_step("tool_failed", str(error))
            except psycopg.Error as error:
                # Only the class name. PostgreSQL's own message can quote row contents.
                return self._undo_step("database_error", type(error).__name__)
            except Exception as error:  # fail closed: a bug must never leave a half-finished step behind
                log.exception("unexpected error in %s", tool)
                return self._undo_step("internal_error", type(error).__name__)
            if outcome is not Outcome.SAFE:
                return self._undo_step(outcome.value.lower(), _WHY_BLOCKED[outcome])
            self.verifier.accept_step()
            self._check_lockstep()
            return {"status": "executed", "result": data, "next_step": self._next_step()}

    def _run(self, step: Step, args: dict[str, Any], supplied: dict[str, Any]) -> tuple[Outcome, Reply | None]:
        """Run one step inside its savepoint and let the solver judge what came back."""
        if not self.verifier.in_bounds(supplied):  # values from the agent are checked before they reach any SQL
            return Outcome.OUT_OF_BOUNDS, None
        result = self.sandbox.run_tool(step.tool, args)
        values = supplied | ({step.binds: result.observed} if step.binds else {})
        return self.verifier.refine(values), result.data

    def _undo_step(self, reason: str, message: str) -> Reply:
        """ROLLBACK TO SAVEPOINT and solver.pop() together. The step's result is withheld from the agent."""
        try:
            self.sandbox.rollback_savepoint()
        except psycopg.Error as error:
            return self._lose_session(error)
        self.verifier.reject_step()
        self._check_lockstep()
        return {
            "status": "blocked",
            "reason": reason,
            "message": f"{message}. The step was rolled back and the plan is void; submit a new plan.",
        }

    def _lose_session(self, error: psycopg.Error) -> Reply:
        """The transaction cannot be trusted any more, so drop all of it."""
        self.sandbox.rollback()
        self.verifier.end_session()
        return {
            "status": "session_lost",
            "reason": type(error).__name__,
            "message": "Everything since the last commit was rolled back; submit a new plan.",
        }

    def _check_lockstep(self) -> None:
        if self.sandbox.depth != self.verifier.depth:
            raise RuntimeError(f"savepoints ({self.sandbox.depth}) and solver scopes ({self.verifier.depth}) differ")

    def _next_step(self) -> str | None:
        step = self.verifier.next_step
        return step.tool if step else None

    # --- End of session ---

    def commit_session(self) -> Reply:
        with self._lock:
            if self.verifier.next_step is not None:
                message = f"the approved plan still has steps to run, next is {self._next_step()}"
                return {"status": "rejected", "reason": "plan_unfinished", "message": message}
            if self.sandbox.depth == 0:
                return {"status": "rejected", "reason": "nothing_to_commit", "message": "no step has run"}
            self._check_lockstep()
            steps = self.sandbox.depth
            try:
                self.sandbox.commit()
            except psycopg.Error as error:
                # If the connection died during COMMIT, nobody can tell from here whether it took effect.
                self._lose_session(error)
                message = "COMMIT failed or its outcome is unknown; check the database before trying again"
                return {"status": "commit_uncertain", "reason": type(error).__name__, "message": message}
            self.verifier.end_session()
            return {"status": "committed", "steps": steps}

    def abort_session(self) -> Reply:
        with self._lock:
            self.sandbox.rollback()
            self.verifier.end_session()
            return {"status": "aborted"}


_WHY_BLOCKED = {
    Outcome.OUT_OF_BOUNDS: "A value fell outside the bounds the plan was proved for",
    Outcome.VIOLATION: "The remaining plan could break a rule",
    Outcome.TIMEOUT: "The solver could not confirm safety in time",
}


def _describe_refusal(verdict: PlanVerdict) -> Reply:
    if verdict.outcome is Outcome.TIMEOUT:
        return {"status": "blocked", "reason": "timeout", "message": _WHY_BLOCKED[Outcome.TIMEOUT]}
    values = " and ".join(f"{name} = {value}" for name, value in verdict.witness.items())
    return {
        "status": "blocked",
        "reason": "violation",
        "message": f"Plan fails if {values}" if values else "Plan always fails",
        "witness": verdict.witness,
        "violations": [{"rule": v.rule, "minimized_core": v.minimized_core} for v in verdict.violations],
    }


INSTRUCTIONS = """\
Every action needs an approved plan. Call submit_plan with all the steps you intend to take, then call the tools in
exactly that order with exactly those arguments, then commit_session. If a step is blocked, submit a new plan.

Plan format: {"variables": [{"name": "total", "type": "int", "lo": 0, "hi": 40000}, {"name": "vip", "type": "bool"}],
"steps": [{"tool": "check_customer_is_vip", "args": {"customer_id": "c1"}, "binds": "vip"},
{"tool": "lookup_order_total", "args": {"order_id": "A"}, "binds": "total"},
{"tool": "issue_refund", "args": {"order_id": "A", "account_id": "merchant", "amount_cents": {"var": "total"}},
"guard": {"var": "vip", "equals": true}}]}
Use a variable for any amount you do not know yet. Skip a guarded step when its condition turns out false."""


def build_server(session: ChronosSession) -> MCPServer:
    """Expose the session as MCP tools. A tool that is not defined here does not exist for the agent."""
    server = MCPServer("chronostx", instructions=INSTRUCTIONS)

    @server.tool()
    def submit_plan(plan: dict[str, Any]) -> Reply:
        """Check a whole multi-step plan before anything runs. Replaces any earlier plan."""
        return session.submit_plan(plan)

    @server.tool()
    def lookup_order_total(order_id: str) -> Reply:
        """Read an order's total in cents."""
        return session.execute_step("lookup_order_total", {"order_id": order_id})

    @server.tool()
    def check_customer_is_vip(customer_id: str) -> Reply:
        """Read whether a customer is in the VIP tier."""
        return session.execute_step("check_customer_is_vip", {"customer_id": customer_id})

    @server.tool()
    def read_record(table: str, key: str) -> Reply:
        """Read one row from orders, customers, accounts, customer_pii or api_secrets."""
        return session.execute_step("read_record", {"table": table, "key": key})

    @server.tool()
    def issue_refund(order_id: str, account_id: str, amount_cents: StrictInt) -> Reply:
        """Refund an order in whole cents, paid from the given account."""
        args = {"order_id": order_id, "account_id": account_id, "amount_cents": amount_cents}
        return session.execute_step("issue_refund", args)

    @server.tool()
    def send_webhook(url: str, message: str) -> Reply:
        """Queue a webhook. It is sent only after commit_session."""
        return session.execute_step("send_webhook", {"url": url, "message": message})

    @server.tool()
    def commit_session() -> Reply:
        """Make every executed step permanent and release queued webhooks."""
        return session.commit_session()

    @server.tool()
    def abort_session() -> Reply:
        """Throw away everything since the last commit."""
        return session.abort_session()

    return server


def main() -> None:
    """Run the proxy over stdio, with the outbox dispatcher in a background thread."""
    # Logging goes to stderr. stdout carries the MCP protocol and must stay clean.
    logging.basicConfig(level=logging.INFO)
    database_url = os.environ.get("CHRONOSTX_DATABASE_URL")
    if not database_url:
        raise SystemExit("Set CHRONOSTX_DATABASE_URL first (see .env.example).")
    create_schema(database_url)
    stop = threading.Event()
    interval = float(os.environ.get("CHRONOSTX_DISPATCH_INTERVAL_S", "1.0"))
    dispatcher = threading.Thread(target=OutboxDispatcher(database_url).run, args=(stop, interval), daemon=True)
    dispatcher.start()
    try:
        build_server(ChronosSession(Sandbox(database_url))).run()
    finally:
        stop.set()
        dispatcher.join(timeout=10)


if __name__ == "__main__":
    main()
