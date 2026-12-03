"""Export, import, restore, adopt and verify (design 03, sections 10 and 11; ADR 0008)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from promptdeck import Deck, MirrorError
from promptdeck._ids import utc_now
from promptdeck._mirror import adopt

NAME = "demo/fixer"
OTHER = "demo/contract"
VARS: dict[str, Any] = {"check": {"type": "string", "required": True, "max_length": 200}}


def body(n: int, score: float = 0.8, newline: bool = True) -> str:
    text = (
        f"# Fixer v{n}\n\nFix the failing check {{{{ check }}}}, one file at a time. score={score}"
    )
    return text + ("\n" if newline else "")


def publish(deck: Deck, name: str, text: str, base: int | None, **kw: Any) -> Any:
    return deck.publish(
        name,
        body=text,
        variables=kw.pop("variables", VARS),
        change_note=kw.pop("change_note", "A change worth a note."),
        base_version=base,
        created_by="ming",
        **kw,
    )


@pytest.fixture
def history(deck: Deck, fake_suite: Any) -> Deck:
    """Two prompts with gate results, a rejection, a rollback and a candidate."""
    deck.register_suite(NAME, fake_suite())
    deck.register_suite(OTHER, fake_suite())
    assert publish(deck, NAME, body(1), None).activated
    assert publish(deck, NAME, body(2, newline=False), 1).activated
    assert publish(deck, NAME, body(3, score=0.1), 2).status == "rejected_gate"
    deck.rollback(NAME, reason="Version 2 misread the logs.", actor="ming")
    publish(deck, NAME, body(4), 1, candidate=True)
    assert publish(deck, OTHER, "End with one outcome block.\n", None, variables={}).activated
    return deck


@pytest.fixture(params=["sqlite", "postgres"])
def other_dsn(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    """A second, empty store: its own SQLite file, or its own Postgres schema."""
    if request.param == "sqlite":
        return f"sqlite:///{tmp_path / 'other.db'}"
    return str(request.getfixturevalue("pg_dsn"))


def tree(directory: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(directory)): p.read_bytes()
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    }


@pytest.mark.req("PD-EXP-1")
def test_export_is_deterministic_and_follows_the_layout(history: Deck, tmp_path: Path) -> None:
    history.export(tmp_path / "a")
    history.export(tmp_path / "b")
    a = tree(tmp_path / "a")
    assert a == tree(tmp_path / "b")
    assert sorted(a) == [
        "demo/contract.md",
        "demo/contract/activations.jsonl",
        "demo/contract/v0001.md",
        "demo/fixer.md",
        "demo/fixer/activations.jsonl",
        "demo/fixer/v0001.md",
        "demo/fixer/v0002.md",
        "demo/fixer/v0003.md",
        "demo/fixer/v0004.md",
    ]
    assert a["demo/fixer.md"] == a["demo/fixer/v0001.md"]  # rolled back to v1
    v2 = a["demo/fixer/v0002.md"].decode()
    assert v2.startswith("---\npromptdeck: 1\nname: demo/fixer\nversion: 2\nbase_version: 1\n")
    assert "final_newline: false" in v2
    assert "final_newline" not in a["demo/fixer/v0001.md"].decode()
    assert "decision: accept" in v2
    assert "decision: reject" in a["demo/fixer/v0003.md"].decode()
    assert all(content.endswith(b"\n") and not content.endswith(b"\n\n") for content in a.values())
    assert history.export(tmp_path / "a") == []  # nothing to rewrite


@pytest.mark.req("PD-EXP-4")
@pytest.mark.req("PD-AUD-3")
def test_restore_into_an_empty_store_round_trips(
    history: Deck, tmp_path: Path, other_dsn: str
) -> None:
    history.export(tmp_path / "mirror")
    with Deck.open(other_dsn, migrate=True) as fresh:
        result = fresh.import_mirror(tmp_path / "mirror", restore=True, actor="ci")
        assert dict(result.restored) == {
            NAME: {"versions": 4, "activations": 3},
            OTHER: {"versions": 1, "activations": 1},
        }
        assert fresh.get(NAME).version == 1
        assert fresh.get(NAME, 2).body == body(2, newline=False)
        assert [a.kind for a in fresh.store.activations(NAME)] == ["publish", "publish", "rollback"]
        assert fresh.verify() == []
        assert fresh.export_check(tmp_path / "mirror") == []
        fresh.export(tmp_path / "again")
        assert tree(tmp_path / "again") == tree(tmp_path / "mirror")
        assert fresh.import_mirror(tmp_path / "mirror", restore=True, actor="ci").unchanged == (
            OTHER,
            NAME,
        )


@pytest.mark.req("PD-EXP-6")
def test_jsonl_carries_the_same_data(history: Deck, tmp_path: Path) -> None:
    history.export(tmp_path / "all.jsonl", format="jsonl")
    history.export(tmp_path / "mirror")
    with Deck.open(f"sqlite:///{tmp_path / 'j.db'}", migrate=True) as fresh:
        fresh.import_mirror(tmp_path / "all.jsonl", restore=True, actor="ci")
        assert fresh.export_check(tmp_path / "mirror") == []


@pytest.mark.req("PD-EXP-2")
def test_export_check_lists_every_difference(history: Deck, tmp_path: Path) -> None:
    mirror = tmp_path / "mirror"
    history.export(mirror)
    (mirror / "README.md").write_text("not part of the layout\n")
    assert history.export_check(mirror) == []
    (mirror / "demo/fixer/v0002.md").write_text("edited\n")
    (mirror / "demo/contract/v0001.md").unlink()
    (mirror / "demo/ghost.md").write_text("stale\n")
    assert sorted(history.export_check(mirror)) == [
        "differs: demo/fixer/v0002.md",
        "missing: demo/contract/v0001.md",
        "not in the store: demo/ghost.md",
    ]
    history.export(mirror)
    assert history.export_check(mirror) == []
    assert (mirror / "README.md").exists()


@pytest.mark.req("PD-EXP-4")
def test_restore_is_fast_forward_only(history: Deck, tmp_path: Path, fake_suite: Any) -> None:
    history.export(tmp_path / "early")
    with Deck.open(f"sqlite:///{tmp_path / 'b.db'}", migrate=True) as target:
        target.import_mirror(tmp_path / "early", restore=True, actor="ci")
        assert publish(history, NAME, body(5), 1).activated
        history.export(tmp_path / "late")
        result = target.import_mirror(tmp_path / "late", restore=True, actor="ci")
        assert dict(result.restored) == {NAME: {"versions": 1, "activations": 1}}
        assert target.get(NAME).version == 5
        # Diverge: the target gains a version the files do not have.
        target.register_suite(OTHER, fake_suite())
        assert publish(target, OTHER, "End with two outcome blocks.\n", 1, variables={}).activated
        before = len(target.store.audit_events())
        with pytest.raises(MirrorError, match="not a prefix"):
            target.import_mirror(tmp_path / "late", restore=True, actor="ci")
        assert len(target.store.audit_events()) == before


@pytest.mark.req("PD-EXP-5")
def test_tampered_files_are_rejected(history: Deck, tmp_path: Path) -> None:
    mirror = tmp_path / "mirror"
    history.export(mirror)
    v2 = mirror / "demo/fixer/v0002.md"
    original = v2.read_text()
    v2.write_text(original.replace("score=0.8", "score=0.9"))
    with Deck.open(f"sqlite:///{tmp_path / 'c.db'}", migrate=True) as fresh:
        with pytest.raises(MirrorError, match="sha256"):
            fresh.import_mirror(mirror, restore=True, actor="ci")
        v2.write_text(original)
        (mirror / "demo/fixer.md").write_text(original)  # the active copy must match v1
        with pytest.raises(MirrorError, match="active version"):
            fresh.import_mirror(mirror, restore=True, actor="ci")
        assert fresh.prompts(include_archived=True) == []


@pytest.mark.req("PD-EXP-3")
def test_default_import_publishes_through_guards_and_gate(
    history: Deck, tmp_path: Path, fake_suite: Any
) -> None:
    history.export(tmp_path / "mirror")
    with Deck.open(f"sqlite:///{tmp_path / 'd.db'}", migrate=True) as fresh:
        suite = fake_suite()
        fresh.register_suite(NAME, suite)
        dry = fresh.import_mirror(tmp_path / "mirror", dry_run=True, actor="ci")
        assert {r.status for r in dry.published} == {"dry_run", "rejected_guard"}
        assert fresh.prompts() == []
        result = fresh.import_mirror(tmp_path / "mirror", actor="ci")
        statuses = [(r.name, r.status) for r in result.published]
        assert statuses[:3] == [(OTHER, "rejected_guard"), (NAME, "activated"), (NAME, "activated")]
        assert len(suite.runs) >= 3  # the gate ran: import is never a bypass
        assert fresh.get(NAME, 1).source == "import"
        again = fresh.import_mirror(tmp_path / "mirror", actor="ci")
        assert f"{NAME}@1" in again.unchanged


def test_adopt_writes_a_restorable_history(tmp_path: Path, sqlite_dsn: str) -> None:
    mirror = tmp_path / "prompts"
    v1 = adopt(
        mirror,
        NAME,
        "You fix failing checks.\n",
        note="Adopted from the prompt file.",
        created_by="ming",
        now=utc_now(),
    )
    v2 = adopt(
        mirror,
        NAME,
        "You fix failing checks.\nRead the log first.\n",
        note="Second revision of the prompt.",
        created_by="ming",
        now=utc_now(),
    )
    assert (v1.version, v1.base_version, v2.version, v2.base_version) == (1, None, 2, 1)
    with pytest.raises(MirrorError, match="already version 1"):
        adopt(
            mirror,
            NAME,
            "You fix failing checks.\n",
            note="Adopted from the prompt file.",
            created_by="ming",
            now=utc_now(),
        )
    with pytest.raises(MirrorError, match="placeholder"):
        adopt(
            mirror,
            OTHER,
            "End with {{ x }}.\n",
            note="Adopted with a placeholder.",
            created_by="ming",
            now=utc_now(),
        )
    with Deck.open(sqlite_dsn, migrate=True) as deck:
        deck.import_mirror(mirror, restore=True, actor="ci")
        assert deck.get(NAME).version == 2
        assert [a.kind for a in deck.store.activations(NAME)] == ["restore", "restore"]
        assert deck.export_check(mirror) == []
        assert deck.verify() == []


@pytest.mark.req("PD-AUD-3")
def test_verify_finds_an_edited_body_and_a_broken_chain(history: Deck) -> None:
    assert history.verify() == []
    with history.store._read() as conn:
        conn.execute("DROP TRIGGER audit_events_no_update")
        conn.execute("UPDATE audit_events SET actor = 'mallory' WHERE seq = 3")
        conn.execute("DROP TRIGGER prompt_versions_no_update")
        conn.execute("UPDATE prompt_versions SET body = body || '!' WHERE version = 2")
    problems = history.verify()
    assert any("demo/fixer@2" in p for p in problems)
    assert any("audit event 3: hash" in p for p in problems)
