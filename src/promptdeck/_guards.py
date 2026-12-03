"""Publish guards PD-PUB-1 to 10 (design 03, section 3).

`check` is pure: the deck reads the prompt's state from the store and passes it in. Every guard runs
and every violation is reported, in guard order, so an author fixes everything in one round.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from promptdeck._errors import InvalidReference, RenderError, SchemaError
from promptdeck._names import check_name
from promptdeck._store import UsageRecord
from promptdeck._template import compile_template, undeclared
from promptdeck._types import PromptRecord, PromptVersion, Violation
from promptdeck._variables import canonical_schema, required_names

MAX_BODY = 100_000
NOTE_MIN, NOTE_MAX = 10, 2_000
PLACEHOLDER_NOTES = frozenset({"wip", "update", "fix", "changes", "test", "tmp"})
OVERRIDES = ("allow_shrink", "allow_variable_removal", "allow_new_required")


def check_note(note: str, what: str = "change note") -> str | None:
    """PD-PUB-2: the reason a note is refused, or None. Also used for rollback reasons."""
    text = note.strip()
    if text.lower().rstrip(".!") in PLACEHOLDER_NOTES:
        return f"the {what} {text!r} is a placeholder: say what changed and why"
    if not NOTE_MIN <= len(text) <= NOTE_MAX:
        return f"the {what} must be {NOTE_MIN} to {NOTE_MAX} characters, not {len(text)}"
    return None


@dataclass
class GuardInput:
    name: str
    body: str  # already normalized
    variables: Mapping[str, Any] | None
    change_note: str
    base_version: int | None
    record: PromptRecord | None
    active: PromptVersion | None
    find_by_sha: Callable[[str], PromptVersion | None]
    usage: Sequence[UsageRecord]
    usage_window_days: int
    suite_registered: bool
    candidate: bool
    overrides: Mapping[str, bool] = field(default_factory=dict)


@dataclass
class GuardOutcome:
    violations: list[Violation] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    overrides_used: list[str] = field(default_factory=list)
    schema: dict[str, dict[str, Any]] = field(default_factory=dict)
    sha256: str | None = None

    @property
    def passed(self) -> bool:
        return not self.violations


def check(g: GuardInput, sha256_of: Callable[[str, Mapping[str, Any]], str]) -> GuardOutcome:
    out = GuardOutcome()
    add = out.violations.append

    def overridable(guard: str, code: str, message: str, flag: str) -> None:
        if g.overrides.get(flag):
            out.overrides_used.append(flag)
            out.warnings.append(f"{guard} overridden with {flag}: {message}")
        else:
            add(Violation(guard, code, message, override=flag))

    # Parse what later guards need; their failures are reported under PD-PUB-8 and 9.
    name_ok = True
    try:
        check_name(g.name)
    except InvalidReference as exc:
        name_ok = False
        name_problem = str(exc)
    schema: dict[str, dict[str, Any]] | None
    try:
        schema = canonical_schema(g.variables)
        schema_problem = None
    except SchemaError as exc:
        schema, schema_problem = None, str(exc)
    if schema is not None:
        out.schema = schema
        out.sha256 = sha256_of(g.body, schema)
    active = g.active
    expected_base = g.record.active_version if g.record else None

    # PD-PUB-1 stale base. Checked again under the lock when anything is written.
    if g.base_version != expected_base:
        add(
            Violation(
                "PD-PUB-1",
                "stale_base",
                f"base_version is {g.base_version} but the active version is {expected_base}:"
                " diff against the active version and publish again",
            )
        )

    # PD-PUB-2 change note.
    note_problem = check_note(g.change_note)
    if note_problem:
        add(Violation("PD-PUB-2", "change_note", note_problem))

    # PD-PUB-3 archived prompt.
    if g.record is not None and g.record.archived:
        add(
            Violation(
                "PD-PUB-3",
                "archived",
                f"{g.name} is archived: unarchive it first (`promptdeck archive --undo`)",
            )
        )

    # PD-PUB-4 identical content.
    if out.sha256 is not None and g.record is not None:
        if active is not None and out.sha256 == active.sha256:
            add(Violation("PD-PUB-4", "no_change", "the content equals the active version"))
        else:
            same = g.find_by_sha(out.sha256)
            if same is not None:
                add(
                    Violation(
                        "PD-PUB-4",
                        "existing_version",
                        f"the content equals version {same.version}: use `rollback` to"
                        " return to it",
                    )
                )

    # PD-PUB-5 large shrink.
    if active is not None and len(g.body) * 2 < len(active.body):
        pct = round(100 * (1 - len(g.body) / len(active.body)))
        overridable(
            "PD-PUB-5",
            "large_shrink",
            f"the body is {pct}% shorter than version {active.version}",
            "allow_shrink",
        )

    # PD-PUB-6 removed variables still passed, and PD-PUB-7 new required variables.
    if active is not None and schema is not None:
        removed = sorted(set(active.variables) - set(schema))
        for var in removed:
            users = sorted({u.consumer for u in g.usage if var in u.variable_names})
            if users:
                overridable(
                    "PD-PUB-6",
                    "removed_variable_in_use",
                    f"variable {var!r} is removed but {', '.join(users)} passed it in the last"
                    f" {g.usage_window_days} days",
                    "allow_variable_removal",
                )
        newly_required = sorted(required_names(schema) - required_names(active.variables))
        for var in newly_required:
            users = sorted({u.consumer for u in g.usage if var not in u.variable_names})
            if users:
                overridable(
                    "PD-PUB-7",
                    "new_required_variable",
                    f"variable {var!r} is newly required but {', '.join(users)} rendered the"
                    f" prompt without it in the last {g.usage_window_days} days",
                    "allow_new_required",
                )

    # PD-PUB-8 template validity.
    try:
        template = compile_template(g.body, "the body")
    except RenderError as exc:
        add(Violation("PD-PUB-8", "template_syntax", str(exc)))
    else:
        if schema is not None:
            missing = undeclared(template, schema)
            if missing:
                add(
                    Violation(
                        "PD-PUB-8",
                        "undeclared_placeholder",
                        f"placeholders not declared in the variables schema: {missing}",
                    )
                )
            unused = sorted(set(schema) - template.placeholders)
            if unused:
                out.warnings.append(f"declared variables the body never uses: {unused}")

    # PD-PUB-9 limits and names.
    if not name_ok:
        add(Violation("PD-PUB-9", "invalid_name", name_problem))
    if len(g.body) > MAX_BODY:
        add(
            Violation(
                "PD-PUB-9",
                "body_too_long",
                f"the body has {len(g.body)} characters; the limit is {MAX_BODY}",
            )
        )
    if not g.body.strip():
        add(Violation("PD-PUB-9", "empty_body", "the body is empty"))
    if schema_problem is not None:
        add(Violation("PD-PUB-9", "invalid_schema", schema_problem))

    # PD-PUB-10 suite registered.
    if not g.candidate and not g.suite_registered:
        add(
            Violation(
                "PD-PUB-10",
                "no_suite",
                f"no eval suite is registered for {g.name}: publish with candidate=True"
                " (`--candidate`) and activate once a suite exists",
                override="candidate",
            )
        )
    return out
