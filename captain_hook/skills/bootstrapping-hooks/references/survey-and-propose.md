# Steps 1-4: scaffold, survey, mine, propose

## 1. Locate + scaffold + pre-flight

Resolve the target repo (argument path, else current project). Inspect what's already set up:

```bash
ls .claude/hooks/ 2>/dev/null
grep -lq 'captain-hook' .claude/settings.json 2>/dev/null && echo COMMITTED || echo FRESH
```

Then scaffold up front, so the framework and the session reviewer are live before you propose
anything. Run `uvx --isolated capt-hook init` in every repo. It scaffolds `.claude/hooks/`, registers the
captain-hook plugin in `.claude/settings.json` (the plugin wires every hook event), installs
the skills, and **enables the session reviewer** (watching this repo; it mines ended sessions
and opens hook PRs — `uvx --isolated capt-hook review disable` to stop).

If capt-hook hooks already exist under `.claude/hooks/`, switch to **additive mode**: never
overwrite existing hook files; new categories go in new files, and the Step 4 menu only offers
candidates not already covered.

## 2. Survey the repo

Read, in order of signal density:

1. `CONTRIBUTING.md`, `AGENTS.md`, `CLAUDE.md`, `STYLEGUIDE.md` (and `docs/` equivalents), `README.md` — explicit rules ("never X", "always Y before Z", "use A not B").
2. `.github/workflows/*.yml` — the exact test/lint job commands become gate skip-conditions.
3. Lint configs — `pyproject.toml [tool.ruff]`, `.ruff.toml`, `.eslintrc*`, `biome.json`, `.golangci.yml`, `.pre-commit-config.yaml`.
4. Task runners — `Makefile`, `justfile`, `package.json` scripts — to learn the *exact* test/lint commands the repo uses.
5. Incident archaeology. Run:

```bash
git log --oneline -50
git log -i --grep="revert\|undo\|accidentally" --oneline -20
```

Repeated "fix lint" commits suggest a lint gate; a revert of a force-push suggests a command block.

## 3. Mine candidates

Map every signal onto the taxonomy below. Record per candidate: the **source quote**
("CONTRIBUTING.md: never force-push to main"), the **category**, the **primitive**, and a
**proposed severity**. Drop nothing silently — weak candidates go in the menu marked as such.

| Category | Repo signals | Primitive |
|---|---|---|
| A. Command safety | "never run X", destructive ops (`rm -rf`, db reset, deploy, force-push), tool substitutions ("use uv not pip") in docs; reverts in git log | `block_command` / `warn_command`; `@on` + `evt.command.q` for compound commands (curl-pipe-sh) |
| B. Code quality | lint configs, "use logger not print", banned imports/idioms in docs | `hook(only_if=[Content(...)])`, `lint()`, `nudge(signals=...)`, `llm_gate` escalation |
| C. Test integrity | `tests/` dir + CI test job; "never skip tests", coverage rules | `gate(only_if=[TouchedFile], skip_if=[RanCommand])`; `prompt_check` on test-file edits |
| D. Workflow rituals | CONTRIBUTING rituals ("run make lint before pushing", "update CHANGELOG"), multi-step done-criteria | `gate` on `PreToolUse` + `Runs("git", "push")`; `workflow()` for ordered checklists |
| E. Styleguide rules | `STYLEGUIDE.md`, style sections in CONTRIBUTING/AGENTS/CLAUDE | **delegate to `translating-styleguides`** |

Worked code per category: the pattern catalog in the `authoring-hooks` skill
(`references/pattern-catalog.md` there).

## 4. Propose via AskUserQuestion

One question per non-empty category (batch up to 4 per AskUserQuestion call), with
`multiSelect: true`. Each option is one concrete hook; its description carries the source quote
and the proposed primitive + severity. Then one final severity question:

- "Block all approved gates"
- "Warn-only everywhere"
- "Decide per hook (use the proposed severities)"

If a styleguide-like markdown was found, category E is a single option: **"Translate `<file>`
into enforced style rules (runs the translating-styleguides skill)"**.
