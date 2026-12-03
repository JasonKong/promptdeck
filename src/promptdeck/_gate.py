"""The eval gate's arithmetic (design 03, section 4; ADR 0008).

The deck runs the suite and stores the result; this module decides. It holds no store and no clock.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from promptdeck._errors import CostCapExceeded
from promptdeck._types import CaseResult, CostMeter, Decision, EvalReport, EvalSuite, GatePolicy

EPS = 1e-9
DEFAULT_CEILING = Decimal("10.00")


def ceiling_usd() -> Decimal:
    """`PROMPTDECK_EVAL_MAX_USD`: the operator's ceiling for one gate run (section 4.4)."""
    raw = os.environ.get("PROMPTDECK_EVAL_MAX_USD")
    return Decimal(raw) if raw else DEFAULT_CEILING


def cost_cap(policy: GatePolicy, max_eval_usd: Decimal | float | str | None) -> Decimal:
    """The smallest of the suite's cap, the caller's flag and the ceiling. A flag only lowers it."""
    cap = min(policy.max_usd, ceiling_usd())
    if max_eval_usd is not None:
        cap = min(cap, Decimal(str(max_eval_usd)))
    return cap


@dataclass
class SideRun:
    """One side of a gate run. `report` is None when the suite raised."""

    report: EvalReport | None
    crashed: str | None = None
    aborted: bool = False

    @property
    def cases(self) -> tuple[CaseResult, ...]:
        return self.report.cases if self.report else ()

    @property
    def cost(self) -> Decimal:
        return self.report.cost_usd if self.report else Decimal("0")


def run_side(suite: EvalSuite, candidate: Any, meter: CostMeter) -> SideRun:
    """Run one side. A suite that lets CostCapExceeded escape loses its finished cases; one that
    catches it and returns a partial report keeps them (PD-GATE-8)."""
    try:
        report = suite.run(candidate, meter)
    except CostCapExceeded:
        return SideRun(None, aborted=True)
    except Exception as exc:  # a suite failure is a gate error, never a crash of the deck
        return SideRun(None, crashed=f"{type(exc).__name__}: {exc}"[:500])
    return SideRun(report, aborted=meter.exhausted)


@dataclass
class Outcome:
    decision: Decision
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)


def _side_summary(run: SideRun) -> dict[str, Any]:
    cases = run.cases
    return {
        "cases": len(cases),
        "errors": sum(1 for c in cases if c.error),
        "passed": sum(1 for c in cases if c.passed and not c.error),
        "score": run.report.score if run.report else None,
    }


def error_check(policy: GatePolicy, side: str, run: SideRun) -> str | None:
    """PD-GATE-6: errors are not answers."""
    if run.crashed:
        return f"the suite failed on the {side}: {run.crashed}"
    if not run.cases:
        return f"the suite returned no cases for the {side}"
    rate = sum(1 for c in run.cases if c.error) / len(run.cases)
    if rate > policy.max_error_rate + EPS:
        return f"{rate:.0%} of the {side}'s cases errored; the limit is {policy.max_error_rate:.0%}"
    return None


def _units(cases: tuple[CaseResult, ...]) -> Mapping[tuple[str, int], CaseResult]:
    return {(c.case_id, c.trial): c for c in cases}


def decide_tolerance(policy: GatePolicy, cand: SideRun, base: SideRun | None) -> Outcome:
    """03 section 4.2: PD-GATE-3, 4 and 5 on top of the shared checks."""
    out = Outcome("accept", summary={"rule": "tolerance", "candidate": _side_summary(cand)})
    if base is not None:
        out.summary["baseline"] = _side_summary(base)
    if cand.report is None:  # error_check runs first; kept for the type checker
        out.decision = "error"
        out.reasons.append("the candidate has no report")
        return out
    score = cand.report.score
    if score + EPS < policy.min_score:
        out.reasons.append(f"PD-GATE-4: score {score:.4f} is below min_score {policy.min_score}")
    if base is not None and base.report is not None:
        floor = base.report.score - policy.tolerance
        out.summary["floor"] = round(floor, 6)
        if score + EPS < floor:
            out.reasons.append(
                f"PD-GATE-3: score {score:.4f} is below the baseline's {base.report.score:.4f}"
                f" minus tolerance {policy.tolerance}"
            )
        cand_units = _units(cand.cases)
        regressions = sorted(
            f"{case_id}#{trial}"
            for (case_id, trial), c in _units(base.cases).items()
            if c.critical
            and c.passed
            and not c.error
            and not (
                (cu := cand_units.get((case_id, trial))) is not None and cu.passed and not cu.error
            )
        )
        out.summary["critical_regressions"] = regressions
        if regressions:
            out.reasons.append(
                f"PD-GATE-5: critical cases that pass on the baseline fail on the candidate:"
                f" {regressions}"
            )
    if out.reasons:
        out.decision = "reject"
    return out
