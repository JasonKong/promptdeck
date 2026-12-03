"""The eval gate (design 03, section 4; ADR 0008): both rules, review findings, the cost cap,
baseline and dry-run reuse, and overrides."""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from promptdeck import (
    CostMeter,
    Deck,
    EvalReport,
    GateFinding,
    GatePolicy,
    PromptVersion,
    PublishResult,
)
from promptdeck._gate import cost_cap, sign_label, sign_test_p

NAME = "demo/fixer"
VARS: dict[str, Any] = {"check": {"type": "string", "required": True}}
PAIRED = GatePolicy(rule="paired", min_quality_units=10, min_critical_units=3)


def body(n: int, marks: str = "score=0.8") -> str:
    return f"Version {n}: fix the failing check {{{{ check }}}}, one file at a time. {marks}"


def publish(deck: Deck, text: str, base: int | None, **kw: Any) -> PublishResult:
    return deck.publish(
        NAME,
        body=text,
        variables=VARS,
        change_note=kw.pop("change_note", "A change worth a note."),
        base_version=base,
        created_by="ming",
        **kw,
    )


def gate(result: PublishResult) -> Any:
    assert result.eval_result is not None
    return result.eval_result


@pytest.fixture
def paired(deck: Deck, fake_suite: Any) -> Any:
    """`demo/fixer` v1 active (q1 and q2 failing) under the paired rule."""
    suite = fake_suite(policy=PAIRED)
    deck.register_suite(NAME, suite)
    assert publish(deck, body(1, "fail=q1 fail=q2"), None).activated
    suite.runs.clear()
    return suite


# ----------------------------------------------------------------------------- the paired rule


def test_sign_test_matches_the_exact_binomial() -> None:
    assert sign_test_p(0, 0) == 1.0
    assert sign_test_p(3, 3) == 1.0
    assert sign_test_p(0, 6) == pytest.approx(0.03125)
    assert sign_label(0, 6) == "worse"
    assert sign_label(0, 4) == "possibly worse"
    assert sign_label(5, 0) == "possibly better"
    assert sign_label(1, 5) == "within noise"


@pytest.mark.parametrize(
    ("marks", "status", "net"),
    [
        ("fail=q1 fail=q2", "activated", 0),  # same failures
        ("fail=q3", "activated", 1),  # fixed q1 and q2, broke q3
        ("fail=q1 fail=q2 fail=q3", "activated", -1),  # -T <= net < 0: warning
        ("fail=q1 fail=q2 fail=q3 fail=q4", "rejected_gate", -2),  # net < -T
    ],
)
def test_paired_rule_judges_fixed_minus_broke(
    deck: Deck, paired: Any, marks: str, status: str, net: int
) -> None:
    result = publish(deck, body(2, marks), 1)
    assert result.status == status
    summary = gate(result).summary
    assert (summary["net"], summary["T"], summary["quality_units"]) == (net, 1, 10)
    assert bool(result.warnings) == (net == -1)


def test_paired_rule_rejects_when_the_sign_test_says_worse(deck: Deck, fake_suite: Any) -> None:
    deck.register_suite(NAME, fake_suite(policy=dataclasses.replace(PAIRED, paired_tolerance=0.5)))
    publish(deck, body(1), None)
    result = publish(deck, body(2, "fail=q1 fail=q2 fail=q3 fail=q4"), 1)
    summary = gate(result).summary
    assert (summary["net"], summary["T"], summary["sign_test"]) == (-4, 5, "possibly worse")
    assert result.status == "rejected_gate"


@pytest.mark.req("PD-GATE-5")
def test_a_failing_critical_unit_rejects_whatever_the_baseline_did(
    deck: Deck, fake_suite: Any
) -> None:
    deck.register_suite(NAME, fake_suite())  # the tolerance rule lets v1 in with its gap
    assert publish(deck, body(1, "fail=k1"), None).activated
    deck.register_suite(NAME, fake_suite(policy=PAIRED))
    result = publish(deck, body(2, "fail=k1"), 1)
    assert result.status == "rejected_gate"
    assert gate(result).summary["critical_failures"] == ["k1#1"]
    assert gate(result).summary["net"] == 0


def test_too_few_units_is_insufficient(deck: Deck, fake_suite: Any) -> None:
    deck.register_suite(NAME, fake_suite(policy=GatePolicy(rule="paired")))
    result = publish(deck, body(1), None)
    assert result.status == "rejected_gate"
    assert gate(result).decision == "insufficient"
    assert "too few units" in gate(result).reasons[0]


# ----------------------------------------------------------------------------- review findings


class ReviewingSuite:
    def __init__(self, inner: Any, findings: Sequence[GateFinding] | Exception) -> None:
        self.inner, self.findings = inner, findings
        self.policy, self.suite_id, self.suite_version = inner.policy, inner.suite_id, "1"
        self.seen: list[tuple[EvalReport, EvalReport | None]] = []

    def estimate(self, candidate: PromptVersion) -> Decimal:
        return Decimal(0)

    def run(self, candidate: PromptVersion, meter: CostMeter) -> EvalReport:
        report: EvalReport = self.inner.run(candidate, meter)
        return report

    def review(self, candidate: EvalReport, baseline: EvalReport | None) -> Sequence[GateFinding]:
        self.seen.append((candidate, baseline))
        if isinstance(self.findings, Exception):
            raise self.findings
        return self.findings


def test_review_findings_reject_or_warn(deck: Deck, fake_suite: Any) -> None:
    deck.register_suite(NAME, fake_suite())
    publish(deck, body(1), None)
    warn = ReviewingSuite(fake_suite(), [GateFinding("warning", "EV-GATE-6", "cost +12%")])
    deck.register_suite(NAME, warn)
    ok = publish(deck, body(2), 1)
    assert ok.activated
    assert "EV-GATE-6: cost +12%" in ok.warnings
    assert warn.seen[0][1] is not None
    deck.register_suite(
        NAME, ReviewingSuite(fake_suite(), [GateFinding("reject", "EV-GATE-5", "ratchet")])
    )
    rejected = publish(deck, body(3), 2)
    assert rejected.status == "rejected_gate"
    assert gate(rejected).reasons == ("EV-GATE-5: ratchet",)
    deck.register_suite(NAME, ReviewingSuite(fake_suite(), RuntimeError("no reference report")))
    assert publish(deck, body(4), 2).status == "gate_error"


# ----------------------------------------------------------------------------- the cost cap


@pytest.mark.req("PD-GATE-7")
def test_the_cap_is_the_smallest_and_a_flag_never_raises_it(monkeypatch: Any) -> None:
    monkeypatch.delenv("PROMPTDECK_EVAL_MAX_USD", raising=False)
    policy = GatePolicy(max_usd=Decimal("50"))
    assert cost_cap(policy, None) == Decimal("10.00")
    assert cost_cap(policy, "100") == Decimal("10.00")
    assert cost_cap(policy, "2.5") == Decimal("2.5")
    monkeypatch.setenv("PROMPTDECK_EVAL_MAX_USD", "50")
    assert cost_cap(policy, None) == Decimal("50")
    assert cost_cap(GatePolicy(), None) == Decimal("10.00")


@pytest.mark.req("PD-GATE-7")
def test_an_estimate_over_the_cap_spends_nothing(deck: Deck, fake_suite: Any) -> None:
    deck.register_suite(NAME, fake_suite())
    publish(deck, body(1), None)
    suite = fake_suite(estimate_usd=Decimal("6"))
    deck.register_suite(NAME, suite)
    result = publish(deck, body(2), 1, fresh_baseline=True)
    assert result.status == "aborted_cost_cap"
    assert suite.runs == []
    assert gate(result).metered_usd == 0
    assert "nothing was spent" in gate(result).reasons[0]
    assert deck.store.eval_cases(gate(result).id) == []
    # Reusing the baseline halves the estimate, which then fits.
    assert publish(deck, body(3), 1).activated


@pytest.mark.req("PD-GATE-7")
def test_each_side_is_estimated_for_its_own_version(deck: Deck, fake_suite: Any) -> None:
    """A suite holding evidence of its own for one version (ADR 0008: patchwright's committed
    reports) prices that side lower, and the gate adds the sides up."""

    class PerVersion:
        def __init__(self) -> None:
            self.inner = fake_suite()
            self.policy, self.suite_id, self.suite_version = GatePolicy(), "test/per-version", "1"
            self.asked: list[int] = []

        def estimate(self, candidate: PromptVersion) -> Decimal:
            self.asked.append(candidate.version)
            return Decimal("0") if candidate.version == 1 else Decimal("6")

        def run(self, candidate: PromptVersion, meter: CostMeter) -> EvalReport:
            report: EvalReport = self.inner.run(candidate, meter)
            return report

    deck.register_suite(NAME, fake_suite())
    publish(deck, body(1), None)
    suite = PerVersion()
    deck.register_suite(NAME, suite)
    result = publish(deck, body(2), 1, fresh_baseline=True)
    assert result.activated  # 6 + 0 fits the default cap of 10; 6 x 2 sides would not
    assert sorted(suite.asked) == [1, 2]
    assert gate(result).summary["estimate_usd"] == "6"


@pytest.mark.req("PD-GATE-7")
def test_a_flag_lowers_the_cap_and_an_escaping_cap_loses_cases(deck: Deck, fake_suite: Any) -> None:
    deck.register_suite(NAME, fake_suite(case_usd=Decimal("0.5")))
    result = publish(deck, body(1), None, max_eval_usd="1")
    assert result.status == "aborted_cost_cap"
    assert len(deck.store.eval_cases(gate(result).id)) == 2
    deck.register_suite(NAME, fake_suite(case_usd=Decimal("0.5"), catch_cap=False))
    escaped = publish(deck, body(2), None, max_eval_usd="1")
    assert escaped.status == "aborted_cost_cap"
    assert deck.store.eval_cases(gate(escaped).id) == []


def test_metered_and_reported_cost_differing_is_a_warning(deck: Deck, fake_suite: Any) -> None:
    class UnderReporting:
        def __init__(self) -> None:
            self.inner = fake_suite(case_usd=Decimal("0.1"))
            self.policy, self.suite_id, self.suite_version = GatePolicy(), "test/under", "1"

        def estimate(self, candidate: PromptVersion) -> Decimal:
            return Decimal(0)

        def run(self, candidate: PromptVersion, meter: CostMeter) -> EvalReport:
            report: EvalReport = self.inner.run(candidate, meter)
            return EvalReport(report.score, report.cases, Decimal("0.5"), report.model_ids)

    deck.register_suite(NAME, UnderReporting())
    result = publish(deck, body(1), None)
    assert result.activated
    assert any("the meter counted USD 1.3" in w for w in result.warnings)


# ----------------------------------------------------------------------------- reuse


def test_the_baseline_is_reused_while_fresh(deck: Deck, fake_suite: Any) -> None:
    suite = fake_suite()
    deck.register_suite(NAME, suite)
    publish(deck, body(1), None)
    first = gate(publish(deck, body(2), 1))
    suite.runs.clear()
    second = gate(publish(deck, body(3), 2))
    assert [pv.version for pv in suite.runs] == [3]
    assert second.baseline_reused_from == first.id
    assert second.baseline_cost_usd == 0
    assert [s for s, _ in deck.store.eval_cases(second.id)].count("baseline") == 13
    suite.runs.clear()
    third = gate(publish(deck, body(4), 3, fresh_baseline=True))
    assert [pv.version for pv in suite.runs] == [4, 3]
    assert third.baseline_reused_from is None


def test_reuse_expires_and_follows_suite_and_model(deck: Deck, fake_suite: Any) -> None:
    suite = fake_suite()
    deck.register_suite(NAME, suite)
    publish(deck, body(1), None)
    later = datetime.now(UTC) + timedelta(days=8)
    deck._clock = lambda: later
    suite.runs.clear()
    assert gate(publish(deck, body(2), 1)).baseline_reused_from is None
    assert len(suite.runs) == 2
    deck.register_suite(NAME, fake_suite(suite_version="2"))
    assert gate(publish(deck, body(3), 2)).baseline_reused_from is None
    deck.register_suite(NAME, fake_suite(suite_version="2", model_ids=("fake/2",)))
    assert gate(publish(deck, body(4), 3)).baseline_reused_from is None


def test_a_dry_run_writes_nothing_and_a_later_publish_reuses_it(
    deck: Deck, fake_suite: Any
) -> None:
    suite = fake_suite()
    deck.register_suite(NAME, suite)
    publish(deck, body(1), None)
    suite.runs.clear()
    dry = publish(deck, body(2), 1, dry_run=True)
    assert dry.status == "dry_run"
    assert gate(dry).dry_run is True
    assert gate(dry).candidate_version is None
    # PD-GATE-1: the suite gets an unstored PromptVersion; the baseline is reused.
    assert [(type(pv), pv.version) for pv in suite.runs] == [(PromptVersion, 0)]
    assert len(deck.versions(NAME)) == 1
    suite.runs.clear()
    real = publish(deck, body(2), 1)
    assert real.activated
    assert suite.runs == []
    assert gate(real).summary["candidate_reused_from"] == gate(dry).id


# ----------------------------------------------------------------------------- overrides


def test_override_activates_a_rejected_version_without_a_new_gate(deck: Deck, paired: Any) -> None:
    rejected = publish(deck, body(2, "fail=q1 fail=q2 fail=q3 fail=q4"), 1)
    assert rejected.status == "rejected_gate"
    paired.runs.clear()
    result = deck.activate(
        NAME,
        2,
        reason="Ship the stricter wording.",
        actor="ming",
        override_reason="Two flaky cases; reviewed the transcripts by hand.",
    )
    assert result.activated
    assert paired.runs == []
    assert result.activation is not None
    assert result.activation.kind == "override"
    assert result.activation.eval_result_id == gate(rejected).id
    event = deck.store.audit_events()[-1]
    assert (event.action, event.detail["kind"]) == ("activation", "override")
    assert event.detail["eval_result_id"] == gate(rejected).id


def test_override_needs_a_stored_reject_or_insufficient(deck: Deck, paired: Any) -> None:
    def override(version: int) -> PublishResult:
        return deck.activate(
            NAME,
            version,
            reason="Ship it anyway, please.",
            actor="ming",
            override_reason="The gate is wrong about this one.",
        )

    publish(deck, body(2), 1, candidate=True)
    assert [v.code for v in override(2).violations] == ["nothing_to_override"]  # never gated
    errored = publish(deck, body(3, "error=3"), 1)
    assert errored.status == "gate_error"
    assert "error" in override(3).violations[0].message
    rejected = publish(deck, body(4, "fail=q1 fail=q2 fail=q3 fail=q4"), 1)
    assert rejected.status == "rejected_gate"
    deck.register_suite(NAME, type(paired)(policy=PAIRED, suite_version="2"))
    assert "suite version" in override(4).violations[0].message
    short = deck.activate(
        NAME, 4, reason="Ship it anyway, please.", actor="ming", override_reason="tmp"
    )
    assert short.violations[0].code == "override_reason"
