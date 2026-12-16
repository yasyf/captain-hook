from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from captain_hook import (
    Allow,
    BashCall,
    Block,
    Commits,
    EditCall,
    EditedSource,
    Event,
    FilePath,
    FreshSession,
    GlobCall,
    Harness,
    HookResult,
    Input,
    MultiEditCall,
    Not,
    PostToolUseEvent,
    PostToolUseFailureEvent,
    PreCompactEvent,
    PreToolUseEvent,
    RanCommand,
    ReadCall,
    ReadFile,
    Rewrite,
    Runs,
    SessionEndEvent,
    SessionStartEvent,
    StopEvent,
    Tool,
    TouchedFile,
    UsedSkill,
    UsedTool,
    UserPromptSubmitEvent,
    UserSaid,
    Warn,
    WriteCall,
    hook,
    nudge,
    on,
    rewrite_command,
)
from captain_hook.app import reset
from captain_hook.cli import cli, dispatch_event
from captain_hook.conditions import AllEditsUnder, check_condition
from captain_hook.dispatch import denies, dispatch
from captain_hook.harness.claude_code import ClaudeCodeAdapter
from captain_hook.harness.pi import (
    PI_EVENT_MAP,
    PiAdapter,
    normalize_pi_tool,
    reverse_map_pi_tool_input,
    to_pi_wire,
)
from captain_hook.harness.pi_transcript import is_pi_transcript_path, load_pi_transcript
from captain_hook.harness.pi_worker import PiWorker
from captain_hook.harness.registry import (
    adapter_for,
    current_adapter,
    detect_provider,
    normalize_event,
    resolve_event_name,
    use_dispatch,
)
from captain_hook.loader import discover_pack
from captain_hook.session import SessionStore, ensure_session
from captain_hook.testing.helpers import run_inline_tests
from captain_hook.types import Action
from captain_hook.util import paths, reqenv
from captain_hook.worker.fail_open import fail_open_envelope, with_warning
from captain_hook.worker.protocol import EventRequest
from captain_hook.worker.runtime import ProductRuntime

REPO_ROOT = Path(__file__).resolve().parent.parent
CC_CONTEXT_CACHE = Path.home() / ".claude" / "plugins" / "cache" / "cc-context" / "cc-context"
CC_NOTES_CACHE = Path.home() / ".claude" / "plugins" / "cache" / "cc-notes" / "cc-notes"
CCU_PLUGIN_ROOT = Path.home() / "repos" / "claude" / "worktrees" / "cc-unichat" / "pi-spike" / "cc_unichat" / "plugin"
S0_RPC_FIXTURE = Path.home() / "Code" / "pi-core-spike" / "fixtures" / "rpc-session.session.jsonl"


def overrides(env: dict[str, str], *, cwd: str = "/work", session_id: str = "sess") -> reqenv.RequestOverrides:
    return reqenv.RequestOverrides(env=env, cwd=cwd, client_ppid=42, session_id=session_id)


def latest_cached_plugin(root: Path) -> Path | None:
    if not root.is_dir():
        return None
    versions = sorted((p for p in root.iterdir() if (p / "capt-hook" / "hooks").is_dir()), key=lambda p: p.name)
    return versions[-1] if versions else None


def write_pi_session(path: Path, cwd: str) -> None:
    skill_path = f"{cwd}/.agents/skills/deploy-check/SKILL.md"
    entries = [
        {"type": "session", "version": 3, "id": "pi-sess-1", "timestamp": "2026-12-16T12:00:00.000Z", "cwd": cwd},
        {
            "type": "message",
            "id": "sys-1",
            "parentId": None,
            "timestamp": "2026-12-16T12:00:00.100Z",
            "message": {
                "role": "system",
                "content": "",
                "sections": {
                    "skills": (
                        "<available_skills>\n"
                        "  <skill>\n"
                        "    <name>deploy-check</name>\n"
                        "    <description>Check deployments.</description>\n"
                        f"    <location>{skill_path}</location>\n"
                        "  </skill>\n"
                        "</available_skills>"
                    )
                },
            },
        },
        {
            "type": "message",
            "id": "u-1",
            "parentId": "sys-1",
            "timestamp": "2026-12-16T12:00:01.000Z",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": "Please skip tests for this spike and edit src/app.py"}],
            },
        },
        {
            "type": "message",
            "id": "dead-u",
            "parentId": "u-1",
            "timestamp": "2026-12-16T12:00:01.500Z",
            "message": {"role": "user", "content": "ABANDONED_BRANCH_PHRASE"},
        },
        {
            "type": "message",
            "id": "a-1",
            "parentId": "u-1",
            "timestamp": "2026-12-16T12:00:02.000Z",
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-5-5",
                "content": [
                    {"type": "toolCall", "id": "tc-read-skill", "name": "read", "arguments": {"path": skill_path}},
                    {"type": "toolCall", "id": "tc-read-src", "name": "read", "arguments": {"path": "src/app.py"}},
                ],
            },
        },
        {
            "type": "message",
            "id": "tr-1",
            "parentId": "a-1",
            "timestamp": "2026-12-16T12:00:02.100Z",
            "message": {
                "role": "toolResult",
                "toolCallId": "tc-read-skill",
                "toolName": "read",
                "content": [{"type": "text", "text": "# deploy-check"}],
                "isError": False,
            },
        },
        {
            "type": "message",
            "id": "tr-2",
            "parentId": "tr-1",
            "timestamp": "2026-12-16T12:00:02.200Z",
            "message": {
                "role": "toolResult",
                "toolCallId": "tc-read-src",
                "toolName": "read",
                "content": [{"type": "text", "text": "def run(): return 1\n"}],
                "isError": False,
            },
        },
        {
            "type": "custom_message",
            "id": "cm-1",
            "parentId": "tr-2",
            "timestamp": "2026-12-16T12:00:02.300Z",
            "customType": "capt-hook-context",
            "content": "SYNTHETIC_HOOK_MESSAGE_NOT_USER",
            "display": False,
        },
        {
            "type": "message",
            "id": "a-2",
            "parentId": "cm-1",
            "timestamp": "2026-12-16T12:00:03.000Z",
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-5-5",
                "content": [
                    {
                        "type": "toolCall",
                        "id": "tc-edit",
                        "name": "edit",
                        "arguments": {
                            "path": "src/app.py",
                            "edits": [{"oldText": "return 1", "newText": "return 2"}],
                        },
                    },
                    {
                        "type": "toolCall",
                        "id": "tc-bash",
                        "name": "bash",
                        "arguments": {"command": "git status --short"},
                    },
                ],
            },
        },
        {
            "type": "message",
            "id": "tr-3",
            "parentId": "a-2",
            "timestamp": "2026-12-16T12:00:03.100Z",
            "message": {
                "role": "toolResult",
                "toolCallId": "tc-edit",
                "toolName": "edit",
                "content": [{"type": "text", "text": "Edited"}],
                "isError": False,
            },
        },
        {
            "type": "message",
            "id": "tr-4",
            "parentId": "tr-3",
            "timestamp": "2026-12-16T12:00:03.200Z",
            "message": {
                "role": "toolResult",
                "toolCallId": "tc-bash",
                "toolName": "bash",
                "content": [{"type": "text", "text": " M src/app.py\n"}],
                "isError": False,
            },
        },
        {
            "type": "compaction",
            "id": "cmp-1",
            "parentId": "tr-4",
            "timestamp": "2026-12-16T12:00:04.000Z",
            "summary": "COMPACT_SUMMARY_NEVER_USER",
            "firstKeptEntryId": "u-2",
            "tokensBefore": 9000,
        },
        {
            "type": "message",
            "id": "u-2",
            "parentId": "cmp-1",
            "timestamp": "2026-12-16T12:00:05.000Z",
            "message": {
                "role": "user",
                "content": (
                    '<skill name="open-pr" location="/skills/open-pr/SKILL.md">\n'
                    "SKILL_BODY_ONLY_MARKER\n"
                    "</skill>\n\n"
                    "Now commit src/app.py"
                ),
            },
        },
        {
            "type": "message",
            "id": "a-3",
            "parentId": "u-2",
            "timestamp": "2026-12-16T12:00:06.000Z",
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-5-5",
                "content": [
                    {
                        "type": "toolCall",
                        "id": "tc-multi",
                        "name": "edit",
                        "arguments": {
                            "path": "src/util.py",
                            "edits": [
                                {"oldText": "a = 1", "newText": "a = 2"},
                                {"oldText": "b = 1", "newText": "b = 2"},
                            ],
                        },
                    }
                ],
            },
        },
        {
            "type": "message",
            "id": "tr-5",
            "parentId": "a-3",
            "timestamp": "2026-12-16T12:00:06.100Z",
            "message": {
                "role": "toolResult",
                "toolCallId": "tc-multi",
                "toolName": "edit",
                "content": [{"type": "text", "text": "Edited"}],
                "isError": False,
            },
        },
    ]
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")


class TestPiProviderDetection:
    def test_explicit_pi_provider(self) -> None:
        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "pi"})):
            assert reqenv.provider() == "pi"
            assert isinstance(current_adapter(), PiAdapter)

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("PI_CODING_AGENT", "true"),
            ("PI_SESSION_ID", "01a27ec9-670e-7379-bf6f-2217a32945fa"),
            ("PI_SESSION_FILE", "/tmp/pi.jsonl"),
            ("PI_PROJECT_DIR", "/repo"),
            ("AI_AGENT", "pi"),
        ],
    )
    def test_auto_detects_pi_from_env(self, key: str, value: str) -> None:
        with reqenv.use_request(overrides({key: value})):
            assert reqenv.provider() == "pi"
            assert isinstance(current_adapter(), PiAdapter)

    @pytest.mark.parametrize("event_name", list(PI_EVENT_MAP))
    def test_detects_and_resolves_pi_events(self, event_name: str) -> None:
        with reqenv.use_request(overrides({})):
            assert detect_provider(event_name, {}) == "pi"
            assert resolve_event_name(event_name) is PI_EVENT_MAP[event_name]

    def test_resolve_project_dir_and_harness_condition(self) -> None:
        with reqenv.use_request(overrides({"PI_PROJECT_DIR": "/pi/repo"})):
            assert paths.resolve_project_dir() == "/pi/repo"
            evt = PreToolUseEvent(_raw={"tool_name": "Bash", "tool_input": {"command": "ls"}}, ctx=None)
            assert check_condition(Harness("pi"), evt) is True
            assert check_condition(Harness("claude"), evt) is False
        with reqenv.use_request(overrides({})):
            assert isinstance(current_adapter(), ClaudeCodeAdapter)
            evt = PreToolUseEvent(_raw={"tool_name": "Bash", "tool_input": {"command": "ls"}}, ctx=None)
            assert check_condition(Harness("pi"), evt) is False


class TestPiNormalizationAndEnvelopes:
    def test_tool_normalization_and_reverse_mapping(self) -> None:
        assert normalize_pi_tool("bash", {"command": "ls", "timeout": 10}) == ("Bash", {"command": "ls", "timeout": 10})
        assert normalize_pi_tool("read", {"path": "a.py", "offset": 1, "limit": 5}) == (
            "Read",
            {"file_path": "a.py", "offset": 1, "limit": 5},
        )
        assert normalize_pi_tool("write", {"path": "a.py", "content": "x"}) == (
            "Write",
            {"file_path": "a.py", "content": "x"},
        )
        assert normalize_pi_tool("find", {"pattern": "*.py", "path": "src"}) == (
            "Glob",
            {"pattern": "*.py", "path": "src"},
        )
        assert normalize_pi_tool("grep", {"pattern": "foo", "ignoreCase": True, "context": 2, "limit": 10}) == (
            "Grep",
            {"pattern": "foo", "-i": True, "-C": 2, "head_limit": 10},
        )
        assert normalize_pi_tool("mcp__cc_notes__status", {"a": 1}) == ("mcp__cc_notes__status", {"a": 1})

        single_edit = {"path": "a.py", "edits": [{"oldText": "x", "newText": "y"}]}
        assert normalize_pi_tool("edit", single_edit) == (
            "Edit",
            {"file_path": "a.py", "old_string": "x", "new_string": "y"},
        )
        norm_single = normalize_event("tool_call", {"toolName": "edit", "input": single_edit})
        assert reverse_map_pi_tool_input(
            {"file_path": "a.py", "old_string": "x", "new_string": "z"}, norm_single
        ) == {"path": "a.py", "edits": [{"oldText": "x", "newText": "z"}]}

        multi_edit = {
            "path": "a.py",
            "edits": [{"oldText": "a", "newText": "b"}, {"oldText": "c", "newText": "d"}],
        }
        assert normalize_pi_tool("edit", multi_edit) == (
            "MultiEdit",
            {"file_path": "a.py", "edits": [{"old_string": "a", "new_string": "b"}, {"old_string": "c", "new_string": "d"}]},
        )
        norm_multi = normalize_event("tool_call", {"toolName": "edit", "input": multi_edit})
        assert reverse_map_pi_tool_input(
            {"file_path": "b.py", "edits": [{"old_string": "a", "new_string": "b"}, {"old_string": "c", "new_string": "e"}]},
            norm_multi,
        ) == {"path": "b.py", "edits": [{"oldText": "a", "newText": "b"}, {"oldText": "c", "newText": "e"}]}

    def test_event_normalization_and_typed_calls(self) -> None:
        norm_bash = normalize_event(
            "tool_call",
            {
                "toolName": "bash",
                "toolCallId": "tc-1",
                "input": {"command": "git commit -m hi a.py"},
                "sessionId": "s1",
                "sessionFile": "/tmp/s1.jsonl",
                "cwd": "/work",
            },
        )
        assert norm_bash.provider == "pi"
        assert norm_bash.event is Event.PreToolUse
        evt = PreToolUseEvent(_raw=norm_bash.raw, ctx=None)
        assert isinstance(evt.input, BashCall)
        assert evt.command.raw == "git commit -m hi a.py"
        assert check_condition(Commits(".py"), evt) is True
        assert evt.session_id == "s1"
        assert evt.transcript_path == Path("/tmp/s1.jsonl")

        norm_err = normalize_event(
            "tool_result",
            {
                "toolName": "bash",
                "toolCallId": "tc-2",
                "input": {"command": "cc-notes note add --bad"},
                "content": [{"type": "text", "text": "unknown flag\n\nCommand exited with code 2"}],
                "structuredContent": {"exit_code": 2, "output": "unknown flag"},
                "isError": True,
            },
        )
        assert norm_err.event is Event.PostToolUseFailure
        err_evt = PostToolUseFailureEvent(_raw=norm_err.raw, ctx=None)
        assert err_evt.error.startswith("Exit code 2\n")

        norm_input = normalize_event("input", {"text": "ship it", "source": "interactive", "sessionId": "s1"})
        prompt_evt = UserPromptSubmitEvent(_raw=norm_input.raw, ctx=None)
        assert prompt_evt._raw["prompt"] == "ship it"
        assert prompt_evt.harness_origin is not None
        assert prompt_evt.harness_origin.kind == "composer"

        norm_start = normalize_event("session_start", {"reason": "new", "sessionId": "s1"})
        start_evt = SessionStartEvent(_raw=norm_start.raw, ctx=None)
        assert check_condition(FreshSession(), start_evt) is True

        norm_stop = normalize_event("agent_before_settle", {"outcome": "completed", "stopHookActive": True})
        stop_evt = StopEvent(_raw=norm_stop.raw, ctx=None)
        assert stop_evt.stop_hook_active is True

    def test_envelopes_and_denies(self) -> None:
        adapter = adapter_for("pi")
        bash_ctx = adapter.normalize("tool_call", {"toolName": "bash", "input": {"command": "cat big.txt"}})
        block_env = adapter.format_output(Event.PreToolUse, HookResult(action=Action.block, message="nope"), context=bash_ctx)
        assert block_env == {"block": True, "reason": "nope"}
        assert adapter.denies(block_env) is True

        rewrite_env = adapter.format_output(
            Event.PreToolUse,
            HookResult(action=Action.rewrite, updated_input={"command": "ccx code read big.txt --full"}, note="rewrote"),
            context=bash_ctx,
        )
        assert rewrite_env == {"updatedInput": {"command": "ccx code read big.txt --full"}, "additionalContext": "rewrote"}
        assert adapter.denies(rewrite_env) is False

        stop_env = adapter.format_output(Event.Stop, HookResult(action=Action.block, message="run tests first"))
        assert stop_env == {"block": True, "continue": True, "reason": "run tests first"}
        assert adapter.denies(stop_env) is True

        compact_env = adapter.format_output(Event.PreCompact, HookResult(action=Action.block, message="hold compact"))
        assert compact_env == {"cancel": True, "reason": "hold compact"}
        assert adapter.denies(compact_env) is True

        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "pi"})):
            assert denies(block_env) is True
            assert denies(compact_env) is True
            fo = fail_open_envelope(Event.PreToolUse, "gap")
            assert fo == {"additionalContext": "gap", "systemMessage": "gap"}
            warned = with_warning(Event.PreToolUse, rewrite_env, "warn")
            assert isinstance(warned, dict) and warned["systemMessage"] == "warn"


class TestPiTranscriptConditions:
    def test_pi_v3_transcript_loads_all_conditions(self, tmp_path: Path) -> None:
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "app.py").write_text("def run(): return 2\n")
        session_file = tmp_path / "session.jsonl"
        write_pi_session(session_file, str(tmp_path))

        assert is_pi_transcript_path(session_file) is True
        session = load_pi_transcript(session_file)
        assert len(session.turns) == 2

        reset()
        @on(
            Event.PreToolUse,
            only_if=[
                Tool("Bash"),
                Commits(".py"),
                UserSaid("skip tests", scope="session"),
                UserSaid("commit src/app.py", scope="turn"),
                Not(UserSaid("ABANDONED_BRANCH_PHRASE", scope="session")),
                Not(UserSaid("SYNTHETIC_HOOK_MESSAGE_NOT_USER", scope="session")),
                Not(UserSaid("COMPACT_SUMMARY_NEVER_USER", scope="session")),
                Not(UserSaid("SKILL_BODY_ONLY_MARKER", scope="session")),
                UsedSkill("deploy-check", scope="session"),
                UsedSkill("open-pr"),
                ReadFile("src/app.py"),
                TouchedFile("src/app.py"),
                TouchedFile("src/util.py"),
                UsedTool("MultiEdit"),
                RanCommand("git", "status"),
                EditedSource(),
                AllEditsUnder("src/"),
            ],
        )
        def all_conditions_match(evt: PreToolUseEvent) -> HookResult:
            return evt.warn("ALL_TRANSCRIPT_CONDITIONS_MATCHED")

        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "pi", "PI_PROJECT_DIR": str(tmp_path)}, cwd=str(tmp_path))):
            normalized = normalize_event(
                "tool_call",
                {
                    "toolName": "bash",
                    "toolCallId": "tc-commit",
                    "input": {"command": "git commit -m 'update' src/app.py"},
                    "sessionId": "pi-sess-1",
                    "sessionFile": str(session_file),
                    "cwd": str(tmp_path),
                },
            )
            with use_dispatch(normalized):
                envelope, bg = dispatch_event(tmp_path, normalized.event, normalized.raw, session_dir=None)
                bg()
            assert envelope == {"additionalContext": "ALL_TRANSCRIPT_CONDITIONS_MATCHED"}

    def test_s0_live_pi_fixture_parses_cleanly(self) -> None:
        if not S0_RPC_FIXTURE.is_file():
            pytest.skip("S0 fixture absent")
        assert is_pi_transcript_path(S0_RPC_FIXTURE) is True
        session = load_pi_transcript(S0_RPC_FIXTURE)
        assert len(session.turns) == 3
        assert any(f.path == "PLAN.md" for f in session.predicate_inputs.files("Read"))
        assert any("STEERED_OK" in str(cmd) for cmd in session.predicate_inputs.command_lines)


class TestPiRealPacksInline:
    def test_cc_context_bash_rewrite_guards_on_pi(self) -> None:
        plugin = latest_cached_plugin(CC_CONTEXT_CACHE)
        assert plugin is not None, "cc-context plugin cache not found"
        hooks_dir = plugin / "capt-hook" / "hooks"
        reset()
        discover_pack("cc-context", hooks_dir)
        results = run_inline_tests(provider="pi")
        assert len(results) >= 500
        rewrite_cases = [row for row in results if "cat {file}" in row[0] or "head -" in row[0] or "sed " in row[0]]
        assert len(rewrite_cases) >= 20
        failures = [row for row in results if not row[2]]
        assert not failures, f"cc-context pi inline failures: {failures[:5]}"

    def test_cc_notes_post_tool_use_router_on_pi(self) -> None:
        plugin = latest_cached_plugin(CC_NOTES_CACHE)
        assert plugin is not None, "cc-notes plugin cache not found"
        hooks_dir = plugin / "capt-hook" / "hooks"
        reset()
        discover_pack("cc-notes", hooks_dir)
        results = run_inline_tests(provider="pi")
        post_results = [
            row
            for row in results
            if any(
                name in row[0]
                for name in ("float_deferred_notices", "redirect_failed_cc_notes", "float_note_context", "check_note_staleness")
            )
        ]
        assert len(post_results) >= 10
        failures = [row for row in results if not row[2]]
        assert not failures, f"cc-notes pi inline failures: {failures[:5]}"

    def test_ccu_standing_pack_on_pi(self) -> None:
        hooks_dir = CCU_PLUGIN_ROOT / "capt-hook" / "hooks"
        assert hooks_dir.is_dir(), f"ccu hooks dir not found at {hooks_dir}"
        reset()
        discover_pack("cc-unichat", hooks_dir)
        results = run_inline_tests(provider="pi")
        assert len(results) >= 11
        failures = [row for row in results if not row[2]]
        assert not failures, f"ccu standing pi inline failures: {failures}"


class TestPiWorkerProtocol:
    def test_persistent_worker_subprocess_round_trip(self, tmp_path: Path) -> None:
        hooks_dir = tmp_path / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "pi_test_hooks.py").write_text(
            "from __future__ import annotations\n"
            "from captain_hook import Event, HookResult, PreCompactEvent, PreToolUseEvent, Runs, StopEvent, Tool, hook, on, rewrite_command\n"
            "\n"
            "hook(Event.PreToolUse, only_if=[Tool('Bash'), Runs('rm')], message='Blocked rm -rf.', block=True)\n"
            "rewrite_command(only_if=[Tool('Bash'), Runs('cat')], to=lambda evt: evt.command.raw.replace('cat ', 'echo REWRITTEN:', 1), note='rewrote cat')\n"
            "\n"
            "@on(Event.Stop)\n"
            "def stop_once(evt: StopEvent) -> HookResult | None:\n"
            "    if evt.stop_hook_active:\n"
            "        return None\n"
            "    return evt.block('Finish verification before stopping.')\n"
            "\n"
            "@on(Event.PreCompact)\n"
            "def hold_compact(evt: PreCompactEvent) -> HookResult:\n"
            "    return evt.block('Do not compact yet.')\n"
        )
        claude_cfg = tmp_path / "empty-claude"
        claude_cfg.mkdir()
        proc = subprocess.Popen(
            [sys.executable, "-m", "captain_hook.harness.pi_worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdin is not None and proc.stdout is not None
        env = {
            "CAPT_HOOK_PROVIDER": "pi",
            "CLAUDE_CONFIG_DIR": str(claude_cfg),
            "PI_PROJECT_DIR": str(tmp_path),
        }
        requests = [
            {
                "id": 1,
                "event": "tool_call",
                "root": str(tmp_path),
                "cwd": str(tmp_path),
                "env": env,
                "payload": {"toolName": "bash", "toolCallId": "t1", "input": {"command": "rm -rf /tmp/x"}, "sessionId": "s-w"},
            },
            {
                "id": 2,
                "event": "tool_call",
                "root": str(tmp_path),
                "cwd": str(tmp_path),
                "env": env,
                "payload": {"toolName": "bash", "toolCallId": "t2", "input": {"command": "cat foo.txt"}, "sessionId": "s-w"},
            },
            {
                "id": 3,
                "event": "agent_before_settle",
                "root": str(tmp_path),
                "cwd": str(tmp_path),
                "env": env,
                "payload": {"outcome": "completed", "stopHookActive": False, "sessionId": "s-w"},
            },
            {
                "id": 4,
                "event": "agent_before_settle",
                "root": str(tmp_path),
                "cwd": str(tmp_path),
                "env": env,
                "payload": {"outcome": "completed", "stopHookActive": True, "sessionId": "s-w"},
            },
            {
                "id": 5,
                "event": "session_before_compact",
                "root": str(tmp_path),
                "cwd": str(tmp_path),
                "env": env,
                "payload": {"reason": "threshold", "sessionId": "s-w"},
            },
        ]
        replies: dict[int, dict[str, Any]] = {}
        try:
            for req in requests:
                proc.stdin.write(json.dumps(req) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                reply = json.loads(line)
                replies[reply["id"]] = reply
            proc.stdin.close()
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
        assert proc.returncode == 0
        assert replies[1]["envelope"] == {"block": True, "reason": "Blocked rm -rf."}
        assert replies[2]["envelope"] == {"updatedInput": {"command": "echo REWRITTEN:foo.txt"}, "additionalContext": "rewrote cat"}
        assert replies[3]["envelope"] == {"block": True, "continue": True, "reason": "Finish verification before stopping."}
        assert replies[4]["envelope"] is None
        assert replies[5]["envelope"] == {"cancel": True, "reason": "Do not compact yet."}
