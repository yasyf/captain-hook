# Create mode — a new hook from a correction

## 1. Restate the correction as a rule

From the verbatim correction and its context, extract:

- **The rule**: one sentence in "never X" / "always Y before Z" / "use A not B" form.
  If the correction names one specific line, file, or test, it is task-scoped — stop
  and say so instead of writing a hook.
- **The offending shape**: the exact tool call or content the user corrected — a
  command line, a file edit, a stop-without-testing. This becomes the firing test.
- **A benign neighbor**: the closest input that must *not* fire — the same command
  with a safe flag, the same edit in a test file, an unrelated file. This becomes the
  `Allow()` test.
- **The slug**: a short snake_case name for the rule (`no_force_push`,
  `logger_not_print`) — it names the file `.claude/hooks/<slug>.py`.

## 2. Pick the primitive

Decide enforcement first, then shape — [pitfalls.md](pitfalls.md)
has the full decision rules and defaults:

| The rule is... | Primitive |
|---|---|
| A guard that must hold on **every** occurrence (safety, correctness) | `hook(..., block=True)` with structural command and target predicates; `Runs(...)` matches an argv prefix. Use `block_command` for textual conditions. |
| A command rule, advisory | `hook(Event.PostToolUse, only_if=[Runs(...)], ...)`; `warn_command` for textual conditions |
| A done-criterion to check once at stop ("run tests before stopping") | `gate(only_if=[...], skip_if=[RanCommand(...)])` |
| Advice worth surfacing once per session | `nudge` |
| A code-content rule needing AST precision | `lint()` |
| A whole style guide | delegate to the `captain-hook:translating-styleguides` skill |

Worked, test-passing code for each shape:
[pattern catalog](pattern-catalog.md).

## 3. Write the hook

Create `.claude/hooks/<slug>.py` containing exactly one registration. (When the
invoking skill names a target file instead — `bootstrapping-hooks` groups hooks by
category into `safety.py`, `quality.py`, ... — append the registration there.) Every
registration gets:

- `from __future__ import annotations` at the top.
- Structural conditions for commands: use `Runs(...)` for argv prefixes. For typed
  options or named operand roles, use a `CommandSchema` and compose predicates over
  its bound targets. Keep command grammar in the schema and policy in the hook.
- Shared path predicates for command targets, preserving the parser's `Word`
  provenance for quoting and expansion. Extend a missing shared operation instead
  of looping over argv, parsing flags, or replacing `$HOME` strings inside a hook.
- `FilePath`/`TestFile` scoping for file edits, with `skip_if` for the benign neighbor.
  Reserve regexes for textual conditions. The regex condition is
  `from captain_hook.types import Command`; top-level `captain_hook.Command` is the
  parsed-command class.
- A **message that meets the [copy bar](the-bar.md)**: the rule in one sentence, then the remediation
  naming the exact command or action. The verbatim correction goes in the PR body.
- Inline `tests = {...}` from Step 1: the offending shape expecting `Block(...)` or
  `Warn(...)` (match the chosen severity), the benign neighbor expecting `Allow()`.
  LLM hooks (`llm_gate`, `llm_nudge`) ship without `tests=` — their inline tests would
  only exercise a stubbed model. Exception: with a required `contexts=` provider, ship
  `tests=`, and use `Input(llm={"fire": False})` (or `{"block": False}`) to wire-test the
  judge-declines path; the default stub still always fires.

## 4. Verify

Run:

```bash
uvx --isolated capt-hook lint .claude/hooks/<slug>.py
uvx --isolated capt-hook test
```

A hook in a plugin pack runs `uvx --isolated capt-hook pack test <plugin root>` instead of
`test`. Each lint finding names its rule: rewrite the message to the [copy bar](the-bar.md), or replace
the hand-rolled code with the primitive the finding names. Add `--json` when parsing
results. Fix failures until green — debugging recipes in
[testing hooks](testing-hooks.md). Never weaken a test to pass; fix the
hook.

Lint clean and tests green is the finish line. The captain-hook plugin already registers every event, so
the new file is picked up on the next session — there is no settings step, whatever
event the hook targets.

## Worked mini-example

Correction received (verbatim): *"stop using pip — this repo is uv-only, you've done
this three times now"*, given right after `pip install requests` ran.

- Rule: use uv, not pip. Offending shape: `pip install requests`. Benign neighbor:
  `uv add requests`. Slug: `uv_not_pip`. Primitive: repeated tool-substitution
  correction, advisory: `hook(Event.PostToolUse, only_if=[Runs(...)], ...)`.

`.claude/hooks/uv_not_pip.py`:

```python
from __future__ import annotations

from captain_hook import Allow, Event, Input, Runs, Warn, hook

hook(
    Event.PostToolUse,
    only_if=[Runs("pip", "install")],
    message="This repo installs packages with uv. Run `uv add <pkg>`.",
    tests={
        Input(command="pip install requests"): Warn(pattern="uv add"),
        Input(command="uv add requests"): Allow(),
    },
)
```

`uvx --isolated capt-hook lint` is clean and `uvx --isolated capt-hook test` passes 2; the hook is
live from the next session — nothing to wire.
