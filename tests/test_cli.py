"""The CLI (design 03, section 9): every command and each exit code, through click.testing."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from promptdeck import Deck, GatePolicy
from promptdeck import cli as cli_module
from promptdeck.cli import main

NAME = "demo/fixer"


class FakeEntryPoint:
    def __init__(self, name: str, target: Any) -> None:
        self.name, self.target = name, target

    def load(self) -> Any:
        return self.target


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_suite: Any) -> dict[str, Any]:
    """A migrated SQLite store and a suite reachable through the entry point group."""
    dsn = f"sqlite:///{tmp_path / 'cli.db'}"
    monkeypatch.setenv("PROMPTDECK_DSN", dsn)
    monkeypatch.setenv("PROMPTDECK_ACTOR", "ming")
    monkeypatch.delenv("PROMPTDECK_EVAL_MAX_USD", raising=False)
    holder: dict[str, Any] = {"suite": fake_suite(case_usd=Decimal("0.1"))}

    def entry_points(group: str) -> list[FakeEntryPoint]:
        assert group == "promptdeck.suites"
        return [FakeEntryPoint(NAME, lambda: holder["suite"])]

    monkeypatch.setattr(cli_module.metadata, "entry_points", entry_points)
    assert CliRunner().invoke(main, ["migrate"]).exit_code == 0
    return {"dsn": dsn, "tmp": tmp_path, "holder": holder}


def run(*args: str) -> Result:
    return CliRunner().invoke(main, list(args), catch_exceptions=False)


def write(env: dict[str, Any], name: str, text: str) -> str:
    path = env["tmp"] / name
    path.write_text(text)
    return str(path)


def body(env: dict[str, Any], n: int, marks: str = "score=0.8") -> str:
    return write(env, f"v{n}.md", f"Version {n}: fix one failing check at a time. {marks}\n")


def test_publish_get_list_history_and_diff(env: dict[str, Any]) -> None:
    first = run(
        "publish", NAME, "--file", body(env, 1), "--base", "none", "--note", "First version."
    )
    assert first.exit_code == 0, first.output
    assert first.output.startswith("activated: demo/fixer v1")
    assert (
        run(
            "publish", NAME, "--file", body(env, 2), "--base", "1", "--note", "Second one."
        ).exit_code
        == 0
    )
    assert run("get", NAME).output == "Version 2: fix one failing check at a time. score=0.8\n"
    record = json.loads(run("get", f"{NAME}@1", "--json").output)
    assert (record["name"], record["version"]) == (NAME, 1)
    assert "active v2" in run("list").output
    assert "publish v1 -> v2" in run("history", NAME).output
    assert "+Version 2" in run("diff", NAME, "1").output


def test_render_with_vars(env: dict[str, Any]) -> None:
    text = write(env, "t.md", "Fix {{ check }} now, one file at a time.\n")
    variables = write(env, "vars.yaml", "check: {type: string, required: true}\n")
    run(
        "publish",
        NAME,
        "--file",
        text,
        "--variables",
        variables,
        "--base",
        "none",
        "--note",
        "Templated version.",
    )
    values = write(env, "values.json", json.dumps({"check": "pytest"}))
    assert (
        run("get", NAME, "--render", "--vars", values).output
        == "Fix pytest now, one file at a time.\n"
    )


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (["--note", "wip"], 2),  # guard rejection
        (["--note", "Worse wording.", "--marks", "score=0.1"], 3),  # gate rejection
        (["--note", "Costly wording.", "--max-eval-usd", "0.2"], 4),  # cost cap
        (["--note", "Stored for later.", "--candidate"], 0),
    ],
)
def test_publish_exit_codes(env: dict[str, Any], args: list[str], code: int) -> None:
    run("publish", NAME, "--file", body(env, 1), "--base", "none", "--note", "First version.")
    marks = "score=0.8"
    if "--marks" in args:
        marks = args[args.index("--marks") + 1]
        args = args[: args.index("--marks")]
    result = run("publish", NAME, "--file", body(env, 2, marks), "--base", "1", *args)
    assert result.exit_code == code, result.output


def test_stale_exits_5(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    run("publish", NAME, "--file", body(env, 1), "--base", "none", "--note", "First version.")
    monkeypatch.setattr(Deck, "_move", lambda self, *a, **k: None)
    result = run("publish", NAME, "--file", body(env, 2), "--base", "1", "--note", "Raced change.")
    assert result.exit_code == 5
    assert "stale_after_eval" in result.output


def test_errors_exit_1(env: dict[str, Any]) -> None:
    result = run("get", "demo/missing")
    assert result.exit_code == 1
    assert "no prompt named demo/missing" in result.output
    plain = run("publish", NAME, "--file", body(env, 1), "--note", "No base given.")
    assert plain.exit_code == 1
    assert "--base" in plain.output


def test_dry_run_exit_follows_the_gate(env: dict[str, Any]) -> None:
    run("publish", NAME, "--file", body(env, 1), "--base", "none", "--note", "First version.")
    ok = run(
        "publish",
        NAME,
        "--file",
        body(env, 2),
        "--base",
        "1",
        "--note",
        "Try the new wording.",
        "--dry-run",
    )
    assert ok.exit_code == 0
    bad = run(
        "publish",
        NAME,
        "--file",
        body(env, 3, "score=0.1"),
        "--base",
        "1",
        "--note",
        "Try a worse one.",
        "--dry-run",
    )
    assert bad.exit_code == 3


def test_activate_override_rollback_and_archive(env: dict[str, Any], fake_suite: Any) -> None:
    env["holder"]["suite"] = fake_suite(policy=GatePolicy(rule="paired", min_quality_units=99))
    first = run(
        "publish", NAME, "--file", body(env, 1), "--base", "none", "--note", "First version."
    )
    assert first.exit_code == 3  # insufficient under the paired rule
    over = run(
        "activate",
        NAME,
        "1",
        "--reason",
        "Seed the prompt.",
        "--override-reason",
        "Too few cases yet; reviewed by hand.",
    )
    assert over.exit_code == 0, over.output
    env["holder"]["suite"] = fake_suite()
    run("publish", NAME, "--file", body(env, 2), "--base", "1", "--note", "Second version.")
    assert run("rollback", NAME, "--reason", "Second version misbehaved.").output == (
        "rolled back demo/fixer: v2 -> v1\n"
    )
    refused = run("rollback", NAME, "--to", "1", "--reason", "Already there, though.")
    assert refused.exit_code == 2
    assert run("archive", NAME, "--reason", "Retired for now.").exit_code == 0
    assert "archived" in run("list", "--archived").output
    assert run("archive", NAME, "--reason", "Needed again.", "--undo").exit_code == 0


def test_shadow_commands(env: dict[str, Any]) -> None:
    run("publish", NAME, "--file", body(env, 1), "--base", "none", "--note", "First version.")
    run(
        "publish",
        NAME,
        "--file",
        body(env, 2),
        "--base",
        "1",
        "--note",
        "A candidate.",
        "--candidate",
    )
    started = run(
        "shadow",
        "start",
        NAME,
        "--candidate",
        "2",
        "--sample-rate",
        "0.5",
        "--until",
        "2099-01-01T00:00:00Z",
        "--max-per-day",
        "10",
    )
    assert started.exit_code == 0, started.output
    assert "shadow v2" in run("list").output
    assert "0 observations" in run("shadow", "report", NAME, "--candidate", "2").output
    assert run("shadow", "stop", NAME).exit_code == 0
    refused = run(
        "shadow",
        "start",
        NAME,
        "--candidate",
        "1",
        "--sample-rate",
        "0.5",
        "--until",
        "2099-01-01T00:00:00Z",
        "--max-per-day",
        "10",
    )
    assert refused.exit_code == 2


@pytest.mark.req("PD-EXP-2")
@pytest.mark.req("PD-AUD-3")
def test_export_check_import_adopt_and_verify(env: dict[str, Any], tmp_path: Path) -> None:
    mirror = tmp_path / "prompts"
    adopted = run(
        "adopt",
        NAME,
        "--file",
        body(env, 1),
        "--note",
        "Adopted from the file.",
        "--out",
        str(mirror),
    )
    assert adopted.exit_code == 0, adopted.output
    restored = run("import", str(mirror), "--restore")
    assert restored.exit_code == 0
    assert "restored demo/fixer: 1 version(s), 1 activation(s)" in restored.output
    assert run("export", "--out", str(mirror), "--check").exit_code == 0
    assert run("verify").output == "store verified\n"
    exported = mirror / "demo" / "fixer.md"
    edited = write(env, "edited.md", exported.read_text().replace("Version 1", "Version 1b"))
    published = run("publish", NAME, "--file", edited, "--note", "Edited the exported file.")
    assert published.exit_code == 0, published.output  # base 1 came from the front matter
    drift = run("export", "--out", str(mirror), "--check")
    assert drift.exit_code == 1
    assert "differs: demo/fixer.md" in drift.output
    assert run("export", "--out", str(mirror)).exit_code == 0
    assert run("export", "--out", str(tmp_path / "all.jsonl"), "--format", "jsonl").exit_code == 0
    with Deck.open(env["dsn"]) as deck, deck.store._read() as conn:
        conn.execute("DROP TRIGGER prompt_versions_no_update")
        conn.execute("UPDATE prompt_versions SET body = body || '!'")
    broken = run("verify")
    assert broken.exit_code == 1
    assert "integrity problem" in broken.output
