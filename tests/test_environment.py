"""Checks that the test run really uses the runtime the spec asks for."""

import os
import sys

import psycopg
import pytest


def test_python_is_3_12():
    assert sys.version_info[:2] == (3, 12)


@pytest.mark.postgres
def test_postgres_is_16():
    with psycopg.connect(os.environ["CHRONOSTX_DATABASE_URL"]) as conn:
        assert conn.info.server_version // 10000 == 16
