# Steps 5-8: write, verify, report

## 5. Clear the demo example.py

Scaffolding already ran in Step 1. If that `init` created the demo `.claude/hooks/example.py`,
delete it once you've drafted the real hooks (Step 6) — the approved hooks replace it. (In a repo
that already had its own `.claude/hooks/`, `init` leaves those files untouched and only adds
`example.py` if it was absent; clear it the same way.)

## 6. Write hooks

One file per approved category: `safety.py`, `quality.py`, `testing.py`, `workflow.py`
(+ `style.py`, owned end-to-end by `translating-styleguides`). Drafting is delegated:
for each approved hook, invoke the `captain-hook:authoring-hooks` skill via the Skill tool, passing

- the **source quote, verbatim** (it grounds the rule and goes in the PR body; the hook
  message itself states only the rule and the remediation),
- the approved **primitive and severity** from Step 4,
- the surveyed repo's *exact* commands (e.g. `make test` vs `uv run pytest` vs
  `npm test`) for messages and `RanCommand` argv tokens,
- the **target category file** so related hooks stay grouped.

`authoring-hooks` owns the rest — primitive-choice pitfalls, the narrowest matching
condition, inline tests (at least one firing `Input` and one `Allow()`), and the
pattern catalog its drafts copy from. If the Skill tool is unavailable, read that
skill's `SKILL.md` directly and follow it — both skills ship together.

## 7. Verify

Run:

```bash
uvx --isolated capt-hook test
```

Add `--json` when parsing results (one JSON record per test). Fix failures until green —
debugging recipes in the `authoring-hooks` skill's `references/testing-hooks.md`. Never
weaken a test to pass; fix the hook.

Green is the ship gate. There is no wiring step: `init` enabled the captain-hook plugin in
Step 1, and the plugin registers every hook event, so the approved hooks are live from the
next session — whatever events they target.

## 8. Final report

Output a markdown table plus a declined list:

```
| hook                    | file        | primitive     | severity | source                       | tests |
|-------------------------|-------------|---------------|----------|------------------------------|-------|
| no-force-push           | safety.py   | block_command | block    | CONTRIBUTING.md "never ..."  | 3     |
| tests-before-stop       | testing.py  | gate          | block    | CI: uv run pytest            | 3     |

Declined: <candidates the user rejected, with their source quotes>
```

Close with next steps: `uvx --isolated capt-hook logs --tail 50` to inspect live firings, and tune
`max_fires` on any hook that nags. Note that Step 1 also armed the **session reviewer** — it now
watches this repo, mines your ended sessions for durable corrections, and opens hook PRs
automatically; `uvx --isolated capt-hook review disable` turns it off.

## Worked mini-example

Survey of a fictional repo finds two signals:

- CONTRIBUTING.md: "always run `make lint` before pushing"
- README.md, Setup: "this repo uses uv, not pip"

Step 4 proposes two options — category D: *lint-before-push gate (block)*, category A:
*warn on pip install (warn)*. The user approves both; each is drafted by the
`authoring-hooks` skill. The pip warning goes in `safety.py` (pattern catalog,
category A). The gate goes in `.claude/hooks/workflow.py`:

```python
from __future__ import annotations

from captain_hook import Allow, Block, Event, Input, RanCommand, Runs, Tool, gate

gate(
    "CONTRIBUTING.md requires `make lint` before pushing.",
    events=Event.PreToolUse,
    only_if=[Tool("Bash"), Runs("git", "push")],
    skip_if=[RanCommand("make", "lint")],
    tests={
        Input(command="git push origin main"): Block(pattern="make lint"),
        Input(command="git status"): Allow(),
    },
)
```

`uvx --isolated capt-hook test` confirms:

```
  PASS  workflow:gate_50b992e3:Input(command='git push origin main', ...)
  PASS  workflow:gate_50b992e3:Input(command='git status', ...)

2 tests: 2 passed, 0 failed, 0 errors, 0 skipped
```

Report row:

```
| lint-before-push | workflow.py | gate | block | CONTRIBUTING.md "always run make lint before pushing" | 2 |
```
