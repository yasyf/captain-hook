# Steps 5-8: write, verify, report

## 5. Write `.claude/hooks/style.py` (Tiers 1-2)

One `StyleRule` / `StyleDiffRule` per rule. Anatomy:

- **Class name** from the rule statement: `NoMutableDefaults`, `UseComprehensions`.
- **Docstring** = condensed guide prose + `{violations}` + a citation line, e.g.
  `(STYLEGUIDE.md "Error Handling")`. Open with a newline after `"""`; the runner
  normalizes indentation with `inspect.cleandoc`.
- **`match`** = a composed `M.` expression, or **`check()`** override for Tier 2
  (yield `Violation(line, label)`). Full matcher surface and recipes:
  [references/matcher-reference.md](matcher-reference.md).
- **`label`** = a short fixed string or `node -> str` callable; omitted, nodes are
  labeled by bound name falling back to `ast.unparse`.
- **`tests`** = inline tests (synthesis procedure below).

Module-level helper functions for `check()` rules live in the same file, above the
classes. Group rules into one `styleguide(...)` call per severity batch:

```python
styleguide(NoBroadExcept, NoMutableDefaults, NoNestedImports, UseComprehensions)
styleguide(NoSqlStrings, block=True, only_if=[FilePath("api/**/*.py")])
```

The built-in guards always apply — `Tool("Edit|Write")`, `FilePath("*.py")`, test files
skipped; `only_if` / `skip_if` narrow from there.

**Test synthesis** when the guide has no code examples:

1. Restate the rule as a predicate over a single construct ("a function parameter
   whose default is a mutable literal").
2. Write the **minimal violating snippet** — at most 5 lines, exactly one construct,
   syntactically complete — as `Input(file="app.py", content=...): Warn()` (or
   `Block()` matching the chosen severity).
3. Write the **minimal compliant twin**, differing only in the one property the rule
   tests, as `Allow()`. Never use a snippet that trips a *different* rule in the same
   `styleguide()` call.
4. For `StyleDiffRule`s, the pair needs `old=`: violating = construct present in
   `content` but absent from `old`; compliant = construct already in `old`
   (pre-existing, must not fire).

When the guide *does* have Good/Bad fences, use them, trimmed to the smallest fragment
that still parses and trips only the rule under test. Add `Warn(pattern=...)` asserting
a distinctive word from the docstring.

Inline-test vocabulary (`from captain_hook import Allow, Block, Input, Warn`):

| Piece | Meaning |
|---|---|
| `Input(file=, content=)` | A Write of `content` to `file` (whole file counts as changed) |
| `Input(file=, old=, content=)` | An Edit replacing `old` with `content` (needed by diff rules) |
| `Warn()` / `Block()` | Hook must warn / block; `pattern=` regex-matches the message |
| `Allow()` | Hook must stay silent |

## 6. Write `.claude/hooks/style_llm.py` (Tier 3)

Write `llm_nudge` / `llm_gate` / `prompt_check` registrations using the templates and
cost controls in [references/llm-rule-patterns.md](llm-rule-patterns.md)
(static `only_if` narrowing, `max_fires`, `model="small"` default; `Signal` fields are
keyword-only). Omit inline `tests` on LLM hooks — `capt-hook test` still verifies the
registrations import cleanly.

## 7. Verify

Run: `uvx --isolated capt-hook test` (add `--json` when parsing). Iterate until green.

**Gotcha:** all rules in one `styleguide()` call merge their tests onto a single hook,
and every `Input` runs through the *whole* styleguide. A failing test usually means the
input trips a sibling rule — shrink it to a single construct that trips exactly one rule.

New events need no wiring: the captain-hook plugin registers every event, so once the
tests are green the new rules are live from the next session.

## 8. Enforcement report

Final output — one row per atomized rule, in guide order. When this skill was invoked
by bootstrapping-hooks, append the table to its report:

```
| § / rule (verbatim stem)            | tier | enforcement              | severity | tests |
|-------------------------------------|------|--------------------------|----------|-------|
| Error Handling / "No broad except"  | 1    | style.py::NoBroadExcept  | warn     | 3 ok  |
| Core 6 / "Minimal changes"          | 3    | style_llm.py llm_nudge   | nudge    | —     |
| Core 7 / "Match surrounding code"   | 4    | NOT ENFORCED — needs project-wide judgment per edit |
```

Tier 4 rows are never dropped.
