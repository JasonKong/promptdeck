"""Shadow mode (design 03, section 5): configuration, sampling, caps, recording and the report."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from promptdeck import (
    Deck,
    OutcomeSummary,
    ShadowObservation,
    ShadowRefused,
    StoreUnavailable,
    Verdict,
)

NAME = "demo/fixer"
VARS: dict[str, Any] = {"check": {"type": "string", "required": True}}
UNTIL = "2099-01-01T00:00:00.000Z"


def body(n: int) -> str:
    return f"Version {n}: fix the failing check {{{{ check }}}}, one file at a time. score=0.8"


@pytest.fixture
def shadowed(any_deck: Deck, fake_suite: Any) -> Deck:
    """v1 active, v2 a candidate on top of it."""
    d = any_deck
    d.register_suite(NAME, fake_suite())
    for n, candidate in ((1, False), (2, True)):
        d.publish(
            NAME,
            body=body(n),
            variables=VARS,
            change_note=f"Version {n} of the fixer.",
            base_version=None if n == 1 else 1,
            created_by="ming",
            candidate=candidate,
        )
    return d


def observe(deck: Deck, subject: str, verdict: Verdict, **cand: Any) -> bool:
    return deck.record_shadow(
        ShadowObservation(
            name=NAME,
            active_version=1,
            candidate_version=2,
            subject_ref=subject,
            verdict=verdict,
            active_summary=OutcomeSummary("passed", 1.0, Decimal("1.00"), 10, 1000),
            candidate_summary=OutcomeSummary(
                "passed",
                1.0,
                cand.get("cost", Decimal("1.00")),
                cand.get("turns", 10),
                cand.get("duration", 1000),
                cand.get("attributes", {}),
            ),
        )
    )


@pytest.mark.req("PD-SHD-1")
def test_the_candidate_must_be_stored_inactive_and_built_on_the_active(shadowed: Deck) -> None:
    with pytest.raises(ShadowRefused, match="active version"):
        shadowed.start_shadow(
            NAME, candidate=1, sample_rate=1, until=UNTIL, max_per_day=5, actor="m"
        )
    with pytest.raises(ShadowRefused, match="sample_rate"):
        shadowed.start_shadow(
            NAME, candidate=2, sample_rate=0, until=UNTIL, max_per_day=5, actor="m"
        )
    with pytest.raises(ShadowRefused, match="passed"):
        shadowed.start_shadow(
            NAME, candidate=2, sample_rate=1, until="2000-01-01T00:00:00Z", max_per_day=5, actor="m"
        )
    config = shadowed.start_shadow(
        NAME, candidate=2, sample_rate=0.5, until=UNTIL, max_per_day=5, actor="m"
    )
    assert shadowed.prompt(NAME).shadow == config
    assert shadowed.store.audit_events()[-1].action == "shadow_start"
    shadowed.publish(
        NAME,
        body=body(3),
        variables=VARS,
        change_note="Version 3 of the fixer.",
        base_version=1,
        created_by="ming",
    )
    with pytest.raises(ShadowRefused, match="written against version 1"):
        shadowed.start_shadow(
            NAME, candidate=2, sample_rate=1, until=UNTIL, max_per_day=5, actor="m"
        )


@pytest.mark.req("PD-SHD-2")
@pytest.mark.req("PD-SHD-3")
def test_shadow_pair_returns_both_versions_only_when_it_should(shadowed: Deck) -> None:
    assert shadowed.shadow_pair(NAME, "job_1") is None  # no shadow configured
    shadowed.start_shadow(NAME, candidate=2, sample_rate=1, until=UNTIL, max_per_day=2, actor="m")
    pair = shadowed.shadow_pair(NAME, "job_1")
    assert pair is not None
    assert (pair.active.version, pair.candidate.version) == (1, 2)
    assert shadowed.get(NAME).version == 1
    observe(shadowed, "job_1", "same")
    observe(shadowed, "job_2", "same")
    assert shadowed.shadow_pair(NAME, "job_3") is None  # today's cap
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    shadowed._clock = lambda: tomorrow
    assert shadowed.shadow_pair(NAME, "job_3") is not None
    shadowed._clock = lambda: datetime(2099, 1, 2, tzinfo=UTC)
    assert shadowed.shadow_pair(NAME, "job_3") is None  # expired
    shadowed._clock = lambda: datetime.now(UTC)
    shadowed.stop_shadow(NAME, actor="m")
    assert shadowed.shadow_pair(NAME, "job_3") is None


@pytest.mark.req("PD-SHD-4")
def test_sampling_is_deterministic_in_the_subject() -> None:
    picks = [Deck.sampled(NAME, 2, f"job_{i}", 0.25) for i in range(2000)]
    assert picks == [Deck.sampled(NAME, 2, f"job_{i}", 0.25) for i in range(2000)]
    assert 0.2 < sum(picks) / len(picks) < 0.3
    assert all(Deck.sampled(NAME, 2, f"job_{i}", 1.0) for i in range(100))


@pytest.mark.req("PD-SHD-5")
def test_record_shadow_never_raises_into_the_consumer(shadowed: Deck, monkeypatch: Any) -> None:
    def broken(observation: Any) -> None:
        raise StoreUnavailable("down")

    monkeypatch.setattr(shadowed.store, "record_shadow", broken)
    assert observe(shadowed, "job_1", "same") is False
    assert shadowed.shadow_failures == 1


def test_oversized_attributes_are_dropped(shadowed: Deck) -> None:
    assert observe(shadowed, "job_1", "different", attributes={"blob": "x" * 20_000})
    stored = shadowed.store.shadow_observations(NAME, 2)[0]
    assert dict(stored.candidate_summary.attributes) == {"dropped_bytes": 20_011}


@pytest.mark.req("PD-SHD-6")
@pytest.mark.req("PD-SHD-7")
def test_recording_activates_nothing_and_a_move_clears_the_shadow(shadowed: Deck) -> None:
    shadowed.start_shadow(NAME, candidate=2, sample_rate=1, until=UNTIL, max_per_day=50, actor="m")
    for i in range(10):
        observe(shadowed, f"job_{i}", "candidate_better")
    assert shadowed.get(NAME).version == 1
    assert shadowed.activate(NAME, 2, reason="Shadow looked better.", actor="ming").activated
    assert shadowed.prompt(NAME).shadow is None


def test_the_report_aggregates_verdicts_and_deltas(shadowed: Deck) -> None:
    for i in range(6):
        observe(shadowed, f"b{i}", "candidate_better", cost=Decimal("0.80"), turns=8, duration=900)
    observe(shadowed, "w", "candidate_worse", cost=Decimal("1.50"), turns=14, duration=3000)
    for i in range(3):
        observe(shadowed, f"s{i}", "same")
    observe(shadowed, "e", "candidate_error")
    report = shadowed.shadow_report(NAME, 2)
    assert report.count == 11
    assert dict(report.verdicts) == {
        "candidate_better": 6,
        "candidate_worse": 1,
        "same": 3,
        "candidate_error": 1,
    }
    assert report.agreement_rate == pytest.approx(3 / 11)
    assert (report.better, report.worse) == (6, 1)
    assert report.sign_test_p == pytest.approx(0.125)
    assert report.median_cost_delta_usd == Decimal("-0.20")
    assert report.median_turns_delta == -2
    assert report.p50_duration_delta_ms == -100
    assert report.p95_duration_delta_ms == 2000
    assert report.candidate_error_rate == pytest.approx(1 / 11)
    assert report.active_error_rate == 0
    empty = shadowed.shadow_report(NAME, 9)
    assert (empty.count, empty.agreement_rate, empty.sign_test_p) == (0, None, 1.0)
