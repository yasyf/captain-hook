from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import jsonschema
import pytest
from cc_transcript.query import Session
from referencing import Registry, Resource

from captain_hook import (
    BashCall,
    Commits,
    Confirm,
    EditedSource,
    Event,
    FreshSession,
    Harness,
    HookResult,
    InPlanMode,
    Not,
    PostToolUseEvent,
    PostToolUseFailureEvent,
    PreCompactEvent,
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
    Waiting,
    on,
)
from captain_hook.app import current_state, reset
from captain_hook.builtin_packs.general.hooks.plans import DirectsReplanning, NoPlanApproval
from captain_hook.cli import reconcile_pack_tools
from captain_hook.conditions import AllEditsUnder, check_condition
from captain_hook.dispatch import denies
from captain_hook.harness.pi import reverse_map_pi_tool_input
from captain_hook.harness.pi_transcript import PiSession, is_pi_transcript_path, load_pi_transcript, normalize_pi_tool
from captain_hook.harness.registry import NormalizedEvent, adapter_for, detect_provider, use_dispatch
from captain_hook.loader import discover_pack
from captain_hook.protocol.v1 import (
    format_v1_response,
    resolve_v1_event,
    v1_fail_open_response,
    v1_request_to_dsl_raw,
    v1_response_denies,
)
from captain_hook.snapshots.client import GATE_WORK_SECONDS, foreground_seconds
from captain_hook.testing.helpers import build_context, run_inline_tests
from captain_hook.types import Action
from captain_hook.util import paths, proc, reqenv
from captain_hook.worker.protocol import EventRequest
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
            assert detect_provider("tool_call", {}) == "pi"
        assert adapter_for("pi").provider == "pi"

    def test_pi_ignores_claude_ancestor_plugin_dirs(self, tmp_path: Path) -> None:
        claude_plugin = tmp_path / "claude-plugin"
        claude_plugin.mkdir()
        claude_row = proc.ProcessRow(
            pid=100,
            ppid=1,
            pgid=100,
            uid=501,
            started=datetime(2026, 12, 28, 0, 0, 0),
            command=f"claude --plugin-dir {claude_plugin}",
            argv=("claude", "--plugin-dir", str(claude_plugin)),
        )
        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "pi"})):
            assert proc.resolve_agent_plugin_dirs(claude_row) == ()
        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "claude"})):
            assert proc.resolve_agent_plugin_dirs(claude_row) == (claude_plugin.resolve(),)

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
            event_resp, bg = runtime.dispatch(
                EventRequest(
                    id=1,
                    event="tool_call",
                    root=str(tmp_path),
                    cwd=str(tmp_path),
                    env=dict(os.environ) | {"CAPT_HOOK_PROVIDER": "pi", "PI_PROJECT_DIR": str(tmp_path)},
                    payload_raw=json.dumps(
                        {
                            "session_id": "pi-sess-1",
                            "transcript_path": str(session_file),
                            "cwd": str(tmp_path),
                            "toolCallId": "tc-commit",
                            "toolName": "bash",
                            "input": {"command": "git commit -m 'update' src/app.py"},
                        }
                    ),
                    client_pid=0,
                    client_ppid=0,
                    deadline_unix_ms=int(time.time() * 1000) + 30_000,
                )
            )
            if bg is not None:
                bg()
            resp = json.loads(event_resp.stdout)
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

    def test_replanning_gate_stands_down_without_plan_mode(self, tmp_path: Path) -> None:
        path = write_pi_entries(
            tmp_path / "session.jsonl", str(tmp_path), [pi_user("u-1", None, "Stop all work until we agree on a plan.")]
        )
        raw = {"tool_name": "Edit", "tool_input": {"file_path": "/x/src/main.py"}}
        evt = PreToolUseEvent(_raw=raw, ctx=build_context(transcript=load_pi_transcript(path)))
        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "pi"})):
            assert check_condition(DirectsReplanning(), evt) is True
            assert check_condition(NoPlanApproval(), evt) is True


def write_pi_entries(path: Path, cwd: str, entries: list[dict[str, Any]], *, session_id: str = "pi-wait-1") -> Path:
    header = {"type": "session", "version": 3, "id": session_id, "timestamp": "2026-12-16T12:00:00.000Z", "cwd": cwd}
    path.write_text("\n".join(json.dumps(item) for item in [header, *entries]) + "\n", encoding="utf-8")
    return path


def pi_msg(
    entry_id: str,
    parent_id: str | None,
    message: dict[str, Any],
    *,
    ts: str = "2026-12-16T12:00:01.000Z",
) -> dict[str, Any]:
    return {"type": "message", "id": entry_id, "parentId": parent_id, "timestamp": ts, "message": message}


def pi_user(entry_id: str, parent_id: str | None, text: str) -> dict[str, Any]:
    return pi_msg(entry_id, parent_id, {"role": "user", "content": [{"type": "text", "text": text}]})


def pi_tool_call(
    entry_id: str,
    parent_id: str | None,
    call_id: str,
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    return pi_msg(
        entry_id,
        parent_id,
        {
            "role": "assistant",
            "model": "claude-sonnet-4-6",
            "content": [{"type": "toolCall", "id": call_id, "name": name, "arguments": arguments}],
        },
    )


def pi_tool_result(
    entry_id: str,
    parent_id: str | None,
    call_id: str,
    text: str = "ok",
    *,
    is_error: bool = False,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "role": "toolResult",
        "toolCallId": call_id,
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }
    if details is not None:
        msg["details"] = details
    return pi_msg(entry_id, parent_id, msg)


class TestPiWaitingCondition:
    def test_load_pi_transcript_returns_pi_session(self, tmp_path: Path) -> None:
        path = write_pi_entries(
            tmp_path / "session.jsonl",
            str(tmp_path),
            [
                pi_user("u-1", None, "run build"),
                pi_tool_call("a-1", "u-1", "tc-1", "bash", {"command": "ls"}),
                pi_tool_result("r-1", "a-1", "tc-1"),
            ],
        )
        full = load_pi_transcript(path)
        tailed = load_pi_transcript(path, tail=2)
        assert isinstance(full, PiSession)
        assert isinstance(full, Session)
        assert isinstance(tailed, PiSession)

    @pytest.mark.parametrize(
        ("tool", "arguments", "expected"),
        [
            pytest.param("bash", {"command": "sleep 60", "run_in_background": True}, True, id="bash_background"),
            pytest.param("bash", {"command": "ls"}, False, id="bash_sync"),
            pytest.param("Execute", {"command": "make", "run_in_background": True}, True, id="execute_background"),
            pytest.param("exec_command", {"cmd": "make", "run_in_background": True}, True, id="exec_cmd_background"),
            pytest.param("Agent", {"prompt": "x", "run_in_background": True}, True, id="agent_background"),
            pytest.param("Agent", {"prompt": "x"}, True, id="bare_agent"),
            pytest.param("Agent", {"subagent_type": "explore", "prompt": "x"}, False, id="typed_agent"),
            pytest.param("Task", {"prompt": "x", "run_in_background": True}, True, id="task_background"),
            pytest.param("Task", {"name": "w", "prompt": "x"}, True, id="bare_task"),
            pytest.param("Task", {"subagent_type": "general-purpose", "prompt": "x"}, False, id="typed_task"),
            pytest.param("Monitor", {"name": "build"}, True, id="monitor"),
            pytest.param("TeamCreate", {"members": []}, True, id="team_create"),
            pytest.param("ScheduleWakeup", {"delaySeconds": 600}, True, id="schedule_wakeup"),
            pytest.param("SendMessage", {"to": "agent-1", "message": "go"}, True, id="send_message"),
            pytest.param("mcp__pool__SendMessage", {"to": "agent-1", "message": "go"}, True, id="mcp_send_message"),
            pytest.param("read", {"path": "src/app.py"}, False, id="read_sync"),
            pytest.param(
                "AskUserQuestion", {"questions": [{"question": "Ship?"}]}, False, id="pending_ask_user_question"
            ),
            pytest.param("ExitPlanMode", {"plan": "# Plan"}, False, id="pending_exit_plan_mode"),
            pytest.param("ExitSpecMode", {"plan": "# Plan"}, False, id="pending_exit_spec_mode"),
        ],
    )
    def test_single_tool_waiting(self, tmp_path: Path, tool: str, arguments: dict[str, Any], expected: bool) -> None:
        path = write_pi_entries(
            tmp_path / "session.jsonl",
            str(tmp_path),
            [pi_user("u-1", None, "work"), pi_tool_call("a-1", "u-1", "tc-1", tool, arguments)],
        )
        evt = StopEvent(_raw={}, ctx=build_context(transcript=load_pi_transcript(path)))
        assert check_condition(Waiting(), evt) is expected

    @pytest.mark.parametrize(
        ("entries", "expected"),
        [
            pytest.param([], False, id="empty_pi_session"),
            pytest.param(
                [
                    pi_user("u-1", None, "start build"),
                    pi_tool_call("a-1", "u-1", "tc-1", "bash", {"command": "make", "run_in_background": True}),
                    pi_msg(
                        "a-2",
                        "a-1",
                        {
                            "role": "assistant",
                            "model": "claude-sonnet-4-6",
                            "content": [{"type": "text", "text": "Waiting."}],
                        },
                    ),
                    {
                        "type": "custom_message",
                        "id": "cm-1",
                        "parentId": "a-2",
                        "timestamp": "2026-12-16T12:00:02.000Z",
                        "content": "hook note",
                    },
                    {
                        "type": "compaction",
                        "id": "cmp-1",
                        "parentId": "cm-1",
                        "timestamp": "2026-12-16T12:00:03.000Z",
                        "summary": "summary",
                        "tokensBefore": 1000,
                    },
                ],
                True,
                id="trailing_text_custom_message_and_compaction_keep_waiting",
            ),
            pytest.param(
                [
                    pi_user("u-1", None, "start build"),
                    pi_tool_call("a-1", "u-1", "tc-1", "Monitor", {"name": "build"}),
                    pi_user("u-2", "a-1", "now check status"),
                    pi_tool_call("a-2", "u-2", "tc-2", "read", {"path": "src/app.py"}),
                ],
                False,
                id="waiting_tool_in_prior_turn_not_waiting",
            ),
            pytest.param(
                [
                    pi_user("u-1", None, "start"),
                    pi_tool_call("dead-a", "u-1", "tc-dead", "Monitor", {"name": "abandoned"}),
                    pi_tool_call("a-1", "u-1", "tc-live", "read", {"path": "src/app.py"}),
                ],
                False,
                id="abandoned_branch_waiting_tool_ignored",
            ),
            pytest.param(
                [
                    pi_user("u-1", None, "start"),
                    pi_tool_call("a-1", "u-1", "tc-1", "Monitor", {"name": "build"}),
                    pi_tool_result("r-1", "a-1", "tc-1", "failed", is_error=True),
                ],
                False,
                id="errored_waiting_tool_not_waiting",
            ),
            pytest.param(
                [
                    pi_user("u-1", None, "run workflow"),
                    pi_tool_call("a-1", "u-1", "tc-wf", "Workflow", {"script": "return 1"}),
                    pi_tool_result("r-1", "a-1", "tc-wf", "boom", is_error=True),
                ],
                False,
                id="errored_workflow_not_waiting",
            ),
            pytest.param(
                [
                    pi_user("u-1", None, "spawn"),
                    pi_tool_call("a-1", "u-1", "tc-async", "Agent", {"subagent_type": "explore", "prompt": "x"}),
                    pi_tool_result("r-1", "a-1", "tc-async", "launched", details={"isAsync": True}),
                    pi_user("u-2", "r-1", "while that runs, check docs"),
                ],
                True,
                id="async_agent_orphaned_across_turn_still_waiting",
            ),
            pytest.param(
                [
                    pi_user("u-1", None, "spawn"),
                    pi_tool_call("a-1", "u-1", "tc-async", "Agent", {"subagent_type": "explore", "prompt": "x"}),
                    pi_tool_result("r-1", "a-1", "tc-async", "launched", details={"isAsync": True}),
                    pi_user(
                        "u-2",
                        "r-1",
                        "<task-notification><tool-use-id>tc-async</tool-use-id></task-notification>",
                    ),
                ],
                False,
                id="async_agent_notified_in_user_message_not_waiting",
            ),
            pytest.param(
                [
                    pi_user("u-1", None, "spawn"),
                    pi_tool_call("a-1", "u-1", "tc-async", "Agent", {"subagent_type": "explore", "prompt": "x"}),
                    pi_tool_result("r-1", "a-1", "tc-async", "launched", details={"isAsync": True}),
                    {
                        "type": "custom_message",
                        "id": "cm-1",
                        "parentId": "r-1",
                        "timestamp": "2026-12-16T12:00:02.000Z",
                        "content": "<task-notification><tool-use-id>tc-async</tool-use-id></task-notification>",
                    },
                ],
                False,
                id="async_agent_notified_in_custom_message_not_waiting",
            ),
            pytest.param(
                [
                    pi_user("u-1", None, "run workflow"),
                    pi_tool_call("a-1", "u-1", "tc-wf", "Workflow", {"script": "return 1"}),
                    pi_user("u-2", "a-1", "also update changelog"),
                ],
                True,
                id="workflow_orphaned_across_turn_still_waiting",
            ),
            pytest.param(
                [
                    pi_user("u-1", None, "run workflow"),
                    pi_tool_call("a-1", "u-1", "tc-wf", "Workflow", {"script": "return 1"}),
                    pi_user(
                        "u-2",
                        "a-1",
                        "<task-notification><tool-use-id>tc-wf</tool-use-id></task-notification>",
                    ),
                ],
                False,
                id="workflow_notified_not_waiting",
            ),
            pytest.param(
                [
                    pi_user("u-1", None, "run workflow"),
                    pi_tool_call("a-1", "u-1", "tc-wf", "Workflow", {"script": "return 1"}),
                    pi_user(
                        "u-2",
                        "a-1",
                        "<task-notification><tool-use-id>tc-other</tool-use-id></task-notification>",
                    ),
                ],
                True,
                id="workflow_unrelated_notification_still_waiting",
            ),
        ],
    )
    def test_waiting_cases_across_pi_structure(
        self, tmp_path: Path, entries: list[dict[str, Any]], expected: bool
    ) -> None:
        path = write_pi_entries(tmp_path / "session.jsonl", str(tmp_path), entries)
        evt = StopEvent(_raw={}, ctx=build_context(transcript=load_pi_transcript(path)))
        assert check_condition(Waiting(), evt) is expected

    def test_registered_pack_waiting_tool(self, tmp_path: Path) -> None:
        path = write_pi_entries(
            tmp_path / "session.jsonl",
            str(tmp_path),
            [
                pi_user("u-1", None, "watch"),
                pi_tool_call("a-1", "u-1", "tc-1", "mcp__review__review_wait", {"name": "build"}),
            ],
        )
        evt = StopEvent(_raw={}, ctx=build_context(transcript=load_pi_transcript(path)))
        assert check_condition(Waiting(), evt) is False
        reconcile_pack_tools({"review_wait": ("Monitor", None)})
        try:
            assert check_condition(Waiting(), evt) is True
        finally:
            reconcile_pack_tools({})

    def test_stop_payload_background_work_shortcuts_clean_pi_transcript(self, tmp_path: Path) -> None:
        path = write_pi_entries(
            tmp_path / "session.jsonl",
            str(tmp_path),
            [pi_user("u-1", None, "check"), pi_tool_call("a-1", "u-1", "tc-1", "read", {"path": "a.py"})],
        )
        ctx = build_context(transcript=load_pi_transcript(path))
        assert check_condition(Waiting(), StopEvent(_raw={}, ctx=ctx)) is False
        assert (
            check_condition(
                Waiting(),
                StopEvent(_raw={"background_tasks": [{"id": "t1", "type": "shell", "status": "running"}]}, ctx=ctx),
            )
            is True
        )
        assert (
            check_condition(
                Waiting(),
                StopEvent(_raw={"session_crons": [{"id": "c1", "schedule": "* * * * *"}]}, ctx=ctx),
            )
            is True
        )

    def test_startup_prompt_reads_unborn_pi_transcript_as_empty(self, tmp_path: Path) -> None:
        transcript = tmp_path / "pi-unborn.jsonl"
        sync_seen: list[int] = []
        async_seen: list[int] = []

        @on(Event.UserPromptSubmit)
        def sync_float(evt: UserPromptSubmitEvent) -> HookResult:
            sync_seen.append(len(evt.ctx.t))
            return evt.warn("SYNC_RAN")

        @on(Event.UserPromptSubmit, async_=True)
        def async_record(evt: UserPromptSubmitEvent) -> None:
            async_seen.append(len(evt.ctx.t))

        snapshot = SimpleNamespace(state=current_state(), tools={}, discovery_stdout="", discovery_stderr="")
        registry = SimpleNamespace(get=lambda *, stale_after=None: snapshot)
        runtime = ProductRuntime(registry_factory=lambda _: registry, install_writer=False)
        pi_env = dict(os.environ) | {"CAPT_HOOK_PROVIDER": "pi", "PI_PROJECT_DIR": str(tmp_path)}
        deadline = int(time.time() * 1000) + 30_000
        base = {"session_id": "pi-unborn-1", "transcript_path": str(transcript), "cwd": str(tmp_path)}
        try:
            start_event, _ = runtime.dispatch(
                EventRequest(
                    id=1,
                    event="session_start",
                    root=str(tmp_path),
                    cwd=str(tmp_path),
                    env=pi_env,
                    payload_raw=json.dumps(base | {"reason": "startup"}),
                    client_pid=0,
                    client_ppid=0,
                    deadline_unix_ms=deadline,
                )
            )
            start_resp = json.loads(start_event.stdout)
            assert start_resp["type"] == "session.start.ok"

            first_event, first_bg = runtime.dispatch(
                EventRequest(
                    id=2,
                    event="input",
                    root=str(tmp_path),
                    cwd=str(tmp_path),
                    env=pi_env,
                    payload_raw=json.dumps(base | {"text": "hello"}),
                    client_pid=0,
                    client_ppid=0,
                    deadline_unix_ms=deadline,
                )
            )
            first_resp = json.loads(first_event.stdout)
            assert first_resp["type"] == "prompt.submit.ok"
            assert first_resp["additional_context"] == "SYNC_RAN"
            assert "system_message" not in first_resp
            assert first_bg is not None
            first_bg()
            assert sync_seen == [0]
            assert async_seen == [0]

            second_event, second_bg = runtime.dispatch(
                EventRequest(
                    id=3,
                    event="input",
                    root=str(tmp_path),
                    cwd=str(tmp_path),
                    env=pi_env,
                    payload_raw=json.dumps(base | {"text": "again"}),
                    client_pid=0,
                    client_ppid=0,
                    deadline_unix_ms=deadline,
                )
            )
            if second_bg is not None:
                second_bg()
            second_resp = json.loads(second_event.stdout)
            assert second_resp["type"] == "prompt.submit.ok"
            assert "sync_float" in second_resp.get("system_message", "")
            assert sync_seen == [0]
            assert async_seen == [0]
        finally:
            runtime.close()

    def test_missed_startup_allows_only_genuinely_new_first_prompt_and_preserves_resume_missing_report(
        self, tmp_path: Path
    ) -> None:
        assert foreground_seconds("input") == GATE_WORK_SECONDS
        sync_seen: list[int] = []
        async_seen: list[int] = []

        @on(Event.UserPromptSubmit)
        def sync_float(evt: UserPromptSubmitEvent) -> HookResult:
            sync_seen.append(len(evt.ctx.t))
            return evt.warn("SYNC_RAN")

        @on(Event.UserPromptSubmit, async_=True)
        def async_record(evt: UserPromptSubmitEvent) -> None:
            async_seen.append(len(evt.ctx.t))

        snapshot = SimpleNamespace(state=current_state(), tools={}, discovery_stdout="", discovery_stderr="")
        registry = SimpleNamespace(get=lambda *, stale_after=None: snapshot)
        runtime = ProductRuntime(registry_factory=lambda _: registry, install_writer=False)
        pi_env = dict(os.environ) | {"CAPT_HOOK_PROVIDER": "pi", "PI_PROJECT_DIR": str(tmp_path)}
        deadline = int(time.time() * 1000) + 30_000

        def send(req_id: int, event: str, payload: dict[str, Any]) -> dict[str, Any]:
            out, bg = runtime.dispatch(
                EventRequest(
                    id=req_id,
                    event=event,
                    root=str(tmp_path),
                    cwd=str(tmp_path),
                    env=pi_env,
                    payload_raw=json.dumps(payload),
                    client_pid=0,
                    client_ppid=0,
                    deadline_unix_ms=deadline,
                )
            )
            if bg is not None:
                bg()
            return json.loads(out.stdout)

        try:
            missed_base = {
                "session_id": "pi-missed-1",
                "transcript_path": str(tmp_path / "missed.jsonl"),
                "cwd": str(tmp_path),
            }
            call = adapter_for("pi").to_v1_request(
                "input", missed_base | {"text": "hello", "startup_unborn": True}, root=str(tmp_path)
            )
            assert call.startup_unborn is True
            assert_v1_schema(call.request)

            first = send(1, "input", missed_base | {"text": "hello", "startup_unborn": True})
            assert first["type"] == "prompt.submit.ok"
            assert first["additional_context"] == "SYNC_RAN"
            assert "system_message" not in first
            assert sync_seen == [0]
            assert async_seen == [0]

            later = send(2, "input", missed_base | {"text": "again", "startup_unborn": True})
            assert "sync_float" in later.get("system_message", "")
            assert sync_seen == [0]
            assert async_seen == [0]

            resume_base = {
                "session_id": "pi-resume-1",
                "transcript_path": str(tmp_path / "resume.jsonl"),
                "cwd": str(tmp_path),
            }
            assert send(3, "session_start", resume_base | {"reason": "resume"})["type"] == "session.start.ok"
            resumed = send(4, "input", resume_base | {"text": "hello", "startup_unborn": True})
            assert "sync_float" in resumed.get("system_message", "")
            assert sync_seen == [0]

            missed_resume_base = {
                "session_id": "pi-resume-2",
                "transcript_path": str(tmp_path / "resume-missed.jsonl"),
                "cwd": str(tmp_path),
            }
            missed_resume = send(5, "input", missed_resume_base | {"text": "hello"})
            assert "sync_float" in missed_resume.get("system_message", "")
            later_after_resume = send(6, "input", missed_resume_base | {"text": "again", "startup_unborn": True})
            assert "sync_float" in later_after_resume.get("system_message", "")
            assert sync_seen == [0]
        finally:
            runtime.close()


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
                for name in (
                    "float_deferred_notices",
                    "redirect_failed_cc_notes",
                    "float_note_context",
                    "check_note_staleness",
                )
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


def pi_v1_validator() -> tuple[Registry[Any], dict[str, dict[str, Any]]]:
    schema_dir = Path(__file__).resolve().parent / "fixtures" / "protocol_v1" / "schema"
    resources: list[tuple[str, Resource[Any]]] = []
    schemas: dict[str, dict[str, Any]] = {}
    for schema_path in sorted(schema_dir.glob("*.schema.json")):
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        schemas[schema_path.name.removesuffix(".schema.json")] = schema
        res = Resource.from_contents(schema)
        if "$id" in schema:
            resources.append((schema["$id"], res))
        resources.append((schema_path.name, res))
    return Registry().with_resources(resources), schemas


def assert_v1_schema(msg: dict[str, Any]) -> None:
    registry, schemas = pi_v1_validator()
    jsonschema.Draft202012Validator(schemas[msg["type"]], registry=registry).validate(msg)


def pi_event_request(tmp_path: Path, event: str, payload: dict[str, Any], *, req_id: int = 1) -> EventRequest:
    return EventRequest(
        id=req_id,
        event=event,
        root=str(tmp_path),
        cwd=str(tmp_path),
        env={"CAPT_HOOK_PROVIDER": "pi", "PI_PROJECT_DIR": str(tmp_path)},
        payload_raw=json.dumps({"session_id": "pi-s1", "cwd": str(tmp_path)} | payload),
        client_pid=0,
        client_ppid=0,
        deadline_unix_ms=int(time.time() * 1000) + 2_000,
    )


class TestPiAdapterDispatch:
    def test_reverse_map_pi_tool_input_shapes(self) -> None:
        assert reverse_map_pi_tool_input({"file_path": "b.py", "offset": 2}, "read", {"path": "a.py"}) == {
            "path": "b.py",
            "offset": 2,
        }
        assert reverse_map_pi_tool_input({"file_path": "b.py", "content": "hi"}, "write", {"path": "a.py"}) == {
            "path": "b.py",
            "content": "hi",
        }
        assert reverse_map_pi_tool_input(
            {"file_path": "b.py", "old_string": "x", "new_string": "y"},
            "edit",
            {"path": "a.py", "oldText": "x", "newText": "old"},
        ) == {"path": "b.py", "oldText": "x", "newText": "y"}
        assert reverse_map_pi_tool_input(
            {"file_path": "b.py", "old_string": "x", "new_string": "y"},
            "edit",
            {"path": "a.py", "edits": [{"oldText": "x", "newText": "old"}]},
        ) == {"path": "b.py", "edits": [{"oldText": "x", "newText": "y"}]}
        assert reverse_map_pi_tool_input(
            {"file_path": "b.py", "edits": [{"old_string": "a", "new_string": "b"}]},
            "edit",
            {"path": "a.py", "edits": [{"oldText": "a", "newText": "z"}, {"oldText": "c", "newText": "d"}]},
        ) == {"path": "b.py", "edits": [{"oldText": "a", "newText": "b"}]}
        assert reverse_map_pi_tool_input(
            {"pattern": "foo", "-i": True, "-C": 3, "head_limit": 20}, "grep", {"pattern": "foo"}
        ) == {"pattern": "foo", "ignoreCase": True, "context": 3, "limit": 20}

    def test_pi_adapter_translates_all_pi_events_to_valid_v1_requests(self, tmp_path: Path) -> None:
        adapter = adapter_for("pi")
        base = {"session_id": "pi-s1", "cwd": str(tmp_path), "transcript_path": str(tmp_path / "s.jsonl")}
        cases: list[tuple[str, dict[str, Any], str]] = [
            ("session_start", base | {"reason": "new", "previousSessionFile": "/prev.jsonl"}, "session.start"),
            ("session_shutdown", base | {"reason": "quit", "targetSessionFile": "/next.jsonl"}, "session.end"),
            (
                "input",
                base
                | {
                    "text": "ship it",
                    "source": "interactive",
                    "streamingBehavior": "followUp",
                    "images": [{"type": "image", "data": "QUFB", "mimeType": "image/png"}],
                },
                "prompt.submit",
            ),
            (
                "tool_call",
                base | {"toolCallId": "tc-1", "parentToolCallId": "p-1", "toolName": "read", "input": {"path": "a.py"}},
                "tool.before",
            ),
            (
                "tool_result",
                base
                | {
                    "toolCallId": "tc-2",
                    "toolName": "bash",
                    "input": {"command": "false"},
                    "isError": True,
                    "content": [
                        {"type": "text", "text": "boom"},
                        {"type": "image", "data": "QUFB", "mimeType": "image/png"},
                    ],
                    "details": {"exitCode": 2},
                    "structuredContent": {"ok": False},
                },
                "tool.after",
            ),
            (
                "session_before_compact",
                base
                | {
                    "reason": "overflow",
                    "customInstructions": "keep decisions",
                    "willRetry": True,
                    "preparation": {"tokensBefore": 12000, "firstKeptEntryId": "e-42"},
                },
                "compact.before",
            ),
        ]
        for event_name, payload, expected_type in cases:
            call = adapter.to_v1_request(event_name, payload, request_id=f"r-{event_name}", root=str(tmp_path))
            assert call.request["type"] == expected_type
            assert call.request["context"]["harness"] == "pi"
            assert call.request["context"]["native_event"] == event_name
            assert_v1_schema(call.request)

        start_req = adapter.to_v1_request("session_start", base | {"reason": "new"}).request
        assert start_req["source"] == "clear"
        input_req = adapter.to_v1_request(
            "input", base | {"text": "hi", "source": "interactive", "streamingBehavior": "followUp"}
        ).request
        assert input_req["prompt"] == "hi"
        assert input_req["source"] == "user"
        assert input_req["streaming_behavior"] == "follow_up"

    def test_runtime_dispatch_pi_events_round_trip(self, tmp_path: Path) -> None:
        reset()

        @on(Event.SessionStart)
        def on_start(evt: SessionStartEvent) -> HookResult:
            return evt.warn(f"started:{evt.source}")

        @on(Event.UserPromptSubmit)
        def on_prompt(evt: UserPromptSubmitEvent) -> HookResult | None:
            if evt.user_prompt == "secret":
                return evt.block("no secrets")
            if evt.user_prompt == "fix me":
                return HookResult(action=Action.rewrite, updated_input={"prompt": "fixed prompt"}, note="normalized")
            return evt.warn("prompt-note")

        @on(Event.PreToolUse, mandatory=True)
        def on_tool(evt: PreToolUseEvent) -> HookResult | None:
            if evt.tool_name == "Bash" and evt.command.raw == "rm -rf /":
                return evt.block("blocked dangerous rm")
            if evt.tool_name == "Read" and evt._tool_input.get("file_path") == "old.py":
                return evt.rewrite({"file_path": "new.py"}, note="redirected read")
            if evt.tool_name == "Edit" and evt.old == "bad":
                return evt.rewrite(
                    {"file_path": "app.py", "old_string": "bad", "new_string": "good"}, note="fixed edit"
                )
            return None

        @on(Event.PostToolUseFailure)
        def on_fail(evt: PostToolUseFailureEvent) -> HookResult:
            return evt.warn(f"saw-fail:{evt.error}")

        @on(Event.PostToolUse)
        def on_after(evt: PostToolUseEvent) -> HookResult:
            return evt.warn(f"saw-after:{evt.tool_response}")

        @on(Event.PreCompact)
        def on_compact(evt: PreCompactEvent) -> HookResult:
            return evt.block(f"cancel:{evt.trigger}")

        registered = current_state()
        snapshot = SimpleNamespace(state=registered, tools={}, discovery_stdout="", discovery_stderr="")
        registry = SimpleNamespace(get=lambda *, stale_after=None: snapshot)
        runtime = ProductRuntime(registry_factory=lambda _: registry, install_writer=False)
        try:
            start_out, _ = runtime.dispatch(pi_event_request(tmp_path, "session_start", {"reason": "new"}))
            start_body = json.loads(start_out.stdout)
            assert_v1_schema(start_body)
            assert start_body["additional_context"] == "started:clear"

            assert runtime.guarded(pi_event_request(tmp_path, "tool_call", {"toolName": "bash", "input": {}})) is True

            block_req = pi_event_request(
                tmp_path, "tool_call", {"toolCallId": "c1", "toolName": "bash", "input": {"command": "rm -rf /"}}
            )
            block_out, _ = runtime.dispatch(block_req)
            block_body = json.loads(block_out.stdout)
            assert_v1_schema(block_body)
            assert block_body["action"] == "block"
            assert block_body["reason"] == "blocked dangerous rm"

            read_req = pi_event_request(
                tmp_path, "tool_call", {"toolCallId": "c2", "toolName": "read", "input": {"path": "old.py"}}
            )
            read_out, _ = runtime.dispatch(read_req)
            read_body = json.loads(read_out.stdout)
            assert_v1_schema(read_body)
            assert read_body["action"] == "rewrite"
            assert read_body["updated_input"] == {"path": "new.py"}
            assert read_body["additional_context"] == "redirected read"

            edit_req = pi_event_request(
                tmp_path,
                "tool_call",
                {
                    "toolCallId": "c3",
                    "toolName": "edit",
                    "input": {"path": "app.py", "edits": [{"oldText": "bad", "newText": "meh"}]},
                },
            )
            edit_out, _ = runtime.dispatch(edit_req)
            edit_body = json.loads(edit_out.stdout)
            assert_v1_schema(edit_body)
            assert edit_body["action"] == "rewrite"
            assert edit_body["updated_input"] == {"path": "app.py", "edits": [{"oldText": "bad", "newText": "good"}]}

            fail_req = pi_event_request(
                tmp_path,
                "tool_result",
                {
                    "toolCallId": "c4",
                    "toolName": "bash",
                    "input": {"command": "false"},
                    "isError": True,
                    "content": [{"type": "text", "text": "kaboom"}],
                    "details": {"exitCode": 7},
                },
            )
            fail_out, _ = runtime.dispatch(fail_req)
            fail_body = json.loads(fail_out.stdout)
            assert_v1_schema(fail_body)
            assert fail_body["additional_context"] == "saw-fail:Exit code 7\nkaboom"

            ok_req = pi_event_request(
                tmp_path,
                "tool_result",
                {
                    "toolCallId": "c5",
                    "toolName": "read",
                    "input": {"path": "a.py"},
                    "isError": False,
                    "content": [{"type": "text", "text": "line1"}],
                },
            )
            ok_out, _ = runtime.dispatch(ok_req)
            ok_body = json.loads(ok_out.stdout)
            assert_v1_schema(ok_body)
            assert ok_body["additional_context"] == "saw-after:line1"

            p_block_req = pi_event_request(tmp_path, "input", {"text": "secret", "source": "interactive"})
            p_block, _ = runtime.dispatch(p_block_req)
            p_block_body = json.loads(p_block.stdout)
            assert_v1_schema(p_block_body)
            assert p_block_body["action"] == "block"
            assert p_block_body["reason"] == "no secrets"

            p_tx_req = pi_event_request(tmp_path, "input", {"text": "fix me", "source": "interactive"})
            p_tx, _ = runtime.dispatch(p_tx_req)
            p_tx_body = json.loads(p_tx.stdout)
            assert_v1_schema(p_tx_body)
            assert p_tx_body["action"] == "transform"
            assert p_tx_body["transformed_prompt"] == "fixed prompt"
            assert p_tx_body["additional_context"] == "normalized"

            compact_req = pi_event_request(
                tmp_path,
                "session_before_compact",
                {"reason": "threshold", "willRetry": False, "preparation": {"tokensBefore": 5000}},
            )
            compact_out, _ = runtime.dispatch(compact_req)
            compact_body = json.loads(compact_out.stdout)
            assert_v1_schema(compact_body)
            assert compact_body["action"] == "cancel"
            assert compact_body["reason"] == "cancel:threshold"

            end_out, _ = runtime.dispatch(pi_event_request(tmp_path, "session_shutdown", {"reason": "quit"}))
            end_body = json.loads(end_out.stdout)
            assert_v1_schema(end_body)
            assert end_body["type"] == "session.end.ok"
        finally:
            runtime.close()

    def test_pi_adapter_sets_ask_capable_and_forwards_permission_mode(self, tmp_path: Path) -> None:
        adapter = adapter_for("pi")
        base = {
            "session_id": "pi-s1",
            "cwd": str(tmp_path),
            "permission_mode": "plan",
        }
        tool_call = adapter.to_v1_request(
            "tool_call",
            base | {"toolCallId": "tc-ask", "toolName": "bash", "input": {"command": "ls"}},
            request_id="r-ask",
            root=str(tmp_path),
        )
        assert tool_call.ask_capable is True
        assert tool_call.request["ask_capable"] is True
        assert tool_call.request["context"]["permission_mode"] == "plan"
        assert_v1_schema(tool_call.request)

        evt = PreToolUseEvent(_raw=v1_request_to_dsl_raw(tool_call), ctx=build_context())
        assert evt.permission_mode == "plan"
        assert check_condition(InPlanMode(), evt) is True

        v1_ask = format_v1_response(
            "tool.before",
            tool_call.request["id"],
            HookResult(action=Action.block, message="confirm bash", confirm=Confirm(rule="confirm rule")),
            ask_capable=tool_call.ask_capable,
        )
        out = adapter.from_v1_response(v1_ask, tool_call)
        assert isinstance(out, dict)
        assert_v1_schema(out)
        assert out["action"] == "ask"
        assert out["reason"] == "confirm bash"
        assert adapter.denies(out) is False

        start_call = adapter.to_v1_request("session_start", base | {"reason": "startup"}, root=str(tmp_path))
        assert start_call.ask_capable is False
        assert start_call.request["context"]["permission_mode"] == "plan"
        assert_v1_schema(start_call.request)
