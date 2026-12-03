"""The public result and protocol types (design 03, sections 2, 4, 5 and 8; ADR 0008).

Everything here is a frozen dataclass or a Protocol, so a consumer can build, compare and
serialise them without touching a store.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, Protocol, runtime_checkable

from promptdeck._errors import CostCapExceeded

ActivationKind = Literal["publish", "activate", "rollback", "restore", "override"]
VersionSource = Literal["api", "cli", "import", "restore"]
Decision = Literal["accept", "reject", "insufficient", "aborted_cost_cap", "error"]
GateRule = Literal["tolerance", "paired"]
PublishStatus = Literal[
    "activated",
    "stored_candidate",
    "rejected_guard",
    "rejected_gate",
    "aborted_cost_cap",
    "gate_error",
    "stale_after_eval",
    "dry_run",
]
Verdict = Literal[
    "same", "candidate_better", "candidate_worse", "different", "candidate_error", "active_error"
]


@dataclass(frozen=True)
class PromptVersion:
    """An immutable version (C5). `variables` is the canonical variables schema."""

    name: str
    version: int
    body: str
    variables: Mapping[str, Mapping[str, Any]] = field(hash=False)
    sha256: str
    base_version: int | None
    created_by: str
    change_note: str
    created_at: str
    source: VersionSource = "api"

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"

    def record(self) -> dict[str, Any]:
        """What a consumer stores about the prompt a run used (C5, PD-AUD-5)."""
        return {"name": self.name, "version": self.version, "sha256": self.sha256}


@dataclass(frozen=True)
class ShadowConfig:
    candidate_version: int
    sample_rate: float
    until: str
    max_per_day: int


@dataclass(frozen=True)
class PromptRecord:
    """The one mutable record per prompt: its pointer, shadow and archive state."""

    id: str
    name: str
    description: str
    active_version: int | None
    archived: bool
    archived_at: str | None
    archived_by: str | None
    archive_reason: str | None
    shadow: ShadowConfig | None
    created_at: str
    updated_at: str

    @property
    def namespace(self) -> str:
        return self.name.partition("/")[0]


@dataclass(frozen=True)
class Activation:
    """One pointer move (PD-MOD-4)."""

    id: str
    name: str
    from_version: int | None
    to_version: int
    kind: ActivationKind
    reason: str
    actor: str
    eval_result_id: str | None
    created_at: str


@dataclass(frozen=True)
class Rendered:
    """A rendered prompt and the C5 triple of the version it came from."""

    text: str
    name: str
    version: int
    sha256: str
    rendered_sha256: str

    def record(self) -> dict[str, Any]:
        return {"name": self.name, "version": self.version, "sha256": self.sha256}


# ----------------------------------------------------------------------------- the eval gate


@dataclass(frozen=True)
class CaseResult:
    """One case of one trial on one side. `error` is an infrastructure failure, not an answer."""

    case_id: str
    passed: bool
    score: float
    critical: bool = False
    cost_usd: Decimal = Decimal("0")
    error: str | None = None
    trial: int = 1
    detail: str | None = None


@dataclass(frozen=True)
class EvalReport:
    score: float
    cases: tuple[CaseResult, ...]
    cost_usd: Decimal
    model_ids: tuple[str, ...]
    notes: str | None = None


@dataclass(frozen=True)
class GatePolicy:
    """The suite's decision parameters (03 section 4.1; ADR 0008 adds the paired rule)."""

    rule: GateRule = "tolerance"
    tolerance: float = 0.02
    min_score: float = 0.0
    max_usd: Decimal = Decimal("10.00")
    max_error_rate: float = 0.10
    baseline_max_age_days: int = 7
    paired_tolerance: float = 0.05
    min_quality_units: int = 12
    min_critical_units: int = 6


@dataclass(frozen=True)
class GateFinding:
    """A consumer-specific rule's outcome from `EvalSuite.review` (ADR 0008)."""

    effect: Literal["reject", "warning"]
    code: str
    message: str


class CostMeter:
    """Counts what a gate run spends; `charge` raises once the cap is reached (PD-GATE-7)."""

    def __init__(self, cap_usd: Decimal) -> None:
        self.cap_usd = cap_usd
        self.total_usd = Decimal("0")

    @property
    def exhausted(self) -> bool:
        return self.total_usd >= self.cap_usd

    def charge(self, usd: Decimal | float | str) -> None:
        amount = Decimal(str(usd))
        if amount < 0:
            raise ValueError("a charge cannot be negative")
        self.total_usd += amount
        if self.total_usd >= self.cap_usd:
            raise CostCapExceeded(
                f"the gate's cost cap of USD {self.cap_usd} is reached (USD {self.total_usd} spent)"
            )


@runtime_checkable
class EvalSuite(Protocol):
    """A consumer's evaluation suite. It renders the candidate it is given (PD-GATE-1) and MAY
    define `review(candidate: EvalReport, baseline: EvalReport | None) -> Sequence[GateFinding]`."""

    suite_id: str
    suite_version: str
    policy: GatePolicy

    def estimate(self, candidate: PromptVersion) -> Decimal: ...

    def run(self, candidate: PromptVersion, meter: CostMeter) -> EvalReport: ...


@dataclass(frozen=True)
class EvalResult:
    """A stored gate run (PD-GATE-8). `summary` holds the rule's arithmetic (units, net, T, p)."""

    id: str
    name: str
    candidate_version: int | None
    candidate_sha256: str
    baseline_version: int | None
    baseline_sha256: str | None
    baseline_reused_from: str | None
    suite_id: str
    suite_version: str
    rule: GateRule
    score: float | None
    baseline_score: float | None
    tolerance: float
    min_score: float
    decision: Decision
    reasons: tuple[str, ...]
    warnings: tuple[str, ...]
    cost_usd: Decimal
    baseline_cost_usd: Decimal
    metered_usd: Decimal
    model_ids: tuple[str, ...]
    dry_run: bool
    imported: bool
    actor: str
    started_at: str
    finished_at: str
    summary: Mapping[str, Any] = field(default_factory=dict, hash=False)


@dataclass(frozen=True)
class Violation:
    """A guard that refused a publish (section 3). `override` names the flag that would allow it."""

    guard: str
    code: str
    message: str
    override: str | None = None


@dataclass(frozen=True)
class PublishResult:
    status: PublishStatus
    name: str
    version: int | None = None
    violations: tuple[Violation, ...] = ()
    warnings: tuple[str, ...] = ()
    eval_result: EvalResult | None = None
    activation: Activation | None = None

    @property
    def activated(self) -> bool:
        return self.status == "activated"


@dataclass(frozen=True)
class ImportResult:
    """What `Deck.import_mirror` did, or with `dry_run` would do (section 10)."""

    restore: bool
    dry_run: bool
    restored: Mapping[str, Mapping[str, int]] = field(default_factory=dict, hash=False)
    published: tuple[PublishResult, ...] = ()
    unchanged: tuple[str, ...] = ()


@dataclass(frozen=True)
class HistoryEntry:
    """One line of `history`: a version written, a pointer moved or a gate run."""

    at: str
    kind: Literal["version", "activation", "gate"]
    version: int | None
    actor: str
    summary: str
    detail: Mapping[str, Any] = field(default_factory=dict, hash=False)


@dataclass(frozen=True)
class PromptDiff:
    name: str
    a: int
    b: int
    unified: str
    variables_added: tuple[str, ...]
    variables_removed: tuple[str, ...]
    variables_changed: tuple[str, ...]
    size_change_pct: float
    sha256_a: str
    sha256_b: str


# ----------------------------------------------------------------------------- shadow mode


@dataclass(frozen=True)
class OutcomeSummary:
    """What a consumer reports about one side of a shadow pair; never a transcript."""

    status: str
    score: float | None = None
    cost_usd: Decimal = Decimal("0")
    turns: int = 0
    duration_ms: int = 0
    attributes: Mapping[str, Any] = field(default_factory=dict, hash=False)


class ShadowComparator(Protocol):
    def compare(self, active: OutcomeSummary, candidate: OutcomeSummary) -> Verdict: ...


@dataclass(frozen=True)
class ShadowPair:
    """The two versions a consumer runs for one sampled subject (section 5)."""

    name: str
    subject_ref: str
    active: PromptVersion
    candidate: PromptVersion


@dataclass(frozen=True)
class ShadowObservation:
    name: str
    active_version: int
    candidate_version: int
    subject_ref: str
    verdict: Verdict
    active_summary: OutcomeSummary
    candidate_summary: OutcomeSummary
    created_at: str | None = None


@dataclass(frozen=True)
class ShadowReport:
    name: str
    active_version: int | None
    candidate_version: int
    count: int
    first_at: str | None
    last_at: str | None
    verdicts: Mapping[str, int] = field(hash=False)
    agreement_rate: float | None
    better: int
    worse: int
    sign_test_p: float
    median_cost_delta_usd: Decimal | None
    median_turns_delta: float | None
    p50_duration_delta_ms: float | None
    p95_duration_delta_ms: float | None
    active_error_rate: float | None
    candidate_error_rate: float | None


def summary_to_json(summary: OutcomeSummary) -> dict[str, Any]:
    return {
        "status": summary.status,
        "score": summary.score,
        "cost_usd": str(summary.cost_usd),
        "turns": summary.turns,
        "duration_ms": summary.duration_ms,
        "attributes": dict(summary.attributes),
    }


def summary_from_json(data: Mapping[str, Any]) -> OutcomeSummary:
    return OutcomeSummary(
        status=str(data["status"]),
        score=None if data.get("score") is None else float(data["score"]),
        cost_usd=Decimal(str(data.get("cost_usd", "0"))),
        turns=int(data.get("turns", 0)),
        duration_ms=int(data.get("duration_ms", 0)),
        attributes=dict(data.get("attributes") or {}),
    )


def as_tuple(values: Sequence[str] | None) -> tuple[str, ...]:
    return tuple(values or ())
