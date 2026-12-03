"""Store fixtures: every contract test runs on SQLite and on a real Postgres (design 03 §14).

Postgres comes from PROMPTDECK_TEST_DATABASE_URL, or patchwright's PATCHWRIGHT_TEST_DATABASE_URL.
Without either the Postgres half errors, never skips. Each test gets a schema of its own.
"""

from __future__ import annotations

import os
import re
import secrets
import time
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest

from promptdeck import (
    CaseResult,
    CostCapExceeded,
    CostMeter,
    Deck,
    EvalReport,
    GatePolicy,
    PromptVersion,
)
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


# ----------------------------------------------------------------------------- decks and suites


class FakeSuite:
    """A scripted EvalSuite. The candidate's body carries its own script:

    - `score=0.78` sets the reported score (default 0.5);
    - `fail=k2` makes critical case k2 fail; `error=3` makes three cases error;
    - `raise=1` makes `run` raise.

    Ten quality cases q1..q10 and three critical cases k1..k3 run, each charging `case_usd`.
    """

    def __init__(
        self,
        *,
        policy: GatePolicy | None = None,
        suite_id: str = "test/fake:gate",
        suite_version: str = "1",
        estimate_usd: Decimal = Decimal("0"),
        case_usd: Decimal = Decimal("0"),
        model_ids: tuple[str, ...] = ("fake/1",),
        catch_cap: bool = True,
        delay: float = 0.0,
    ) -> None:
        self.policy = policy or GatePolicy()
        self.suite_id, self.suite_version = suite_id, suite_version
        self.estimate_usd, self.case_usd = estimate_usd, case_usd
        self.model_ids, self.catch_cap, self.delay = model_ids, catch_cap, delay
        self.runs: list[PromptVersion] = []

    @staticmethod
    def _marks(body: str) -> dict[str, list[str]]:
        marks: dict[str, list[str]] = {}
        for key, value in re.findall(r"\b(score|fail|error|raise)=([\w.]+)", body):
            marks.setdefault(key, []).append(value)
        return marks

    def estimate(self, candidate: PromptVersion) -> Decimal:
        return self.estimate_usd

    def run(self, candidate: PromptVersion, meter: CostMeter) -> EvalReport:
        self.runs.append(candidate)
        if self.delay:
            time.sleep(self.delay)
        marks = self._marks(candidate.body)
        if marks.get("raise"):
            raise RuntimeError("the fake suite broke")
        errors = int(marks.get("error", ["0"])[0])
        failing = set(marks.get("fail", []))
        planned = [(f"q{i}", False) for i in range(1, 11)] + [(f"k{i}", True) for i in (1, 2, 3)]
        done: list[CaseResult] = []
        for index, (case_id, critical) in enumerate(planned):
            errored = index < errors
            passed = not errored and case_id not in failing
            done.append(
                CaseResult(
                    case_id=case_id,
                    passed=passed,
                    score=1.0 if passed else 0.0,
                    critical=critical,
                    cost_usd=self.case_usd,
                    error="sandbox died" if errored else None,
                )
            )
            try:
                meter.charge(self.case_usd)
            except CostCapExceeded:
                if not self.catch_cap:
                    raise
                break
        score = float(marks.get("score", ["0.5"])[0])
        return EvalReport(
            score=score,
            cases=tuple(done),
            cost_usd=sum((c.cost_usd for c in done), Decimal("0")),
            model_ids=self.model_ids,
        )


@pytest.fixture
def fake_suite() -> type[FakeSuite]:
    return FakeSuite


@pytest.fixture
def deck(sqlite_dsn: str) -> Iterator[Deck]:
    d = Deck.open(sqlite_dsn, consumer="tests", migrate=True)
    try:
        yield d
    finally:
        d.close()


@pytest.fixture
def any_deck(dsn: str) -> Iterator[Deck]:
    """A deck on each store, for behaviour that touches locking or SQL."""
    d = Deck.open(dsn, consumer="tests", migrate=True)
    try:
        yield d
    finally:
        d.close()
