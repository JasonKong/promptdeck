"""One contract suite for both stores (design 03, section 7; PD-STO-1)."""

from __future__ import annotations

import threading
import time
from decimal import Decimal
from typing import Any

import psycopg
import pytest

from promptdeck import (
    CaseResult,
    EvalResult,
    IntegrityError,
    OutcomeSummary,
    ShadowConfig,
    ShadowObservation,
    StoreUnavailable,
    content_sha256,
)
from promptdeck._ids import new_id, utc_now
from promptdeck._store import NewActivation, NewVersion, UsageRow, open_store
from promptdeck._store._sql import GENESIS, audit_hash, audit_material, check_migrated

NAME = "pw/fix_failing_check"


def new_version(body: str, variables: dict[str, Any] | None = None, **kw: Any) -> NewVersion:
    schema = variables or {}
    return NewVersion(
        body=body,
        variables=schema,
        sha256=content_sha256(body, schema),
        change_note=kw.pop("change_note", "a contract test version"),
        created_by=kw.pop("created_by", "tester"),
        created_at=kw.pop("created_at", utc_now()),
        base_version=kw.pop("base_version", None),
        source=kw.pop("source", "api"),
        version=kw.pop("version", None),
    )


def seed(store: Any, *bodies: str) -> None:
    with store.transaction(NAME) as tx:
        if tx.prompt() is None:
            tx.create_prompt("the fix prompt", utc_now())
        for body in bodies:
            tx.insert_version(new_version(body))


def raw(store: Any, sql: str) -> None:
    with store._read() as conn:
        conn.execute(sql)


def test_unmigrated_store_is_unavailable(dsn: str) -> None:
    s = open_store(dsn)
    try:
        with pytest.raises(StoreUnavailable, match="migrate"):
            check_migrated(s)
        with pytest.raises(StoreUnavailable):
            s.get_prompt(NAME)
    finally:
        s.close()


def test_migrations_are_recorded_and_edits_refused(store: Any) -> None:
    check_migrated(store)
    assert store.migrate() == []
    raw(store, "UPDATE schema_migrations SET sha256 = 'edited'")
    with pytest.raises(IntegrityError, match="edited"):
        store.migrate()


@pytest.mark.req("PD-MOD-2")
def test_versions_are_dense_and_assigned_under_the_lock(store: Any) -> None:
    seed(store, "one", "two")
    assert [v.version for v in store.list_versions(NAME)] == [2, 1]
    with store.transaction(NAME) as tx, pytest.raises(IntegrityError, match="gap"):
        tx.insert_version(new_version("four", version=4))
    with pytest.raises(Exception, match=r"(?i)unique"), store.transaction(NAME) as tx:
        tx.insert_version(new_version("one"))  # the same content hash twice
    assert [v.version for v in store.list_versions(NAME)] == [2, 1]  # rolled back
    assert store.get_version(NAME, 2).body == "two"
    assert store.get_version_by_sha(NAME, content_sha256("one", {})).version == 1
    assert store.list_versions(NAME, limit=1, before=2)[0].version == 1


@pytest.mark.req("PD-MOD-1")
def test_versions_and_audit_events_are_immutable(store: Any) -> None:
    seed(store, "one")
    with store.transaction(NAME) as tx:
        tx.append_audit("tester", "version_published", {"version": 1})
    for sql in (
        "UPDATE prompt_versions SET body = 'changed'",
        "DELETE FROM prompt_versions",
        "UPDATE audit_events SET actor = 'mallory'",
        "DELETE FROM audit_events",
    ):
        with pytest.raises(Exception, match="immutable"):
            raw(store, sql)
    assert store.get_version(NAME, 1).body == "one"


@pytest.mark.req("PD-MOD-4")
def test_pointer_moves_write_activations(store: Any) -> None:
    seed(store, "one", "two")
    with store.transaction(NAME) as tx:
        first = tx.move_pointer(NewActivation(1, "restore", "seed", "tester", utc_now()))
    with store.transaction(NAME) as tx:
        second = tx.move_pointer(
            NewActivation(2, "publish", "better", "tester", utc_now(), "pev_x")
        )
    assert (first.from_version, first.to_version) == (None, 1)
    assert (second.from_version, second.to_version, second.eval_result_id) == (1, 2, "pev_x")
    assert store.get_prompt(NAME).active_version == 2
    assert [a.kind for a in store.activations(NAME)] == ["restore", "publish"]


def test_json_decimal_and_time_round_trips(store: Any) -> None:
    variables = {"text": {"type": "string", "default": "naïve, ü é ok", "max_length": 99}}
    with store.transaction(NAME) as tx:
        tx.create_prompt("x", utc_now())
        written = tx.insert_version(new_version("bonjour {{ text }}", variables))
    read = store.get_version(NAME, 1)
    assert read == written and read.variables == variables
    assert read.sha256 == content_sha256(read.body, read.variables)
    when = utc_now()
    result = EvalResult(
        id=new_id("pev"),
        name=NAME,
        candidate_version=1,
        candidate_sha256=read.sha256,
        baseline_version=None,
        baseline_sha256=None,
        baseline_reused_from=None,
        suite_id="pw/fix:gate",
        suite_version="3",
        rule="paired",
        score=0.75,
        baseline_score=None,
        tolerance=0.02,
        min_score=0.0,
        decision="accept",
        reasons=("ok",),
        warnings=("a warning",),
        cost_usd=Decimal("1.234567"),
        baseline_cost_usd=Decimal("0"),
        metered_usd=Decimal("1.2"),
        model_ids=("m1", "m2"),
        dry_run=False,
        imported=False,
        actor="tester",
        started_at=when,
        finished_at=when,
        summary={"net": -1, "t": 1, "nested": {"p": 0.5}},
    )
    cases = [
        ("candidate", CaseResult("LH-1", True, 1.0, critical=True, cost_usd=Decimal("0.5"))),
        ("candidate", CaseResult("LH-2", False, 0.0, trial=2, detail="x" * 20_000)),
        ("baseline", CaseResult("LH-1", True, 1.0, error="boom")),
    ]
    with store.transaction(NAME) as tx:
        tx.insert_eval_result(result, cases)
    assert store.get_eval_result(result.id) == result
    assert store.eval_results(NAME, candidate_sha256=read.sha256)[0].id == result.id
    stored = store.eval_cases(result.id)
    assert [(side, c.case_id, c.trial) for side, c in stored] == [
        ("baseline", "LH-1", 1),
        ("candidate", "LH-1", 1),
        ("candidate", "LH-2", 2),
    ]
    detail = stored[2][1].detail
    assert detail is not None and len(detail.encode()) <= 16 * 1024
    assert detail.endswith("[truncated]")
    assert stored[1][1].cost_usd == Decimal("0.5") and stored[1][1].critical


@pytest.mark.req("PD-AUD-2")
def test_audit_events_are_hash_chained(store: Any) -> None:
    seed(store, "one")
    with store.transaction(NAME) as tx:
        tx.append_audit("a", "version_published", {"version": 1, "note": "é"})
        tx.append_audit("a", "activation", {"to": 1})
    with store.transaction(None) as tx:
        tx.append_audit("b", "publish_rejected", {"guards": ["PD-PUB-2"]}, prompt_name=NAME)
    events = store.audit_events()
    assert [e.seq for e in events] == [1, 2, 3]
    prev = GENESIS
    for e in events:
        assert e.prev_hash == prev
        assert e.hash == audit_hash(
            prev, audit_material(e.seq, e.at, e.actor, e.action, e.prompt_name, e.detail)
        )
        prev = e.hash
    assert events[2].prompt_name == NAME


@pytest.mark.req("PD-PUB-6")
def test_usage_rows_accumulate(store: Any) -> None:
    seed(store, "one")
    rows = [UsageRow(NAME, "patchwright", ("b", "a"), 1, "2026-12-01T00:00:00.000Z")]
    store.record_usage(rows)
    store.record_usage(
        [UsageRow(NAME, "patchwright", ("a", "b"), 2, "2026-12-02T00:00:00.000Z", 3)]
    )
    store.record_usage([UsageRow("pw/unknown_prompt", "x", (), 1, utc_now())])  # ignored
    (row,) = store.usage(NAME, "2026-11-01T00:00:00.000Z")
    assert (row.variable_names, row.last_version, row.renders) == (("a", "b"), 2, 4)
    assert row.first_seen_at == "2026-12-01T00:00:00.000Z"
    assert store.usage(NAME, "2026-12-03T00:00:00.000Z") == []


def test_shadow_config_and_observations(store: Any) -> None:
    seed(store, "one", "two")
    with store.transaction(NAME) as tx:
        tx.set_shadow(ShadowConfig(2, 0.25, "2026-12-10T00:00:00.000Z", 20), utc_now())
    assert store.get_prompt(NAME).shadow == ShadowConfig(2, 0.25, "2026-12-10T00:00:00.000Z", 20)
    obs = ShadowObservation(
        NAME,
        1,
        2,
        "job_1",
        "candidate_better",
        OutcomeSummary("succeeded", 1.0, Decimal("0.4"), 9, 1200, {"k": "v"}),
        OutcomeSummary("failed"),
        "2026-12-03T01:00:00.000Z",
    )
    store.record_shadow(obs)
    assert store.shadow_observations(NAME, 2) == [obs]
    assert store.shadow_count_since(NAME, 2, "2026-12-03T00:00:00.000Z") == 1
    assert store.shadow_count_since(NAME, 2, "2026-12-04T00:00:00.000Z") == 0
    with store.transaction(NAME) as tx:
        tx.set_shadow(None, utc_now())
        tx.set_archived(True, "tester", "retired", utc_now())
    record = store.get_prompt(NAME)
    assert record.shadow is None and record.archived and record.archive_reason == "retired"
    assert store.list_prompts() == [] and len(store.list_prompts(include_archived=True)) == 1


@pytest.mark.req("PD-STO-1")
def test_the_prompt_lock_serialises_writers(store: Any) -> None:
    seed(store, "v1")
    order: list[str] = []
    entered = threading.Event()

    def slow() -> None:
        with store.transaction(NAME) as tx:
            entered.set()
            n = tx.max_version()
            time.sleep(0.4)
            tx.insert_version(new_version(f"slow after {n}"))
            order.append("slow")

    def fast() -> None:
        entered.wait(5)
        with store.transaction(NAME) as tx:
            n = tx.max_version()
            tx.insert_version(new_version(f"fast after {n}"))
            order.append("fast")

    threads = [threading.Thread(target=slow), threading.Thread(target=fast)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert order == ["slow", "fast"]
    bodies = [v.body for v in reversed(store.list_versions(NAME))]
    assert bodies == ["v1", "slow after 1", "fast after 2"]


PID = "(SELECT id FROM prompts LIMIT 1)"
ROLE_CASES = [
    ("promptdeck_reader", "SELECT count(*) FROM prompt_versions", "ok"),
    (
        "promptdeck_reader",
        "INSERT INTO prompt_versions (id, prompt_id, version, body, variables, sha256,"
        f" change_note, created_by, created_at, source) VALUES ('x', {PID}, 9, 'b', '{{}}', 's',"
        " 'n', 'c', now(), 'api')",
        "denied",
    ),
    ("promptdeck_reader", f"UPDATE prompts SET active_version = 1 WHERE id = {PID}", "denied"),
    (
        "promptdeck_reader",
        f"INSERT INTO variable_usage VALUES ({PID}, 'c', '[]', 1, now(), now(), 1)",
        "ok",
    ),
    ("promptdeck_publisher", f"UPDATE prompts SET active_version = 1 WHERE id = {PID}", "ok"),
    ("promptdeck_publisher", f"UPDATE prompts SET description = 'x' WHERE id = {PID}", "denied"),
    ("promptdeck_publisher", "UPDATE prompt_versions SET body = 'x'", "denied"),
    ("promptdeck_publisher", "DELETE FROM audit_events", "denied"),
]


def test_postgres_roles_follow_section_7_4(pg_dsn: str) -> None:
    s = open_store(pg_dsn)
    s.migrate()
    seed(s, "one")
    s.close()
    schema = pg_dsn.rsplit("promptdeck_schema=", 1)[1]
    base = pg_dsn.split("?")[0]

    def attempt(role: str, sql: str) -> str:
        with psycopg.connect(base, autocommit=True, options=f"-c search_path={schema}") as conn:
            conn.execute(f"SET ROLE {role}")
            try:
                conn.execute(sql)  # type: ignore[arg-type]
                return "ok"
            except psycopg.errors.InsufficientPrivilege:
                return "denied"

    assert [attempt(role, sql) for role, sql, _ in ROLE_CASES] == [e for _, _, e in ROLE_CASES]
