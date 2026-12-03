"""Names and references (design 03, section 2.1; contract C5).

A full name is `<namespace>/<name>`. A reference adds `@<version>` or `@active`; no suffix means
`@active`. Versions are positive integers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from promptdeck._errors import InvalidReference

NAMESPACE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
NAME = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
ACTIVE: Literal["active"] = "active"


def check_name(full_name: str) -> str:
    """Return `full_name` if it is `<namespace>/<name>` per section 2.1, else raise."""
    namespace, sep, name = full_name.partition("/")
    if not sep or not NAMESPACE.match(namespace) or not NAME.match(name):
        raise InvalidReference(
            f"{full_name!r} is not a prompt name: <namespace>/<name>, namespace matching"
            f" {NAMESPACE.pattern} and name matching {NAME.pattern}"
        )
    return full_name


def namespace_of(full_name: str) -> str:
    return check_name(full_name).partition("/")[0]


@dataclass(frozen=True)
class Reference:
    """A parsed C5 reference: a full name and either a version number or `"active"`."""

    name: str
    version: int | Literal["active"]

    def __str__(self) -> str:
        return f"{self.name}@{self.version}"


def check_version(version: object) -> int | Literal["active"]:
    if version == ACTIVE:
        return ACTIVE
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise InvalidReference(f"{version!r} is not a version: a positive integer or 'active'")
    return version


def parse_reference(ref: str) -> Reference:
    """Parse `ns/name@7`, `ns/name@active` or `ns/name` (which means `@active`)."""
    name, sep, selector = ref.partition("@")
    check_name(name)
    if not sep:
        return Reference(name, ACTIVE)
    if selector == ACTIVE:
        return Reference(name, ACTIVE)
    if not selector.isdigit() or selector.startswith("0"):
        raise InvalidReference(f"{ref!r}: the version must be a positive integer or 'active'")
    return Reference(name, int(selector))
