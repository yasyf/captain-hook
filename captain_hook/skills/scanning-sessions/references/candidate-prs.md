# 3-7. One PR per candidate

Follow [references/pr-workflow.md](pr-workflow.md) exactly:

1. **Overlap check → change shape → target + tree.** For a **create** candidate,
   screen the mined rule against every hook active in the watched repo before
   anything else: run `uvx --isolated capt-hook hooks` (one line per active hook —
   pack, home repo, source file, name, events, message; format in
   [review-cli.md](review-cli.md)) and read the repo-local
   `.claude/hooks/*.py` sources. Compare the candidate's `rule`, `sample_text`, and
   evidence quotes against hook names, source-file stems, and messages. The screen is
   offline — clone a pack repo only when a pack hook plausibly overlaps (read its
   full source there before deciding), at most one clone per run, reused as the PR
   workspace. Decide:

   | Finding | Outcome |
   |---|---|
   | An active hook already fires on the offending shape | Duplicate — logged skip; the candidate stays `watching` |
   | The rule is a bug-level fix or a clear broadening of a pack hook's stated intent, correct for **every** consumer of that pack | Edit — amend the hook in the pack's repo |
   | The rule overlaps an existing repo-local hook | Edit — amend it in the watched-repo worktree (no universality bar; the repo's hooks are its own) |
   | The rule overlaps a pack hook's domain but is repo-specific or preference-shaped | New repo-local hook |
   | Uncertain, on any axis | New repo-local hook — a wrong local hook harms one repo; a wrong pack PR ships to everyone |

   The universality bar's negative test: if the rule's justification cites anything
   about *this* repo — its tooling, conventions, directory names, or the user's
   phrasing of a preference — it is not universal. A pack edit's PR body must carry a
   one-sentence universality justification; if you cannot write that sentence, the
   rule is repo-local.

   Then the tree: a repo-local target (new hook or repo-local edit) gets a worktree —
   fetch, then `git worktree add` a `capt-hook/review/<rule-slug>` branch off
   `origin/<default>`. Any pack-targeted PR — a fix whose `show` output carries a
   `routing:` line, or a create-as-edit from the table above — gets a temp-dir clone
   of the target repo instead, per pr-workflow's "Cross-repo (pack) edit" section (a
   fix's branch is `capt-hook/review/pack-<slug>`; a create-as-edit keeps
   `capt-hook/review/<rule-slug>`).
2. **Draft** — invoke the `captain-hook:authoring-hooks` skill via the Skill tool, passing the
   verbatim correction, its context, and the worktree (or clone) path. For a new hook
   it picks the primitive, writes `.claude/hooks/<slug>.py` with inline tests (one
   firing on the offending shape, one `Allow()` on a benign neighbor), and runs
   `uvx --isolated capt-hook test`. For a **fix** candidate,
   invoke its FIX mode instead, passing the target hook file, the misfire class, and
   the verbatim complaint — it amends the hook and adds the mandatory regression test
   (silent on the misfiring input, still firing on the genuine case). For a
   **create-as-edit**, invoke its EXTEND mode, passing the matched hook file (in the
   worktree or clone), the mined rule, and the verbatim correction — it broadens the
   hook and adds the new test pair without touching existing tests.
3. **Verify** — run `uvx --isolated capt-hook test` in the worktree yourself (in a clone, the
   pack-kind verify command from the Hard Rules); green or the candidate is skipped
   this pass.
4. **PR** — slot-check the target repo first (`review slots --repo <target> --kind <kind>`,
   whatever repo Step 3 picked — the exact step lives in
   [pr-workflow.md](pr-workflow.md)), then commit the hook file, push
   the branch, `gh pr create` with the template body: the rule, the hook's behavior,
   and an Evidence section quoting each verbatim correction with its session id and
   date. A pack-targeted create-as-edit's body carries the universality
   justification per pr-workflow; a fix PR never needs one.
5. **Record** — `uvx --isolated capt-hook review update <ID> pr_open --pr-url <url>`, then remove
   the worktree. If that update fails with `no candidate with id <ID>` or a transition
   error like `rejected -> pr_open`, a concurrent judge pass regrouped the candidate
   (realistic when sessions share one review database) — **do not abort the run**.
   Re-run `uvx --isolated capt-hook review list --repo <key>` (`<key>` is the watched repo's
   key — the candidate's home even when the PR targeted a pack) and stamp the successor create
   candidate whose `rule` equals the branch's slug; if none exists (judge-retired),
   close the just-opened PR with the `gh pr close` command in
   [pr-workflow.md](pr-workflow.md) — an unstamped PR is invisible to
   `sync-prs` — then note the closed PR in the final report and continue.
