"""promptdeck: versioned prompts with publish guards, an eval gate, shadow comparisons and
one-command rollback (design 03). The public API is exactly `__all__` (ARC-DEP-2)."""

from __future__ import annotations

from promptdeck._deck import Deck
from promptdeck._errors import (
    CostCapExceeded,
    IntegrityError,
    InvalidReference,
    MirrorError,
    PromptdeckError,
    PromptNotFound,
    RenderError,
    RollbackRefused,
    SchemaError,
    StoreUnavailable,
    SuiteNotFound,
    VersionNotFound,
)
from promptdeck._hashing import content_sha256, normalize_body
from promptdeck._names import Reference, parse_reference
from promptdeck._types import (
    Activation,
    CaseResult,
    CostMeter,
    EvalReport,
    EvalResult,
    EvalSuite,
    GateFinding,
    GatePolicy,
    HistoryEntry,
    OutcomeSummary,
    PromptDiff,
    PromptRecord,
    PromptVersion,
    PublishResult,
    Rendered,
    ShadowComparator,
    ShadowConfig,
    ShadowObservation,
    ShadowPair,
    ShadowReport,
    Violation,
)

__version__ = "0.1.0"

__all__ = [
    "Activation",
    "CaseResult",
    "CostCapExceeded",
    "CostMeter",
    "Deck",
    "EvalReport",
    "EvalResult",
    "EvalSuite",
    "GateFinding",
    "GatePolicy",
    "HistoryEntry",
    "IntegrityError",
    "InvalidReference",
    "MirrorError",
    "OutcomeSummary",
    "PromptDiff",
    "PromptNotFound",
    "PromptRecord",
    "PromptVersion",
    "PromptdeckError",
    "PublishResult",
    "Reference",
    "RenderError",
    "Rendered",
    "RollbackRefused",
    "SchemaError",
    "ShadowComparator",
    "ShadowConfig",
    "ShadowObservation",
    "ShadowPair",
    "ShadowReport",
    "StoreUnavailable",
    "SuiteNotFound",
    "VersionNotFound",
    "Violation",
    "content_sha256",
    "normalize_body",
    "parse_reference",
]
