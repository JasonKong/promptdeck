"""The public API is frozen in a golden file (design 03, section 13).

A change to `promptdeck.__all__` or to any public signature fails this test until
`tests/golden/public_api.txt` is regenerated in the same commit, with a CHANGELOG entry:

    PROMPTDECK_UPDATE_GOLDEN=1 uv run pytest packages/promptdeck/tests/test_public_api.py
"""

from __future__ import annotations

import dataclasses
import inspect
import os
from pathlib import Path
from typing import Any

import pytest

import promptdeck

GOLDEN = Path(__file__).parent / "golden" / "public_api.txt"


def _signature(obj: Any) -> str:
    try:
        return str(inspect.signature(obj))
    except (TypeError, ValueError):
        return "(...)"


def _describe(name: str, obj: Any) -> list[str]:
    if inspect.isclass(obj):
        lines = [f"class {name}({', '.join(b.__name__ for b in obj.__bases__)})"]
        if dataclasses.is_dataclass(obj):
            for f in dataclasses.fields(obj):
                lines.append(f"  field {f.name}: {f.type}")
        for attr, value in sorted(vars(obj).items()):
            if attr.startswith("_") and attr != "__init__":
                continue
            if isinstance(value, property):
                lines.append(f"  property {attr}")
            elif inspect.isfunction(value) and not (
                dataclasses.is_dataclass(obj) and attr == "__init__"
            ):
                lines.append(f"  def {attr}{_signature(value)}")
            elif isinstance(value, (classmethod, staticmethod)):
                kind = "classmethod" if isinstance(value, classmethod) else "staticmethod"
                lines.append(f"  {kind} {attr}{_signature(value.__func__)}")
        for attr, annotation in sorted(getattr(obj, "__annotations__", {}).items()):
            if not dataclasses.is_dataclass(obj) and not attr.startswith("_"):
                lines.append(f"  attr {attr}: {annotation}")
        return lines
    if callable(obj):
        return [f"def {name}{_signature(obj)}"]
    return [f"{name} = {obj!r}"]


def snapshot() -> str:
    lines: list[str] = []
    for name in sorted(promptdeck.__all__):
        lines += _describe(name, getattr(promptdeck, name))
    return "\n".join(lines) + "\n"


def test_all_names_exist() -> None:
    missing = [n for n in promptdeck.__all__ if not hasattr(promptdeck, n)]
    assert missing == []
    assert promptdeck.__all__ == sorted(promptdeck.__all__)


def test_public_api_matches_the_golden_file() -> None:
    current = snapshot()
    if os.environ.get("PROMPTDECK_UPDATE_GOLDEN") == "1":
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(current)
        pytest.skip("golden file rewritten")
    assert GOLDEN.read_text() == current, (
        "promptdeck's public API changed: regenerate tests/golden/public_api.txt"
        " (PROMPTDECK_UPDATE_GOLDEN=1) and add a CHANGELOG entry"
    )
