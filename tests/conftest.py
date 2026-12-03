"""Store fixtures: every contract test runs on SQLite and on a real Postgres (design 03 §14).

Postgres comes from PROMPTDECK_TEST_DATABASE_URL, or patchwright's PATCHWRIGHT_TEST_DATABASE_URL.
Without either the Postgres half errors, never skips. Each test gets a schema of its own.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from promptdeck._store import open_store


@pytest.fixture(scope="session")
def pd_postgres_url() -> str:
    url = os.environ.get("PROMPTDECK_TEST_DATABASE_URL") or os.environ.get(
        "PATCHWRIGHT_TEST_DATABASE_URL"
    )
    if not url:
        pytest.fail("set PROMPTDECK_TEST_DATABASE_URL (or PATCHWRIGHT_TEST_DATABASE_URL)")
    return url


@pytest.fixture
def pg_dsn(pd_postgres_url: str) -> Iterator[str]:
    """A Postgres DSN whose promptdeck schema exists only for this test."""
    schema = f"pd_{secrets.token_hex(4)}"
    sep = "&" if "?" in pd_postgres_url else "?"
    try:
        yield f"{pd_postgres_url}{sep}promptdeck_schema={schema}"
    finally:
        with psycopg.connect(pd_postgres_url, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


@pytest.fixture
def sqlite_dsn(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'promptdeck.db'}"


@pytest.fixture(params=["sqlite", "postgres"])
def dsn(request: pytest.FixtureRequest) -> str:
    name = "sqlite_dsn" if request.param == "sqlite" else "pg_dsn"
    return str(request.getfixturevalue(name))


@pytest.fixture
def store(dsn: str) -> Iterator[Any]:
    s = open_store(dsn)
    s.migrate()
    try:
        yield s
    finally:
        s.close()
