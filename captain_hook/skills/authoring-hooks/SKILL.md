---
name: authoring-hooks
description: Drafts, fixes, or broadens one capt-hook (captain-hook) hook. Use when the user says "author a hook", "write a hook", "clean up this hook", "encode this correction as a hook", "fix this misfiring hook", "broaden this hook", or when bootstrapping-hooks or scanning-sessions delegates a hook.
argument-hint: "[the correction to encode — verbatim user text + context]"
allowed-tools: Read, Grep, Glob, Write, Edit, Bash(uvx capt-hook:*, uvx --isolated capt-hook:*, capt-hook:*, ls:*, git log:*)
---

# Authoring a Hook from a Correction

Drafts one capt-hook (captain-hook) hook from a durable correction — the user's verbatim feedback plus its context — as a new .claude/hooks/<slug>.py, or (FIX mode) amends a misfiring hook with a regression test reproducing the misfire, or (EXTEND mode) broadens a hook to a newly mined rule without weakening its tests. Picks the primitive (nudge for one-shot advice, gate for one-shot stop checks, hook(block=True) for enforcement), writes the narrowest condition, a message that states the rule then the remediation, and inline tests (one Input that fires, one Allow() on a benign neighbor), then proves the file with uvx --isolated capt-hook lint and test. Every hook change in any repo or plugin pack goes through this skill.

capt-hook is a declarative hook framework for Claude Code. Hooks are Python files in
`.claude/hooks/`, dispatched by the `bin/hook run <Event>` entries the captain-hook plugin
registers for every event. Each hook carries inline tests —
`tests={Input(...): Block() | Warn() | Allow()}` — run with `uvx --isolated capt-hook test`. This
skill turns **one durable correction** (the user's verbatim feedback plus the context it
fired in) into **one new hook file** `.claude/hooks/<slug>.py`. Full API:
[capt-hook API reference](references/capt-hook-api.md).

## Hard Rules

- **Read [references/pitfalls.md](references/pitfalls.md) before picking a primitive.**
  Every rule there is a shipped failure mode, not advice.
- **`gate()`/`nudge()` are one-shot nudges, never enforcement.** An always-enforcing
  guard is `hook(..., block=True)` (or `block_command`). Never use `gate()` for
  security or correctness.
- **Narrowest condition that captures the correction.** An over-broad condition
  re-fires on unrelated calls and erodes trust; misfire complaints get mined and turned
  into fix-PRs against your hook.
- Compose shared predicates before writing a handler. Read the command and target
  APIs in the [API reference](references/capt-hook-api.md). If an operation is missing,
  extend the reusable schema or predicate; keep the hook as a declaration of the rule.
- **Every deterministic hook ships inline tests** — one `Input` asserting the hook
  fires on the offending shape, one asserting it stays silent on a benign neighbor.
- **`uvx --isolated capt-hook test` must be green before the hook goes live.** Every event is
  already registered, so a hook file that fails at dispatch blocks the user's session;
  ship only what is proven to run. `test` and `pack test` also run `capt-hook lint` over
  the hook files, so a message or code shape that misses [the bar](references/the-bar.md) fails the run.
- **Every hook change goes through this skill**, whoever writes it and whichever repo or
  plugin pack it lands in. The finish step is the lint, and a hook that skips it fails
  the repo's `capt-hook test` or `pack test` in CI.

## Commands

```bash
uvx --isolated capt-hook lint .claude/hooks/<slug>.py   # the copy and code bar
uvx --isolated capt-hook test                           # inline tests, plus lint
uvx --isolated capt-hook pack test <plugin root>        # instead of `test` for a plugin-pack hook
```

## Pick the mode, then read its reference

Read the one reference that matches the input before writing anything; each holds that
mode's full steps.

| The input is... | Mode | Read |
|---|---|---|
| A durable correction (verbatim feedback plus context) | Create a new `.claude/hooks/<slug>.py` | [create-mode.md](references/create-mode.md) |
| A misfire complaint naming the target hook file, its registered name, and the misfire class | FIX: amend that hook with a regression test | [fix-mode.md](references/fix-mode.md) |
| A mined rule that broadens an active hook's stated intent | EXTEND: amend that hook without weakening its tests | [extend-mode.md](references/extend-mode.md), which also applies FIX mode's location and identity rules |

In every mode, read [the-bar.md](references/the-bar.md) before writing or rewording a
message, reason, hint, or rewrite note, or adding a registration; read its "Escape and
intent annotations" section when a hook skips on an escape, reads intent, blocks with
`confirm=`, or must refuse with no escape.

## References

- [capt-hook API reference](references/capt-hook-api.md) — events, primitives, conditions, event object, CLI.
- [Pattern catalog](references/pattern-catalog.md) — one validated hook file per taxonomy category.
- [Testing hooks](references/testing-hooks.md) — inline test format, fixtures, debugging recipes.
- [Pitfalls](references/pitfalls.md) — primitive-choice and dispatch failure modes; read before [Step 2](references/create-mode.md#2-pick-the-primitive).
