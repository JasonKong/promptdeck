"""Exceptions (design 03, section 8). Policy outcomes are returned in results; these are errors."""

from __future__ import annotations


class PromptdeckError(Exception):
    """Base class of every promptdeck exception."""


class InvalidReference(PromptdeckError, ValueError):
    """A name, reference or version that does not follow section 2.1."""


class PromptNotFound(PromptdeckError, LookupError):
    """No prompt has this name, or it has no active version yet."""


class VersionNotFound(PromptdeckError, LookupError):
    """The prompt exists but has no such version."""


class RenderError(PromptdeckError, ValueError):
    """A template or a value that cannot be rendered (section 6). Never carries the value."""


class SchemaError(PromptdeckError, ValueError):
    """A variables schema that does not follow section 6.2."""


class RollbackRefused(PromptdeckError, ValueError):
    """A rollback whose target was never active, is already active, or whose reason is refused."""


class ShadowRefused(PromptdeckError, ValueError):
    """A shadow configuration that breaks PD-SHD-1 or has invalid limits."""


class SuiteNotFound(PromptdeckError, LookupError):
    """No eval suite is registered for the prompt (section 4.1)."""


class IntegrityError(PromptdeckError):
    """A stored hash does not match the stored content, or the audit chain is broken."""


class StoreUnavailable(PromptdeckError):
    """The store cannot be reached or is not migrated."""


class CostCapExceeded(PromptdeckError):
    """Raised by `CostMeter.charge` once the gate's cost cap is reached (section 4.4)."""


class MirrorError(PromptdeckError):
    """An export directory or import file that is not a valid mirror (section 10)."""
