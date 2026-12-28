# The Bar

`capt-hook lint` (run automatically by `capt-hook test` and `pack test`) enforces this bar mechanically.

**Copy bar** (every message, reason, hint, and rewrite note):
- At most two sentences (the rule, then the remediation) and at most 300 characters. Verbatim data the hook must deliver goes in a fenced block exempt from the bar; text outside the fence still meets it.
- A block names the exact command or action to run instead; a nudge names the one verb to run. Put commands, paths, and flags in `backticks`.
- No quoted user/owner messages, provenance citations (`User feedback <date>: '...'`), record/PR/issue/session/commit ids (`R624`, `ruling 8B`, `#24918`, `37768ef4`), dates, times, token counts, narrative (`first seen`, `has not replied`, `what went wrong last time`), or interpolated prompt text / LLM-judge `{reasoning}`. Any unavoidable time is Pacific.

**Code bar** (every registration):
- One hook enforces one rule. Prefer declarative primitives (`rewrite_command`, `block_command`, `warn_command`, `nudge`, `gate`, `llm_gate`, `llm_nudge`, `lint`, `approve`, `deny`) over `@on`, reserving `@on` for runtime logic.
- Match commands structurally (`Runs(...)`, `evt.command.q`, an ast-grep `rewrite_command` pattern), not via regex or `shlex.split` over the raw command line.
- Read session history through `evt.ctx.t`, `RanCommand`, `UsedTool`, `UsedSkill`, `ReadFile`, or `TouchedFile`, never by opening transcript files.
- No try/except fallbacks or broad `except`; the dispatcher records a raising hook's fault.
- Zero comments except `TODO`, `WORKAROUND:`, and `# capt-hook: no-escape <reason>`.
- Inline `tests = {...}`: at least one firing `Input` and one benign neighbor expecting `Allow()`.
- Read escapes and intent through `Annotated(...)` or `evt.annotations` (never hand-parsing `# ccx:raw`, `tooling-lane:`, or `CAPT_HOOK_CCX_RAW`), and offer only the live escapes (`# ccx:raw`, `CAPT_HOOK_CCX_RAW=1`, or a `ccx:` line).
- Blocking hooks name an escape (`skip_if=[Annotated(<key>)]`, `confirm=Confirm(rule=...)`, or both); only security, merge, and session guards block with neither, and a deliberate refusal on a dispatch or read carries `# capt-hook: no-escape <reason>`.

## Escape and intent annotations

One notation carries every escape hatch and intent marker. `evt.annotations` maps `ccx:<key>[=<value>]`
tokens from three carriers: a real comment on a Bash command (`gt submit  # ccx:raw`; quoted text and
heredoc bodies never count), a whole `ccx: key=value ...` line in an Agent or Task prompt or in Skill
args, and `CAPT_HOOK_CCX_RAW` set to `1`, `true`, or `yes` for `raw`; any other value, `0` included,
contributes nothing. Keys in use: `raw` (run the command as written), `tooling-lane=<key>` (this
dispatch is the tooling lane for `<key>`), and
`role=<fix|helper|reader|watch|export|evidence|handoff|comms|triage>` (a lane's job).

`# ccx:raw` is the single command escape. `# root:raw` and the bare `tooling-lane: <key>` prompt line
are retired; a hook neither honors nor offers them.

- Skip on an annotation with `skip_if=[Annotated("raw")]`. `Annotated("role", "evidence",
  scope="session")` reads only the session's dispatch prompt, so a command can never claim a role.
- Route a block that tends to misfire through TypeSafe Jev with `confirm=Confirm(rule="<the one
  sentence the block protects>")` on `hook(...)` or `evt.block(...)`. The block lands only when Jev
  confirms the match; otherwise the call runs, with a one-line note when the check failed. Stub the
  answer in inline tests with `decide=CONFIRMED` or `decide=UNCONFIRMED`.
- `capt-hook lint` flags hand-parsed escapes, a message that offers a retired escape or a
  `CAPT_HOOK_CCX_RAW` value other than `1`, `true`, or `yes`, and a blocking hook on Agent, Task,
  Skill, Read, Grep, or Glob that carries neither an `Annotated` escape nor `confirm=`.
- A refusal that must have no way through, such as a block whose message names the exact line to
  add, carries `# capt-hook: no-escape <reason>` on its `@on(...)` decorator or `hook(...)` call,
  on any line the call spans. The lint skips that hook, and `capt-hook lint` and `capt-hook test`
  list it with its reason. A marker with no reason is itself a finding and exempts nothing.

The history behind a rule (who asked for it, when, after which incident) belongs in the
PR body and the commit message. The agent reading a hook message needs the rule and the
next action, nothing else.
