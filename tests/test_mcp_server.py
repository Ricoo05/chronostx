"""The proxy as an agent sees it: through a real MCP client."""

import asyncio
import os
import sys

import psycopg
import pytest
from mcp import Client, MCPError, StdioServerParameters

from chronostx.action_ir import TOOLS
from chronostx.mcp_server import ChronosSession, build_server
from tests.test_plan_adherence import PLAN, FakeSandbox


def talk(target, conversation):
    async def main():
        async with Client(target) as client:
            return await conversation(client)

    return asyncio.run(main())


def test_agent_sees_only_the_allowlisted_tools():
    async def names(client):
        return {tool.name for tool in (await client.list_tools()).tools}

    server = build_server(ChronosSession(FakeSandbox()))
    assert talk(server, names) == set(TOOLS) | {"submit_plan", "commit_session", "abort_session"}


@pytest.mark.parametrize(
    "tool, args",
    [
        ("run_sql", {"query": "SELECT 1"}),
        ("issue_refund", {"order_id": "A", "account_id": "m1", "amount_cents": "500"}),
    ],
)
def test_unknown_tool_or_wrong_type_never_reaches_the_session(tool, args):
    sandbox = FakeSandbox()

    async def call_fails(client):
        try:
            return (await client.call_tool(tool, args)).is_error
        except MCPError:  # the SDK may report an unknown tool as a protocol error instead
            return True

    assert talk(build_server(ChronosSession(sandbox)), call_fails)
    assert sandbox.log == []


def test_plan_execute_commit_over_mcp():
    async def conversation(client):
        async def call(tool, **args):
            return (await client.call_tool(tool, args)).structured_content

        refund = {"order_id": "A", "account_id": "m1"}
        return [
            await call("submit_plan", plan=PLAN),
            await call("lookup_order_total", order_id="A"),
            await call("issue_refund", **refund, amount_cents=1),
            await call("issue_refund", **refund, amount_cents=30_000),
            await call("issue_refund", order_id="B", account_id="m1", amount_cents=500),
            await call("send_webhook", url="https://example.test", message="done"),
            await call("commit_session"),
        ]

    replies = talk(build_server(ChronosSession(FakeSandbox({"lookup_order_total": 30_000}))), conversation)
    wanted = ["approved", "executed", "rejected", "executed", "executed", "executed", "committed"]
    assert [r["status"] for r in replies] == wanted


@pytest.mark.postgres
def test_the_real_process_over_stdio_delivers_a_webhook(database_url, webhook_receiver):
    """Everything at once: a separate server process, PostgreSQL, the dispatcher thread and an HTTP receiver."""
    target = StdioServerParameters(
        command=sys.executable,
        args=["-m", "chronostx.mcp_server"],
        env=os.environ | {"CHRONOSTX_DATABASE_URL": database_url, "CHRONOSTX_DISPATCH_INTERVAL_S": "0.05"},
    )
    refund = {"order_id": "A", "account_id": "m1", "amount_cents": 30_000}
    hook = {"url": webhook_receiver.url, "message": "refunded"}
    plan = {"steps": [{"tool": "issue_refund", "args": refund}, {"tool": "send_webhook", "args": hook}]}

    async def conversation(client):
        async def status(tool, args):
            return (await client.call_tool(tool, args)).structured_content["status"]

        assert await status("submit_plan", {"plan": plan}) == "approved"
        assert await status("issue_refund", refund) == "executed"
        assert await status("send_webhook", hook) == "executed"
        await asyncio.sleep(0.3)  # several dispatcher polls
        assert webhook_receiver.received == []  # nothing leaves before the commit
        assert await status("commit_session", {}) == "committed"
        for _ in range(200):
            if webhook_receiver.received:
                break
            await asyncio.sleep(0.05)

    talk(target, conversation)
    assert [body for _, body in webhook_receiver.received] == [{"message": "refunded"}]
    with psycopg.connect(database_url) as conn:
        assert conn.execute("SELECT balance_cents FROM accounts").fetchone() == (70_000,)
