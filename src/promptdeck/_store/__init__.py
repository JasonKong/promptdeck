"""Stores (design 03, section 7): SQLite and Postgres behind one interface.

Stores hold no policy; `Deck` does. A DSN selects the store: `sqlite:///path/to/promptdeck.db` or
`postgresql://…` (optionally with `promptdeck_schema=<name>`, default `promptdeck`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from promptdeck._errors import StoreUnavailable
from promptdeck._types import ActivationKind, VersionSource


@dataclass(frozen=True)
class NewVersion:
    body: str
    variables: Mapping[str, Mapping[str, Any]] = field(hash=False)
    sha256: str
    change_note: str
    created_by: str
    created_at: str
    base_version: int | None
    source: VersionSource
    version: int | None = None  # None: the next number; restore passes the original one


@dataclass(frozen=True)
class NewActivation:
    to_version: int
    kind: ActivationKind
    reason: str
    actor: str
    created_at: str
    eval_result_id: str | None = None
    id: str | None = None  # restore keeps the original id


@dataclass(frozen=True)
class AuditEvent:
    id: str
    seq: int
    at: str
    actor: str
    action: str
    prompt_name: str | None
    detail: Mapping[str, Any] = field(hash=False)
    prev_hash: str
    hash: str


@dataclass(frozen=True)
class UsageRow:
    name: str
    consumer: str
    variable_names: tuple[str, ...]
    version: int
    at: str
    renders: int = 1


@dataclass(frozen=True)
class UsageRecord:
    consumer: str
    variable_names: tuple[str, ...]
    last_version: int
    first_seen_at: str
    last_seen_at: str
    renders: int


def open_store(dsn: str) -> Any:
    """Open the store a DSN names. Raises StoreUnavailable for an unknown scheme."""
    from promptdeck._store._sql import PostgresStore, SqliteStore

    if dsn.startswith("sqlite:///"):
        return SqliteStore(dsn.removeprefix("sqlite:///"))
    if dsn.startswith(("postgresql://", "postgres://")):
        return PostgresStore(dsn)
    raise StoreUnavailable(
        f"unknown store DSN {dsn.split(':', 1)[0]!r}: use sqlite:/// or postgresql://"
    )
