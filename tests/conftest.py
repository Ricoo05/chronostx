"""Shared fixtures. Tests marked `postgres` need a real PostgreSQL 16 server."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import psycopg
import pytest

from chronostx.pg_sandbox import create_schema

DATABASE_URL = os.environ.get("CHRONOSTX_DATABASE_URL")


def pytest_collection_modifyitems(items):
    """Skip database tests on a machine without PostgreSQL, but never in CI."""
    if DATABASE_URL or os.environ.get("CHRONOSTX_REQUIRE_POSTGRES"):
        return
    for item in items:
        if item.get_closest_marker("postgres"):
            item.add_marker(pytest.mark.skip(reason="set CHRONOSTX_DATABASE_URL to run"))


@pytest.fixture
def database_url():
    """A database with the schema and a few known rows. The tables are EMPTIED first: never point it at real data."""
    create_schema(DATABASE_URL)
    with psycopg.connect(DATABASE_URL) as conn:
        conn.execute(
            "TRUNCATE orders, customers, customer_pii, api_secrets, accounts, refunds, outbox_events RESTART IDENTITY"
        )
        conn.execute("INSERT INTO accounts VALUES ('m1', 100000)")
        conn.execute("INSERT INTO orders VALUES ('A', 'c1', 30000), ('B', 'c2', 45000), ('A2', 'c1', 9000)")
        # Lets a test make PostgreSQL refuse a refund halfway through the step, after the balance has changed.
        conn.execute("ALTER TABLE refunds DROP CONSTRAINT IF EXISTS test_fault")
        conn.execute("ALTER TABLE refunds ADD CONSTRAINT test_fault CHECK (amount_cents <> 666)")
        conn.execute("INSERT INTO customers VALUES ('c1', 'VIP'), ('c2', 'STANDARD')")
        conn.execute("INSERT INTO customer_pii VALUES ('c1', 'Test Person', 'person@example.test')")
        conn.execute("INSERT INTO api_secrets VALUES ('demo', 'not-a-real-secret')")
    return DATABASE_URL


@pytest.fixture
def webhook_receiver():
    """A real local HTTP server. `received` lists (Idempotency-Key, body); `answers` queues status codes to return."""
    received, answers = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.headers["Idempotency-Key"], body))
            self.send_response(answers.pop(0) if answers else 200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}/hook", received=received, answers=answers)
    server.shutdown()
    server.server_close()
