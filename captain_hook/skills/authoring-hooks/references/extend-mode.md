# EXTEND mode — broadening an existing hook

When the mined rule belongs inside a hook that already exists — the scanning-sessions
skill's overlap check matched an active hook whose stated intent the rule broadens —
you **amend that hook file**, never write a new one. The invoking skill hands you the
target hook file (in the watched repo's worktree, or a pack repo's clone for a pack
hook), the mined rule, and the verbatim correction.

- Extract per [Step 1 of a create](create-mode.md#1-restate-the-correction-as-a-rule) — rule sentence, offending shape, benign neighbor —
  except the offending shape is the case the hook currently **misses**.
- [FIX mode](fix-mode.md)'s location and identity rules apply unchanged: a pack hook is amended in
  the pack's own repo, and the message string stays **byte-identical** unless the
  broadening is the message itself or the message misses the [copy bar](the-bar.md).
- Tests, inside the hook's `tests = {...}`: one `Input` built from the newly covered
  shape, asserting the hook now fires (`Block(...)`/`Warn(...)` matching its
  severity); one `Allow()` on a benign neighbor of the new case. Every pre-existing
  test stays untouched and green — an existing test failing means the broadening is
  too broad; narrow the condition, never weaken a test.
- `uvx --isolated capt-hook test` green is the finish line, existing tests included
  (in a pack clone, the invoking skill verifies with the pack-kind command from its
  PR workflow instead).
