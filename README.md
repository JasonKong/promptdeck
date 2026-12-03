# promptdeck

Versioned prompts with publish guards, an eval gate, shadow comparisons and one-command rollback.
It incubates inside patchwright as `packages/promptdeck` and moves to its own repository at M9.
The design is seaworthy's `docs/design/03-promptdeck.md`; decisions taken while building it are in
ADR 0008.

- Every version is immutable and hashed (`sha256` over the normalized body and the variables schema).
- A prompt is addressed as `<namespace>/<name>`, and a reference pins a version or follows the active
  one: `patchwright/fix_failing_check@7`, `@active`.
- The public API is exactly `promptdeck.__all__`; `tests/golden/public_api.txt` freezes it.
