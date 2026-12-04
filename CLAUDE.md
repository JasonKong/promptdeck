# promptdeck

Versioned prompts with publish guards, an eval gate, shadow comparisons and one-command rollback.
A Python 3.12 library and the `promptdeck` command. Split out of patchwright at M9; design 03 in the
[seaworthy](https://github.com/JasonKong/seaworthy) repository is the specification.

## Commands

```bash
uv sync --all-extras
export PROMPTDECK_TEST_DATABASE_URL=postgresql://user:pass@127.0.0.1:5432/db   # the Postgres half errors without it
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
uv run mypy            # strict
```

## Rules to keep

- The public API is `promptdeck.__all__`, frozen in `tests/golden/public_api.txt`. A change to it
  regenerates the golden file and adds a CHANGELOG entry in the same commit
  (`PROMPTDECK_UPDATE_GOLDEN=1 uv run pytest tests/test_public_api.py`).
- Every store test runs on SQLite and on Postgres; a missing database fails, never skips.
- Published versions and audit events are immutable (database triggers); the migration history only
  grows.
- A test that covers a requirement cites it: `@pytest.mark.req("PD-PUB-3")`.

## Work items

One GitHub issue per task, one pull request per issue (`Closes #N`), branches named
`m<milestone>/<nn>-<slug>`.
