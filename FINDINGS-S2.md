# S2 Findings: `capt-hook` on `pi`

**Branch:** `pi-spike` in `captain-hook`
**Verified against:** `pi` `1.10.0` (`@earendil-works/pi-coding-agent`), `cc-transcript` `14.48.0`, `cc-context` `0.96.66`, `cc-notes` `0.82.9`, `cc-unichat` `standing.py` + `run_inbox.py`

## Summary

Existing `capt-hook` packs run unchanged under `pi` `1.10.0`.

- **Adapter + extension + transcript reader shipped on `pi-spike`:** `PiAdapter` (`captain_hook/harness/pi.py`), pi v3 JSONL translator (`captain_hook/harness/pi_transcript.py`), persistent stdio worker (`captain_hook/harness/pi_worker.py`), and `pi-plugin/` (`pi-plugin/package.json` + `pi-plugin/extensions/capt-hook.ts`).
- **Inline pack tests (`provider="pi"`):** `1,169 / 1,169` passed with zero edits to any pack (`cc-context` `862/862`, `cc-notes` `296/296`, `cc-unichat` `11/11`), plus `26 / 26` unit/transcript/worker tests in `tests/test_harness_pi.py`.
- **Live `pi` `1.10.0` session proof:** In one live session with unmodified `cc-context` `0.96.66` and local `.claude/hooks/`, all five hook paths fired end-to-end: `UserPromptSubmit` context injection (`input` -> `deliverAs: "nextTurn"`), real `cc-context` `cat big.py` -> `ccx code read big.py --full` rewrite (`tool_call` in-place `event.input` mutation), `PreToolUse` block, `PostToolUse` context injection, and `Stop` continuation (`agent_before_settle` returning `continue: true`, settling once).
- **Warm latency:** `9–12 ms` p50 round-trip (`8.6–11.9 ms` inside Python, `< 0.5 ms` Node<->Python NDJSON overhead) via one persistent `pi_worker` per `pi` process, vs `454 ms` median for cold one-shot CLI dispatch.
- **Deletable code if `pi` were the only harness:** ~`42,500` lines across the Go daemon (`capt-hookd`), macOS helper (`Captain Hook.app`), launcher shims, multi-harness adapters, and Claude-specific plugin/process glue.

---

## Architecture & Placement

### Why `pi-plugin/` lives inside `captain-hook`

`pi` packages are npm/git directories whose `package.json` declares `"keywords": ["pi-package"]` and `"pi": { "extensions": [...] }`. Putting `pi-plugin/` beside `.claude-plugin/` and `.cursor-plugin/` keeps the extension wire contract locked to `PiAdapter` in one repo, while remaining loadable via `pi -e ./pi-plugin` or `pi install`.

### Why a persistent stdio `pi_worker` instead of `capt-hookd`

`capt-hookd` exists because Claude Code spawns a fresh short-lived subprocess (`bin/hook`) on every single hook event; without a system daemon, every tool call would pay Python startup (~`454 ms`). `pi` extensions are already long-lived inside the `pi` Node.js process (`session_start` -> `session_shutdown`). Spawning one persistent `python -m captain_hook.harness.pi_worker` child over NDJSON stdio:

- Keeps `ProductRuntime` warm in memory (same `ThreadPoolExecutor` + `async_=True` background execution model as `worker/service.py`).
- Gives `9–12 ms` warm round-trip with zero sockets, launchd services, macOS app bundles, or launcher tamper-repair code.
- Completely avoids touching the running `capt-hookd` / `Captain Hook.app`.
- Keeps `pi` startup free of Python import cost until the first hook fires (lazy spawn), though `session_start` currently spawns it immediately (`~607 ms` once per session).

---

## Event Mapping: Claude Code (`Event`) vs `pi` `1.10.0`

Every variant of `captain_hook.types.Event`:

| `capt-hook` `Event` | `pi` `1.10.0` event | Fit | Notes & Gaps |
|---|---|---|---|
| `PreToolUse` | `tool_call` | **Clean** | Block via `{ block: true, reason }`. Input rewrite via in-place mutation of `event.input` (confirmed in S0 and live run: `validateToolArguments` clones `toolCall.arguments` into `validatedArgs`, which `tool_call` and `tool.execute()` share). **Caveat:** `tool_execution_start` and the persisted assistant `toolCall` in JSONL keep the original unmutated arguments, while `tool.execute()` and `tool_result` receive the rewritten input. `additionalContext` has no return field on `tool_call`, so the extension stashes it by `toolCallId` and appends it in `tool_result`. |
| `PostToolUse` | `tool_result` (`isError: false`) | **Clean** | Context injection appends a `{ type: "text" }` block to `event.content` while preserving `details`, `structuredContent`, and `isError`. **Gap:** Claude Code supports a post-hoc `decision: "block"` feedback field on `PostToolUse`; `pi`'s `tool_result` cannot un-run a tool and only modifies the returned result content / `isError`. |
| `PostToolUseFailure` | `tool_result` (`isError: true`) -> dispatched as `tool_result_error` | **Clean** | `PiAdapter` normalizes `Bash` error exit codes from `structuredContent.exit_code` / `details.exitCode` / trailing `Command exited with code N` into Claude's `Exit code N\n...` format so hooks like `cc-notes/redirect.py` match unchanged. Note: `pi` does **not** emit `tool_result` when `tool_call` blocks a call (matching Claude Code's `PreToolUse` deny). |
| `UserPromptSubmit` | `input` | **Clean** | Block via `{ action: "handled" }` + `ctx.ui.notify(reason)`. Context injection via `pi.sendMessage(..., { deliverAs: "nextTurn" })` when idle (`agent-session.js` injects `_pendingNextTurnMessages` into the starting turn immediately in `_prepareStartMessages`) or `{ triggerTurn: false }` when streaming. `source: "interactive"` maps to `"user"` so `evt.harness_origin.kind == "composer"` works natively without `prompt_origin.ts`. Skips `source === "extension"` to avoid self-recursion. |
| `Stop` | `agent_before_settle` (`outcome === "completed"`) | **Clean** | Returns `{ entries: [...event.entries, { type: "custom_message", customType: "capt-hook-stop", content: reason, display: true }], continue: true }`. Runs after auto-retry, auto-compaction, and follow-ups drain; forces continuation without emitting a premature `agent_settled`. Extension tracks `stopHookActive` per user turn and resets it on `input` / `session_start`. |
| `SessionStart` | `session_start` | **Clean** | Maps `reason: "new"` -> `source: "clear"` (so `FreshSession` matches), preserving `"startup"`, `"resume"`, `"fork"`, `"compact"`. `additionalContext` injected via `deliverAs: "nextTurn"` and delivered on turn 1. |
| `SessionEnd` | `session_shutdown` | **Clean** | Dispatches `SessionEnd`, then gracefully closes `pi_worker` stdin with a 2s SIGTERM cap. |
| `PreCompact` | `session_before_compact` | **Partial** | Block maps cleanly to `{ cancel: true }`. **Gap:** Claude Code `PreCompact` returning plain text injects compaction instructions into the built-in compactor; `pi`'s `session_before_compact` only accepts `{ cancel: true }` or `{ compaction: { summary, firstKeptEntryId, tokensBefore } }` (replacing the entire compaction summary). Non-blocking `additionalContext` is instead queued with `deliverAs: "nextTurn"` for the post-compaction turn. |
| `SubagentStart` | *None built-in* | **No native event** | `pi` core has no built-in `Agent` subagent tool; subagents are extension-provided (e.g., S1's subagent extension / `ccu` workers). If subagents run as separate `pi` processes, they fire their own `session_start` / `session_shutdown` rather than parent `SubagentStart` / `SubagentStop`. |
| `SubagentStop` | *None built-in* | **No native event** | Same as `SubagentStart`. Hooks written with `Event.Stop \| Event.SubagentStop` still work on `Stop` inside each worker `pi` process. |
| `PermissionRequest` | *None built-in* | **No native event** | `pi` has no Claude-style permission prompt dialog; all gating goes through `tool_call`. (`PiAdapter` maps `PermissionRequest` allow/deny/rewrite cleanly for inline tests.) |
| `Notification` | *None built-in* | **No native event** | `pi` has `ctx.ui.notify(...)` outbound, not an inbound idle/permission notification hook event. |
| `MessageDisplay` | *None built-in* | **No native event** | `pi` TUI rendering is owned by custom renderers/themes, not a pre-display text rewrite hook. |
| `ResourcePressure` | *None built-in* | **External / host** | Generated by `capt-hook`'s own `procwatch` monitor, not by Claude Code itself. |

---

## Output Fields & Tool Schema Mapping

### Output Envelope Fields

| Claude Code output field | `PiAdapter` envelope | Applied by `pi-plugin/extensions/capt-hook.ts` | Caveats |
|---|---|---|---|
| `permissionDecision: "deny"` + `permissionDecisionReason` | `{ block: true, reason }` | `tool_call` -> `{ block: true, reason }`; `input` -> `{ action: "handled" }` + UI notify | Clean. |
| `permissionDecision: "allow"` | `null` (or `{ additionalContext }`) | Pass-through (`undefined` / `{ action: "continue" }`) | `pi` has no permission dialog to pre-approve, so explicit allow without context is a no-op. |
| `updatedInput` | `{ updatedInput, additionalContext? }` | In-place key sync + `Object.assign(event.input, updatedInput)` after reverse-mapping Claude tool keys back to `pi` keys | Works for `bash`, `read`, `write`, `edit`, `grep`, `find`, `ls`. `toolCall.arguments` in JSONL retains original unmutated args. |
| `additionalContext` | `{ additionalContext }` | `tool_call` -> stashed by `toolCallId`, appended in `tool_result`; `tool_result` -> appended `{ type: "text" }`; `input`/`session_start`/`session_before_compact` -> `pi.sendMessage(..., { deliverAs: "nextTurn" })` | Clean; proven visible to model in live run for both `input` and `tool_result`. |
| `decision: "block"` + `reason` (`Stop`) | `{ block: true, continue: true, reason }` | `agent_before_settle` -> `{ entries: [...event.entries, custom_message], continue: true }` | Clean; guarded by `stopHookActive`. |
| `decision: "block"` (`PreCompact`) | `{ cancel: true, reason }` | `session_before_compact` -> `{ cancel: true }` + UI notify | Clean. |
| `systemMessage` (notices / warnings) | `{ systemMessage }` | `ctx.ui.notify(systemMessage, "info")` when `ctx.hasUI` | No-op in headless `--mode json` / `-p` where `ctx.hasUI === false`. |
| `displayContent` (`MessageDisplay`) | *Not supported* | Ignored | No `pi` hook surface. |

### Tool Name & Input Normalization

| `pi` tool | Normalized `capt-hook` tool | Field translation (forward & reverse) |
|---|---|---|
| `bash`, `powershell` | `Bash` | `command` pass-through (`timeout` preserved) |
| `read` | `Read` | `path` <-> `file_path` (`offset`, `limit` preserved) |
| `write` | `Write` | `path` <-> `file_path` (`content` preserved) |
| `edit` (1 edit in `edits[]`) | `Edit` | `path` <-> `file_path`, `edits[0].{oldText,newText}` <-> `{old_string,new_string}` |
| `edit` (2+ edits in `edits[]`) | `MultiEdit` | `path` <-> `file_path`, `edits[].{oldText,newText}` <-> `edits[].{old_string,new_string}` |
| `grep` | `Grep` | `ignoreCase` <-> `-i`, `context` <-> `-C`, `limit` <-> `head_limit` |
| `find` | `Glob` | `pattern`, `path` pass-through |
| `ls` | `LS` | `path` pass-through |
| `mcp__*` | `mcp__*` | Pass-through. **Gap found via S0:** `pi`'s built-in MCP client normalizes hyphenated server names (`cc-notes` -> `mcp__cc_notes__*`) and defaults to `codemode` (wrapping nested MCP calls with `parentToolCallId`). Hooks matching `Tool("mcp__cc-notes__*")` need either hyphen/underscore aliasing in `PiAdapter` or `mode: "tools"` / consistent server naming in `pi`. |

---

## Transcript Conditions & `cc-transcript`

### How `captain_hook/harness/pi_transcript.py` works

`captain_hook/transcripts.py` routes `load_transcript`, `tail_transcript`, and `scan_excerpt` to `pi_transcript.py` whenever `reqenv.provider() == "pi"` or the JSONL header is a `pi` v3 session (`{"type": "session", "version": 3, "id": ...}`).

`pi_transcript.py`:
1. Reconstructs the active tree branch by walking `id` -> `parentId` from leaf to root, dropping abandoned branches.
2. Translates `pi` v3 records (`user`, `assistant` with normalized `toolCall` names/inputs, `toolResult`, `bashExecution`, `custom_message`, `compaction`) into Claude-shaped JSONL bytes and feeds them into `cc_transcript.parser.parse_events_from_bytes` + `lift_session` (cached on `(st_size, st_mtime_ns)`).
3. Marks `custom_message` and `compaction` summaries `isMeta: True` so hook-injected messages never false-trigger `UserSaid(...)`.
4. Synthesizes `Skill` `tool_use` + `tool_result` pairs for both of `pi`'s skill-loading paths so `UsedSkill(...)` works unchanged:
   - `/skill:<name> ...` expanded `<skill name="..." location="...">` user messages (also stripping the injected skill body from the user prompt so skill instructions never false-trigger `UserSaid(...)`).
   - `read` calls targeting a `SKILL.md` file (resolved via `<available_skills>` in the session's `system.sections.skills` entry or parent directory name).

All 17 transcript conditions tested (`Commits`, `UserSaid` turn/session + `Not(UserSaid)` against abandoned branches / `custom_message` / compaction / skill body, `UsedSkill` via both paths, `ReadFile`, `TouchedFile`, `UsedTool("MultiEdit")`, `RanCommand`, `EditedSource`, `AllEditsUnder`) passed in `TestPiTranscriptConditions`, along with S0's live `rpc-session.session.jsonl` fixture and our own live session JSONL.

### Upstream work needed in `~/Code/cc-transcript`

We intentionally did **not** edit `~/Code/cc-transcript`. In `captain_hook/cli.py`, `run_event` currently skips `client_scope()` (`cc-transcript-owner`) when `provider == "pi"`. Moving beyond a spike to full parity requires:

1. Adding a `pi` v3 parser in `~/Code/cc-transcript` (analogous to `cc_transcript/codex.py` or inside `_native` Rust parser) plus `~/.pi/agent/sessions` discovery in `cc_transcript/discovery.py`.
2. Updating `cc-transcript-owner` (`capt-hook` tickets / deep review / mining) to index `pi` session JSONL files so `cc-transcript list|show|grep` and `capt-hook review` work on `pi` sessions natively.

---

## Proof Results

### Proof (a): Inline Tests on Real Packs (`provider="pi"`)

Every test ran through `to_pi_wire` -> `PiAdapter.normalize` -> `dispatch_event` -> `PiAdapter.format_output` -> `validate_pi_envelope` via `.venv/bin/pytest tests/test_harness_pi.py -v`:

| Suite / Pack | Source | Passed | Failed |
|---|---|---|---|
| `tests/test_harness_pi.py` (unit, adapter, transcript, real packs, worker) | `tests/test_harness_pi.py` | **26** | **0** |
| `cc-context` (`0.96.66`) — all Bash->ccx rewrites (`cat`, `head`/`tail`, `sed`, `find`, `ls`, `rg`, `git`, `json_guards`, `documents`, `session_state`) | `~/.claude/plugins/cache/cc-context/cc-context/0.96.66/capt-hook/hooks` | **862** | **0** |
| `cc-notes` (`0.82.9`) — full pack including PostToolUse routers (`deferred.py`, `redirect.py`, `surface.py`, `workflow.py`) | `~/.claude/plugins/cache/cc-notes/cc-notes/0.82.9/capt-hook/hooks` | **296** | **0** |
| `cc-unichat` — `standing.py` + `run_inbox.py` | `~/.claude/plugins/marketplaces/cc-unichat/plugin/capt-hook/hooks` | **11** | **0** |
| **Total real-pack inline cases** | | **1,169** | **0** |

Running `cc-context`'s full suite on `provider="pi"` caught two real adapter/harness bugs during the spike (both fixed on `pi-spike`):
1. `SessionStart` `source="compact"` was getting collapsed to `"startup"` during `reason` mapping.
2. `captain_hook/testing/helpers.py` dropped `evt.__dict__["_home_dir"]` when reconstructing events after provider wire normalization (breaking `FileFixture(home=True)` cases like `cat ~/big.md` for both `pi` and `cursor`).

### Proof (b): Live `pi` `1.10.0` Session

Ran `pi --provider anthropic --model claude-sonnet-5-5 --thinking off --no-extensions --no-mcp -e ./pi-plugin --mode json` in an isolated git scratch repo (`~/.vcache/scratch/pi-s2-live`) with unmodified `cc-context@0.96.66` enabled via `CLAUDE_CONFIG_DIR` and a local `.claude/hooks/live_proof.py`:

1. **`UserPromptSubmit` context injection:** `live_proof.py` returned `INJECTED_PROMPT_CONTEXT_TOKEN=PINEAPPLE_7492` -> injected via `deliverAs: "nextTurn"` -> model reported `INJECTED_PROMPT_CONTEXT_TOKEN = PINEAPPLE_7492`.
2. **Real `cc-context` Bash rewrite:** model invoked `bash { command: "cat big.py" }` (`20,340` bytes > `LARGE_READ_BYTES = 20_000`) -> `cc-context` `cat_rewrites.py` rewrote it to `ccx code read big.py --full` -> tool executed `ccx`, returning `# read big.py:1-1201#qfa9 (1201 lines)` and `Rewrote the command to ccx code read --full: same content, token-bounded.` -> model read `MAGIC_BIG_FILE_HEADER = "BIG_FILE_SIGNATURE_8841"` and confirmed the `ccx` rewrite.
3. **`PreToolUse` block:** model invoked `bash { command: "echo FORBIDDEN_LIVE_CMD" }` -> blocked before execution with `LIVE_BLOCK_OK: forbidden command blocked by capt-hook on pi` (`isError: true`, no `tool_result` event emitted) -> model reported the exact block error.
4. **`PostToolUse` context injection:** model invoked `bash { command: "echo POST_CTX_PROBE" }` -> `PostToolUse` appended `INJECTED_POST_TOOL_TOKEN=MANGO_3185` to `toolResult.content` -> model reported `INJECTED_POST_TOOL_TOKEN = MANGO_3185`.
5. **`Stop` continuation (`agent_before_settle`):** after `agent_end #1`, `stop_continuation_once` saw `stop_hook_active=False` and returned `evt.block(...)` -> extension returned `{ entries: [...event.entries, custom_message], continue: true }` -> model took a second turn, replied `STOP_CONTINUATION_OK` repeating both tokens -> `agent_end #2` -> `agent_before_settle` #2 saw `stop_hook_active=True` and allowed -> **single** `agent_settled (aborted=false)`.
6. **Live transcript verification:** `load_pi_transcript` parsed the resulting live `.jsonl` cleanly: `1` user turn (none of the 3 `custom_message` entries polluted `UserSaid`), `command_lines == ['cat big.py', 'echo POST_CTX_PROBE']` (blocked call excluded; `cat big.py` stored unmutated in assistant `toolCall.arguments`, matching S0).

**Real live-run surprise uncovered:** `captain_hook/builtin_packs/general/hooks/prompts/tools/preload_nudge.md` fired on `SessionStart` in `pi` and told the model to call Claude Code's `ToolSearch` (`select:TaskCreate,TaskGet,...`). Builtin packs currently assume Claude Code unless gated on `provider` (or migrated to `pi`-specific builtin packs).

---

## Latency per Hook

### Controlled Microbenchmark (real `cc-context` `0.96.66` + `live_proof.py` loaded)

Measured with Node.js driving `captain_hook.harness.pi_worker` over stdio (`n=30` warm calls per verdict) vs cold one-shot `python -m captain_hook run tool_call` (`n=5`):

| Path | Round-Trip (Node <-> Python) | Inside Python Worker | IPC Overhead |
|---|---|---|---|
| **Cold spawn + first `session_start`** (`pi_worker`) | `607.1 ms` | `285.3 ms` | `~322 ms` (Python spawn + import) |
| **Warm `tool_call` allow** (`n=30`) | **p50 `10.06 ms`**, p95 `18.40 ms`, mean `11.03 ms` | p50 `9.69 ms`, p95 `17.13 ms` | `0.37 ms` |
| **Warm `tool_call` `ccx` rewrite** (`n=30`) | **p50 `12.26 ms`**, p95 `15.06 ms`, mean `11.68 ms` | p50 `11.88 ms`, p95 `14.69 ms` | `0.38 ms` |
| **Warm `tool_call` block** (`n=30`) | **p50 `9.01 ms`**, p95 `12.70 ms`, mean `9.36 ms` | p50 `8.58 ms`, p95 `12.24 ms` | `0.43 ms` |
| **Cold one-shot `python -m captain_hook run`** (`n=5`) | **median `453.9 ms`** (`443–464 ms`) | — | ~`45x` slower than warm `pi_worker` |

### Live `pi` `1.10.0` Session Timings (`metrics.jsonl`)

| Event | Tool | Verdict | Worker (ms) | Round-Trip (ms) | Notes |
|---|---|---|---|---|---|
| `session_start` | — | `context` | `299.4` | `671.9` | One-time Python worker startup + pack load |
| `input` | — | `context` | `13.3` | `14.6` | `UserPromptSubmit` |
| `tool_call` | `bash` | `rewrite` | `11.2` | `12.2` | Real `cc-context` `cat big.py` -> `ccx` |
| `tool_result` | `bash` | `allow` | `728.6` | `729.6` | First `PostToolUse` runs `cc-context` `documents.py:backfill_documents` once per session |
| `tool_call` | `bash` | `block` | `11.3` | `12.9` | Blocked `echo FORBIDDEN_LIVE_CMD` |
| `tool_call` | `bash` | `allow` | `8.7` | `9.7` | Allowed `echo POST_CTX_PROBE` |
| `tool_result` | `bash` | `context` | `4.1` | `4.9` | Subsequent `PostToolUse` (steady state) |
| `agent_before_settle` | — | `block` | `11.8` | `12.7` | Forced continuation (`stopHookActive=false`) |
| `agent_before_settle` | — | `allow` | `36.6` | `37.4` | Settled (`stopHookActive=true`) |
| `session_shutdown` | — | `allow` | `1.0` | `1.7` | Clean teardown |

---

## What `captain-hook` Code Would Be Deletable If `pi` Were the Only Harness

Current repo size: `captain_hook/` is `74,770` lines (`249` files) + Go/Swift/shell infrastructure is `38,711` lines (`119` files). If `pi` were the sole harness, roughly **~`42,500` lines** of daemon, native-host, launcher, and multi-harness glue become deletable (and `capt-hook` becomes a pure Python package + one `pi` extension, with no Go toolchain, no macOS signing/notarization, and no background daemon):

| Component | Exact paths | Files | Lines | Why deletable on `pi`-only |
|---|---|---:|---:|---|
| **Go daemon (`capt-hookd`)** | `cmd/`, `internal/`, `go.mod`, `go.sum`, `pyproject.go`, `hatch_build.py` (Go build portions) | 90 | `36,868` | `pi` extensions are already persistent; a 110-line stdio `pi_worker` replaces the entire multi-process Unix-socket daemon, worker pool, IPC framing, and Go cross-compilation pipeline. |
| **macOS helper (`Captain Hook.app`)** | `helper/`, `captain_hook/desktop/`, `captain_hook/linux/` | 33 | `2,116` | Existed only to host `capt-hookd` via launchd/Login Items and work around macOS TCC/signing for a persistent daemon. |
| **Daemon client, launchd & launcher repair** | `capt_hook_client/`, `captain_hook/bin/`, `captain_hook/daemon/`, `captain_hook/update/launchers.py`, `captain_hook/worker/{protocol,service,__main__,fail_open}.py` | 20 | `2,930` | No per-event `bin/hook` subprocess client, no daemon socket client, no `.in_use` launcher tamper-restoration. (`worker/runtime.py` stays as the in-process runtime behind `pi_worker.py`.) |
| **Claude / Codex / Cursor adapters** | `captain_hook/harness/{claude_code.py,codex.py,cursor/}` | 6 | `737` | Replaced by `PiAdapter` alone (or simplified out of the registry altogether). |
| **Claude / Cursor plugin manifests & prompt-origin shim** | `.claude-plugin/`, `captain_hook/.claude-plugin/`, `.cursor-plugin/`, `hooks/`, `captain_hook/hooks/` (`prompt_origin.ts`) | 6 | `342` | Replaced by `pi-plugin/`. `pi`'s native `input.source` eliminates the `prompt_origin.ts` marker-file workaround. |
| **Claude ancestor-process walking & plugin roster** | `captain_hook/util/proc.py` (Claude `--plugin-dir` / PID walking), `captain_hook/packs/plugins.py` (`installed_plugins.json` + Claude `settings.json`), `captain_hook/settings.py` | 3 | `1,048` | `proc.py` shrinks to minimal env/session helpers; `packs/plugins.py` gets replaced by a small `pi` package discovery reader (`~/.pi/agent/settings.json` + installed `pi` packages). |
| **Total directly deletable / replaceable** | | **~158** | **~`44,041`** | *(Actual net deletion ~`42.5k` lines after keeping `worker/runtime.py` and slim `pi` package discovery.)* |

**What stays (the core value of `capt-hook`):**
- Hook DSL, event/condition/action model, `dispatch.py`, `cmd.py`, `command_schema*`, `ast_grep.py`, `search_policy.py`, `style/`, `classifiers/`, `review/`, `testing/`, `inline_tests.py`, `state.py`, `builtin_packs/` (minus Claude-only hooks like `preload_nudge.md`).

---

## Gaps & Decisions for the Session

1. **Pack discovery on `pi`:** Right now `packs/plugins.py` still discovers packs from `~/.claude/plugins/installed_plugins.json` and `enabledPlugins` (which let unmodified `cc-context` load immediately). On a pure `pi` setup, should `capt-hook` discover packs from `pi` packages (e.g., `pi-package` dirs shipping `capt-hook/{pack.toml,hooks/}` referenced in `~/.pi/agent/settings.json`) while optionally keeping `.claude/hooks/` for repo-local hooks?
2. **Claude-specific builtin hooks:** Builtin packs (e.g. `general/hooks/prompts/tools/preload_nudge.md` nudging `ToolSearch`) assume Claude Code's toolset and fired on `pi`. Should `capt-hook` gate Claude-only builtin hooks on `provider == "claude"` (or add a `Provider("claude")` condition)?
3. **MCP tool name normalization:** `pi`'s built-in MCP client normalizes hyphens to underscores (`cc-notes` -> `mcp__cc_notes__*`) and defaults to `codemode`. Should `PiAdapter` normalize `mcp__cc_notes__*` (or should `capt-hook` `Tool(...)` matching treat `-` and `_` equivalently for `mcp__` prefixes), or will our `pi` MCP setup register tools under canonical names directly?
4. **Long-term transcript parser home:** `pi_transcript.py` works cleanly inside `capt-hook` for all 17 hook conditions, while `cc-transcript` CLI / `cc-transcript-owner` / `capt-hook review` need native `pi` v3 support in `~/Code/cc-transcript`. If we proceed past the spike, moving the `pi` v3 parser into `~/Code/cc-transcript` eliminates the duplicate translator.
5. **Pre-compaction instruction injection:** `pi`'s `session_before_compact` can cancel or replace compaction wholesale, not append instructions to `pi`'s built-in compactor. Only one hook shape (non-blocking `PreCompact` returning prompt text) is affected; if needed, this would be a small upstream PR to `pi` (`session_before_compact` returning `{ customInstructions }`).
