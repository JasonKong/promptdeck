"""Publish guards PD-PUB-1 to 10, one test each, with their overrides (design 03, section 3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from promptdeck import Deck, PublishResult

NAME = "demo/fixer"
BODY = "Fix the failing check {{ check }}. Read the log first, then edit one file. score=0.8"
VARS: dict[str, Any] = {"check": {"type": "string", "required": True}}
NOTE = "Ask for the failing test name first."


def publish(deck: Deck, body: str = BODY, **kw: Any) -> PublishResult:
    args: dict[str, Any] = {
        "variables": VARS,
        "change_note": NOTE,
        "base_version": None,
        "created_by": "ming",
    }
    args.update(kw)
    return deck.publish(NAME, body=body, **args)


@pytest.fixture
def seeded(deck: Deck, fake_suite: Any) -> Deck:
    """`demo/fixer` with version 1 active and a suite registered."""
    deck.register_suite(NAME, fake_suite())
    assert publish(deck).status == "activated"
    return deck


def guards(result: PublishResult) -> list[str]:
    return [v.guard for v in result.violations]


def codes(result: PublishResult) -> list[str]:
    return [v.code for v in result.violations]


def actions(deck: Deck) -> list[str]:
    return [e.action for e in deck.store.audit_events()]


@pytest.mark.req("PD-PUB-1")
def test_stale_base_is_refused(seeded: Deck) -> None:
    assert codes(publish(seeded, BODY + " more", base_version=None)) == ["stale_base"]
    assert codes(publish(seeded, BODY + " more", base_version=7)) == ["stale_base"]
    assert publish(seeded, BODY + " more", base_version=1).status == "activated"


@pytest.mark.req("PD-PUB-2")
@pytest.mark.parametrize("note", ["wip", "  update. ", "short", "x" * 2001, "          "])
def test_change_note_must_say_something(seeded: Deck, note: str) -> None:
    result = publish(seeded, BODY + " more", base_version=1, change_note=note)
    assert codes(result) == ["change_note"]


@pytest.mark.req("PD-PUB-3")
def test_archived_prompt_refuses_publishes(seeded: Deck) -> None:
    seeded.archive(NAME, reason="replaced by demo/fixer2", actor="ming")
    assert codes(publish(seeded, BODY + " more", base_version=1)) == ["archived"]
    seeded.unarchive(NAME, reason="needed again", actor="ming")
    assert publish(seeded, BODY + " more", base_version=1).status == "activated"


@pytest.mark.req("PD-PUB-4")
def test_identical_content_is_refused_with_a_rollback_hint(seeded: Deck) -> None:
    assert codes(publish(seeded, base_version=1)) == ["no_change"]
    assert publish(seeded, BODY + " v2", base_version=1).status == "activated"
    result = publish(seeded, base_version=2)
    assert codes(result) == ["existing_version"]
    assert "rollback" in result.violations[0].message


@pytest.mark.req("PD-PUB-5")
def test_large_shrink_needs_its_override(seeded: Deck) -> None:
    short = "Fix {{ check }}. score=0.8"
    result = publish(seeded, short, base_version=1)
    assert codes(result) == ["large_shrink"]
    assert result.violations[0].override == "allow_shrink"
    ok = publish(seeded, short, base_version=1, allow_shrink=True)
    assert ok.status == "activated"
    assert any("allow_shrink" in w for w in ok.warnings)
    published = [e for e in seeded.store.audit_events() if e.action == "version_published"]
    assert published[-1].detail["overrides"] == ["allow_shrink"]


@pytest.mark.req("PD-PUB-6")
def test_removing_a_variable_a_consumer_passes_is_refused(seeded: Deck) -> None:
    seeded.render(seeded.get(NAME), {"check": "pytest"})
    seeded.flush_usage()
    body = "Fix the failing check. Read the log first, then edit one file. score=0.8 padding"
    result = publish(seeded, body, base_version=1, variables={})
    assert codes(result) == ["removed_variable_in_use"]
    assert "tests" in result.violations[0].message
    assert publish(
        seeded, body, base_version=1, variables={}, allow_variable_removal=True
    ).activated


@pytest.mark.req("PD-PUB-6")
def test_usage_older_than_the_window_does_not_count(seeded: Deck) -> None:
    seeded.render(seeded.get(NAME), {"check": "pytest"})
    seeded.flush_usage()
    later = datetime.now(UTC) + timedelta(days=31)
    seeded._clock = lambda: later
    body = "Fix the failing check. Read the log first, then edit one file. score=0.8 padding"
    assert publish(seeded, body, base_version=1, variables={}).activated


@pytest.mark.req("PD-PUB-7")
def test_new_required_variable_is_refused_while_consumers_omit_it(seeded: Deck) -> None:
    seeded.render(seeded.get(NAME), {"check": "pytest"})
    seeded.flush_usage()
    variables = {**VARS, "repo": {"type": "string", "required": True}}
    body = BODY + " in {{ repo }}"
    result = publish(seeded, body, base_version=1, variables=variables)
    assert codes(result) == ["new_required_variable"]
    assert publish(
        seeded, body, base_version=1, variables=variables, allow_new_required=True
    ).activated


@pytest.mark.req("PD-PUB-7")
def test_new_optional_variable_is_fine(seeded: Deck) -> None:
    seeded.render(seeded.get(NAME), {"check": "pytest"})
    variables = {**VARS, "repo": {"type": "string", "default": "here"}}
    assert publish(seeded, BODY + " in {{ repo }}", base_version=1, variables=variables).activated


@pytest.mark.req("PD-PUB-8")
def test_template_must_compile_and_declare_every_placeholder(seeded: Deck) -> None:
    assert codes(publish(seeded, BODY + " {{ Bad }}", base_version=1)) == ["template_syntax"]
    assert codes(publish(seeded, BODY + " {{ repo }}", base_version=1)) == [
        "undeclared_placeholder"
    ]
    variables = {**VARS, "unused": {"type": "string"}}
    result = publish(seeded, BODY + " v2", base_version=1, variables=variables)
    assert result.activated
    assert any("never uses" in w for w in result.warnings)


@pytest.mark.req("PD-PUB-9")
def test_limits_and_names(deck: Deck, fake_suite: Any) -> None:
    bad = deck.publish(
        "Demo/Fixer",
        body=BODY,
        variables=VARS,
        change_note=NOTE,
        base_version=None,
        created_by="ming",
        candidate=True,
    )
    assert codes(bad) == ["invalid_name"]
    rejected = [e for e in deck.store.audit_events() if e.action == "publish_rejected"]
    assert rejected[-1].prompt_name is None
    assert rejected[-1].detail["name"] == "Demo/Fixer"
    assert codes(publish(deck, "x{{ check }}" * 20_000, candidate=True)) == ["body_too_long"]
    many = {f"v{i}": {"type": "string"} for i in range(51)}
    assert codes(publish(deck, variables=many, candidate=True)) == ["invalid_schema"]


@pytest.mark.req("PD-PUB-10")
def test_activation_needs_a_registered_suite(deck: Deck, fake_suite: Any) -> None:
    result = publish(deck)
    assert codes(result) == ["no_suite"]
    assert result.violations[0].override == "candidate"
    stored = publish(deck, candidate=True)
    assert stored.status == "stored_candidate"
    assert stored.version == 1


def test_every_violation_is_reported_in_guard_order(seeded: Deck) -> None:
    seeded.archive(NAME, reason="frozen for the audit", actor="ming")
    result = publish(seeded, "{{ x }}", base_version=3, change_note="tmp")
    assert guards(result) == ["PD-PUB-1", "PD-PUB-2", "PD-PUB-3", "PD-PUB-5", "PD-PUB-8"]


@pytest.mark.req("PD-AUD-1")
def test_a_rejection_writes_no_version_but_an_audit_event(seeded: Deck) -> None:
    before = len(seeded.versions(NAME))
    publish(seeded, base_version=1, change_note="tmp")
    assert len(seeded.versions(NAME)) == before
    event = seeded.store.audit_events()[-1]
    assert event.action == "publish_rejected"
    assert event.detail["guards"] == ["PD-PUB-2", "PD-PUB-4"]


def test_guards_only_spends_nothing_and_writes_nothing(seeded: Deck, fake_suite: Any) -> None:
    suite = fake_suite()
    seeded.register_suite(NAME, suite)
    result = publish(seeded, BODY + " v2", base_version=1, guards_only=True)
    assert result.status == "dry_run"
    assert result.eval_result is None
    assert suite.runs == []
    assert len(seeded.versions(NAME)) == 1
