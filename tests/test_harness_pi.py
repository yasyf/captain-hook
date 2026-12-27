from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from captain_hook import (
    BashCall,
    Commits,
    EditedSource,
    Event,
    FreshSession,
    Harness,
    HookResult,
    Not,
    PostToolUseFailureEvent,
    PreToolUseEvent,
    RanCommand,
    ReadFile,
    SessionStartEvent,
    StopEvent,
    Tool,
    TouchedFile,
    UsedSkill,
    UsedTool,
    UserPromptSubmitEvent,
    UserSaid,
    on,
)
from captain_hook.app import current_state, reset
from captain_hook.conditions import AllEditsUnder, check_condition
from captain_hook.dispatch import denies
from captain_hook.harness.pi_transcript import is_pi_transcript_path, load_pi_transcript, normalize_pi_tool
from captain_hook.harness.registry import NormalizedEvent, adapter_for, use_dispatch
from captain_hook.loader import discover_pack
from captain_hook.protocol.v1 import (
    format_v1_response,
    resolve_v1_event,
    v1_fail_open_response,
    v1_request_to_dsl_raw,
    v1_response_denies,
)
from captain_hook.testing.helpers import run_inline_tests
from captain_hook.types import Action
from captain_hook.util import paths, reqenv
from captain_hook.worker.runtime import ProductRuntime

CC_CONTEXT_CACHE = Path.home() / ".claude" / "plugins" / "cache" / "cc-context" / "cc-context"
CC_NOTES_CACHE = Path.home() / ".claude" / "plugins" / "cache" / "cc-notes" / "cc-notes"
CCU_PLUGIN_ROOT = Path.home() / "repos" / "claude" / "worktrees" / "cc-unichat" / "pi-spike" / "cc_unichat" / "plugin"
S0_RPC_FIXTURE = Path.home() / "Code" / "pi-core-spike" / "fixtures" / "rpc-session.session.jsonl"
ALL_FRONTENDS: tuple[Literal["claude", "codex", "cursor", "cursor_cloud", "pi"], ...] = (
    "claude",
    "codex",
    "cursor",
    "cursor_cloud",
    "pi",
)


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
        with pytest.raises(KeyError):
            adapter_for("pi")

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

    def test_resolve_project_dir_and_harness_condition(self) -> None:
        with reqenv.use_request(overrides({"PI_PROJECT_DIR": "/pi/repo"})):
            assert paths.resolve_project_dir() == "/pi/repo"
            evt = PreToolUseEvent(_raw={"tool_name": "Bash", "tool_input": {"command": "ls"}}, ctx=None)
            assert check_condition(Harness("pi"), evt) is True
            assert check_condition(Harness("claude"), evt) is False
        with reqenv.use_request(overrides({})):
            assert reqenv.provider() is None
            evt = PreToolUseEvent(_raw={"tool_name": "Bash", "tool_input": {"command": "ls"}}, ctx=None)
            assert check_condition(Harness("pi"), evt) is False


class TestPiTranscriptNormalizationAndV1Responses:
    def test_pi_transcript_tool_normalization(self) -> None:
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
        assert normalize_pi_tool("mcp__cc_notes__status", {"a": 1}) == ("mcp__cc-notes__status", {"a": 1})
        assert normalize_pi_tool("mcp__cc_notes__note_add", {"title": "x"}) == (
            "mcp__cc-notes__note_add",
            {"title": "x"},
        )
        assert normalize_pi_tool("mcp__cc_context__ccx_code_grep", {"text": "x"}) == (
            "mcp__cc-context__ccx_code_grep",
            {"text": "x"},
        )
        assert normalize_pi_tool("mcp__plugin_cc-notes_cc-notes__status", {}) == (
            "mcp__plugin_cc-notes_cc-notes__status",
            {},
        )

        single_edit = {"path": "a.py", "edits": [{"oldText": "x", "newText": "y"}]}
        assert normalize_pi_tool("edit", single_edit) == (
            "Edit",
            {"file_path": "a.py", "old_string": "x", "new_string": "y"},
        )

        multi_edit = {
            "path": "a.py",
            "edits": [{"oldText": "a", "newText": "b"}, {"oldText": "c", "newText": "d"}],
        }
        assert normalize_pi_tool("edit", multi_edit) == (
            "MultiEdit",
            {
                "file_path": "a.py",
                "edits": [
                    {"old_string": "a", "new_string": "b"},
                    {"old_string": "c", "new_string": "d"},
                ],
            },
        )

    def test_v1_event_normalization_and_typed_calls(self) -> None:
        base_ctx: dict[str, Any] = {
            "harness": "pi",
            "session_id": "s1",
            "cwd": "/work",
            "root": "/work",
            "transcript_path": "/tmp/s1.jsonl",
            "timestamp_ms": 1000,
        }
        bash_req = {
            "v": 1,
            "type": "tool.before",
            "id": "r1",
            "context": base_ctx,
            "tool_name": "Bash",
            "tool_call_id": "tc-1",
            "tool_input": {"command": "git commit -m hi a.py"},
        }
        assert resolve_v1_event(bash_req) is Event.PreToolUse
        evt = PreToolUseEvent(_raw=v1_request_to_dsl_raw(bash_req), ctx=None)
        assert isinstance(evt.input, BashCall)
        assert evt.command.raw == "git commit -m hi a.py"
        assert check_condition(Commits(".py"), evt) is True
        assert evt.session_id == "s1"
        assert evt.transcript_path == Path("/tmp/s1.jsonl")

        err_req = {
            "v": 1,
            "type": "tool.after",
            "id": "r2",
            "context": base_ctx,
            "tool_name": "Bash",
            "tool_call_id": "tc-2",
            "tool_input": {"command": "cc-notes note add --bad"},
            "content": [{"type": "text", "text": "unknown flag"}],
            "exit_code": 2,
            "is_error": True,
        }
        assert resolve_v1_event(err_req) is Event.PostToolUseFailure
        err_evt = PostToolUseFailureEvent(_raw=v1_request_to_dsl_raw(err_req), ctx=None)
        assert err_evt.error.startswith("Exit code 2\n")

        prompt_req = {
            "v": 1,
            "type": "prompt.submit",
            "id": "r3",
            "context": base_ctx,
            "prompt": "ship it",
            "source": "user",
        }
        prompt_evt = UserPromptSubmitEvent(_raw=v1_request_to_dsl_raw(prompt_req), ctx=None)
        assert prompt_evt._raw["prompt"] == "ship it"
        assert prompt_evt.harness_origin is not None
        assert prompt_evt.harness_origin.kind == "composer"

        start_req = {
            "v": 1,
            "type": "session.start",
            "id": "r4",
            "context": base_ctx,
            "source": "startup",
        }
        start_evt = SessionStartEvent(_raw=v1_request_to_dsl_raw(start_req), ctx=None)
        assert check_condition(FreshSession(), start_evt) is True

        stop_req = {
            "v": 1,
            "type": "turn.stop",
            "id": "r5",
            "context": base_ctx,
            "outcome": "completed",
            "stop_hook_active": True,
        }
        stop_evt = StopEvent(_raw=v1_request_to_dsl_raw(stop_req), ctx=None)
        assert stop_evt.stop_hook_active is True

    def test_v1_responses_and_denies(self) -> None:
        block_resp = format_v1_response("tool.before", "1", HookResult(action=Action.block, message="nope"))
        assert block_resp == {"v": 1, "type": "tool.before.ok", "id": "1", "action": "block", "reason": "nope"}
        assert v1_response_denies(block_resp) is True

        rewrite_resp = format_v1_response(
            "tool.before",
            "2",
            HookResult(
                action=Action.rewrite,
                updated_input={"command": "ccx code read big.txt --full"},
                note="rewrote",
            ),
        )
        assert rewrite_resp == {
            "v": 1,
            "type": "tool.before.ok",
            "id": "2",
            "action": "rewrite",
            "updated_input": {"command": "ccx code read big.txt --full"},
            "additional_context": "rewrote",
        }
        assert v1_response_denies(rewrite_resp) is False

        stop_resp = format_v1_response("turn.stop", "3", HookResult(action=Action.block, message="run tests first"))
        assert stop_resp == {
            "v": 1,
            "type": "turn.stop.ok",
            "id": "3",
            "action": "continue",
            "reason": "run tests first",
        }
        assert v1_response_denies(stop_resp) is True

        compact_resp = format_v1_response(
            "compact.before", "4", HookResult(action=Action.block, message="hold compact")
        )
        assert compact_resp == {
            "v": 1,
            "type": "compact.before.ok",
            "id": "4",
            "action": "cancel",
            "reason": "hold compact",
        }
        assert v1_response_denies(compact_resp) is True

        fo = v1_fail_open_response("tool.before", "5", "gap")
        assert fo == {
            "v": 1,
            "type": "tool.before.ok",
            "id": "5",
            "action": "allow",
            "additional_context": "gap",
            "system_message": "gap",
        }

        pi_dispatch = NormalizedEvent(provider="pi", event=Event.PreToolUse, raw={}, source_event="tool.before")
        with use_dispatch(pi_dispatch):
            assert denies(block_resp) is True
            assert denies(compact_resp) is True
            assert denies(rewrite_resp) is False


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

        registered = current_state()
        snapshot = SimpleNamespace(state=registered, tools={}, discovery_stdout="", discovery_stderr="")
        registry = SimpleNamespace(get=lambda *, stale_after=None: snapshot)
        runtime = ProductRuntime(registry_factory=lambda _: registry, install_writer=False)
        try:
            resp, bg = runtime.dispatch_v1(
                {
                    "v": 1,
                    "type": "tool.before",
                    "id": "pi-transcript-1",
                    "context": {
                        "harness": "pi",
                        "session_id": "pi-sess-1",
                        "transcript_path": str(session_file),
                        "cwd": str(tmp_path),
                        "root": str(tmp_path),
                        "timestamp_ms": int(time.time() * 1000),
                        "env": {"PI_PROJECT_DIR": str(tmp_path)},
                    },
                    "tool_name": "Bash",
                    "tool_call_id": "tc-commit",
                    "tool_input": {"command": "git commit -m 'update' src/app.py"},
                }
            )
            if bg is not None:
                bg()
            assert resp["action"] == "allow"
            assert resp["additional_context"] == "ALL_TRANSCRIPT_CONDITIONS_MATCHED"
        finally:
            runtime.close()

    def test_s0_live_pi_fixture_parses_cleanly(self) -> None:
        if not S0_RPC_FIXTURE.is_file():
            pytest.skip("S0 fixture absent")
        assert is_pi_transcript_path(S0_RPC_FIXTURE) is True
        session = load_pi_transcript(S0_RPC_FIXTURE)
        assert len(session.turns) == 3
        assert any(f.path == "PLAN.md" for f in session.predicate_inputs.files("Read"))
        assert any("STEERED_OK" in str(cmd) for cmd in session.predicate_inputs.command_lines)


class TestRealPacksEveryFrontend:
    @pytest.mark.parametrize("provider", ALL_FRONTENDS)
    def test_cc_context_inline_tests_on_frontend(
        self, provider: Literal["claude", "codex", "cursor", "cursor_cloud", "pi"]
    ) -> None:
        plugin = latest_cached_plugin(CC_CONTEXT_CACHE)
        if plugin is None:
            pytest.skip("cc-context plugin cache not found")
        hooks_dir = plugin / "capt-hook" / "hooks"
        reset()
        discover_pack("cc-context", hooks_dir)
        results = run_inline_tests(provider=provider)
        assert len(results) >= 500
        rewrite_cases = [row for row in results if "cat {file}" in row[0] or "head -" in row[0] or "sed " in row[0]]
        assert len(rewrite_cases) >= 20
        failures = [row for row in results if not row[2]]
        assert not failures, f"cc-context {provider} inline failures: {failures[:5]}"

    @pytest.mark.parametrize("provider", ALL_FRONTENDS)
    def test_cc_notes_inline_tests_on_frontend(
        self, provider: Literal["claude", "codex", "cursor", "cursor_cloud", "pi"]
    ) -> None:
        plugin = latest_cached_plugin(CC_NOTES_CACHE)
        if plugin is None:
            pytest.skip("cc-notes plugin cache not found")
        hooks_dir = plugin / "capt-hook" / "hooks"
        reset()
        discover_pack("cc-notes", hooks_dir)
        results = run_inline_tests(provider=provider)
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
        assert not failures, f"cc-notes {provider} inline failures: {failures[:5]}"

    @pytest.mark.parametrize("provider", ALL_FRONTENDS)
    def test_ccu_standing_pack_inline_tests_on_frontend(
        self, provider: Literal["claude", "codex", "cursor", "cursor_cloud", "pi"]
    ) -> None:
        hooks_dir = CCU_PLUGIN_ROOT / "capt-hook" / "hooks"
        if not hooks_dir.is_dir():
            pytest.skip("cc-unichat plugin hooks not found")
        reset()
        discover_pack("cc-unichat", hooks_dir)
        results = run_inline_tests(provider=provider)
        assert len(results) >= 11
        failures = [row for row in results if not row[2]]
        assert not failures, f"ccu standing {provider} inline failures: {failures}"
