# FIX mode — amending a misfiring hook

When the input is a **misfire complaint** instead of a correction — the scanning-sessions
skill hands you a fix candidate carrying the target hook file, the hook's registered
name, the misfire class, and Claude's verbatim complaint — you **amend the existing
hook file**, never write a new one.

A pack hook is amended in the **pack's own repo**: the invoking skill hands you a
clone and the hook file's path there (`captain_hook/builtin_packs/<pack>/hooks/…` for a builtin
pack), never a copy under the watched repo's `.claude/hooks/`. Keep the hook's message
string **byte-identical** unless the amendment is the message itself or the message misses
the [copy bar](the-bar.md) — fire history and complaint attribution key on a hash of the message, so a
reword orphans both, but a message that fails the lint is rewritten in the same change. The
regression matrix lives inline on the hook: the amended file's `tests = {...}` is
where the misfire and genuine-case pairs go, never a separate test file.

## 1. Reproduce the misfire

From the complaint and its context, extract the **offending input**: the exact tool
call or content the hook wrongly fired on (for a re-fire, the repeat occurrence the
hook should have stayed silent on). Also extract the **genuine case**: the input the
hook exists to catch — read it off the hook's current inline tests and message. If you
cannot state the offending input precisely, stop and report the candidate as
unreproducible instead of guessing.

## 2. Pick the narrowest amendment

In order of preference:

| Misfire shape | Amendment |
|---|---|
| The condition matches calls outside the rule's intent | **Tighten the condition** — use structural command or target predicates, scope with `FilePath`/`TestFile`, add a `skip_if` carve-out |
| The hook re-fires on content it already fired on (`max_fires` too high, no per-turn guard) | **Add a re-fire guard** — lower `max_fires`, or `skip_if` on the already-satisfied state |
| The hook re-fires because it greps stale transcript text instead of live state | **Switch to live state** — read the event object (`evt.tasks`, `evt.ctx`) instead of transcript text |
| The rule is real but blocking is disproportionate | **Demote `block=True` → `Warn`** (or `block_command` → `warn_command`) |
| The rule no longer holds at all | **Remove the registration** (and say so in the PR body) |

An amendment that changes a shared helper's result reaches every hook importing it. Run `ccx code symbol --callers` on the helper first. If another hook relies on the old result, leave the helper alone and add one that only the amended hook calls.

## 3. Write the regression test

Every fix ships a regression test reproducing the misfire inside the hook's
`tests = {...}`:

- one `Input(...)` built from the **offending input**, asserting the amended hook
  stays silent: `Allow()`;
- one `Input(...)` for the **genuine case**, asserting the hook still fires
  (`Block(...)`/`Warn(...)` matching its severity).

A fix without the silent-on-misfire test is not done — that test is what stops the
same complaint from being mined again next session.

## 4. Verify

`uvx --isolated capt-hook lint` must be clean and `uvx --isolated capt-hook test` green, existing tests included. Never delete or weaken
the hook's existing tests to make the amendment pass; if the genuine-case test now
fails, the amendment is too broad — go back to Step 2. No settings wiring changes:
the file is already dispatched.
