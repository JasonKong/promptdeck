"""Deck: reads, rendering, activation, rollback, archive, history, diff and the audit log
(design 03, sections 3, 4.2, 8 and 11)."""

from __future__ import annotations

import logging
import threading
from decimal import Decimal
from typing import Any

import pytest

from promptdeck import (
    Deck,
    GatePolicy,
    IntegrityError,
    PromptNotFound,
    PublishResult,
    RollbackRefused,
    ShadowConfig,
    StoreUnavailable,
    SuiteNotFound,
    VersionNotFound,
)
from promptdeck._store._sql import GENESIS, audit_hash, audit_material

NAME = "demo/fixer"
VARS: dict[str, Any] = {"check": {"type": "string", "required": True}}


def body(n: int, score: float = 0.8, extra: str = "") -> str:
    return (
        f"Version {n}: fix the failing check {{{{ check }}}}, one file at a time."
        f" score={score}{extra}"
    )


def publish(deck: Deck, text: str, base: int | None, **kw: Any) -> PublishResult:
    return deck.publish(
        NAME,
        body=text,
        variables=kw.pop("variables", VARS),
        change_note=kw.pop("change_note", "A change worth a note."),
        base_version=base,
        created_by="ming",
        **kw,
    )


@pytest.fixture
def seeded(deck: Deck, fake_suite: Any) -> Deck:
    deck.register_suite(NAME, fake_suite())
    assert publish(deck, body(1), None).activated
    return deck


# ----------------------------------------------------------------------------- opening and reads


def test_open_refuses_an_unmigrated_store(sqlite_dsn: str, monkeypatch: Any) -> None:
    with pytest.raises(StoreUnavailable):
        Deck.open(sqlite_dsn)
    Deck.open(sqlite_dsn, migrate=True).close()
    Deck.open(sqlite_dsn).close()
    monkeypatch.delenv("PROMPTDECK_DSN", raising=False)
    with pytest.raises(StoreUnavailable, match="PROMPTDECK_DSN"):
        Deck.from_env()
    monkeypatch.setenv("PROMPTDECK_DSN", sqlite_dsn)
    monkeypatch.setenv("PROMPTDECK_CONSUMER", "worker")
    with Deck.from_env() as d:
        assert d.consumer == "worker"


@pytest.mark.req("PD-MOD-5")
def test_get_and_resolve_return_c5_versions(seeded: Deck) -> None:
    pv = seeded.get(NAME)
    assert (pv.name, pv.version, pv.base_version, pv.created_by) == (NAME, 1, None, "ming")
    assert pv.record() == {"name": NAME, "version": 1, "sha256": pv.sha256}
    assert seeded.resolve(f"{NAME}@1") == pv
    assert seeded.resolve(NAME) == pv
    assert seeded.resolve(f"{NAME}@active") == pv
    with pytest.raises(VersionNotFound):
        seeded.get(NAME, 9)
    with pytest.raises(PromptNotFound):
        seeded.get("demo/missing")


def test_a_prompt_with_only_a_candidate_has_no_active_version(deck: Deck) -> None:
    assert publish(deck, body(1), None, candidate=True).status == "stored_candidate"
    with pytest.raises(PromptNotFound, match="no active version"):
        deck.get(NAME)
    assert deck.get(NAME, 1).version == 1


@pytest.mark.req("PD-AUD-4")
def test_get_verifies_the_stored_hash(seeded: Deck) -> None:
    with seeded.store._read() as conn:
        conn.execute("DROP TRIGGER prompt_versions_no_update")
        conn.execute("UPDATE prompt_versions SET body = body || ' tampered'")
    with pytest.raises(IntegrityError):
        seeded.get(NAME)


def test_the_active_cache_honours_its_ttl_and_our_own_moves(seeded: Deck) -> None:
    cached = Deck(seeded.store, cache_ttl_seconds=60)
    assert cached.get(NAME).version == 1
    assert publish(seeded, body(2), 1).activated
    assert cached.get(NAME).version == 1  # another deck moved the pointer; the TTL holds
    cached.rollback(NAME, reason="Back to the first version.", actor="ming")
    assert cached.get(NAME).version == 1
    assert seeded.get(NAME).version == 1


# ----------------------------------------------------------------------------- rendering and usage


def test_render_records_variable_names_at_most_every_ten_minutes(seeded: Deck) -> None:
    pv = seeded.get(NAME)
    out = seeded.render(pv, {"check": "pytest"})
    assert "pytest" in out.text
    assert out.record() == pv.record()
    seeded.render(f"{NAME}@1", {"check": "ruff"})
    rows = seeded.store.usage(NAME, "2000-01-01T00:00:00.000Z")
    assert [(r.consumer, r.variable_names, r.renders) for r in rows] == [("tests", ("check",), 1)]
    seeded.flush_usage()
    rows = seeded.store.usage(NAME, "2000-01-01T00:00:00.000Z")
    assert rows[0].renders == 2


def test_a_failing_usage_write_never_breaks_a_render(seeded: Deck, monkeypatch: Any) -> None:
    def broken(rows: Any) -> None:
        raise StoreUnavailable("down")

    monkeypatch.setattr(seeded.store, "record_usage", broken)
    assert seeded.render(seeded.get(NAME), {"check": "pytest"}).text


# ----------------------------------------------------------------------------- the gate path


@pytest.mark.req("PD-GATE-3")
def test_a_worse_version_is_kept_but_not_activated(seeded: Deck) -> None:
    result = publish(seeded, body(2, score=0.7), 1)
    assert result.status == "rejected_gate"
    assert result.version == 2
    assert result.eval_result is not None
    assert result.eval_result.decision == "reject"
    assert seeded.get(NAME).version == 1
    assert seeded.get(NAME, 2).version == 2


@pytest.mark.req("PD-GATE-3")
def test_the_tolerance_boundary_accepts(seeded: Deck) -> None:
    assert publish(seeded, body(2, score=0.78), 1).activated
    assert publish(seeded, body(3, score=0.7599), 2).status == "rejected_gate"


@pytest.mark.req("PD-GATE-5")
def test_a_critical_regression_rejects(seeded: Deck) -> None:
    result = publish(seeded, body(2, score=0.9, extra=" fail=k2"), 1)
    assert result.status == "rejected_gate"
    assert result.eval_result is not None
    assert result.eval_result.summary["critical_regressions"] == ["k2#1"]


@pytest.mark.req("PD-GATE-6")
def test_errors_are_not_answers(seeded: Deck, fake_suite: Any) -> None:
    result = publish(seeded, body(2, extra=" error=2"), 1)
    assert result.status == "gate_error"
    seeded.register_suite(NAME, fake_suite())
    crashed = publish(seeded, body(3, extra=" raise=1"), 1)
    assert crashed.status == "gate_error"
    assert crashed.eval_result is not None
    assert "fake suite broke" in crashed.eval_result.reasons[0]
    assert seeded.get(NAME).version == 1


@pytest.mark.req("PD-GATE-8")
def test_an_aborted_run_keeps_its_finished_cases(seeded: Deck, fake_suite: Any) -> None:
    seeded.register_suite(
        NAME, fake_suite(case_usd=Decimal("1.00"), policy=GatePolicy(max_usd=Decimal("4.00")))
    )
    result = publish(seeded, body(2), 1)
    assert result.status == "aborted_cost_cap"
    assert result.eval_result is not None
    assert result.eval_result.metered_usd == Decimal("4.00")
    cases = seeded.store.eval_cases(result.eval_result.id)
    assert [side for side, _ in cases] == ["candidate"] * 4


@pytest.mark.req("PD-PUB-1")
def test_concurrent_publishes_from_one_base(any_deck: Deck, fake_suite: Any) -> None:
    any_deck.register_suite(NAME, fake_suite())
    assert publish(any_deck, body(1), None).activated
    any_deck.register_suite(NAME, fake_suite(delay=0.3))
    results: dict[str, PublishResult] = {}

    def run(tag: str) -> None:
        results[tag] = publish(any_deck, body(2, extra=f" {tag}"), 1)

    threads = [threading.Thread(target=run, args=(t,)) for t in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r.status for r in results.values()) == ["activated", "stale_after_eval"]
    assert any_deck.get(NAME).version in {2, 3}


def test_activate_runs_the_gate_on_a_stored_candidate(seeded: Deck) -> None:
    stored = publish(seeded, body(2), 1, candidate=True)
    assert stored.status == "stored_candidate"
    assert seeded.get(NAME).version == 1
    result = seeded.activate(NAME, 2, reason="Promote the candidate.", actor="ming")
    assert result.activated
    assert result.activation is not None
    assert result.activation.kind == "activate"
    assert seeded.activate(NAME, 2, reason="Promote it again.", actor="ming").status == (
        "rejected_guard"
    )


@pytest.mark.req("PD-PUB-1")
def test_activate_refuses_a_candidate_built_on_an_old_base(seeded: Deck) -> None:
    publish(seeded, body(2), 1, candidate=True)
    assert publish(seeded, body(3), 1).activated
    result = seeded.activate(NAME, 2, reason="Promote the old candidate.", actor="ming")
    assert [v.code for v in result.violations] == ["stale_base"]


def test_activate_without_a_suite(deck: Deck) -> None:
    publish(deck, body(1), None, candidate=True)
    result = deck.activate(NAME, 1, reason="First activation.", actor="ming")
    assert [v.guard for v in result.violations] == ["PD-PUB-10"]
    with pytest.raises(SuiteNotFound):
        deck.suite(NAME)


# ----------------------------------------------------------------------------- rollback


@pytest.mark.req("PD-GATE-9")
def test_rollback_is_one_call_without_a_gate(seeded: Deck, fake_suite: Any) -> None:
    assert publish(seeded, body(2), 1).activated
    assert publish(seeded, body(3), 2).activated
    suite = fake_suite()
    seeded.register_suite(NAME, suite)
    moved = seeded.rollback(NAME, reason="v3 broke the nightly run.", actor="ming")
    assert (moved.from_version, moved.to_version, moved.kind) == (3, 2, "rollback")
    assert suite.runs == []
    assert seeded.get(NAME).version == 2
    assert seeded.rollback(NAME, 1, reason="Back to the original.", actor="ming").to_version == 1


def test_rollback_only_to_a_version_that_was_active(seeded: Deck) -> None:
    publish(seeded, body(2, score=0.1), 1)  # rejected by the gate: never active
    with pytest.raises(RollbackRefused, match="never active"):
        seeded.rollback(NAME, 2, reason="Try the rejected one.", actor="ming")
    with pytest.raises(RollbackRefused, match="already active"):
        seeded.rollback(NAME, 1, reason="Stay where we are.", actor="ming")
    with pytest.raises(RollbackRefused, match="no version was active before"):
        seeded.rollback(NAME, reason="Nothing to go back to.", actor="ming")
    with pytest.raises(RollbackRefused, match="placeholder"):
        seeded.rollback(NAME, reason="fix", actor="ming")


@pytest.mark.req("PD-SHD-6")
def test_any_pointer_move_clears_the_shadow(seeded: Deck) -> None:
    assert publish(seeded, body(2), 1).activated
    publish(seeded, body(3), 2, candidate=True)
    with seeded.store.transaction(NAME) as tx:
        tx.set_shadow(ShadowConfig(3, 0.5, "2099-01-01T00:00:00.000Z", 10), seeded._now())
    assert seeded.prompt(NAME).shadow is not None
    seeded.rollback(NAME, reason="Back to version one.", actor="ming")
    assert seeded.prompt(NAME).shadow is None
    assert seeded.store.audit_events()[-1].action == "shadow_stop"


# ----------------------------------------------------------------------------- archive


def test_an_archived_prompt_still_resolves_with_a_warning(
    seeded: Deck, caplog: pytest.LogCaptureFixture
) -> None:
    seeded.archive(NAME, reason="Replaced by demo/fixer2.", actor="ming")
    assert seeded.prompt(NAME).archived
    with caplog.at_level(logging.WARNING, logger="promptdeck"):
        assert seeded.get(NAME).version == 1
    assert "archived" in caplog.text
    assert seeded.prompts() == []
    assert [p.name for p in seeded.prompts(include_archived=True)] == [NAME]
    with pytest.raises(ValueError, match="reason"):
        seeded.unarchive(NAME, reason=" ", actor="ming")


# ----------------------------------------------------------------------------- history and diff


def test_history_lists_versions_gates_and_moves_in_order(seeded: Deck) -> None:
    publish(seeded, body(2, score=0.1), 1)
    publish(seeded, body(3), 1)
    seeded.rollback(NAME, reason="Back to version one.", actor="ming")
    kinds = [(e.kind, e.version) for e in seeded.history(NAME)]
    assert kinds == [
        ("version", 1),
        ("gate", 1),
        ("activation", 1),
        ("version", 2),
        ("gate", 2),
        ("version", 3),
        ("gate", 3),
        ("activation", 3),
        ("activation", 1),
    ]
    assert seeded.history(NAME)[4].detail["decision"] == "reject"
    assert len(seeded.history(NAME, limit=3)) == 3


def test_diff_reports_body_variables_and_size(seeded: Deck) -> None:
    variables = {**VARS, "repo": {"type": "string", "default": "here"}}
    longer = body(2) + "\nAlso name the repository {{ repo }}."
    publish(seeded, longer, 1, variables=variables)
    d = seeded.diff(NAME, 1, 2)
    assert d.unified.startswith(f"--- {NAME}@1\n+++ {NAME}@2\n")
    assert d.variables_added == ("repo",)
    assert d.variables_removed == ()
    assert d.size_change_pct > 0
    assert seeded.diff(NAME, 2).b == 2


# ----------------------------------------------------------------------------- the audit log


@pytest.mark.req("PD-AUD-1")
@pytest.mark.req("PD-AUD-2")
@pytest.mark.req("PD-MOD-4")
def test_every_state_change_appends_a_chained_audit_event(any_deck: Deck, fake_suite: Any) -> None:
    any_deck.register_suite(NAME, fake_suite())
    publish(any_deck, body(1), None)
    publish(any_deck, body(2), 1)
    publish(any_deck, "tmp", 2, change_note="tmp")
    any_deck.rollback(NAME, reason="Back to version one.", actor="ming")
    any_deck.archive(NAME, reason="Retired for the audit.", actor="ming")
    events = any_deck.store.audit_events()
    assert [e.action for e in events] == [
        "prompt_created",
        "version_published",
        "gate_decision",
        "activation",
        "version_published",
        "gate_decision",
        "activation",
        "publish_rejected",
        "rollback",
        "archive",
    ]
    prev = GENESIS
    for e in events:
        material = audit_material(e.seq, e.at, e.actor, e.action, e.prompt_name, dict(e.detail))
        assert e.prev_hash == prev
        assert e.hash == audit_hash(prev, material)
        prev = e.hash
    moves = [e for e in events if e.action in {"activation", "rollback"}]
    assert len(any_deck.store.activations(NAME)) == len(moves)
    assert moves[-1].detail["from_version"] == 2
    assert moves[-1].detail["to_version"] == 1
