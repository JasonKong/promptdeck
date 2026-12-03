"""The variables schema (design 03, section 6.2).

A schema maps variable names to specs. It is stored and hashed in a canonical, minimal form: `type`
always, and every other key only when it differs from its default, so two spellings of the same
schema hash alike.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any

from promptdeck._errors import SchemaError

VARIABLE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
TYPES = ("string", "integer", "number", "boolean", "string_list", "json")
KEYS = {"type", "required", "default", "max_length", "description", "untrusted"}
MAX_VARIABLES = 50


class ValueProblem(ValueError):
    """A value that does not fit its spec. The message never contains the value (PD-TPL-7)."""


def check_value(spec: Mapping[str, Any], value: object) -> str:
    """Validate `value` against `spec` and return its rendered text (section 6.2's table)."""
    kind = spec["type"]
    if kind == "string":
        if not isinstance(value, str):
            raise ValueProblem("expected a string")
        text = value
    elif kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueProblem("expected an integer")
        text = json.dumps(value)
    elif kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueProblem("expected a number")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueProblem("expected a finite number")
        text = json.dumps(value)
    elif kind == "boolean":
        if not isinstance(value, bool):
            raise ValueProblem("expected true or false")
        text = "true" if value else "false"
    elif kind == "string_list":
        if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
            raise ValueProblem("expected a list of strings")
        text = "\n".join(value)
    else:  # json
        try:
            text = json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueProblem(f"expected a JSON value ({type(exc).__name__})") from None
    limit = spec.get("max_length")
    if limit is not None and len(text) > limit:
        raise ValueProblem(f"longer than its max_length of {limit} characters")
    return text


def canonical_schema(raw: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Validate a schema and return its canonical form. Raises SchemaError naming every problem."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise SchemaError("the variables schema must be a mapping of names to specs")
    problems: list[str] = []
    if len(raw) > MAX_VARIABLES:
        problems.append(f"{len(raw)} variables; at most {MAX_VARIABLES} (PD-PUB-9)")
    out: dict[str, dict[str, Any]] = {}
    for name, spec in raw.items():
        if not isinstance(name, str) or not VARIABLE_NAME.match(name):
            problems.append(f"{name!r} is not a variable name ({VARIABLE_NAME.pattern})")
            continue
        if not isinstance(spec, Mapping):
            problems.append(f"{name}: the spec must be a mapping")
            continue
        unknown = set(spec) - KEYS
        if unknown:
            problems.append(f"{name}: unknown keys {sorted(unknown)}")
        kind = spec.get("type")
        if kind not in TYPES:
            problems.append(f"{name}: type must be one of {', '.join(TYPES)}")
            continue
        canon: dict[str, Any] = {"type": kind}
        required = spec.get("required", False)
        untrusted = spec.get("untrusted", False)
        max_length = spec.get("max_length")
        description = spec.get("description")
        if not isinstance(required, bool):
            problems.append(f"{name}: required must be true or false")
        elif required:
            canon["required"] = True
        if not isinstance(untrusted, bool):
            problems.append(f"{name}: untrusted must be true or false")
        elif untrusted:
            canon["untrusted"] = True
        if max_length is not None:
            if isinstance(max_length, bool) or not isinstance(max_length, int) or max_length < 1:
                problems.append(f"{name}: max_length must be a positive integer")
            else:
                canon["max_length"] = max_length
        if description is not None:
            if not isinstance(description, str) or len(description) > 500:
                problems.append(f"{name}: description must be text of at most 500 characters")
            else:
                canon["description"] = description
        if "default" in spec:
            if required is True:
                problems.append(f"{name}: a required variable has no default")
            else:
                try:
                    check_value(canon, spec["default"])
                    canon["default"] = spec["default"]
                except ValueProblem as exc:
                    problems.append(f"{name}: the default is invalid: {exc}")
        out[name] = canon
    if problems:
        raise SchemaError("invalid variables schema: " + "; ".join(problems))
    return dict(sorted(out.items()))


def required_names(schema: Mapping[str, Mapping[str, Any]]) -> set[str]:
    return {n for n, s in schema.items() if s.get("required") and "default" not in s}
