# Steps 1-4: locate, atomize, classify, confirm

## 1. Locate the guide

Use the argument path when given. Otherwise glob, in order: `STYLEGUIDE.md`,
`docs/STYLEGUIDE*.md`, then style/conventions sections of `CONTRIBUTING.md`,
`AGENTS.md`, and `CLAUDE.md`. Follow `@file` includes — an `AGENTS.md` line reading
`@STYLEGUIDE.md` pulls that whole file into scope, so read the target too.

## 2. Atomize the prose

Walk the markdown heading by heading. Each imperative statement ("never X",
"prefer Y over Z", "every A needs B") is one candidate rule. Record per candidate:

- the section heading (it becomes the citation in the rule docstring),
- the verbatim prose stem (it anchors the report row),
- any `# Good` / `# Bad` fenced code examples — these become inline tests.

## 3. Classify each rule by tier

Full criteria and a 12-row worked classification: [references/tier-rubric.md](tier-rubric.md).
Condensed:

- **Tier 1 — declarative Matcher.** The violation is a property of one AST node
  (possibly with ancestry/sibling context) expressible by composing the matcher
  vocabulary: `M.kind / M.calls / M.kwarg / M.ref / M.named / M.annotated /
  M.under / M.child_of / M.following`, the prebuilt constants (`M.imports`,
  `M.control_flow`, ...), `& | ~`, and `.where()`. Litmus: can you state it as
  "a node that IS x AND/UNDER y"?
- **Tier 2 — custom `check()`.** Deterministic on the tree but needs cross-node
  aggregation, counting, statement ordering, or body-shape analysis. Matchers still
  serve as selectors inside (`M.func.over(change.tree)`). Rules about *comments* or
  formatting are not in the AST — use string-mode `lint(fn: (content: str) -> list[str])`.
- **Tier 3 — LLM.** Requires judging intent, scope, naming quality, or "is this
  justified?". `llm_nudge` by default (advisory); `llm_gate` only when the guide says
  "never"; `prompt_check` when the judgment is over an old → new diff.
- **Tier 4 — unenforceable.** Needs context no hook event carries (project-wide
  consistency, review-time aesthetics, PR/process rules), or an LLM hook would fire on
  every edit at prohibitive cost. Goes in the report with a reason.

Non-Python repos: Tiers 1-2 are unavailable (AST rules parse Python only). Degrade to
`hook(Content(r"..."))` regex rules or Tier 3, and say so in the report.

## 4. Confirm with the user

One `AskUserQuestion`. Put the rule → tier table in the question text. Options:

1. **Enforce all as proposed (warn)** — every Tier 1-3 rule, warn severity.
2. **Enforce all, block Tier 1** — Tier 1 rules get their own `styleguide(..., block=True)` call.
3. **Let me adjust** — follow up rule by rule.
4. **Tier 1-2 only (no LLM hooks)** — skip `style_llm.py` entirely.
