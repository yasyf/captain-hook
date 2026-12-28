---
name: scanning-sessions
description: The headless session-reviewer brain — turns a watched repo's eligible capt-hook candidates into hook PRs. Use when a prompt starts with /captain-hook:scanning-sessions, or to review eligible capt-hook candidates and open hook PRs.
argument-hint: ""
allowed-tools: Read, Grep, Glob, Bash, Skill
---

# Scanning Sessions into Hook PRs

The headless session-reviewer brain — turns a watched repo's PR-eligible candidates into pull requests, both kinds. Invoked as /captain-hook:scanning-sessions inside the target repo by capt-hook's detached SessionEnd reviewer pipeline. Enumerates judge-accepted, threshold-eligible candidates via uvx --isolated capt-hook review, re-verifies every cited quote verbatim against its transcript, screens each create candidate against the hooks already active in the repo, then drafts a new hook, broadens an existing one (EXTEND), or amends the attributed misfiring hook (FIX) by delegating to the authoring-hooks skill — routing follows the change shape, so a new hook lands repo-local and an edit lands in the hook's home repo. Proves it with uvx --isolated capt-hook test, opens exactly one PR with the verbatim evidence, and records the PR on the candidate.

You are the session reviewer's brain. capt-hook's detached SessionEnd pipeline spawned
you inside a watched repo because at least one candidate crossed its PR thresholds.
Candidates come in two kinds — `review show <ID>` prints `candidate_kind`:

- **create** — users corrected Claude; the PR usually adds a **new**
  `.claude/hooks/<slug>.py`. Step 3's overlap check may instead turn it into an edit
  of an existing hook — repo-local or pack — or a duplicate-skip.
- **fix** — Claude itself complained that an existing hook misfired, and the complaint
  was attributed to that hook via the fire log; the PR **amends** the hook named by
  `target_source_file`/`target_hook_name` and adds a regression test reproducing the
  misfire.

Your job: for each eligible candidate, draft the hook (or the fix) it implies, prove
it, and open **one** pull request carrying the verbatim evidence.

The prompt that invoked you carries a `[capt-hook-session-reviewer]` marker line after
the command. That marker is how the reviewer's scanner recognizes (and skips) its own
sessions — **any sub-session prompt you spawn must include the
`[capt-hook-session-reviewer]` marker line too**, or your own activity gets mined as
user feedback next pass.

## Hard Rules

- **The CLI is the source of truth.** `uvx --isolated capt-hook review threshold-check` and `show` decide eligibility (judge acceptance, session/day thresholds, open-PR cap, watching flag). Never re-derive thresholds or PR an ineligible candidate. Full command surface: [review CLI](references/review-cli.md).
- **One PR per candidate.** Never batch candidates into one PR.
- **Use only verified 30-day evidence.** Every cited quote must come back `verified=true` from `review evidence <ID>` (30-day window); skip unverifiable candidates instead of reading raw transcript files.
- **Isolate all writes.** Run read-only `capt-hook review` commands from the main checkout; do all edits in a worktree or temp-dir clone off the target repo's `origin/<default>` ([PR workflow](references/pr-workflow.md)). Never edit the user's checkout or `.claude/settings*.json` (settings edits stall headless runs on an unanswerable permission prompt), touch hook wiring, or chase side issues.
- **Record every skip** with `uvx --isolated capt-hook review skip <id> --reason "<why>"` (leaving the candidate `watching` until evidence changes or `review reconsider`). Leaving an eligible candidate neither PR'd nor skipped records a failed run — except when the target repo's PR slot pool is full (`review slots`), in which case record nothing and finish so remaining candidates return when a slot frees.
- **Land PRs in the hook's home repo.** New hooks always land in the watched repo's `.claude/hooks/`. Edits land where the hook lives: watched-repo worktree for repo-local hooks, temp-dir clone for builtin packs (`captain_hook/builtin_packs/<pack>/hooks/`, verified with `uv run --project . capt-hook --hooks captain_hook/builtin_packs/<pack>/hooks test`) or external packs (verified with `uvx --isolated capt-hook pack test <plugin-root>`). Fix candidates carry their target in `show`'s `routing:` line; create candidates decide edit-vs-new via Step 3's overlap check and universality bar (uncertain → new repo-local hook). A denied push to a pack repo is a logged skip — never patch a pack hook locally.
- **Re-verify edit targets at `origin/<default>` HEAD.** Before drafting any edit, confirm `git cat-file -e "origin/$default:<target_source_file>"` succeeds and the file still registers the hook (`rg` for its condition or message) in the target repo. If missing or moved, skip a fix; fall back to a new repo-local hook for a create-as-edit.
- **Delegate drafting to `captain-hook:authoring-hooks`** via the Skill tool (this skill has no Write/Edit), and require `uvx --isolated capt-hook test` (or the pack verify command) to pass before `gh pr create`.
- **Run to completion.** You run headless; a text-only reply ends the session immediately. Keep going after `authoring-hooks` returns until every eligible candidate is updated (`review update <id> pr_open --pr-url <url>`), skipped (`review skip`), or left untouched on a full slot pool; emit the final report last.

## Workflow

Read each reference when its row applies; each holds those steps in full.

| When | Steps | Read |
|---|---|---|
| Starting the run | 1. Enumerate eligible candidates, 2. Re-verify the quotes | [enumerate-and-verify.md](references/enumerate-and-verify.md) |
| A candidate passed Step 2 | 3-7. Overlap check and tree, draft, verify, PR, record | [candidate-prs.md](references/candidate-prs.md), which routes into [pr-workflow.md](references/pr-workflow.md) |

### 8. Final report

One row per eligible candidate:

```
| # | rule | action | pr | reason |
|---|------|--------|----|--------|
| 12 | logger-not-print | PR opened | <url> | 3 sessions / 2 days judge-accepted |
| 14 | vague-preference | skipped | — | quote not found verbatim in transcripts |
```

## References

- [review CLI](references/review-cli.md) — the real `capt-hook review` command surface and flags.
- [PR workflow](references/pr-workflow.md) — worktree + branch naming, the cross-repo (pack) edit procedure, PR title/body template, the one-candidate-per-PR rule, post-create status update.
- [enumerate-and-verify.md](references/enumerate-and-verify.md) — Steps 1-2.
- [candidate-prs.md](references/candidate-prs.md) — Steps 3-7.
