"""The `promptdeck` command (design 03, section 9).

Exit codes: 0 success, 1 error, 2 guard rejection, 3 gate rejection, 4 cost cap, 5 stale.
Configuration: PROMPTDECK_DSN, PROMPTDECK_ACTOR (default: the OS user), PROMPTDECK_CONSUMER,
PROMPTDECK_EVAL_MAX_USD and PROMPTDECK_USAGE_WINDOW_DAYS. Eval suites load from the
`promptdeck.suites` entry point group, keyed by the prompt's full name.
"""

from __future__ import annotations

import functools
import getpass
import json
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path
from typing import Any, NoReturn

import click
import yaml

from promptdeck import _mirror
from promptdeck._deck import Deck
from promptdeck._errors import MirrorError, PromptdeckError, RollbackRefused, ShadowRefused
from promptdeck._ids import utc_now
from promptdeck._types import EvalResult, EvalSuite, PublishResult

EXIT_OK, EXIT_ERROR, EXIT_GUARD, EXIT_GATE, EXIT_COST, EXIT_STALE = 0, 1, 2, 3, 4, 5
STATUS_EXIT = {
    "activated": EXIT_OK,
    "stored_candidate": EXIT_OK,
    "rejected_guard": EXIT_GUARD,
    "rejected_gate": EXIT_GATE,
    "aborted_cost_cap": EXIT_COST,
    "gate_error": EXIT_ERROR,
    "stale_after_eval": EXIT_STALE,
}
DECISION_EXIT = {
    "accept": EXIT_OK,
    "reject": EXIT_GATE,
    "insufficient": EXIT_GATE,
    "aborted_cost_cap": EXIT_COST,
    "error": EXIT_ERROR,
}


def actor() -> str:
    return os.environ.get("PROMPTDECK_ACTOR") or getpass.getuser()


def fail(message: str, code: int = EXIT_ERROR) -> NoReturn:
    click.echo(f"error: {message}", err=True)
    sys.exit(code)


def errors[F: Callable[..., Any]](fn: F) -> F:
    """Turn promptdeck errors into a message and exit code 1 (2 for a refused rollback)."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except (RollbackRefused, ShadowRefused) as exc:
            fail(str(exc), EXIT_GUARD)
        except (PromptdeckError, OSError, ValueError) as exc:
            fail(str(exc))

    return wrapper  # type: ignore[return-value]


@contextmanager
def open_deck(ctx: click.Context, *, migrate: bool = False) -> Iterator[Deck]:
    dsn = ctx.obj.get("dsn")
    if not dsn:
        fail("set PROMPTDECK_DSN or pass --dsn")
    deck = Deck.open(dsn, consumer=os.environ.get("PROMPTDECK_CONSUMER"), migrate=migrate)
    try:
        yield deck
    finally:
        deck.close()


def load_suite(deck: Deck, name: str) -> None:
    """Register the suite the `promptdeck.suites` entry point group names for `name`, if any.
    An entry point may name a suite object or a callable that returns one."""
    for ep in metadata.entry_points(group="promptdeck.suites"):
        if ep.name != name:
            continue
        obj = ep.load()
        suite = obj if isinstance(obj, EvalSuite) else obj()
        deck.register_suite(name, suite)
        return


def dump(data: Any) -> None:
    click.echo(json.dumps(data, indent=2, sort_keys=True, default=str))


def read_variables(path: str | None) -> dict[str, Any] | None:
    if path is None:
        return None
    loaded = yaml.safe_load(Path(path).read_text("utf-8"))
    if loaded is not None and not isinstance(loaded, dict):
        raise ValueError(f"{path}: the variables schema must be a mapping")
    return loaded or {}


def eval_line(r: EvalResult) -> str:
    score = "n/a" if r.score is None else f"{r.score:.4f}"
    base = "" if r.baseline_score is None else f" (baseline {r.baseline_score:.4f})"
    spent = r.cost_usd + r.baseline_cost_usd
    return f"gate {r.decision}: {score}{base} on {r.suite_id}@{r.suite_version}, USD {spent}"


def report(result: PublishResult, as_json: bool) -> NoReturn:
    if as_json:
        dump(
            {
                "status": result.status,
                "name": result.name,
                "version": result.version,
                "violations": [v.__dict__ for v in result.violations],
                "warnings": list(result.warnings),
                "eval_result": result.eval_result.__dict__ if result.eval_result else None,
            }
        )
    else:
        click.echo(f"{result.status}: {result.name} v{result.version or '-'}")
        for v in result.violations:
            hint = f" (override: {v.override})" if v.override else ""
            click.echo(f"  {v.guard} {v.code}: {v.message}{hint}")
        if result.eval_result:
            click.echo(f"  {eval_line(result.eval_result)}")
            for reason in result.eval_result.reasons:
                click.echo(f"    - {reason}")
        for w in result.warnings:
            click.echo(f"  warning: {w}")
    code = STATUS_EXIT.get(result.status, EXIT_OK)
    if result.status == "dry_run" and result.eval_result is not None:
        code = DECISION_EXIT[result.eval_result.decision]
    sys.exit(code)


# ----------------------------------------------------------------------------- commands


@click.group()
@click.option("--dsn", envvar="PROMPTDECK_DSN", help="Store DSN (PROMPTDECK_DSN).")
@click.pass_context
def main(ctx: click.Context, dsn: str | None) -> None:
    """Versioned prompts with publish guards, an eval gate, shadow comparisons and rollback."""
    ctx.ensure_object(dict)
    ctx.obj["dsn"] = dsn


@main.command()
@click.pass_context
@errors
def migrate(ctx: click.Context) -> None:
    """Apply pending migrations."""
    with open_deck(ctx, migrate=True):
        click.echo("migrated")


@main.command("list")
@click.option("--namespace")
@click.option("--archived", is_flag=True, help="Include archived prompts.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@errors
def list_(ctx: click.Context, namespace: str | None, archived: bool, as_json: bool) -> None:
    """Prompts with their active version, last change and shadow state."""
    with open_deck(ctx) as deck:
        rows = deck.prompts(namespace, include_archived=archived)
    if as_json:
        dump([r.__dict__ for r in rows])
        return
    for r in rows:
        shadow = f" shadow v{r.shadow.candidate_version}" if r.shadow else ""
        flag = " archived" if r.archived else ""
        click.echo(f"{r.name}  active v{r.active_version or '-'}  {r.updated_at}{shadow}{flag}")


@main.command()
@click.argument("ref")
@click.option("--render", is_flag=True)
@click.option("--vars", "vars_file", type=click.Path(exists=True, dir_okay=False))
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@errors
def get(ctx: click.Context, ref: str, render: bool, vars_file: str | None, as_json: bool) -> None:
    """Print a version, or render it with --render --vars FILE.json."""
    with open_deck(ctx) as deck:
        pv = deck.resolve(ref)
        if render:
            values = json.loads(Path(vars_file).read_text("utf-8")) if vars_file else {}
            out = deck.render(pv, values)
            if as_json:
                dump({**out.record(), "rendered_sha256": out.rendered_sha256, "text": out.text})
            else:
                click.echo(out.text, nl=False)
            return
    if as_json:
        dump({**pv.__dict__, "variables": dict(pv.variables)})
    else:
        click.echo(pv.body, nl=False)


@main.command()
@click.argument("name")
@click.argument("a", required=False)
@click.argument("b", required=False)
@click.pass_context
@errors
def diff(ctx: click.Context, name: str, a: str | None, b: str | None) -> None:
    """Diff two versions; by default the active version against the newest."""
    with open_deck(ctx) as deck:
        first: Any = int(a) if a and a != "active" else "active"
        if b is None:
            second: Any = deck.versions(name, limit=1)[0].version
        else:
            second = int(b) if b != "active" else "active"
        d = deck.diff(name, first, second)
    click.echo(d.unified, nl=False)
    click.echo(
        f"variables +{list(d.variables_added)} -{list(d.variables_removed)}"
        f" ~{list(d.variables_changed)}; size {d.size_change_pct:+.1f}%"
    )


@main.command()
@click.argument("name")
@click.option("--limit", default=50, show_default=True)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@errors
def history(ctx: click.Context, name: str, limit: int, as_json: bool) -> None:
    """Versions, activations and gate results."""
    with open_deck(ctx) as deck:
        entries = deck.history(name, limit=limit)
    if as_json:
        dump([e.__dict__ for e in entries])
        return
    for e in entries:
        version = f"v{e.version}" if e.version is not None else "dry"
        click.echo(f"{e.at}  {e.kind:<10} {version:<5} {e.actor}  {e.summary}")


@main.command()
@click.argument("name")
@click.option("--file", "body_file", required=True, type=click.Path(exists=True, dir_okay=False))
@click.option("--variables", "vars_file", type=click.Path(exists=True, dir_okay=False))
@click.option("--base", help="The active version you started from, or 'none' for a new prompt.")
@click.option("--note", required=True, help="The change note (10 to 2,000 characters).")
@click.option("--description", help="One line, for a new prompt.")
@click.option("--allow-shrink", is_flag=True)
@click.option("--allow-variable-removal", is_flag=True)
@click.option("--allow-new-required", is_flag=True)
@click.option("--candidate", is_flag=True, help="Store without the gate or a pointer move.")
@click.option("--dry-run", is_flag=True, help="Run the guards and the gate; write no version.")
@click.option("--guards-only", is_flag=True, help="Run only the guards; costs nothing.")
@click.option("--max-eval-usd", help="Lower the gate's cost cap.")
@click.option("--fresh-baseline", is_flag=True)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@errors
def publish(
    ctx: click.Context,
    name: str,
    body_file: str,
    vars_file: str | None,
    base: str | None,
    note: str,
    description: str | None,
    allow_shrink: bool,
    allow_variable_removal: bool,
    allow_new_required: bool,
    candidate: bool,
    dry_run: bool,
    guards_only: bool,
    max_eval_usd: str | None,
    fresh_baseline: bool,
    as_json: bool,
) -> None:
    """Publish a new version. --file may be an exported Markdown file: its front matter then
    supplies the variables and, as the base, the version it was exported from."""
    text = Path(body_file).read_text("utf-8")
    variables = read_variables(vars_file)
    base_version: int | None = None
    if text.startswith("---\npromptdeck:"):
        exported = _mirror.parse_version_text(text, body_file)
        text = exported.body
        variables = variables if variables is not None else exported.variables
        base_version = exported.version
    elif base is None:
        fail("pass --base N (the active version you started from), or --base none")
    if base is not None:
        base_version = None if base.lower() == "none" else int(base)
    with open_deck(ctx) as deck:
        load_suite(deck, name)
        result = deck.publish(
            name,
            body=text,
            variables=variables,
            change_note=note,
            base_version=base_version,
            created_by=actor(),
            allow_shrink=allow_shrink,
            allow_variable_removal=allow_variable_removal,
            allow_new_required=allow_new_required,
            candidate=candidate,
            dry_run=dry_run,
            guards_only=guards_only,
            max_eval_usd=max_eval_usd,
            fresh_baseline=fresh_baseline,
            description=description,
            source="cli",
        )
    report(result, as_json)


@main.command()
@click.argument("name")
@click.argument("version", type=int)
@click.option("--reason", required=True)
@click.option("--override-reason", help="Activate over a stored reject or insufficient result.")
@click.option("--max-eval-usd")
@click.option("--fresh-baseline", is_flag=True)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@errors
def activate(
    ctx: click.Context,
    name: str,
    version: int,
    reason: str,
    override_reason: str | None,
    max_eval_usd: str | None,
    fresh_baseline: bool,
    as_json: bool,
) -> None:
    """Activate a stored candidate through the gate."""
    with open_deck(ctx) as deck:
        load_suite(deck, name)
        result = deck.activate(
            name,
            version,
            reason=reason,
            actor=actor(),
            max_eval_usd=max_eval_usd,
            fresh_baseline=fresh_baseline,
            override_reason=override_reason,
        )
    report(result, as_json)


@main.command()
@click.argument("name")
@click.option("--to", "to_version", type=int, help="Default: the version active before.")
@click.option("--reason", required=True)
@click.pass_context
@errors
def rollback(ctx: click.Context, name: str, to_version: int | None, reason: str) -> None:
    """Roll back in one command, without a gate."""
    with open_deck(ctx) as deck:
        moved = deck.rollback(name, to_version, reason=reason, actor=actor())
    click.echo(f"rolled back {name}: v{moved.from_version} -> v{moved.to_version}")


@main.command()
@click.argument("name")
@click.option("--reason", required=True)
@click.option("--undo", is_flag=True, help="Unarchive.")
@click.pass_context
@errors
def archive(ctx: click.Context, name: str, reason: str, undo: bool) -> None:
    """Archive a prompt (it keeps resolving), or unarchive it with --undo."""
    with open_deck(ctx) as deck:
        if undo:
            deck.unarchive(name, reason=reason, actor=actor())
        else:
            deck.archive(name, reason=reason, actor=actor())
    click.echo(f"{'unarchived' if undo else 'archived'} {name}")


@main.group()
def shadow() -> None:
    """Shadow a stored candidate on live work."""


@shadow.command("start")
@click.argument("name")
@click.option("--candidate", type=int, required=True)
@click.option("--sample-rate", type=float, required=True)
@click.option("--until", required=True, help="UTC time, for example 2026-12-10T00:00:00Z.")
@click.option("--max-per-day", type=int, required=True)
@click.pass_context
@errors
def shadow_start(
    ctx: click.Context, name: str, candidate: int, sample_rate: float, until: str, max_per_day: int
) -> None:
    with open_deck(ctx) as deck:
        config = deck.start_shadow(
            name,
            candidate=candidate,
            sample_rate=sample_rate,
            until=until,
            max_per_day=max_per_day,
            actor=actor(),
        )
    click.echo(f"shadowing {name} v{config.candidate_version} until {config.until}")


@shadow.command("stop")
@click.argument("name")
@click.pass_context
@errors
def shadow_stop(ctx: click.Context, name: str) -> None:
    with open_deck(ctx) as deck:
        deck.stop_shadow(name, actor=actor())
    click.echo(f"stopped shadowing {name}")


@shadow.command("report")
@click.argument("name")
@click.option("--candidate", type=int, required=True)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
@errors
def shadow_report(ctx: click.Context, name: str, candidate: int, as_json: bool) -> None:
    with open_deck(ctx) as deck:
        r = deck.shadow_report(name, candidate)
    if as_json:
        dump(r.__dict__)
        return
    click.echo(f"{name} v{r.candidate_version} against v{r.active_version}: {r.count} observations")
    click.echo(
        f"  verdicts {dict(r.verdicts)}; better {r.better}, worse {r.worse},"
        f" sign test p = {r.sign_test_p:.3f}"
    )


@main.command("export")
@click.option("--out", required=True, type=click.Path(), help="Mirror directory or JSONL file.")
@click.option("--format", "fmt", type=click.Choice(["md", "jsonl"]), default="md")
@click.option("--check", is_flag=True, help="Exit 1 if --out differs from the store.")
@click.pass_context
@errors
def export_(ctx: click.Context, out: str, fmt: str, check: bool) -> None:
    """Write the mirror, or check it."""
    with open_deck(ctx) as deck:
        if check:
            problems = deck.export_check(out)
            for p in problems:
                click.echo(p)
            if problems:
                fail(f"{len(problems)} difference(s) between the store and {out}")
            click.echo(f"{out} matches the store")
            return
        written = deck.export(out, format="jsonl" if fmt == "jsonl" else "md")
    click.echo(f"wrote {len(written)} file(s)")


@main.command("import")
@click.argument("path", type=click.Path(exists=True))
@click.option("--restore", is_flag=True, help="Recreate history; fast-forward only.")
@click.option("--dry-run", is_flag=True)
@click.pass_context
@errors
def import_(ctx: click.Context, path: str, restore: bool, dry_run: bool) -> None:
    """Load a mirror directory or JSONL file."""
    with open_deck(ctx) as deck:
        if not restore:
            for name in {p.name for p in _mirror.read_path(Path(path))}:
                load_suite(deck, name)
        result = deck.import_mirror(path, restore=restore, dry_run=dry_run, actor=actor())
    prefix = "would restore" if dry_run else "restored"
    for name, counts in result.restored.items():
        click.echo(
            f"{prefix} {name}: {counts['versions']} version(s),"
            f" {counts['activations']} activation(s)"
        )
    code = EXIT_OK
    for r in result.published:
        click.echo(f"{r.status}: {r.name} v{r.version or '-'}")
        code = max(code, STATUS_EXIT.get(r.status, EXIT_OK))
    sys.exit(code)


@main.command()
@click.argument("name")
@click.option("--file", "body_file", required=True, type=click.Path(exists=True, dir_okay=False))
@click.option("--note", required=True)
@click.option("--out", required=True, type=click.Path(file_okay=False))
@click.option("--variables", "vars_file", type=click.Path(exists=True, dir_okay=False))
@errors
def adopt(name: str, body_file: str, note: str, out: str, vars_file: str | None) -> None:
    """Write a text that predates the store into a mirror as its next version (no store)."""
    try:
        v = _mirror.adopt(
            Path(out),
            name,
            Path(body_file).read_text("utf-8"),
            note=note,
            created_by=actor(),
            now=utc_now(),
            variables=read_variables(vars_file),
        )
    except MirrorError as exc:
        fail(str(exc))
    click.echo(
        f"adopted {name} as v{v.version} in {out}; load it with `promptdeck import --restore {out}`"
    )


@main.command()
@click.pass_context
@errors
def verify(ctx: click.Context) -> None:
    """Recompute every version hash and the audit chain (PD-AUD-3)."""
    with open_deck(ctx) as deck:
        problems = deck.verify()
    for p in problems:
        click.echo(p)
    if problems:
        fail(f"{len(problems)} integrity problem(s)")
    click.echo("store verified")
