"""Templating (design 03, section 6): plain, one-pass substitution of declared variables.

A placeholder is `{{ name }}` with optional spaces inside the braces. `\\{{` renders a literal `{{`.
Nothing else is special: no filters, expressions, loops, conditionals, includes or comments. A
value is inserted as text and never expanded, so whoever can write a prompt can change words but
never run code in a consumer.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from promptdeck._errors import RenderError
from promptdeck._hashing import text_sha256
from promptdeck._types import PromptVersion, Rendered
from promptdeck._variables import ValueProblem, check_value

PLACEHOLDER = re.compile(r"\{\{[ \t]*([a-z][a-z0-9_]{0,63})[ \t]*\}\}")
MAX_RENDERED = 400_000


@dataclass(frozen=True)
class Template:
    """A compiled body: literal text and placeholder names, alternating."""

    segments: tuple[str | tuple[str], ...]

    @property
    def placeholders(self) -> frozenset[str]:
        return frozenset(s[0] for s in self.segments if isinstance(s, tuple))


def compile_template(body: str, where: str = "the body") -> Template:
    """Tokenize `body`; raise RenderError at the first `{{` that is neither escaped nor valid."""
    segments: list[str | tuple[str]] = []
    literal: list[str] = []
    i = 0
    while True:
        j = body.find("{{", i)
        if j < 0:
            literal.append(body[i:])
            break
        if j > 0 and body[j - 1] == "\\":
            literal.append(body[i : j - 1] + "{{")
            i = j + 2
            continue
        match = PLACEHOLDER.match(body, j)
        if match is None:
            line = body.count("\n", 0, j) + 1
            raise RenderError(
                f"{where}: line {line}: '{{{{' starts no valid placeholder; write {{{{ name }}}}"
                " with a lower-case name, or \\{{ for a literal"
            )
        literal.append(body[i:j])
        segments.append("".join(literal))
        literal = []
        segments.append((match.group(1),))
        i = match.end()
    segments.append("".join(literal))
    return Template(tuple(s for s in segments if s != ""))


def undeclared(template: Template, schema: Mapping[str, Any]) -> list[str]:
    """Placeholders the schema does not declare (PD-TPL-1)."""
    return sorted(template.placeholders - set(schema))


def _wrap_untrusted(name: str, text: str) -> str:
    return (
        f'<untrusted name="{name}">' + text.replace("</untrusted", "<\\/untrusted") + "</untrusted>"
    )


def render_version(version: PromptVersion, values: Mapping[str, object]) -> Rendered:
    """Render `version` with `values` (PD-TPL-2 to 7). Pure: no clock, environment or I/O."""
    ref = version.ref
    schema = version.variables
    template = compile_template(version.body, ref)
    missing_decl = undeclared(template, schema)
    if missing_decl:
        raise RenderError(f"{ref}: placeholders not declared in the schema: {missing_decl}")
    extra = sorted(set(values) - set(schema))
    if extra:
        raise RenderError(f"{ref}: variables not declared in the schema: {extra}")
    texts: dict[str, str] = {}
    for name, spec in schema.items():
        if name in values:
            value = values[name]
        elif spec.get("required") and "default" not in spec:
            raise RenderError(f"{ref}: the required variable {name!r} is missing")
        elif "default" in spec:
            value = spec["default"]
        else:
            texts[name] = ""
            continue
        try:
            text = check_value(spec, value)
        except ValueProblem as exc:
            raise RenderError(f"{ref}: variable {name!r}: {exc}") from None
        texts[name] = _wrap_untrusted(name, text) if spec.get("untrusted") else text
    out = "".join(s if isinstance(s, str) else texts[s[0]] for s in template.segments)
    if len(out) > MAX_RENDERED:
        raise RenderError(f"{ref}: the rendered text exceeds {MAX_RENDERED} characters")
    return Rendered(
        text=out,
        name=version.name,
        version=version.version,
        sha256=version.sha256,
        rendered_sha256=text_sha256(out),
    )
