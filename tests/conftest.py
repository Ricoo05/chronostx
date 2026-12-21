"""Shared fixtures. Tests marked `postgres` need a real PostgreSQL 16 server."""

import os

import pytest

DATABASE_URL = os.environ.get("CHRONOSTX_DATABASE_URL")


def pytest_collection_modifyitems(items):
    """Skip database tests on a machine without PostgreSQL, but never in CI."""
    if DATABASE_URL or os.environ.get("CHRONOSTX_REQUIRE_POSTGRES"):
        return
    for item in items:
        if item.get_closest_marker("postgres"):
            item.add_marker(pytest.mark.skip(reason="set CHRONOSTX_DATABASE_URL to run"))
