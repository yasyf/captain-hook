---
name: bootstrapping-hooks
description: Sets up captain-hook (capt-hook) guardrails for a repo. Use when the user asks to "set up captain hook", "set up capt-hook", "set up hooks", "bootstrap capt-hook", "add guardrails", "enforce our conventions with hooks", "protect this repo", or "make Claude follow CONTRIBUTING.md".
argument-hint: "[repo path] (defaults to current project)"
allowed-tools: Read, Grep, Glob, AskUserQuestion, Write, Edit, Bash(uvx capt-hook:*, uvx --isolated capt-hook:*, capt-hook:*, git log:*, git diff:*, ls:*, find:*)
---

# Bootstrapping capt-hook Guardrails

Surveys a repository and sets up captain-hook (capt-hook) guardrails for Claude Code — blocking gates, advisory nudges, command blocks, and test-integrity checks mined from the repo's own docs, CI workflows, lint configs, and git history. Scaffolds the framework and enables the session reviewer up front (Step 1), then proposes categorized candidates for user approval before writing anything, then writes .claude/hooks/*.py with inline tests and verifies with capt-hook test — the captain-hook plugin registers every hook event, so nothing else needs wiring.

capt-hook is a declarative hook framework for Claude Code. Hooks are Python files in
`.claude/hooks/`, dispatched by the `bin/hook run <Event>` entries the captain-hook plugin
registers for every event. Each hook carries inline tests —
`tests={Input(...): Block() | Warn() | Allow()}` — run with `uvx --isolated capt-hook test`. Hooks are
always Python regardless of the target repo's language: conditions like `Command` and
`FilePath` are language-agnostic; only AST `lint` rules are Python-specific. The full
API reference, pattern catalog, and testing guide ship with the `authoring-hooks`
skill, which owns hook drafting (Step 6 delegates to it).

## Hard Rules

- **Survey and get approval before writing any hook.** Present candidates via `AskUserQuestion` (Step 4) and write only what the user selects.
- **Verify every deterministic hook with inline tests.** Each deterministic hook carries at least one firing `Input` and one `Allow()`, and `uvx --isolated capt-hook test` must pass before the final report. LLM hooks (`llm_gate`, `llm_nudge`, `prompt_check`) and signal-scored `nudge`s omit `tests=` unless gated by a required `contexts=` provider (in which case test the gate and use `Input(llm={"fire": False})` / `{"block": False}` to wire-test declines; never treat a stubbed verdict as proof of model judgment).
- **Propose `block` only for irreversible or destructive actions** (history rewrites, data deletion, deploys, secret leaks); default everything else to warn.
- **Delegate style guides whole to `translating-styleguides`.** Never write `StyleRule`s in this skill.

## Commands

```bash
uvx --isolated capt-hook init             # Step 1: scaffold, register the plugin, enable the reviewer
uvx --isolated capt-hook test             # Step 7: the ship gate; add --json when parsing
uvx --isolated capt-hook review disable   # turn the session reviewer off
```

## Workflow

Read each reference when its row applies; each holds those steps in full.

| When | Steps | Read |
|---|---|---|
| Starting, before running or proposing anything | 1. Locate + scaffold + pre-flight, 2. Survey the repo, 3. Mine candidates, 4. Propose via AskUserQuestion | [survey-and-propose.md](references/survey-and-propose.md) |
| The user has answered the Step 4 questions | 5. Clear the demo example.py, 6. Write hooks, 7. Verify, 8. Final report, then a worked mini-example | [write-and-verify.md](references/write-and-verify.md) |

## Delegating style guides

When the survey finds a style guide (`STYLEGUIDE.md`, a "Code style" section in
CONTRIBUTING/AGENTS/CLAUDE, `docs/style*.md`), this skill **never** writes `StyleRule`s
itself. If the user approves the category E option, invoke the `captain-hook:translating-styleguides`
skill via the Skill tool with the markdown path as args; it owns `style.py` end-to-end and
its enforcement report is appended to this skill's final report. If the Skill tool is
unavailable, read that skill's `SKILL.md` directly and follow it — both skills ship together.

## References

The capt-hook API reference, pattern catalog, and testing guide live in the
`authoring-hooks` skill's `references/` directory — Step 6 delegates drafting there, so
this skill carries none of its own.

This skill's own step references:

- [survey-and-propose.md](references/survey-and-propose.md) — Steps 1-4.
- [write-and-verify.md](references/write-and-verify.md) — Steps 5-8 and the worked mini-example.
