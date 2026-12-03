# Changelog

promptdeck follows semantic versioning. During incubation inside patchwright it stays at `0.x` and is
not published (design 03, section 12). Every change to the public API (`promptdeck.__all__` and its
signatures) updates `tests/golden/public_api.txt` and adds an entry here in the same commit.

## Unreleased

### Added

- Names and references (`parse_reference`, `Reference`), body normalization and the content hash
  (`normalize_body`, `content_sha256`), the public result and protocol types, the cost meter and the
  exceptions (patchwright#102).
- Strict one-pass templating and the canonical variables schema (section 6). No public API change:
  rendering is reached through `Deck.render` (patchwright#103).
- SQLite and Postgres stores behind one contract (section 7): numbered migrations with checksums,
  immutable versions and audit events (database triggers), per-prompt write locks, the hash-chained
  audit log and the Postgres reader and publisher roles. No public API change (patchwright#104).
