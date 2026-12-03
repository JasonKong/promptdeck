"""Export, import and the mirror (design 03, section 10; ADR 0008 adds `adopt`).

The mirror is a deterministic projection of the store into files:

    <dir>/<namespace>/<name>.md                    the active version, what reviewers diff
    <dir>/<namespace>/<name>/v0007.md              every version, never edited once written
    <dir>/<namespace>/<name>/activations.jsonl     every pointer move

A version file is YAML front matter between `---` lines, then the body as it is. A body that does
not end with a newline gets one, and the front matter says `final_newline: false`, so every file
ends with a newline and every body round-trips byte for byte.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from promptdeck._errors import MirrorError, RenderError, SchemaError
from promptdeck._guards import check_note
from promptdeck._hashing import canonical_json, content_sha256, normalize_body
from promptdeck._ids import format_time, new_id
from promptdeck._names import NAME, NAMESPACE, check_name
from promptdeck._template import compile_template, undeclared
from promptdeck._types import Activation, EvalResult
from promptdeck._variables import canonical_schema

FORMAT = 1
JSONL_FORMAT = "promptdeck-mirror/1"
EVAL_FIELDS = (
    "id",
    "suite",
    "rule",
    "decision",
    "score",
    "baseline_version",
    "baseline_score",
    "tolerance",
    "min_score",
    "cost_usd",
    "baseline_cost_usd",
    "metered_usd",
    "model_ids",
    "reasons",
    "warnings",
    "actor",
    "started_at",
    "finished_at",
)


@dataclass
class MirrorVersion:
    name: str
    version: int
    base_version: int | None
    sha256: str
    created_by: str
    created_at: str
    change_note: str
    variables: dict[str, Any]
    body: str
    eval: dict[str, Any] | None = None


@dataclass
class MirrorPrompt:
    name: str
    versions: list[MirrorVersion] = field(default_factory=list)
    activations: list[dict[str, Any]] = field(default_factory=list)

    @property
    def active_version(self) -> int | None:
        return int(self.activations[-1]["to_version"]) if self.activations else None


def _split(name: str) -> tuple[str, str]:
    ns, _, short = check_name(name).partition("/")
    return ns, short


def _sorted(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _sorted(value[k]) for k in sorted(value)}
    if isinstance(value, list | tuple):
        return [_sorted(v) for v in value]
    return value


def _plain(value: Any) -> Any:
    """YAML may load an unquoted time as a datetime; bring it back to section 2.2's text form."""
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=UTC)
        return format_time(moment)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


# ----------------------------------------------------------------------------- one version file


def version_text(v: MirrorVersion) -> str:
    meta: dict[str, Any] = {
        "promptdeck": FORMAT,
        "name": v.name,
        "version": v.version,
        "base_version": v.base_version,
        "sha256": v.sha256,
        "created_by": v.created_by,
        "created_at": v.created_at,
        "change_note": v.change_note,
        "variables": _sorted(v.variables),
    }
    if v.eval is not None:
        meta["eval"] = _sorted(v.eval)
    body = v.body
    if not body.endswith("\n"):
        meta["final_newline"] = False
        body += "\n"
    dumped = yaml.safe_dump(
        meta, sort_keys=False, allow_unicode=True, width=1_000_000, default_flow_style=False
    )
    if "\n---\n" in dumped or yaml.safe_load(dumped) != meta:
        dumped = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, default_style='"')
    return "---\n" + dumped + "---\n" + body


def parse_version_text(text: str, where: str) -> MirrorVersion:
    if not text.startswith("---\n"):
        raise MirrorError(f"{where}: no front matter")
    end = text.find("\n---\n", 3)
    if end < 0:
        raise MirrorError(f"{where}: the front matter is not closed")
    try:
        meta = _plain(yaml.safe_load(text[4 : end + 1]))
    except yaml.YAMLError as exc:
        raise MirrorError(f"{where}: invalid front matter: {exc}") from None
    if not isinstance(meta, dict) or meta.get("promptdeck") != FORMAT:
        raise MirrorError(f"{where}: not a promptdeck {FORMAT} file")
    body = text[end + 5 :]
    if meta.get("final_newline") is False:
        if not body.endswith("\n"):
            raise MirrorError(f"{where}: final_newline is false but the file has no newline")
        body = body[:-1]
    try:
        return MirrorVersion(
            name=str(meta["name"]),
            version=int(meta["version"]),
            base_version=None if meta.get("base_version") is None else int(meta["base_version"]),
            sha256=str(meta["sha256"]),
            created_by=str(meta["created_by"]),
            created_at=str(meta["created_at"]),
            change_note=str(meta["change_note"]),
            variables=dict(meta.get("variables") or {}),
            body=body,
            eval=dict(meta["eval"]) if meta.get("eval") else None,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise MirrorError(f"{where}: missing or invalid field {exc}") from None


# ----------------------------------------------------------------------------- store -> files


def eval_summary(r: EvalResult) -> dict[str, Any]:
    return {
        "id": r.id,
        "suite": f"{r.suite_id}@{r.suite_version}",
        "rule": r.rule,
        "decision": r.decision,
        "score": r.score,
        "baseline_version": r.baseline_version,
        "baseline_score": r.baseline_score,
        "tolerance": r.tolerance,
        "min_score": r.min_score,
        "cost_usd": f"{r.cost_usd:.6f}",
        "baseline_cost_usd": f"{r.baseline_cost_usd:.6f}",
        "metered_usd": f"{r.metered_usd:.6f}",
        "model_ids": list(r.model_ids),
        "reasons": list(r.reasons),
        "warnings": list(r.warnings),
        "actor": r.actor,
        "started_at": r.started_at,
        "finished_at": r.finished_at,
    }


def activation_json(a: Activation) -> dict[str, Any]:
    return {
        "id": a.id,
        "from_version": a.from_version,
        "to_version": a.to_version,
        "kind": a.kind,
        "reason": a.reason,
        "actor": a.actor,
        "eval_result_id": a.eval_result_id,
        "created_at": a.created_at,
    }


def from_store(store: Any) -> list[MirrorPrompt]:
    """Every prompt, archived ones included, in name order."""
    out: list[MirrorPrompt] = []
    for record in store.list_prompts(include_archived=True):
        name = record.name
        acts = store.activations(name)
        evals = {r.id: r for r in store.eval_results(name, limit=1_000_000) if not r.dry_run}
        gated_by = {a.to_version: a.eval_result_id for a in acts if a.eval_result_id}
        latest: dict[int, EvalResult] = {}
        for r in sorted(evals.values(), key=lambda r: (r.finished_at, r.id)):
            if r.candidate_version is not None:
                latest[r.candidate_version] = r
        prompt = MirrorPrompt(name, activations=[activation_json(a) for a in acts])
        for pv in reversed(store.list_versions(name, limit=1_000_000)):
            chosen = evals.get(gated_by.get(pv.version, "")) or latest.get(pv.version)
            prompt.versions.append(
                MirrorVersion(
                    name=name,
                    version=pv.version,
                    base_version=pv.base_version,
                    sha256=pv.sha256,
                    created_by=pv.created_by,
                    created_at=pv.created_at,
                    change_note=pv.change_note,
                    variables=dict(pv.variables),
                    body=pv.body,
                    eval=eval_summary(chosen) if chosen else None,
                )
            )
        out.append(prompt)
    return out


def prompt_files(prompt: MirrorPrompt) -> dict[str, str]:
    ns, short = _split(prompt.name)
    files = {f"{ns}/{short}/v{v.version:04d}.md": version_text(v) for v in prompt.versions}
    if prompt.activations:
        files[f"{ns}/{short}/activations.jsonl"] = "".join(
            canonical_json(a) + "\n" for a in prompt.activations
        )
        active = prompt.active_version
        files[f"{ns}/{short}.md"] = files[f"{ns}/{short}/v{active:04d}.md"]
    return files


def snapshot(prompts: Sequence[MirrorPrompt]) -> dict[str, str]:
    files: dict[str, str] = {}
    for p in prompts:
        files.update(prompt_files(p))
    return dict(sorted(files.items()))


def to_jsonl(prompts: Sequence[MirrorPrompt]) -> str:
    """PD-EXP-6: the same data, one object per line."""
    lines = [canonical_json({"type": "header", "format": JSONL_FORMAT})]
    for p in prompts:
        for v in p.versions:
            lines.append(canonical_json({"type": "version", **v.__dict__}))
        for a in p.activations:
            lines.append(canonical_json({"type": "activation", "name": p.name, **a}))
    return "\n".join(lines) + "\n"


def _mirror_files(directory: Path) -> set[str]:
    """Files under `directory` that belong to the mirror layout; anything else is left alone."""
    found: set[str] = set()
    if not directory.is_dir():
        return found
    for ns_dir in directory.iterdir():
        if not (ns_dir.is_dir() and NAMESPACE.match(ns_dir.name)):
            continue
        for item in ns_dir.iterdir():
            if item.is_file() and item.suffix == ".md" and NAME.match(item.stem):
                found.add(f"{ns_dir.name}/{item.name}")
            elif item.is_dir() and NAME.match(item.name):
                for f in item.iterdir():
                    if f.is_file() and (f.name == "activations.jsonl" or f.suffix == ".md"):
                        found.add(f"{ns_dir.name}/{item.name}/{f.name}")
    return found


def write_dir(files: Mapping[str, str], directory: Path) -> list[str]:
    """Write the snapshot and remove mirror files it no longer contains."""
    directory.mkdir(parents=True, exist_ok=True)
    for stale in sorted(_mirror_files(directory) - set(files)):
        (directory / stale).unlink()
    written = []
    for rel, text in files.items():
        path = directory / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_bytes() != text.encode("utf-8"):
            path.write_bytes(text.encode("utf-8"))
            written.append(rel)
    return written


def check_dir(files: Mapping[str, str], directory: Path) -> list[str]:
    """PD-EXP-2: every difference between the store's projection and `directory`."""
    present = _mirror_files(directory)
    problems = [f"missing: {rel}" for rel in files if rel not in present]
    problems += [f"not in the store: {rel}" for rel in sorted(present - set(files))]
    for rel, text in files.items():
        if rel in present and (directory / rel).read_bytes() != text.encode("utf-8"):
            problems.append(f"differs: {rel}")
    return problems


# ----------------------------------------------------------------------------- files -> prompts


def _check_prompt(p: MirrorPrompt, where: str) -> None:
    numbers = [v.version for v in p.versions]
    if numbers != list(range(1, len(numbers) + 1)):
        raise MirrorError(f"{where}: versions must be 1 to {len(numbers)} without gaps: {numbers}")
    for v in p.versions:
        if v.name != p.name:
            raise MirrorError(f"{where}: v{v.version} names {v.name}")
        try:
            schema = canonical_schema(v.variables)
        except SchemaError as exc:
            raise MirrorError(f"{where}: v{v.version}: {exc}") from None
        if content_sha256(v.body, schema) != v.sha256:
            raise MirrorError(
                f"{where}: v{v.version}: the content does not match its sha256 (PD-EXP-5)"
            )
        v.variables = schema
    for a in p.activations:
        if not 1 <= int(a.get("to_version", 0)) <= len(numbers):
            raise MirrorError(f"{where}: activation {a.get('id')} points to a missing version")


def read_dir(directory: Path) -> list[MirrorPrompt]:
    if not directory.is_dir():
        raise MirrorError(f"{directory} is not a directory")
    prompts: list[MirrorPrompt] = []
    for ns_dir in sorted(p for p in directory.iterdir() if p.is_dir()):
        if not NAMESPACE.match(ns_dir.name):
            continue
        for item in sorted(p for p in ns_dir.iterdir() if p.is_dir() and NAME.match(p.name)):
            name = f"{ns_dir.name}/{item.name}"
            prompt = MirrorPrompt(name)
            for f in sorted(item.glob("v*.md")):
                v = parse_version_text(f.read_text("utf-8"), str(f))
                if f.name != f"v{v.version:04d}.md":
                    raise MirrorError(f"{f}: holds version {v.version}")
                prompt.versions.append(v)
            acts = item / "activations.jsonl"
            if acts.exists():
                for n, line in enumerate(acts.read_text("utf-8").splitlines(), 1):
                    try:
                        prompt.activations.append(json.loads(line))
                    except json.JSONDecodeError:
                        raise MirrorError(f"{acts}:{n}: not JSON") from None
            _check_prompt(prompt, str(item))
            copy = ns_dir / f"{item.name}.md"
            if prompt.active_version is not None:
                expected = version_text(prompt.versions[prompt.active_version - 1])
                if not copy.exists() or copy.read_text("utf-8") != expected:
                    raise MirrorError(f"{copy}: not a copy of the active version")
            prompts.append(prompt)
    return prompts


def read_jsonl(path: Path) -> list[MirrorPrompt]:
    prompts: dict[str, MirrorPrompt] = {}
    for n, line in enumerate(path.read_text("utf-8").splitlines(), 1):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            raise MirrorError(f"{path}:{n}: not JSON") from None
        kind = row.pop("type", None)
        if kind == "header":
            if row.get("format") != JSONL_FORMAT:
                raise MirrorError(f"{path}: unknown format {row.get('format')!r}")
        elif kind == "version":
            v = MirrorVersion(**row)
            prompts.setdefault(v.name, MirrorPrompt(v.name)).versions.append(v)
        elif kind == "activation":
            name = row.pop("name")
            prompts.setdefault(name, MirrorPrompt(name)).activations.append(row)
        else:
            raise MirrorError(f"{path}:{n}: unknown row type {kind!r}")
    for p in prompts.values():
        p.versions.sort(key=lambda v: v.version)
        _check_prompt(p, str(path))
    return [prompts[k] for k in sorted(prompts)]


def read_path(path: Path) -> list[MirrorPrompt]:
    return read_jsonl(path) if path.is_file() else read_dir(path)


def eval_from_summary(v: MirrorVersion, baseline_sha: str | None) -> EvalResult:
    """Rebuild a stored gate result from a version's `eval` summary (`imported = true`)."""
    e = v.eval or {}
    suite_id, _, suite_version = str(e["suite"]).rpartition("@")
    return EvalResult(
        id=str(e["id"]),
        name=v.name,
        candidate_version=v.version,
        candidate_sha256=v.sha256,
        baseline_version=e.get("baseline_version"),
        baseline_sha256=baseline_sha,
        baseline_reused_from=None,
        suite_id=suite_id,
        suite_version=suite_version,
        rule=e.get("rule", "tolerance"),
        score=e.get("score"),
        baseline_score=e.get("baseline_score"),
        tolerance=float(e.get("tolerance", 0.0)),
        min_score=float(e.get("min_score", 0.0)),
        decision=e["decision"],
        reasons=tuple(e.get("reasons", ())),
        warnings=tuple(e.get("warnings", ())),
        cost_usd=Decimal(str(e.get("cost_usd", "0"))),
        baseline_cost_usd=Decimal(str(e.get("baseline_cost_usd", "0"))),
        metered_usd=Decimal(str(e.get("metered_usd", "0"))),
        model_ids=tuple(e.get("model_ids", ())),
        dry_run=False,
        imported=True,
        actor=str(e.get("actor", v.created_by)),
        started_at=str(e.get("started_at", v.created_at)),
        finished_at=str(e.get("finished_at", v.created_at)),
    )


# ----------------------------------------------------------------------------- adopt


def adopt(
    directory: Path,
    name: str,
    text: str,
    *,
    note: str,
    created_by: str,
    now: str,
    variables: Mapping[str, Any] | None = None,
) -> MirrorVersion:
    """Write the next version of a text that predates the store into a mirror, with a `restore`
    activation (ADR 0008). `import --restore` then loads it; nothing here touches a store."""
    check_name(name)
    problem = check_note(note)
    if problem:
        raise MirrorError(problem)
    body = normalize_body(text)
    try:
        schema = canonical_schema(variables)
        missing = undeclared(compile_template(body), schema)
    except (SchemaError, RenderError) as exc:
        raise MirrorError(str(exc)) from None
    if missing:
        raise MirrorError(f"placeholders not declared in the variables schema: {missing}")
    existing = [p for p in read_dir(directory) if p.name == name] if directory.exists() else []
    prompt = existing[0] if existing else MirrorPrompt(name)
    sha = content_sha256(body, schema)
    for v in prompt.versions:
        if v.sha256 == sha:
            raise MirrorError(f"{name}: this text is already version {v.version}")
    version = MirrorVersion(
        name=name,
        version=len(prompt.versions) + 1,
        base_version=prompt.active_version,
        sha256=sha,
        created_by=created_by,
        created_at=now,
        change_note=note.strip(),
        variables=schema,
        body=body,
    )
    prompt.versions.append(version)
    prompt.activations.append(
        {
            "id": new_id("pac"),
            "from_version": version.base_version,
            "to_version": version.version,
            "kind": "restore",
            "reason": f"adopted: {note.strip()}",
            "actor": created_by,
            "eval_result_id": None,
            "created_at": now,
        }
    )
    files = prompt_files(prompt)
    for rel, content in files.items():
        path = directory / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
    return version
