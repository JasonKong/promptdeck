"""Body normalization and the content hash (design 03, section 2.3; PD-MOD-3).

`sha256` is the SHA-256 of the UTF-8 bytes of the canonical JSON object
`{"body": <normalized body>, "format": "promptdeck/1", "variables": <variables schema>}`, with keys
sorted, no insignificant whitespace and non-ASCII characters left unescaped.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Mapping
from typing import Any

FORMAT = "promptdeck/1"


def normalize_body(body: str) -> str:
    """LF line endings and Unicode NFC, the form every body is stored in."""
    return unicodedata.normalize("NFC", body.replace("\r\n", "\n").replace("\r", "\n"))


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def content_sha256(body: str, variables: Mapping[str, Any]) -> str:
    """The hash of a normalized body and its canonical variables schema."""
    material = {"body": normalize_body(body), "format": FORMAT, "variables": dict(variables)}
    return hashlib.sha256(canonical_json(material).encode("utf-8")).hexdigest()


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
