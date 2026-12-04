# Changelog

promptdeck follows semantic versioning (design 03, section 12). Every change to the public API
(`promptdeck.__all__` and its signatures) updates `tests/golden/public_api.txt` and adds an entry
here in the same commit. A release tag `vX.Y.Z` must match `__version__` and a heading below.

## 1.0.1

The first release on PyPI, as `promptdeck-lib` (promptdeck#7).

### Changed

- The distribution is `promptdeck-lib`: PyPI refuses `promptdeck` as too similar to an existing
  project. The import name, the `promptdeck` command and `promptdeck.__all__` are unchanged.
  Depend on `promptdeck-lib>=1.0,<2`.

## 1.0.0

Tagged, never published: the release stopped before either index accepted it, and the name
`promptdeck` turned out to be unavailable on PyPI. Its contents are 1.0.1's.

The first release: the API built inside patchwright (as `0.1.0`, unpublished), moved to this
repository with its history (M9). No change to `promptdeck.__all__` since `0.1.0`.

### Changed

- The Postgres half of the test suite reads only `PROMPTDECK_TEST_DATABASE_URL` (promptdeck#2).
- Package metadata for PyPI: classifiers, project URLs, the license file; the version comes from
  `promptdeck.__version__` (promptdeck#3).

### Added (in patchwright, before the move)

- Names and references (`parse_reference`, `Reference`), body normalization and the content hash
  (`normalize_body`, `content_sha256`), the public result and protocol types, the cost meter and the
  exceptions (patchwright#102).
- Strict one-pass templating and the canonical variables schema (section 6). No public API change:
  rendering is reached through `Deck.render` (patchwright#103).
- SQLite and Postgres stores behind one contract (section 7): numbered migrations with checksums,
  immutable versions and audit events (database triggers), per-prompt write locks, the hash-chained
  audit log and the Postgres reader and publisher roles. No public API change (patchwright#104).
- `Deck` (section 8): `open`, `from_env`, `get` with hash verification, `resolve`, `render` with
  variable-usage recording, `publish` through guards PD-PUB-1 to 10, `activate`, `rollback`,
  `archive` and `unarchive`, `history`, `diff`, `versions`, `prompts`, `eval_results` and
  `register_suite`. The gate applies the tolerance rule; the paired rule, baseline reuse and
  overrides follow. New exception `RollbackRefused` (patchwright#105).
- The full eval gate (section 4, ADR 0008): `GatePolicy.rule = "paired"` with critical units,
  fixed minus broke against `T` and the exact sign test; the `insufficient` decision; findings from
  an optional `EvalSuite.review`; refusal on the estimate; a warning when metered and reported cost
  differ by more than 5%; baseline reuse within `baseline_max_age_days` (`fresh_baseline` forces a
  run); reuse of a dry run's candidate side. `Deck.activate` gains `override_reason`, which
  activates a version whose latest gate result is `reject` or `insufficient` with kind `override`
  (patchwright#106).
- Shadow mode (section 5): `Deck.start_shadow`, `stop_shadow`, `shadow_pair` with deterministic
  sampling, expiry and a daily cap, `record_shadow` that never raises into the consumer,
  `shadow_report` with the sign test and duration percentiles, and `Deck.sampled`. New exception
  `ShadowRefused`; `Verdict` is exported for comparators (patchwright#107).
- The mirror (section 10): `Deck.export` (Markdown directory or JSONL), `Deck.export_check`,
  `Deck.import_mirror` (publish through guards and gate, or `restore`, fast-forward only, with
  hashes recomputed) and `Deck.verify` (every version hash and the audit chain). New result type
  `ImportResult`. `adopt` writes a pre-store text into a mirror as the next version with a
  `restore` activation (ADR 0008); it is reached through the CLI (patchwright#108).
- The `promptdeck` console script (section 9): `migrate`, `list`, `get`, `diff`, `history`,
  `publish`, `activate`, `rollback`, `archive`, `shadow start|stop|report`, `export [--check]`,
  `import [--restore]`, `adopt` and `verify`, with exit codes 0 to 5. Suites load from the
  `promptdeck.suites` entry point group. No change to `promptdeck.__all__` (patchwright#109).
