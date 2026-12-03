"""Ids and times (design 01, section 8): a prefix and a ULID; UTC with a `Z` suffix."""

from __future__ import annotations

import os
import threading
import time
from datetime import UTC, datetime

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
PREFIXES = frozenset({"pmt", "pmv", "pac", "pev", "psh", "pau"})


_lock = threading.Lock()
_last = 0


def ulid(now_ms: int | None = None) -> str:
    """A 26-character Crockford base32 ULID: 48 bits of milliseconds, 80 random bits.

    Monotonic within the process: ids made in the same millisecond still sort in creation order,
    so rows written together (activations, audit events) keep their order by id.
    """
    global _last
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    with _lock:
        value = (ms << 80) | int.from_bytes(os.urandom(10), "big")
        if now_ms is None and value <= _last:
            value = _last + 1
        if now_ms is None:
            _last = value
    return "".join(_ALPHABET[(value >> (5 * i)) & 31] for i in reversed(range(26)))


def new_id(prefix: str) -> str:
    if prefix not in PREFIXES:
        raise ValueError(f"unknown promptdeck id prefix {prefix!r}")
    return f"{prefix}_{ulid()}"


def format_time(moment: datetime) -> str:
    """ISO 8601 in UTC with millisecond precision and a `Z` suffix."""
    return (
        moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"
    )


def utc_now() -> str:
    return format_time(datetime.now(UTC))


def parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)
