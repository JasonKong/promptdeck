# promptdeck

Versioned prompts with publish guards, an eval gate, shadow comparisons and one-command rollback.
It was built inside patchwright and has its own repository since M9, history included. The design
is seaworthy's `docs/design/03-promptdeck.md`; decisions taken while building it are in ADR 0008.

- Every version is immutable and hashed (`sha256` over the normalized body and the variables schema).
- A prompt is addressed as `<namespace>/<name>`, and a reference pins a version or follows the active
  one: `patchwright/fix_failing_check@7`, `@active`.
- The public API is exactly `promptdeck.__all__`; `tests/golden/public_api.txt` freezes it.

## Install

```bash
pip install promptdeck-lib               # the SQLite store needs nothing more
pip install "promptdeck-lib[postgres]"   # adds the Postgres store
```

The distribution is `promptdeck-lib` (PyPI has a different project called `prompt-deck`); the
package imports as `promptdeck` and installs the `promptdeck` command. Python 3.12 or later.
Semantic versioning: depend on `promptdeck-lib>=1.0,<2`.

## Use it from Python

```python
from promptdeck import Deck

deck = Deck.open("sqlite:///var/promptdeck.db", consumer="my-app", migrate=True)
pv = deck.get("demo/fixer")  # follows @active, verifies the hash
out = deck.render(pv, {"check_name": "pytest"})
run_record = out.record()  # {"name", "version", "sha256"} (C5)

deck.register_suite("demo/fixer", my_suite)  # an EvalSuite: estimate, run, policy
result = deck.publish(
    "demo/fixer",
    body=new_body,
    variables=schema,
    base_version=pv.version,
    change_note="Ask for the failing test name first.",
    created_by="ming",
)
print(result.status)  # activated, rejected_guard, rejected_gate, ...
deck.rollback("demo/fixer", reason="v8 broke the nightly run.", actor="ming")
```

## Use it from the shell

```bash
export PROMPTDECK_DSN=sqlite:///var/promptdeck.db
promptdeck migrate
promptdeck publish demo/fixer --file fixer.md --base 7 --note "Ask for the failing test name first."
promptdeck history demo/fixer
promptdeck rollback demo/fixer --reason "v8 broke the nightly run."
promptdeck export --out prompts/ && promptdeck export --out prompts/ --check
promptdeck import prompts/ --restore && promptdeck verify
```

Exit codes: `0` success, `1` error, `2` guard rejection, `3` gate rejection, `4` cost cap, `5`
stale. Suites for the CLI come from the `promptdeck.suites` entry point group, keyed by the
prompt's full name.

## Stores

`sqlite:///path.db` needs nothing extra. `postgresql://…` needs `promptdeck[postgres]` and uses
the schema `promptdeck` unless the DSN says `promptdeck_schema=<name>`. Both pass the same
contract tests.
