"""The two stores (design 03, sections 7.2 to 7.5), sharing their SQL.

Queries are written once with `?` placeholders. SQLite runs them as they are; Postgres sees `%s`.
Values cross the boundary in one shape: JSON as canonical text (both stores keep the hashed JSON as
text, so the bytes a hash covers never change), times as ISO 8601 strings with a `Z`, money as
`Decimal`, flags as `bool`.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from promptdeck._errors import IntegrityError, StoreUnavailable
from promptdeck._hashing import canonical_json
from promptdeck._ids import format_time, new_id, utc_now
from promptdeck._names import check_name
from promptdeck._store import AuditEvent, NewActivation, NewVersion, UsageRecord, UsageRow
from promptdeck._types import (
    Activation,
    CaseResult,
    EvalResult,
    OutcomeSummary,
    PromptRecord,
    PromptVersion,
    ShadowConfig,
    ShadowObservation,
    summary_from_json,
    summary_to_json,
)

GENESIS = "0" * 64
MAX_DETAIL = 16 * 1024
SCHEMA_PARAM = "promptdeck_schema"


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, (str, bytes)) else value


def _time(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return format_time(value)
    return str(value)


def _dec(value: Any) -> Decimal:
    return Decimal(str(value))


def audit_hash(prev_hash: str, event: Mapping[str, Any]) -> str:
    """PD-AUD-2: `sha256(prev_hash ‖ canonical_json(event))`."""
    return hashlib.sha256((prev_hash + canonical_json(dict(event))).encode("utf-8")).hexdigest()


def audit_material(
    seq: int, at: str, actor: str, action: str, prompt: str | None, detail: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "seq": seq,
        "at": at,
        "actor": actor,
        "action": action,
        "prompt": prompt,
        "detail": dict(detail),
    }


def _split(name: str) -> tuple[str, str]:
    namespace, _, short = check_name(name).partition("/")
    return namespace, short


class SqlStore:
    """Everything both stores share. Subclasses provide connections, locks and the dialect."""

    dialect = "sql"

    # --------------------------------------------------------------- dialect hooks

    def _q(self, sql: str) -> str:
        return sql

    @contextmanager
    def _read(self) -> Iterator[Any]:  # pragma: no cover - abstract
        raise NotImplementedError
        yield

    @contextmanager
    def _write(self, name: str | None) -> Iterator[Any]:  # pragma: no cover - abstract
        raise NotImplementedError
        yield

    def _lock_audit(self, conn: Any) -> None:
        """Serialise audit appends (SQLite already serialises every write)."""

    def migrate(self) -> list[str]:  # pragma: no cover - abstract
        raise NotImplementedError

    def close(self) -> None:
        pass

    # --------------------------------------------------------------- plumbing

    def _all(self, conn: Any, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        cur = conn.execute(self._q(sql), tuple(params))
        return [dict(r) for r in cur.fetchall()]

    def _one(self, conn: Any, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        rows = self._all(conn, sql, params)
        return rows[0] if rows else None

    def _run(self, conn: Any, sql: str, params: Sequence[Any] = ()) -> None:
        conn.execute(self._q(sql), tuple(params))

    # --------------------------------------------------------------- row mapping

    @staticmethod
    def _prompt(row: Mapping[str, Any]) -> PromptRecord:
        shadow = None
        if row["shadow_version"] is not None:
            shadow = ShadowConfig(
                candidate_version=int(row["shadow_version"]),
                sample_rate=float(row["shadow_sample_rate"]),
                until=_time(row["shadow_until"]) or "",
                max_per_day=int(row["shadow_max_per_day"]),
            )
        return PromptRecord(
            id=row["id"],
            name=f"{row['namespace']}/{row['name']}",
            description=row["description"],
            active_version=row["active_version"],
            archived=bool(row["archived"]),
            archived_at=_time(row["archived_at"]),
            archived_by=row["archived_by"],
            archive_reason=row["archive_reason"],
            shadow=shadow,
            created_at=_time(row["created_at"]) or "",
            updated_at=_time(row["updated_at"]) or "",
        )

    @staticmethod
    def _version(row: Mapping[str, Any], name: str) -> PromptVersion:
        return PromptVersion(
            name=name,
            version=int(row["version"]),
            body=row["body"],
            variables=_json(row["variables"]),
            sha256=row["sha256"],
            base_version=row["base_version"],
            created_by=row["created_by"],
            change_note=row["change_note"],
            created_at=_time(row["created_at"]) or "",
            source=row["source"],
        )

    @staticmethod
    def _activation(row: Mapping[str, Any], name: str) -> Activation:
        return Activation(
            id=row["id"],
            name=name,
            from_version=row["from_version"],
            to_version=int(row["to_version"]),
            kind=row["kind"],
            reason=row["reason"],
            actor=row["actor"],
            eval_result_id=row["eval_result_id"],
            created_at=_time(row["created_at"]) or "",
        )

    @staticmethod
    def _eval(row: Mapping[str, Any]) -> EvalResult:
        return EvalResult(
            id=row["id"],
            name=row["prompt_name"],
            candidate_version=row["candidate_version"],
            candidate_sha256=row["candidate_sha256"],
            baseline_version=row["baseline_version"],
            baseline_sha256=row["baseline_sha256"],
            baseline_reused_from=row["baseline_reused_from"],
            suite_id=row["suite_id"],
            suite_version=row["suite_version"],
            rule=row["rule"],
            score=row["score"],
            baseline_score=row["baseline_score"],
            tolerance=float(row["tolerance"]),
            min_score=float(row["min_score"]),
            decision=row["decision"],
            reasons=tuple(_json(row["reasons"])),
            warnings=tuple(_json(row["warnings"])),
            cost_usd=_dec(row["cost_usd"]),
            baseline_cost_usd=_dec(row["baseline_cost_usd"]),
            metered_usd=_dec(row["metered_usd"]),
            model_ids=tuple(_json(row["model_ids"])),
            dry_run=bool(row["dry_run"]),
            imported=bool(row["imported"]),
            actor=row["actor"],
            started_at=_time(row["started_at"]) or "",
            finished_at=_time(row["finished_at"]) or "",
            summary=_json(row["summary"]),
        )

    @staticmethod
    def _audit(row: Mapping[str, Any]) -> AuditEvent:
        return AuditEvent(
            id=row["id"],
            seq=int(row["seq"]),
            at=_time(row["at"]) or "",
            actor=row["actor"],
            action=row["action"],
            prompt_name=row["prompt_name"],
            detail=_json(row["detail"]),
            prev_hash=row["prev_hash"],
            hash=row["hash"],
        )

    # --------------------------------------------------------------- reads

    _PROMPT = "SELECT * FROM prompts WHERE namespace = ? AND name = ?"
    _VERSION = (
        "SELECT v.* FROM prompt_versions v JOIN prompts p ON p.id = v.prompt_id"
        " WHERE p.namespace = ? AND p.name = ?"
    )

    def get_prompt(self, name: str) -> PromptRecord | None:
        with self._read() as conn:
            row = self._one(conn, self._PROMPT, _split(name))
        return self._prompt(row) if row else None

    def list_prompts(
        self, namespace: str | None = None, include_archived: bool = False
    ) -> list[PromptRecord]:
        sql, params = "SELECT * FROM prompts WHERE 1 = 1", list[Any]()
        if namespace is not None:
            sql += " AND namespace = ?"
            params.append(namespace)
        if not include_archived:
            sql += " AND archived = ?"
            params.append(False)
        with self._read() as conn:
            rows = self._all(conn, sql + " ORDER BY namespace, name", params)
        return [self._prompt(r) for r in rows]

    def get_version(self, name: str, version: int) -> PromptVersion | None:
        with self._read() as conn:
            row = self._one(conn, self._VERSION + " AND v.version = ?", (*_split(name), version))
        return self._version(row, name) if row else None

    def get_version_by_sha(self, name: str, sha256: str) -> PromptVersion | None:
        with self._read() as conn:
            row = self._one(conn, self._VERSION + " AND v.sha256 = ?", (*_split(name), sha256))
        return self._version(row, name) if row else None

    def list_versions(
        self, name: str, limit: int = 50, before: int | None = None
    ) -> list[PromptVersion]:
        sql, params = self._VERSION, list[Any](_split(name))
        if before is not None:
            sql += " AND v.version < ?"
            params.append(before)
        with self._read() as conn:
            rows = self._all(conn, sql + " ORDER BY v.version DESC LIMIT ?", [*params, limit])
        return [self._version(r, name) for r in rows]

    def version_ids(self, name: str) -> dict[int, str]:
        """Row ids by version number. Ids are monotonic ULIDs, so they order rows written in the
        same millisecond (history uses this)."""
        with self._read() as conn:
            rows = self._all(
                conn,
                "SELECT v.version, v.id FROM prompt_versions v JOIN prompts p ON p.id = v.prompt_id"
                " WHERE p.namespace = ? AND p.name = ?",
                _split(name),
            )
        return {int(r["version"]): r["id"] for r in rows}

    def activations(self, name: str) -> list[Activation]:
        with self._read() as conn:
            rows = self._all(
                conn,
                "SELECT a.* FROM activations a JOIN prompts p ON p.id = a.prompt_id"
                " WHERE p.namespace = ? AND p.name = ? ORDER BY a.created_at, a.id",
                _split(name),
            )
        return [self._activation(r, name) for r in rows]

    def eval_results(
        self,
        name: str,
        *,
        candidate_sha256: str | None = None,
        candidate_version: int | None = None,
        suite_id: str | None = None,
        limit: int = 100,
    ) -> list[EvalResult]:
        sql, params = (
            "SELECT * FROM eval_results WHERE prompt_name = ?",
            list[Any]([check_name(name)]),
        )
        for column, value in (
            ("candidate_sha256", candidate_sha256),
            ("candidate_version", candidate_version),
            ("suite_id", suite_id),
        ):
            if value is not None:
                sql += f" AND {column} = ?"
                params.append(value)
        with self._read() as conn:
            rows = self._all(
                conn, sql + " ORDER BY finished_at DESC, id DESC LIMIT ?", [*params, limit]
            )
        return [self._eval(r) for r in rows]

    def get_eval_result(self, eval_result_id: str) -> EvalResult | None:
        with self._read() as conn:
            row = self._one(conn, "SELECT * FROM eval_results WHERE id = ?", (eval_result_id,))
        return self._eval(row) if row else None

    def eval_cases(self, eval_result_id: str) -> list[tuple[str, CaseResult]]:
        with self._read() as conn:
            rows = self._all(
                conn,
                "SELECT * FROM eval_case_results WHERE eval_result_id = ?"
                " ORDER BY side, case_id, trial",
                (eval_result_id,),
            )
        return [
            (
                r["side"],
                CaseResult(
                    case_id=r["case_id"],
                    passed=bool(r["passed"]),
                    score=float(r["score"]),
                    critical=bool(r["critical"]),
                    cost_usd=_dec(r["cost_usd"]),
                    error=r["error"],
                    trial=int(r["trial"]),
                    detail=r["detail"],
                ),
            )
            for r in rows
        ]

    def usage(self, name: str, since: str) -> list[UsageRecord]:
        with self._read() as conn:
            rows = self._all(
                conn,
                "SELECT u.* FROM variable_usage u JOIN prompts p ON p.id = u.prompt_id"
                " WHERE p.namespace = ? AND p.name = ? AND u.last_seen_at >= ?"
                " ORDER BY u.consumer, u.variable_names",
                (*_split(name), since),
            )
        return [
            UsageRecord(
                consumer=r["consumer"],
                variable_names=tuple(_json(r["variable_names"])),
                last_version=int(r["last_version"]),
                first_seen_at=_time(r["first_seen_at"]) or "",
                last_seen_at=_time(r["last_seen_at"]) or "",
                renders=int(r["renders"]),
            )
            for r in rows
        ]

    def record_usage(self, rows: Sequence[UsageRow]) -> None:
        with self._read() as conn:
            for row in rows:
                prompt = self._one(
                    conn,
                    "SELECT id FROM prompts WHERE namespace = ? AND name = ?",
                    _split(row.name),
                )
                if prompt is None:
                    continue
                self._run(
                    conn,
                    "INSERT INTO variable_usage (prompt_id, consumer, variable_names, last_version,"
                    " first_seen_at, last_seen_at, renders) VALUES (?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT (prompt_id, consumer, variable_names) DO UPDATE SET"
                    " last_version = excluded.last_version, last_seen_at = excluded.last_seen_at,"
                    " renders = variable_usage.renders + excluded.renders",
                    (
                        prompt["id"],
                        row.consumer,
                        canonical_json(sorted(row.variable_names)),
                        row.version,
                        row.at,
                        row.at,
                        row.renders,
                    ),
                )

    def record_shadow(self, observation: ShadowObservation) -> None:
        with self._read() as conn:
            prompt = self._one(
                conn,
                "SELECT id FROM prompts WHERE namespace = ? AND name = ?",
                _split(observation.name),
            )
            if prompt is None:
                raise StoreUnavailable(f"{observation.name}: no such prompt")
            self._run(
                conn,
                "INSERT INTO shadow_observations (id, prompt_id, active_version, candidate_version,"
                " subject_ref, verdict, active_summary, candidate_summary, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new_id("psh"),
                    prompt["id"],
                    observation.active_version,
                    observation.candidate_version,
                    observation.subject_ref,
                    observation.verdict,
                    canonical_json(summary_to_json(observation.active_summary)),
                    canonical_json(summary_to_json(observation.candidate_summary)),
                    observation.created_at or utc_now(),
                ),
            )

    def shadow_observations(self, name: str, candidate_version: int) -> list[ShadowObservation]:
        with self._read() as conn:
            rows = self._all(
                conn,
                "SELECT s.* FROM shadow_observations s JOIN prompts p ON p.id = s.prompt_id"
                " WHERE p.namespace = ? AND p.name = ? AND s.candidate_version = ?"
                " ORDER BY s.created_at, s.id",
                (*_split(name), candidate_version),
            )
        out = []
        for r in rows:
            active: OutcomeSummary = summary_from_json(_json(r["active_summary"]))
            out.append(
                ShadowObservation(
                    name=name,
                    active_version=int(r["active_version"]),
                    candidate_version=int(r["candidate_version"]),
                    subject_ref=r["subject_ref"],
                    verdict=r["verdict"],
                    active_summary=active,
                    candidate_summary=summary_from_json(_json(r["candidate_summary"])),
                    created_at=_time(r["created_at"]),
                )
            )
        return out

    def shadow_count_since(self, name: str, candidate_version: int, since: str) -> int:
        with self._read() as conn:
            row = self._one(
                conn,
                "SELECT count(*) AS n FROM shadow_observations s"
                " JOIN prompts p ON p.id = s.prompt_id"
                " WHERE p.namespace = ? AND p.name = ? AND s.candidate_version = ?"
                " AND s.created_at >= ?",
                (*_split(name), candidate_version, since),
            )
        return int(row["n"]) if row else 0

    def audit_events(self) -> list[AuditEvent]:
        with self._read() as conn:
            rows = self._all(conn, "SELECT * FROM audit_events ORDER BY seq")
        return [self._audit(r) for r in rows]

    def all_version_rows(self) -> list[tuple[str, PromptVersion]]:
        """Every version of every prompt, for `verify` (PD-AUD-3)."""
        with self._read() as conn:
            rows = self._all(
                conn,
                "SELECT v.*, p.namespace AS ns, p.name AS short FROM prompt_versions v"
                " JOIN prompts p ON p.id = v.prompt_id ORDER BY p.namespace, p.name, v.version",
            )
        return [
            (f"{r['ns']}/{r['short']}", self._version(r, f"{r['ns']}/{r['short']}")) for r in rows
        ]

    # --------------------------------------------------------------- writes

    @contextmanager
    def transaction(self, name: str | None) -> Iterator[StoreTx]:
        """A write transaction holding the prompt lock (section 7.5). `None` locks no prompt."""
        if name is not None:
            check_name(name)
        with self._write(name) as conn:
            yield StoreTx(self, conn, name)


class StoreTx:
    """Writes inside one transaction, under the prompt's lock. Holds no policy."""

    def __init__(self, store: SqlStore, conn: Any, name: str | None) -> None:
        self.store, self.conn, self.name = store, conn, name

    def _need(self) -> str:
        if self.name is None:
            raise RuntimeError("this transaction holds no prompt lock")
        return self.name

    def prompt(self) -> PromptRecord | None:
        row = self.store._one(self.conn, SqlStore._PROMPT, _split(self._need()))
        return SqlStore._prompt(row) if row else None

    def _prompt_id(self) -> str:
        record = self.prompt()
        if record is None:
            raise StoreUnavailable(f"{self.name}: no such prompt")
        return record.id

    def create_prompt(
        self, description: str, at: str, prompt_id: str | None = None
    ) -> PromptRecord:
        namespace, short = _split(self._need())
        self.store._run(
            self.conn,
            "INSERT INTO prompts (id, namespace, name, description, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (prompt_id or new_id("pmt"), namespace, short, description, at, at),
        )
        record = self.prompt()
        if record is None:  # pragma: no cover - the row was just written
            raise StoreUnavailable(f"{self.name}: the new prompt cannot be read back")
        return record

    def max_version(self) -> int:
        row = self.store._one(
            self.conn,
            "SELECT max(version) AS v FROM prompt_versions WHERE prompt_id = ?",
            (self._prompt_id(),),
        )
        return int(row["v"]) if row and row["v"] is not None else 0

    def insert_version(self, new: NewVersion, version_id: str | None = None) -> PromptVersion:
        """Write a version under the lock (PD-MOD-2): dense numbers, never reused."""
        prompt_id = self._prompt_id()
        number = self.max_version() + 1
        if new.version is not None and new.version != number:
            raise IntegrityError(
                f"{self.name}: version {new.version} would leave a gap or reuse a number"
                f" (next is {number})"
            )
        self.store._run(
            self.conn,
            "INSERT INTO prompt_versions (id, prompt_id, version, body, variables, sha256,"
            " change_note, created_by, created_at, base_version, source)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                version_id or new_id("pmv"),
                prompt_id,
                number,
                new.body,
                canonical_json(dict(new.variables)),
                new.sha256,
                new.change_note,
                new.created_by,
                new.created_at,
                new.base_version,
                new.source,
            ),
        )
        row = self.store._one(
            self.conn,
            "SELECT * FROM prompt_versions WHERE prompt_id = ? AND version = ?",
            (prompt_id, number),
        )
        if row is None:  # pragma: no cover - the row was just written
            raise StoreUnavailable(f"{self.name}: version {number} cannot be read back")
        return SqlStore._version(row, self._need())

    def move_pointer(self, activation: NewActivation) -> Activation:
        """Move `active_version` and write its activation row together (PD-MOD-4)."""
        record = self.prompt()
        if record is None:
            raise StoreUnavailable(f"{self.name}: no such prompt")
        activation_id = activation.id or new_id("pac")
        self.store._run(
            self.conn,
            "UPDATE prompts SET active_version = ?, updated_at = ? WHERE id = ?",
            (activation.to_version, activation.created_at, record.id),
        )
        self.store._run(
            self.conn,
            "INSERT INTO activations (id, prompt_id, from_version, to_version, kind, reason,"
            " actor, eval_result_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                activation_id,
                record.id,
                record.active_version,
                activation.to_version,
                activation.kind,
                activation.reason,
                activation.actor,
                activation.eval_result_id,
                activation.created_at,
            ),
        )
        return Activation(
            id=activation_id,
            name=record.name,
            from_version=record.active_version,
            to_version=activation.to_version,
            kind=activation.kind,
            reason=activation.reason,
            actor=activation.actor,
            eval_result_id=activation.eval_result_id,
            created_at=activation.created_at,
        )

    def set_shadow(self, config: ShadowConfig | None, at: str) -> None:
        self.store._run(
            self.conn,
            "UPDATE prompts SET shadow_version = ?, shadow_sample_rate = ?, shadow_until = ?,"
            " shadow_max_per_day = ?, updated_at = ? WHERE id = ?",
            (
                config.candidate_version if config else None,
                config.sample_rate if config else None,
                config.until if config else None,
                config.max_per_day if config else None,
                at,
                self._prompt_id(),
            ),
        )

    def set_archived(self, archived: bool, actor: str, reason: str, at: str) -> None:
        self.store._run(
            self.conn,
            "UPDATE prompts SET archived = ?, archived_at = ?, archived_by = ?, archive_reason = ?,"
            " updated_at = ? WHERE id = ?",
            (
                archived,
                at if archived else None,
                actor if archived else None,
                reason if archived else None,
                at,
                self._prompt_id(),
            ),
        )

    def insert_eval_result(
        self, result: EvalResult, cases: Sequence[tuple[str, CaseResult]]
    ) -> EvalResult:
        prompt = self.store._one(
            self.conn,
            "SELECT id FROM prompts WHERE namespace = ? AND name = ?",
            _split(result.name),
        )
        self.store._run(
            self.conn,
            "INSERT INTO eval_results (id, prompt_id, prompt_name, candidate_version,"
            " candidate_sha256, baseline_version, baseline_sha256, baseline_reused_from, suite_id,"
            " suite_version, rule, score, baseline_score, tolerance, min_score, decision, reasons,"
            " warnings, cost_usd, baseline_cost_usd, metered_usd, model_ids, dry_run, imported,"
            " actor, started_at, finished_at, summary)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
            " ?, ?)",
            (
                result.id,
                prompt["id"] if prompt else None,
                result.name,
                result.candidate_version,
                result.candidate_sha256,
                result.baseline_version,
                result.baseline_sha256,
                result.baseline_reused_from,
                result.suite_id,
                result.suite_version,
                result.rule,
                result.score,
                result.baseline_score,
                result.tolerance,
                result.min_score,
                result.decision,
                canonical_json(list(result.reasons)),
                canonical_json(list(result.warnings)),
                str(result.cost_usd),
                str(result.baseline_cost_usd),
                str(result.metered_usd),
                canonical_json(list(result.model_ids)),
                result.dry_run,
                result.imported,
                result.actor,
                result.started_at,
                result.finished_at,
                canonical_json(dict(result.summary)),
            ),
        )
        for side, case in cases:
            detail = case.detail
            if detail is not None and len(detail.encode("utf-8")) > MAX_DETAIL:
                detail = (
                    detail.encode("utf-8")[: MAX_DETAIL - 16].decode("utf-8", "ignore")
                    + " [truncated]"
                )
            self.store._run(
                self.conn,
                "INSERT INTO eval_case_results (eval_result_id, side, case_id, trial, passed,"
                " score, critical, cost_usd, error, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    result.id,
                    side,
                    case.case_id,
                    case.trial,
                    case.passed,
                    case.score,
                    case.critical,
                    str(case.cost_usd),
                    case.error,
                    detail,
                ),
            )
        return result

    def append_audit(
        self,
        actor: str,
        action: str,
        detail: Mapping[str, Any],
        at: str | None = None,
        prompt_name: str | None = None,
    ) -> AuditEvent:
        """Append a hash-chained audit event (PD-AUD-1, PD-AUD-2)."""
        self.store._lock_audit(self.conn)
        last = self.store._one(
            self.conn, "SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1"
        )
        seq = int(last["seq"]) + 1 if last else 1
        prev = last["hash"] if last else GENESIS
        when = at or utc_now()
        prompt = prompt_name if prompt_name is not None else self.name
        body = dict(json.loads(canonical_json(dict(detail))))
        digest = audit_hash(prev, audit_material(seq, when, actor, action, prompt, body))
        event_id = new_id("pau")
        self.store._run(
            self.conn,
            "INSERT INTO audit_events (id, seq, at, actor, action, prompt_name, detail, prev_hash,"
            " hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (event_id, seq, when, actor, action, prompt, canonical_json(body), prev, digest),
        )
        return AuditEvent(event_id, seq, when, actor, action, prompt, body, prev, digest)


# ----------------------------------------------------------------------------- SQLite


class SqliteStore(SqlStore):
    """Standard library sqlite3: WAL, foreign keys on, busy_timeout 5000, BEGIN IMMEDIATE."""

    dialect = "sqlite"

    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        except sqlite3.Error as exc:
            raise StoreUnavailable(f"sqlite: {exc}") from exc
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    @contextmanager
    def _read(self) -> Iterator[Any]:
        conn = self._connect()
        try:
            yield conn
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                raise StoreUnavailable(
                    "the store is not migrated: run `promptdeck migrate`"
                ) from exc
            raise
        finally:
            conn.close()

    @contextmanager
    def _write(self, name: str | None) -> Iterator[Any]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                raise StoreUnavailable(
                    "the store is not migrated: run `promptdeck migrate`"
                ) from exc
            raise
        finally:
            conn.close()

    def migrate(self) -> list[str]:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return apply_migrations(self, conn)
        finally:
            conn.close()


# ----------------------------------------------------------------------------- Postgres


class PostgresStore(SqlStore):
    """psycopg 3 with a small pool, in schema `promptdeck` (or `promptdeck_schema=` in the DSN).
    The prompt lock is a transaction-scoped advisory lock on the name, which also covers a prompt
    that does not exist yet."""

    dialect = "postgres"

    def __init__(self, dsn: str) -> None:
        try:
            import psycopg  # noqa: F401
            from psycopg_pool import ConnectionPool
        except ImportError as exc:  # pragma: no cover - the extra is installed in patchwright
            raise StoreUnavailable(
                "Postgres needs the extra: pip install 'promptdeck[postgres]'"
            ) from exc
        parts = urlsplit(dsn)
        query = parse_qsl(parts.query)
        self.schema = dict(query).get(SCHEMA_PARAM, "promptdeck")
        if not self.schema.replace("_", "").isalnum():
            raise StoreUnavailable(f"invalid schema name {self.schema!r}")
        self.dsn = urlunsplit(
            parts._replace(query=urlencode([q for q in query if q[0] != SCHEMA_PARAM]))
        )
        from psycopg.rows import dict_row

        self.pool = ConnectionPool(
            self.dsn,
            min_size=0,
            max_size=4,
            kwargs={
                "autocommit": True,
                "row_factory": dict_row,
                "options": f"-c search_path={self.schema}",
            },
            open=True,
        )

    def _q(self, sql: str) -> str:
        return sql.replace("%", "%%").replace("?", "%s")

    @contextmanager
    def _conn(self) -> Iterator[Any]:
        import psycopg

        try:
            with self.pool.connection(timeout=10) as conn:
                yield conn
        except psycopg.errors.UndefinedTable as exc:
            raise StoreUnavailable("the store is not migrated: run `promptdeck migrate`") from exc
        except psycopg.OperationalError as exc:
            raise StoreUnavailable(f"postgres: {exc}") from exc

    @contextmanager
    def _read(self) -> Iterator[Any]:
        with self._conn() as conn:
            yield conn

    @contextmanager
    def _write(self, name: str | None) -> Iterator[Any]:
        with self._conn() as conn, conn.transaction():
            if name is not None:
                conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"promptdeck:{name}",)
                )
            yield conn

    def _lock_audit(self, conn: Any) -> None:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('promptdeck:audit', 0))")

    def migrate(self) -> list[str]:
        with self._conn() as conn:
            conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            return apply_migrations(self, conn)

    def close(self) -> None:
        self.pool.close()


# ----------------------------------------------------------------------------- migrations


def migration_files(dialect: str) -> list[tuple[str, bytes]]:
    root = resources.files("promptdeck._store") / "migrations" / dialect
    return sorted(
        (entry.name, entry.read_bytes()) for entry in root.iterdir() if entry.name.endswith(".sql")
    )


def apply_migrations(store: SqlStore, conn: Any) -> list[str]:
    """Forward-only migrations with recorded checksums; an edited applied file is refused."""
    q = store._q
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations"
        " (filename TEXT PRIMARY KEY, sha256 TEXT NOT NULL, applied_at TEXT NOT NULL)"
    )
    applied = {
        r["filename"]: r["sha256"]
        for r in (dict(x) for x in conn.execute("SELECT filename, sha256 FROM schema_migrations"))
    }
    files = migration_files(store.dialect)
    edited = [
        n for n, data in files if n in applied and applied[n] != hashlib.sha256(data).hexdigest()
    ]
    if edited:
        raise IntegrityError(f"applied migrations were edited: {edited}; add a new file instead")
    done: list[str] = []
    for filename, data in files:
        if filename in applied:
            continue
        script = data.decode("utf-8")
        if store.dialect == "sqlite":
            conn.executescript("BEGIN;\n" + script + "\nCOMMIT;")
            conn.execute(
                "INSERT INTO schema_migrations VALUES (?, ?, ?)",
                (filename, hashlib.sha256(data).hexdigest(), utc_now()),
            )
        else:
            with conn.transaction():
                conn.execute(script)
                conn.execute(
                    q("INSERT INTO schema_migrations VALUES (?, ?, ?)"),
                    (filename, hashlib.sha256(data).hexdigest(), utc_now()),
                )
        done.append(filename)
    return done


def check_migrated(store: SqlStore) -> None:
    """Raise StoreUnavailable unless every shipped migration is applied."""
    try:
        with store._read() as conn:
            rows = store._all(conn, "SELECT filename FROM schema_migrations")
    except StoreUnavailable:
        raise
    except Exception as exc:
        raise StoreUnavailable("the store is not migrated: run `promptdeck migrate`") from exc
    missing = {n for n, _ in migration_files(store.dialect)} - {r["filename"] for r in rows}
    if missing:
        raise StoreUnavailable(
            f"the store is missing migrations {sorted(missing)}: run `promptdeck migrate`"
        )
