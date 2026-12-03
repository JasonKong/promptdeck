"""`Deck`: the policy over a store (design 03, sections 3, 4, 8 and 11).

Reads verify hashes (PD-AUD-4). Every state change runs under the prompt's lock and appends a
hash-chained audit event in the same transaction (PD-AUD-1, PD-AUD-2). A gate run happens outside
any lock, because it can take minutes; the pointer move after it re-checks the base under the lock
(PD-PUB-1).
"""

from __future__ import annotations

import dataclasses
import difflib
import hashlib
import logging
import math
import os
import statistics
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from promptdeck import _gate, _mirror
from promptdeck._errors import (
    IntegrityError,
    InvalidReference,
    MirrorError,
    PromptNotFound,
    RollbackRefused,
    ShadowRefused,
    StoreUnavailable,
    SuiteNotFound,
    VersionNotFound,
)
from promptdeck._guards import OVERRIDES, GuardInput, GuardOutcome, check, check_note
from promptdeck._hashing import canonical_json, content_sha256, normalize_body
from promptdeck._ids import format_time, new_id, parse_time
from promptdeck._names import check_name, check_version, parse_reference
from promptdeck._store import NewActivation, NewVersion, UsageRow, open_store
from promptdeck._store._sql import (
    GENESIS,
    SqlStore,
    StoreTx,
    audit_hash,
    audit_material,
    check_migrated,
)
from promptdeck._template import render_version
from promptdeck._types import (
    Activation,
    ActivationKind,
    CostMeter,
    EvalReport,
    EvalResult,
    EvalSuite,
    HistoryEntry,
    ImportResult,
    OutcomeSummary,
    PromptDiff,
    PromptRecord,
    PromptVersion,
    PublishResult,
    PublishStatus,
    Rendered,
    ShadowConfig,
    ShadowObservation,
    ShadowPair,
    ShadowReport,
    VersionSource,
    Violation,
)

log = logging.getLogger("promptdeck")

USAGE_FLUSH_SECONDS = 600
DEFAULT_USAGE_WINDOW_DAYS = 30
GATE_STATUS: dict[str, PublishStatus] = {
    "reject": "rejected_gate",
    "insufficient": "rejected_gate",
    "aborted_cost_cap": "aborted_cost_cap",
    "error": "gate_error",
}


MAX_ATTRIBUTES = 16 * 1024


def _fit_summary(summary: OutcomeSummary) -> OutcomeSummary:
    """Attributes are capped at 16 KiB (section 5); larger ones are dropped, not truncated."""
    size = len(canonical_json(dict(summary.attributes)).encode("utf-8"))
    if size <= MAX_ATTRIBUTES:
        return summary
    return dataclasses.replace(summary, attributes={"dropped_bytes": size})


def _nearest_rank(ordered: Sequence[float], q: float) -> float | None:
    if not ordered:
        return None
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


class Deck:
    """Versioned prompts over one store. Open one with `Deck.open(dsn)` or `Deck.from_env()`.

    PD-SHD-8: a consumer that runs a shadow candidate MUST run it without any capability that
    changes an external system and MUST NOT route its outcome to approvals. promptdeck cannot
    enforce this; the consumer does.
    """

    def __init__(
        self,
        store: SqlStore,
        *,
        consumer: str | None = None,
        cache_ttl_seconds: float = 0,
    ) -> None:
        self.store = store
        self.consumer = consumer
        self.cache_ttl_seconds = cache_ttl_seconds
        self.usage_window_days = _env_int("PROMPTDECK_USAGE_WINDOW_DAYS", DEFAULT_USAGE_WINDOW_DAYS)
        self._suites: dict[str, EvalSuite] = {}
        self._cache: dict[str, tuple[float, PromptVersion]] = {}
        self._usage: dict[tuple[str, tuple[str, ...]], list[Any]] = {}
        self._warned_archived: set[str] = set()
        self._lock = threading.Lock()
        self.shadow_failures = 0
        self._clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    # ------------------------------------------------------------------ opening

    @classmethod
    def open(
        cls,
        dsn: str,
        consumer: str | None = None,
        cache_ttl_seconds: float = 0,
        *,
        migrate: bool = False,
    ) -> Deck:
        """Open the store `dsn` names. With `migrate=True` pending migrations are applied first;
        otherwise an unmigrated store raises StoreUnavailable."""
        store = open_store(dsn)
        try:
            if migrate:
                store.migrate()
            check_migrated(store)
        except BaseException:
            store.close()
            raise
        return cls(store, consumer=consumer, cache_ttl_seconds=cache_ttl_seconds)

    @classmethod
    def from_env(cls, *, migrate: bool = False) -> Deck:
        """`PROMPTDECK_DSN` and `PROMPTDECK_CONSUMER` (section 9)."""
        dsn = os.environ.get("PROMPTDECK_DSN")
        if not dsn:
            raise StoreUnavailable("PROMPTDECK_DSN is not set")
        return cls.open(dsn, consumer=os.environ.get("PROMPTDECK_CONSUMER"), migrate=migrate)

    def close(self) -> None:
        self.flush_usage()
        self.store.close()

    def __enter__(self) -> Deck:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _now(self) -> str:
        return format_time(self._clock())

    # ------------------------------------------------------------------ reads

    def prompt(self, name: str) -> PromptRecord:
        """The prompt's record: pointer, archive and shadow state."""
        record = self.store.get_prompt(check_name(name))
        if record is None:
            raise PromptNotFound(f"no prompt named {name}")
        return record

    def prompts(
        self, namespace: str | None = None, include_archived: bool = False
    ) -> list[PromptRecord]:
        return list(self.store.list_prompts(namespace, include_archived))

    def versions(self, name: str, limit: int = 50) -> list[PromptVersion]:
        """Stored versions, newest first."""
        self.prompt(name)
        return [self._verified(v) for v in self.store.list_versions(name, limit=limit)]

    def get(self, name: str, version: int | Literal["active"] = "active") -> PromptVersion:
        """A version (C5, PD-MOD-5). Follows `@active` by default and verifies the hash."""
        check_name(name)
        wanted = check_version(version)
        if wanted == "active" and self.cache_ttl_seconds > 0:
            hit = self._cache.get(name)
            if hit is not None and hit[0] > time.monotonic():
                return hit[1]
        record = self.prompt(name)
        if record.archived and name not in self._warned_archived:
            self._warned_archived.add(name)
            log.warning("promptdeck: %s is archived but still resolves", name)
        if wanted == "active":
            if record.active_version is None:
                raise PromptNotFound(f"{name} has no active version yet")
            number = record.active_version
        else:
            number = wanted
        stored = self.store.get_version(name, number)
        if stored is None:
            raise VersionNotFound(f"{name} has no version {number}")
        pv = self._verified(stored)
        if wanted == "active" and self.cache_ttl_seconds > 0:
            self._cache[name] = (time.monotonic() + self.cache_ttl_seconds, pv)
        return pv

    def resolve(self, ref: str) -> PromptVersion:
        """`ns/name@7`, `ns/name@active` or `ns/name` (section 2.1)."""
        parsed = parse_reference(ref)
        return self.get(parsed.name, parsed.version)

    @staticmethod
    def _verified(pv: PromptVersion) -> PromptVersion:
        """PD-AUD-4: recompute the hash of what the store returned."""
        if content_sha256(pv.body, pv.variables) != pv.sha256:
            raise IntegrityError(f"{pv.ref}: the stored content does not match its sha256")
        return pv

    # ------------------------------------------------------------------ rendering

    def render(
        self, version: PromptVersion | str, values: Mapping[str, object] | None = None
    ) -> Rendered:
        """Render a version (section 6). A string is resolved first. When the deck has a consumer,
        the variable names passed (never the values) feed PD-PUB-6 and 7."""
        pv = self.resolve(version) if isinstance(version, str) else version
        given = dict(values or {})
        rendered = render_version(pv, given)
        if self.consumer and pv.version >= 1:
            self._note_usage(pv, tuple(sorted(given)))
        return rendered

    def _note_usage(self, pv: PromptVersion, names: tuple[str, ...]) -> None:
        """At most one write per process, prompt and name set every 10 minutes."""
        key = (pv.name, names)
        now = time.monotonic()
        with self._lock:
            entry = self._usage.get(key)
            if entry is None:
                entry = self._usage[key] = [now - USAGE_FLUSH_SECONDS - 1, 0, pv.version]
            entry[1] += 1
            entry[2] = pv.version
            if now - entry[0] < USAGE_FLUSH_SECONDS:
                return
            renders, entry[0], entry[1] = entry[1], now, 0
        self._write_usage(
            [UsageRow(pv.name, str(self.consumer), names, pv.version, self._now(), renders)]
        )

    def flush_usage(self) -> None:
        """Write any usage counted since the last write (called by `close`)."""
        rows = []
        with self._lock:
            for (name, names), entry in self._usage.items():
                if entry[1]:
                    rows.append(
                        UsageRow(name, str(self.consumer), names, entry[2], self._now(), entry[1])
                    )
                    entry[1] = 0
        if rows:
            self._write_usage(rows)

    def _write_usage(self, rows: Sequence[UsageRow]) -> None:
        try:
            self.store.record_usage(rows)
        except Exception:  # usage feeds a guard; it must never break a render
            log.warning("promptdeck: recording variable usage failed", exc_info=True)

    # ------------------------------------------------------------------ suites

    def register_suite(self, name: str, suite: EvalSuite) -> None:
        """The eval suite that gates `name` (section 4.1)."""
        check_name(name)
        if not isinstance(suite, EvalSuite):
            raise TypeError(f"{suite!r} does not implement promptdeck.EvalSuite")
        self._suites[name] = suite

    def suite(self, name: str) -> EvalSuite:
        try:
            return self._suites[check_name(name)]
        except KeyError:
            raise SuiteNotFound(f"no eval suite is registered for {name}") from None

    # ------------------------------------------------------------------ publish

    def publish(
        self,
        name: str,
        *,
        body: str,
        variables: Mapping[str, Mapping[str, Any]] | None = None,
        change_note: str,
        base_version: int | None,
        created_by: str,
        allow_shrink: bool = False,
        allow_variable_removal: bool = False,
        allow_new_required: bool = False,
        candidate: bool = False,
        dry_run: bool = False,
        guards_only: bool = False,
        max_eval_usd: Decimal | float | str | None = None,
        fresh_baseline: bool = False,
        description: str | None = None,
        source: VersionSource = "api",
    ) -> PublishResult:
        """Publish a new version through the guards and, unless `candidate`, the gate (section 3).
        Policy outcomes are in the result's `status`; exceptions are for errors only."""
        text = normalize_body(body)
        record, active = self._state(name)
        outcome = self._guards(
            name,
            text,
            variables,
            change_note,
            base_version,
            record,
            active,
            candidate,
            {
                "allow_shrink": allow_shrink,
                "allow_variable_removal": allow_variable_removal,
                "allow_new_required": allow_new_required,
            },
        )
        warnings = tuple(outcome.warnings)
        if not outcome.passed:
            self._reject(name, created_by, outcome, base_version)
            return PublishResult(
                "rejected_guard", name, violations=tuple(outcome.violations), warnings=warnings
            )
        if guards_only:
            return PublishResult("dry_run", name, warnings=warnings)
        sha = str(outcome.sha256)
        unsaved = PromptVersion(
            name=name,
            version=0,
            body=text,
            variables=outcome.schema,
            sha256=sha,
            base_version=base_version,
            created_by=created_by,
            change_note=change_note.strip(),
            created_at=self._now(),
            source=source,
        )
        if dry_run:
            result = self._run_gate(
                self.suite(name), unsaved, active, created_by, True, max_eval_usd, fresh_baseline
            )
            return PublishResult(
                "dry_run", name, warnings=(*warnings, *result.warnings), eval_result=result
            )
        written = self._write_version(unsaved, description, outcome, candidate)
        if isinstance(written, PublishResult):
            return written
        if candidate:
            return PublishResult(
                "stored_candidate", name, version=written.version, warnings=warnings
            )
        return self._gate_and_move(
            written,
            active,
            "publish",
            change_note.strip(),
            created_by,
            warnings,
            max_eval_usd,
            fresh_baseline,
        )

    def _state(self, name: str) -> tuple[PromptRecord | None, PromptVersion | None]:
        try:
            check_name(name)
        except InvalidReference:
            return None, None  # PD-PUB-9 reports the name
        record = self.store.get_prompt(name)
        if record is None or record.active_version is None:
            return record, None
        stored = self.store.get_version(name, record.active_version)
        if stored is None:
            raise IntegrityError(f"{name}: active version {record.active_version} is missing")
        return record, self._verified(stored)

    def _guards(
        self,
        name: str,
        text: str,
        variables: Mapping[str, Any] | None,
        change_note: str,
        base_version: int | None,
        record: PromptRecord | None,
        active: PromptVersion | None,
        candidate: bool,
        overrides: Mapping[str, bool],
    ) -> GuardOutcome:
        since = format_time(self._clock() - timedelta(days=self.usage_window_days))
        usage = self.store.usage(name, since) if active is not None else []
        return check(
            GuardInput(
                name=name,
                body=text,
                variables=variables,
                change_note=change_note,
                base_version=base_version,
                record=record,
                active=active,
                find_by_sha=lambda sha: self.store.get_version_by_sha(name, sha),
                usage=usage,
                usage_window_days=self.usage_window_days,
                suite_registered=name in self._suites,
                candidate=candidate,
                overrides=overrides,
            ),
            content_sha256,
        )

    def _reject(
        self, name: str, actor: str, outcome: GuardOutcome, base_version: int | None
    ) -> None:
        detail = {
            "guards": sorted({v.guard for v in outcome.violations}),
            "codes": [v.code for v in outcome.violations],
            "sha256": outcome.sha256,
            "base_version": base_version,
        }
        try:
            check_name(name)
        except InvalidReference:
            with self.store.transaction(None) as tx:
                tx.append_audit(actor, "publish_rejected", {**detail, "name": name[:200]})
            return
        with self.store.transaction(name) as tx:
            tx.append_audit(actor, "publish_rejected", detail, at=self._now())

    def _write_version(
        self,
        pv: PromptVersion,
        description: str | None,
        outcome: GuardOutcome,
        candidate: bool,
    ) -> PromptVersion | PublishResult:
        """Write the version under the lock, re-checking what can change between the guards and
        the write: the base (PD-PUB-1) and the archive flag (PD-PUB-3)."""
        now = self._now()
        with self.store.transaction(pv.name) as tx:
            record = tx.prompt()
            current = record.active_version if record else None
            late: list[Violation] = []
            if current != pv.base_version:
                late.append(
                    Violation(
                        "PD-PUB-1",
                        "stale_base",
                        f"the active version moved to {current} while publishing",
                    )
                )
            if record is not None and record.archived:
                late.append(Violation("PD-PUB-3", "archived", f"{pv.name} was archived"))
            if late:
                tx.append_audit(
                    pv.created_by,
                    "publish_rejected",
                    {
                        "guards": sorted({v.guard for v in late}),
                        "codes": [v.code for v in late],
                        "sha256": pv.sha256,
                        "base_version": pv.base_version,
                    },
                    at=now,
                )
                return PublishResult("rejected_guard", pv.name, violations=tuple(late))
            if record is None:
                record = tx.create_prompt((description or "").strip()[:500], now)
                tx.append_audit(pv.created_by, "prompt_created", {"prompt_id": record.id}, at=now)
            written = tx.insert_version(
                NewVersion(
                    body=pv.body,
                    variables=pv.variables,
                    sha256=pv.sha256,
                    change_note=pv.change_note,
                    created_by=pv.created_by,
                    created_at=now,
                    base_version=pv.base_version,
                    source=pv.source,
                )
            )
            tx.append_audit(
                pv.created_by,
                "version_published",
                {
                    "version": written.version,
                    "sha256": written.sha256,
                    "base_version": written.base_version,
                    "candidate": candidate,
                    "overrides": outcome.overrides_used,
                    "source": written.source,
                },
                at=now,
            )
        return written

    # ------------------------------------------------------------------ the gate

    def _run_gate(
        self,
        suite: EvalSuite,
        candidate: PromptVersion,
        baseline: PromptVersion | None,
        actor: str,
        dry_run: bool,
        max_eval_usd: Decimal | float | str | None,
        fresh_baseline: bool,
    ) -> EvalResult:
        """Run the suite on the candidate and, for an existing prompt, on the baseline; decide;
        store the result with its cases, whatever the decision (PD-GATE-8).

        A stored dry run of the same content stands in for the candidate side, and a recent stored
        run of the active version for the baseline side (section 4.3), so a gate pays only for
        what it has not already measured. The estimate is the sum of `suite.estimate` over the
        versions of the sides it will run."""
        policy = suite.policy
        started = self._now()
        cap = _gate.cost_cap(policy, max_eval_usd)
        meter = CostMeter(cap)
        summary: dict[str, Any] = {}
        reused_cand = None if dry_run else self._reusable(suite, candidate, dry_runs=True)
        reused_base = (
            None
            if baseline is None or fresh_baseline
            else self._reusable(suite, baseline, dry_runs=False)
        )
        to_run = [candidate] if reused_cand is None else []
        if baseline is not None and reused_base is None:
            to_run.append(baseline)
        sides = len(to_run)
        cand: _gate.SideRun = _gate.SideRun(None)
        base: _gate.SideRun | None = None
        base_reused_from: str | None = None
        outcome: _gate.Outcome
        try:
            # Each side is estimated for its own version: a suite that can reuse evidence of
            # its own for one version (patchwright's committed reports) prices that side lower.
            estimate = sum((Decimal(str(suite.estimate(pv))) for pv in to_run), Decimal(0))
        except Exception as exc:
            estimate = Decimal(0)
            outcome = _gate.Outcome("error", [f"the suite's estimate failed: {exc}"[:500]])
        else:
            summary["estimate_usd"] = str(estimate)
            if estimate > cap:
                outcome = _gate.Outcome(
                    "aborted_cost_cap",
                    [
                        f"PD-GATE-7: the estimate of USD {estimate} for {sides} side(s) exceeds"
                        f" the cap of USD {cap}; nothing was spent"
                    ],
                )
            else:
                if reused_cand is not None:
                    cand = reused_cand[1]
                    summary["candidate_reused_from"] = reused_cand[0]
                else:
                    cand = _gate.run_side(suite, candidate, meter)
                problem = _gate.error_check(policy, "candidate", cand)
                if not cand.aborted and problem is None and baseline is not None:
                    cand_models = cand.report.model_ids if cand.report else ()
                    if (
                        reused_base is not None
                        and reused_base[1].report is not None
                        and (tuple(reused_base[1].report.model_ids) == tuple(cand_models))
                    ):
                        base_reused_from, base = reused_base[0], reused_base[1]
                    else:
                        base = _gate.run_side(suite, baseline, meter)
                    problem = _gate.error_check(policy, "baseline", base)
                if cand.aborted or (base is not None and base.aborted):
                    outcome = _gate.Outcome(
                        "aborted_cost_cap", [f"PD-GATE-7: the cost cap of USD {cap} was reached"]
                    )
                elif problem is not None:
                    outcome = _gate.Outcome("error", [f"PD-GATE-6: {problem}"])
                else:
                    outcome = _gate.decide(policy, cand, base)
                    _gate.apply_review(suite, outcome, cand, base)
        spent_cand = Decimal(0) if reused_cand is not None else cand.cost
        spent_base = Decimal(0) if base is None or base_reused_from else base.cost
        drift = _gate.metering_warning(meter.total_usd, spent_cand + spent_base)
        if drift:
            outcome.warnings.append(drift)
        summary.update(outcome.summary)
        summary.setdefault("rule", policy.rule)
        summary["cap_usd"] = str(cap)
        if base is not None and base.report is not None:
            summary["baseline_model_ids"] = list(base.report.model_ids)
        result = EvalResult(
            id=new_id("pev"),
            name=candidate.name,
            candidate_version=None if dry_run else candidate.version,
            candidate_sha256=candidate.sha256,
            baseline_version=baseline.version if baseline else None,
            baseline_sha256=baseline.sha256 if baseline else None,
            baseline_reused_from=base_reused_from,
            suite_id=suite.suite_id,
            suite_version=suite.suite_version,
            rule=policy.rule,
            score=cand.report.score if cand.report else None,
            baseline_score=base.report.score if base and base.report else None,
            tolerance=policy.paired_tolerance if policy.rule == "paired" else policy.tolerance,
            min_score=policy.min_score,
            decision=outcome.decision,
            reasons=tuple(outcome.reasons),
            warnings=tuple(outcome.warnings),
            cost_usd=spent_cand,
            baseline_cost_usd=spent_base,
            metered_usd=meter.total_usd,
            model_ids=tuple(cand.report.model_ids) if cand.report else (),
            dry_run=dry_run,
            imported=False,
            actor=actor,
            started_at=started,
            finished_at=self._now(),
            summary=summary,
        )
        cases = [("candidate", c) for c in cand.cases]
        if base is not None:
            cases += [("baseline", c) for c in base.cases]
        with self.store.transaction(candidate.name) as tx:
            tx.insert_eval_result(result, cases)
            tx.append_audit(
                actor,
                "gate_decision",
                {
                    "eval_result_id": result.id,
                    "decision": result.decision,
                    "candidate_version": result.candidate_version,
                    "candidate_sha256": result.candidate_sha256,
                    "baseline_version": result.baseline_version,
                    "baseline_reused_from": base_reused_from,
                    "suite": f"{result.suite_id}@{result.suite_version}",
                    "score": result.score,
                    "baseline_score": result.baseline_score,
                    "dry_run": dry_run,
                },
                at=result.finished_at,
            )
        return result

    def _reusable(
        self, suite: EvalSuite, pv: PromptVersion, *, dry_runs: bool
    ) -> tuple[str, _gate.SideRun] | None:
        """A stored measurement of `pv` on this suite that a gate may reuse (section 4.3): same
        suite id and version, not an error or an aborted run, younger than the policy's age
        limit, and measured fresh rather than itself reused.

        With `dry_runs`, only the candidate side of a dry run qualifies (section 4.5). Otherwise
        either side of any run that measured `pv` does: the baseline side of an earlier gate, or
        the candidate side of the gate that activated it."""
        oldest = format_time(self._clock() - timedelta(days=suite.policy.baseline_max_age_days))
        for r in self.store.eval_results(pv.name, suite_id=suite.suite_id, limit=100):
            if r.finished_at < oldest:
                break
            if r.suite_version != suite.suite_version or r.decision in (
                "error",
                "aborted_cost_cap",
            ):
                continue
            side: str | None = None
            fresh_candidate = "candidate_reused_from" not in r.summary
            if r.candidate_sha256 == pv.sha256 and fresh_candidate and (r.dry_run or not dry_runs):
                side = "candidate"
            elif (
                not dry_runs
                and r.baseline_sha256 == pv.sha256
                and r.baseline_reused_from is None
                and r.baseline_score is not None
            ):
                side = "baseline"
            if side is None:
                continue
            cases = tuple(c for s, c in self.store.eval_cases(r.id) if s == side)
            if side == "candidate":
                score, models = r.score, r.model_ids
            else:
                score, models = r.baseline_score, tuple(r.summary.get("baseline_model_ids", ()))
            if score is None or not cases:
                continue
            report = EvalReport(score=score, cases=cases, cost_usd=Decimal(0), model_ids=models)
            return r.id, _gate.SideRun(report)
        return None

    def _gate_and_move(
        self,
        pv: PromptVersion,
        baseline: PromptVersion | None,
        kind: ActivationKind,
        reason: str,
        actor: str,
        warnings: tuple[str, ...],
        max_eval_usd: Decimal | float | str | None,
        fresh_baseline: bool,
    ) -> PublishResult:
        result = self._run_gate(
            self.suite(pv.name), pv, baseline, actor, False, max_eval_usd, fresh_baseline
        )
        warnings = (*warnings, *result.warnings)
        if result.decision != "accept":
            return PublishResult(
                GATE_STATUS[result.decision],
                pv.name,
                version=pv.version,
                warnings=warnings,
                eval_result=result,
            )
        moved = self._move(pv, kind, reason, actor, result.id, expect=pv.base_version)
        if moved is None:
            return PublishResult(
                "stale_after_eval",
                pv.name,
                version=pv.version,
                warnings=warnings,
                eval_result=result,
            )
        return PublishResult(
            "activated",
            pv.name,
            version=pv.version,
            warnings=warnings,
            eval_result=result,
            activation=moved,
        )

    def _move(
        self,
        pv: PromptVersion,
        kind: ActivationKind,
        reason: str,
        actor: str,
        eval_result_id: str | None,
        *,
        expect: int | None,
    ) -> Activation | None:
        """Move the pointer if the active version is still `expect` (PD-PUB-1 under the lock).
        Returns None when it moved meanwhile."""
        now = self._now()
        with self.store.transaction(pv.name) as tx:
            record = tx.prompt()
            current = record.active_version if record else None
            if current != expect:
                tx.append_audit(
                    actor,
                    "activation_stale",
                    {
                        "version": pv.version,
                        "expected_active": expect,
                        "active": current,
                        "eval_result_id": eval_result_id,
                    },
                    at=now,
                )
                return None
            moved = self._pointer(tx, pv.version, kind, reason, actor, eval_result_id, now)
        self._cache.pop(pv.name, None)
        return moved

    def _pointer(
        self,
        tx: StoreTx,
        to_version: int,
        kind: ActivationKind,
        reason: str,
        actor: str,
        eval_result_id: str | None,
        now: str,
    ) -> Activation:
        """Move the pointer, write its activation and audit event, and clear any shadow
        (PD-MOD-4, PD-SHD-6)."""
        record = tx.prompt()
        moved = tx.move_pointer(
            NewActivation(to_version, kind, reason, actor, now, eval_result_id=eval_result_id)
        )
        tx.append_audit(
            actor,
            "rollback" if kind == "rollback" else "activation",
            {
                "kind": kind,
                "from_version": moved.from_version,
                "to_version": moved.to_version,
                "reason": reason,
                "eval_result_id": eval_result_id,
                "activation_id": moved.id,
            },
            at=now,
        )
        if record is not None and record.shadow is not None:
            tx.set_shadow(None, now)
            tx.append_audit(
                actor,
                "shadow_stop",
                {
                    "candidate_version": record.shadow.candidate_version,
                    "reason": "the active version changed",
                },
                at=now,
            )
        return moved

    # ------------------------------------------------------------------ activate and rollback

    def activate(
        self,
        name: str,
        version: int,
        *,
        reason: str,
        actor: str,
        max_eval_usd: Decimal | float | str | None = None,
        fresh_baseline: bool = False,
        override_reason: str | None = None,
    ) -> PublishResult:
        """Activate a stored candidate through PD-PUB-1 and the gate.

        With `override_reason` (ADR 0008, 07 EV-GATE-8) no gate runs: the version's latest stored
        gate result, on the current suite version and against the current active version, must be
        `reject` or `insufficient`, and the activation is recorded with kind `override` and that
        result's id. `error` and `aborted_cost_cap` are never overridden."""
        record = self.prompt(name)
        pv = self.get(name, version)
        violations: list[Violation] = []
        note_problem = check_note(reason, "reason")
        if note_problem:
            violations.append(Violation("PD-PUB-2", "change_note", note_problem))
        if override_reason is not None:
            override_problem = check_note(override_reason, "override reason")
            if override_problem:
                violations.append(Violation("PD-PUB-2", "override_reason", override_problem))
        if record.archived:
            violations.append(Violation("PD-PUB-3", "archived", f"{name} is archived"))
        if record.active_version == pv.version:
            violations.append(
                Violation("PD-PUB-4", "no_change", f"version {pv.version} is already active")
            )
        elif pv.base_version != record.active_version:
            violations.append(
                Violation(
                    "PD-PUB-1",
                    "stale_base",
                    f"version {pv.version} was written against version {pv.base_version}, but"
                    f" the active version is {record.active_version}: publish it again on top",
                )
            )
        if name not in self._suites:
            violations.append(
                Violation("PD-PUB-10", "no_suite", f"no eval suite is registered for {name}")
            )
        if violations:
            outcome = GuardOutcome(violations=violations, sha256=pv.sha256)
            self._reject(name, actor, outcome, pv.base_version)
            return PublishResult(
                "rejected_guard", name, version=pv.version, violations=tuple(violations)
            )
        _, active = self._state(name)
        if override_reason is not None:
            return self._override(pv, active, reason.strip(), override_reason.strip(), actor)
        return self._gate_and_move(
            pv, active, "activate", reason.strip(), actor, (), max_eval_usd, fresh_baseline
        )

    def _override(
        self,
        pv: PromptVersion,
        active: PromptVersion | None,
        reason: str,
        override_reason: str,
        actor: str,
    ) -> PublishResult:
        suite = self.suite(pv.name)
        latest = self.store.eval_results(
            pv.name, candidate_version=pv.version, suite_id=suite.suite_id, limit=1
        )
        gate = latest[0] if latest else None
        problem = None
        if gate is None:
            problem = f"version {pv.version} has no stored gate result on {suite.suite_id}"
        elif gate.decision not in ("reject", "insufficient"):
            problem = (
                f"its latest gate result {gate.id} is {gate.decision}, which no override covers"
            )
        elif gate.suite_version != suite.suite_version:
            problem = (
                f"its latest gate result ran suite version {gate.suite_version}, not the current"
                f" {suite.suite_version}"
            )
        elif gate.baseline_sha256 != (active.sha256 if active else None):
            problem = "its latest gate result compared against a version that is no longer active"
        if problem is not None or gate is None:
            violation = Violation(
                "PD-GATE-9",
                "nothing_to_override",
                f"an override needs a stored reject or insufficient gate result: {problem}."
                " Run activate without an override first",
            )
            self._reject(
                pv.name,
                actor,
                GuardOutcome(violations=[violation], sha256=pv.sha256),
                pv.base_version,
            )
            return PublishResult(
                "rejected_guard", pv.name, version=pv.version, violations=(violation,)
            )
        moved = self._move(
            pv,
            "override",
            f"{reason} | override: {override_reason}",
            actor,
            gate.id,
            expect=pv.base_version,
        )
        if moved is None:
            return PublishResult("stale_after_eval", pv.name, version=pv.version, eval_result=gate)
        return PublishResult(
            "activated",
            pv.name,
            version=pv.version,
            warnings=(f"override of {gate.decision}",),
            eval_result=gate,
            activation=moved,
        )

    def rollback(
        self, name: str, to_version: int | None = None, *, reason: str, actor: str
    ) -> Activation:
        """Return to a version that was active before, in one call and without a gate
        (PD-GATE-9). The default target is the version active before the current one."""
        problem = check_note(reason, "reason")
        if problem:
            raise RollbackRefused(problem)
        self.prompt(name)
        now = self._now()
        with self.store.transaction(name) as tx:
            record = tx.prompt()
            if record is None or record.active_version is None:
                raise RollbackRefused(f"{name} has no active version")
            current = record.active_version
            history = self.store.activations(name)
            if to_version is None:
                into_current = [a for a in history if a.to_version == current]
                target = into_current[-1].from_version if into_current else None
                if target is None:
                    raise RollbackRefused(f"{name}: no version was active before {current}")
            else:
                target = to_version
            if target == current:
                raise RollbackRefused(f"{name}: version {target} is already active")
            if target not in {a.to_version for a in history}:
                raise RollbackRefused(
                    f"{name}: version {target} was never active; use `activate`, which runs"
                    " the gate"
                )
            moved = self._pointer(tx, target, "rollback", reason.strip(), actor, None, now)
        self._cache.pop(name, None)
        return moved

    # ------------------------------------------------------------------ shadow mode

    def start_shadow(
        self,
        name: str,
        *,
        candidate: int,
        sample_rate: float,
        until: str,
        max_per_day: int,
        actor: str,
    ) -> ShadowConfig:
        """Shadow a stored candidate on live work (section 5). It must not be active and must be
        built on the current active version (PD-SHD-1). A running shadow is replaced."""
        if not 0 < sample_rate <= 1:
            raise ShadowRefused(f"sample_rate must be in (0, 1], not {sample_rate}")
        if max_per_day < 1:
            raise ShadowRefused("max_per_day must be at least 1")
        try:
            end = format_time(parse_time(until))
        except ValueError:
            raise ShadowRefused(f"until is not a UTC time: {until!r}") from None
        if end <= self._now():
            raise ShadowRefused(f"until {end} has already passed")
        pv = self.get(name, candidate)
        config = ShadowConfig(pv.version, float(sample_rate), end, int(max_per_day))
        now = self._now()
        with self.store.transaction(name) as tx:
            record = tx.prompt()
            if record is None or record.active_version is None:
                raise ShadowRefused(f"{name} has no active version to compare against")
            if pv.version == record.active_version:
                raise ShadowRefused(f"version {pv.version} is the active version")
            if pv.base_version != record.active_version:
                raise ShadowRefused(
                    f"version {pv.version} was written against version {pv.base_version}, not"
                    f" the active version {record.active_version}"
                )
            tx.set_shadow(config, now)
            tx.append_audit(
                actor,
                "shadow_start",
                {
                    "candidate_version": config.candidate_version,
                    "active_version": record.active_version,
                    "sample_rate": config.sample_rate,
                    "until": config.until,
                    "max_per_day": config.max_per_day,
                    "replaced": record.shadow.candidate_version if record.shadow else None,
                },
                at=now,
            )
        return config

    def stop_shadow(self, name: str, *, actor: str, reason: str = "stopped by hand") -> None:
        now = self._now()
        with self.store.transaction(check_name(name)) as tx:
            record = tx.prompt()
            if record is None:
                raise PromptNotFound(f"no prompt named {name}")
            if record.shadow is None:
                return
            tx.set_shadow(None, now)
            tx.append_audit(
                actor,
                "shadow_stop",
                {"candidate_version": record.shadow.candidate_version, "reason": reason},
                at=now,
            )

    @staticmethod
    def sampled(name: str, candidate_version: int, subject_ref: str, sample_rate: float) -> bool:
        """PD-SHD-4: deterministic in the subject, so a retried job gets the same answer."""
        digest = hashlib.sha256(f"{name}\x00{candidate_version}\x00{subject_ref}".encode()).digest()
        return int.from_bytes(digest[:8], "big") / 2**64 < sample_rate

    def shadow_pair(self, name: str, subject_ref: str) -> ShadowPair | None:
        """The active version and the shadow candidate for one subject, or None when no shadow is
        configured, the subject is not sampled, the shadow expired or today's cap is reached
        (PD-SHD-3). `get(name)` never returns the candidate (PD-SHD-2)."""
        record = self.prompt(name)
        shadow = record.shadow
        if shadow is None or record.active_version is None:
            return None
        now = self._clock()
        if format_time(now) >= shadow.until:
            return None
        if not self.sampled(name, shadow.candidate_version, subject_ref, shadow.sample_rate):
            return None
        midnight = format_time(now.replace(hour=0, minute=0, second=0, microsecond=0))
        if self.store.shadow_count_since(name, shadow.candidate_version, midnight) >= (
            shadow.max_per_day
        ):
            return None
        return ShadowPair(
            name=name,
            subject_ref=subject_ref,
            active=self.get(name, record.active_version),
            candidate=self.get(name, shadow.candidate_version),
        )

    def record_shadow(self, observation: ShadowObservation) -> bool:
        """Store one comparison. Never raises into the consumer's live path (PD-SHD-5): a failure
        is logged and counted in `shadow_failures`, and False is returned. Recording activates
        nothing (PD-SHD-7)."""
        try:
            fitted = ShadowObservation(
                name=observation.name,
                active_version=observation.active_version,
                candidate_version=observation.candidate_version,
                subject_ref=observation.subject_ref[:200],
                verdict=observation.verdict,
                active_summary=_fit_summary(observation.active_summary),
                candidate_summary=_fit_summary(observation.candidate_summary),
                created_at=observation.created_at or self._now(),
            )
            self.store.record_shadow(fitted)
        except Exception:
            self.shadow_failures += 1
            log.warning("promptdeck: recording a shadow observation failed", exc_info=True)
            return False
        return True

    def shadow_report(self, name: str, candidate: int) -> ShadowReport:
        """Aggregate the observations of one candidate (section 5). Evidence for a person
        deciding whether to `activate`; not a gate."""
        self.prompt(name)
        rows = self.store.shadow_observations(name, candidate)
        count = len(rows)
        verdicts: dict[str, int] = {}
        for r in rows:
            verdicts[r.verdict] = verdicts.get(r.verdict, 0) + 1
        better = verdicts.get("candidate_better", 0)
        worse = verdicts.get("candidate_worse", 0)
        cost = [r.candidate_summary.cost_usd - r.active_summary.cost_usd for r in rows]
        turns = [float(r.candidate_summary.turns - r.active_summary.turns) for r in rows]
        duration = sorted(
            float(r.candidate_summary.duration_ms - r.active_summary.duration_ms) for r in rows
        )
        return ShadowReport(
            name=name,
            active_version=rows[-1].active_version if rows else None,
            candidate_version=candidate,
            count=count,
            first_at=rows[0].created_at if rows else None,
            last_at=rows[-1].created_at if rows else None,
            verdicts=verdicts,
            agreement_rate=verdicts.get("same", 0) / count if count else None,
            better=better,
            worse=worse,
            sign_test_p=_gate.sign_test_p(better, worse),
            median_cost_delta_usd=statistics.median(cost) if cost else None,
            median_turns_delta=statistics.median(turns) if turns else None,
            p50_duration_delta_ms=_nearest_rank(duration, 0.50),
            p95_duration_delta_ms=_nearest_rank(duration, 0.95),
            active_error_rate=verdicts.get("active_error", 0) / count if count else None,
            candidate_error_rate=verdicts.get("candidate_error", 0) / count if count else None,
        )

    # ------------------------------------------------------------------ archive

    def archive(self, name: str, *, reason: str, actor: str) -> PromptRecord:
        """Archive a prompt. It still resolves, with a warning, so a running consumer never
        breaks; publishing to it is refused (PD-PUB-3)."""
        return self._set_archived(name, True, reason, actor)

    def unarchive(self, name: str, *, reason: str, actor: str) -> PromptRecord:
        return self._set_archived(name, False, reason, actor)

    def _set_archived(self, name: str, archived: bool, reason: str, actor: str) -> PromptRecord:
        if not reason.strip():
            raise ValueError("a reason is required")
        self.prompt(name)
        now = self._now()
        with self.store.transaction(name) as tx:
            before = tx.prompt()
            if before is not None and before.archived != archived:
                tx.set_archived(archived, actor, reason.strip(), now)
                tx.append_audit(
                    actor,
                    "archive" if archived else "unarchive",
                    {"before": before.archived, "after": archived, "reason": reason.strip()},
                    at=now,
                )
        self._warned_archived.discard(name)
        return self.prompt(name)

    # ------------------------------------------------------------------ history and diff

    def history(self, name: str, limit: int = 50) -> list[HistoryEntry]:
        """Versions, pointer moves and gate runs, oldest first; the newest `limit` entries."""
        self.prompt(name)
        keyed: list[tuple[str, str, HistoryEntry]] = []
        ids = self.store.version_ids(name)
        for v in self.store.list_versions(name, limit=limit):
            entry = HistoryEntry(
                at=v.created_at,
                kind="version",
                version=v.version,
                actor=v.created_by,
                summary=f"v{v.version} written ({v.source}): {v.change_note}",
                detail={"sha256": v.sha256, "base_version": v.base_version},
            )
            keyed.append((v.created_at, ids.get(v.version, ""), entry))
        for a in self.store.activations(name):
            entry = HistoryEntry(
                at=a.created_at,
                kind="activation",
                version=a.to_version,
                actor=a.actor,
                summary=f"{a.kind} v{a.from_version} -> v{a.to_version}: {a.reason}",
                detail={
                    "from_version": a.from_version,
                    "kind": a.kind,
                    "eval_result_id": a.eval_result_id,
                },
            )
            keyed.append((a.created_at, a.id, entry))
        for r in self.store.eval_results(name, limit=limit):
            score = "n/a" if r.score is None else f"{r.score:.4f}"
            base = "" if r.baseline_score is None else f" vs {r.baseline_score:.4f}"
            entry = HistoryEntry(
                at=r.finished_at,
                kind="gate",
                version=r.candidate_version,
                actor=r.actor,
                summary=f"gate {r.decision}{' (dry run)' if r.dry_run else ''}:"
                f" {score}{base} on {r.suite_id}@{r.suite_version}",
                detail={
                    "eval_result_id": r.id,
                    "decision": r.decision,
                    "reasons": list(r.reasons),
                    "warnings": list(r.warnings),
                    "cost_usd": str(r.cost_usd + r.baseline_cost_usd),
                },
            )
            keyed.append((r.finished_at, r.id, entry))
        # Ties within a millisecond fall back to the row ids: monotonic ULIDs (prefix stripped).
        keyed.sort(key=lambda k: (k[0], k[1].partition("_")[2]))
        entries = [k[2] for k in keyed]
        return entries[-limit:]

    def diff(
        self, name: str, a: int | Literal["active"], b: int | Literal["active"] = "active"
    ) -> PromptDiff:
        """A unified body diff with three lines of context, the variable changes and the size
        change from `a` to `b`."""
        va, vb = self.get(name, a), self.get(name, b)
        unified = "".join(
            difflib.unified_diff(
                va.body.splitlines(keepends=True),
                vb.body.splitlines(keepends=True),
                fromfile=va.ref,
                tofile=vb.ref,
                n=3,
            )
        )
        sa, sb = dict(va.variables), dict(vb.variables)
        if va.body:
            pct = round(100 * (len(vb.body) - len(va.body)) / len(va.body), 1)
        else:
            pct = 0.0 if not vb.body else 100.0
        return PromptDiff(
            name=name,
            a=va.version,
            b=vb.version,
            unified=unified,
            variables_added=tuple(sorted(set(sb) - set(sa))),
            variables_removed=tuple(sorted(set(sa) - set(sb))),
            variables_changed=tuple(sorted(k for k in set(sa) & set(sb) if sa[k] != sb[k])),
            size_change_pct=pct,
            sha256_a=va.sha256,
            sha256_b=vb.sha256,
        )

    # ------------------------------------------------------------------ export, import, verify

    def export(self, out: str | Path, *, format: Literal["md", "jsonl"] = "md") -> list[str]:
        """Write the mirror (section 10). `md` writes a directory and removes mirror files the
        store no longer has; `jsonl` writes one file. Returns the paths written."""
        prompts = _mirror.from_store(self.store)
        target = Path(out)
        if format == "jsonl":
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(_mirror.to_jsonl(prompts).encode("utf-8"))
            return [str(target)]
        return _mirror.write_dir(_mirror.snapshot(prompts), target)

    def export_check(self, directory: str | Path) -> list[str]:
        """Every difference between the store and a mirror directory; empty when they agree
        (PD-EXP-2)."""
        return _mirror.check_dir(_mirror.snapshot(_mirror.from_store(self.store)), Path(directory))

    def import_mirror(
        self, path: str | Path, *, restore: bool = False, dry_run: bool = False, actor: str
    ) -> ImportResult:
        """Load a mirror directory or JSONL file (section 10).

        By default every version whose hash the store lacks is published through the guards and
        the gate (PD-EXP-3). With `restore`, versions keep their numbers, authors and times and
        activations and gate summaries are recreated; the store's history of each prompt must be
        a prefix of the files' history, or nothing is written (PD-EXP-4). Every hash is recomputed
        and a mismatch rejects the whole import (PD-EXP-5)."""
        prompts = _mirror.read_path(Path(path))
        if restore:
            return self._restore(prompts, dry_run, actor)
        published: list[PublishResult] = []
        unchanged: list[str] = []
        for p in prompts:
            for v in p.versions:
                if self.store.get_version_by_sha(p.name, v.sha256) is not None:
                    unchanged.append(f"{p.name}@{v.version}")
                    continue
                published.append(
                    self.publish(
                        p.name,
                        body=v.body,
                        variables=v.variables,
                        change_note=v.change_note,
                        base_version=v.base_version,
                        created_by=v.created_by,
                        guards_only=dry_run,
                        source="import",
                    )
                )
        if published and not dry_run:
            with self.store.transaction(None) as tx:
                tx.append_audit(
                    actor,
                    "import",
                    {
                        "path": Path(path).name,
                        "published": [
                            {"name": r.name, "version": r.version, "status": r.status}
                            for r in published
                        ],
                    },
                    at=self._now(),
                )
        return ImportResult(
            restore=False, dry_run=dry_run, published=tuple(published), unchanged=tuple(unchanged)
        )

    def _restore(
        self, prompts: Sequence[_mirror.MirrorPrompt], dry_run: bool, actor: str
    ) -> ImportResult:
        plan: list[tuple[_mirror.MirrorPrompt, int, int]] = []
        for p in prompts:
            stored = list(reversed(self.store.list_versions(p.name, limit=1_000_000)))
            acts = self.store.activations(p.name)
            same_versions = len(stored) <= len(p.versions) and all(
                s.version == f.version and s.sha256 == f.sha256
                for s, f in zip(stored, p.versions, strict=False)
            )
            same_acts = len(acts) <= len(p.activations) and all(
                a.id == f.get("id") for a, f in zip(acts, p.activations, strict=False)
            )
            if not (same_versions and same_acts):
                raise MirrorError(
                    f"{p.name}: the store's history is not a prefix of the files' history;"
                    " nothing was restored (PD-EXP-4)"
                )
            plan.append((p, len(stored), len(acts)))
        restored: dict[str, dict[str, int]] = {}
        unchanged: list[str] = []
        for p, have_versions, have_acts in plan:
            new_versions = p.versions[have_versions:]
            new_acts = p.activations[have_acts:]
            if not new_versions and not new_acts:
                unchanged.append(p.name)
                continue
            restored[p.name] = {"versions": len(new_versions), "activations": len(new_acts)}
            if not dry_run:
                self._restore_prompt(p, new_versions, new_acts, actor)
        return ImportResult(
            restore=True, dry_run=dry_run, restored=restored, unchanged=tuple(unchanged)
        )

    def _restore_prompt(
        self,
        p: _mirror.MirrorPrompt,
        versions: Sequence[_mirror.MirrorVersion],
        activations: Sequence[Mapping[str, Any]],
        actor: str,
    ) -> None:
        shas = {v.version: v.sha256 for v in p.versions}
        now = self._now()
        with self.store.transaction(p.name) as tx:
            if tx.prompt() is None:
                first = p.versions[0].created_at if p.versions else now
                record = tx.create_prompt("", first)
                tx.append_audit(actor, "prompt_created", {"prompt_id": record.id}, at=now)
            for v in versions:
                tx.insert_version(
                    NewVersion(
                        body=v.body,
                        variables=v.variables,
                        sha256=v.sha256,
                        change_note=v.change_note,
                        created_by=v.created_by,
                        created_at=v.created_at,
                        base_version=v.base_version,
                        source="restore",
                        version=v.version,
                    )
                )
                if v.eval and self.store.get_eval_result(str(v.eval["id"])) is None:
                    base_sha = shas.get(v.eval.get("baseline_version") or 0)
                    tx.insert_eval_result(_mirror.eval_from_summary(v, base_sha), [])
            for a in activations:
                current = tx.prompt()
                if current is None or current.active_version != a.get("from_version"):
                    raise MirrorError(
                        f"{p.name}: activation {a.get('id')} starts from version"
                        f" {a.get('from_version')}, but the pointer is at"
                        f" {current.active_version if current else None}"
                    )
                tx.move_pointer(
                    NewActivation(
                        to_version=int(a["to_version"]),
                        kind=a["kind"],
                        reason=str(a["reason"]),
                        actor=str(a["actor"]),
                        created_at=str(a["created_at"]),
                        eval_result_id=a.get("eval_result_id"),
                        id=str(a["id"]),
                    )
                )
            tx.append_audit(
                actor,
                "restore",
                {
                    "versions": [v.version for v in versions],
                    "activations": [str(a["id"]) for a in activations],
                },
                at=now,
            )
        self._cache.pop(p.name, None)

    def verify(self) -> list[str]:
        """PD-AUD-3: recompute every version's hash and the whole audit chain. Returns every
        problem found; empty means the store is intact."""
        problems = [
            f"{pv.ref}: the stored content does not match its sha256"
            for _, pv in self.store.all_version_rows()
            if content_sha256(pv.body, pv.variables) != pv.sha256
        ]
        prev = GENESIS
        for expected_seq, e in enumerate(self.store.audit_events(), 1):
            if e.seq != expected_seq:
                problems.append(f"audit event {e.id}: sequence {e.seq}, expected {expected_seq}")
            if e.prev_hash != prev:
                problems.append(f"audit event {e.seq}: prev_hash does not match event {e.seq - 1}")
            material = audit_material(e.seq, e.at, e.actor, e.action, e.prompt_name, e.detail)
            if audit_hash(e.prev_hash, material) != e.hash:
                problems.append(f"audit event {e.seq}: hash does not match its content")
            prev = e.hash
        return problems

    def eval_results(self, name: str, limit: int = 20) -> list[EvalResult]:
        """Stored gate runs for a prompt, newest first."""
        return list(self.store.eval_results(check_name(name), limit=limit))


__all__ = ["OVERRIDES", "Deck"]
