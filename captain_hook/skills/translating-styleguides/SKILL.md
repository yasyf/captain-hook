---
name: translating-styleguides
description: Translates a prose style guide into enforced captain-hook rules with inline tests. Use when the user says "enforce our style guide", "turn STYLEGUIDE.md into hooks", "make Claude follow our coding conventions", or when bootstrapping-hooks finds a style guide.
argument-hint: "[path to styleguide .md] (auto-detects STYLEGUIDE.md / CONTRIBUTING.md / CLAUDE.md when omitted)"
allowed-tools: Read, Grep, Glob, AskUserQuestion, Write, Edit, Bash(uvx capt-hook:*, uvx --isolated capt-hook:*, capt-hook:*, ls:*)
---

# Translating Styleguides

Translates a prose style guide (STYLEGUIDE.md, CONTRIBUTING style sections, CLAUDE.md conventions) into enforced captain-hook rules — AST Matcher StyleRules where the rule is mechanical, custom check() logic for complex-but-deterministic rules, LLM gates/nudges for semantic rules — each with inline tests synthesized from the guide's own good/bad examples, plus a final report of what is and is not enforced.

`styleguide()` is a substrate that ships zero rules. A rule is a `StyleRule` subclass:
the docstring is the message (`{violations}` substituted at fire time), `match` is a
`Matcher` composed from `captain_hook.style.matchers` (imported as `M`), the class name
is the identity (`NoNestedImports` → `no-nested-imports`), and inline `tests` make it
verifiable. `StyleDiffRule` flags constructs *introduced by this edit*. Rules are
change-scoped: the whole post-edit file is parsed, but only violations on edited lines
are reported. Each `styleguide(...)` call registers exactly one hook; severity
(warn vs `block=True`) is per call.

This skill turns a prose guide into `.claude/hooks/style.py` (deterministic rules) and
`.claude/hooks/style_llm.py` (semantic rules), then proves them with `uvx --isolated capt-hook test`.

## Hard Rules

- Every guide statement lands in the final report — Tier 4 (unenforceable) rows included,
  each with a one-line reason. Never silently drop a rule.
- Every Tier 1-2 rule carries inline `tests` with at least one firing and one allowing
  input. `uvx --isolated capt-hook test` must pass before you report.
- Do not write hook files before the user confirms the classification (Step 4).
- Default severity is warn. Propose `block=True` only where the guide says
  "never" / "forbidden", and only if the user opts in.

## Commands

```bash
uvx --isolated capt-hook test          # Step 7: must pass before you report
uvx --isolated capt-hook test --json   # one JSON record per test, for parsing
```

## Workflow

Read each reference when its row applies; each holds those steps in full.

| When | Steps | Read |
|---|---|---|
| Starting, through the user's confirmation | 1. Locate the guide, 2. Atomize the prose, 3. Classify each rule by tier, 4. Confirm with the user | [locate-and-classify.md](references/locate-and-classify.md) |
| The user confirmed the classification in Step 4 | 5. Write `style.py`, 6. Write `style_llm.py`, 7. Verify, 8. Enforcement report | [write-and-verify.md](references/write-and-verify.md) |
| You want a full worked case while classifying or writing | Six rules from a real STYLEGUIDE.md: tiers, both hook files, the report | [worked-example.md](references/worked-example.md) |

## References

- [references/matcher-reference.md](references/matcher-reference.md) — full `M.` surface, operators, terminals, validated recipes
- [references/tier-rubric.md](references/tier-rubric.md) — full tier criteria + 12-row classification table
- [references/llm-rule-patterns.md](references/llm-rule-patterns.md) — Tier 3 templates + cost controls
- [references/locate-and-classify.md](references/locate-and-classify.md) — Steps 1-4
- [references/write-and-verify.md](references/write-and-verify.md) — Steps 5-8
- [references/worked-example.md](references/worked-example.md) — six rules from a real STYLEGUIDE.md, end to end
