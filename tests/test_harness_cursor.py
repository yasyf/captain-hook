from __future__ import annotations

import http.server
import json
import shutil
import socketserver
import tempfile
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from captain_hook import (
    Allow,
    BashCall,
    Block,
    EditCall,
    Event,
    FilePath,
    GlobCall,
    Harness,
    HookResult,
    Input,
    Not,
    PostToolUseEvent,
    PostToolUseFailureEvent,
    PreToolUseEvent,
    ReadCall,
    Rewrite,
    Runs,
    Tool,
    Warn,
    WriteCall,
    hook,
    nudge,
    on,
    rewrite_command,
)
from captain_hook.cli import cli, dispatch_event
from captain_hook.dispatch import denies, dispatch
from captain_hook.harness.claude_code import ClaudeCodeAdapter
from captain_hook.harness.codex import CodexAdapter
from captain_hook.harness.cursor import (
    CURSOR_EVENT_MAP,
    CursorCloudAdapter,
    CursorIdeAdapter,
    clear_socket_cache,
    fetch_agent_id,
    is_redacted_tool_output,
    normalize_tool_name,
    to_cursor_wire,
)
from captain_hook.harness.registry import (
    adapter_for,
    current_adapter,
    detect_provider,
    normalize_event,
    resolve_event_name,
    use_dispatch,
)
from captain_hook.session import ensure_session
from captain_hook.testing.helpers import run_inline_tests
from captain_hook.types import Action
from captain_hook.util import paths, reqenv
from captain_hook.worker.fail_open import fail_open_envelope, with_warning
from captain_hook.worker.protocol import EventRequest
from captain_hook.worker.runtime import ProductRuntime

REPO_ROOT = Path(__file__).resolve().parent.parent


def make_context() -> MagicMock:
    return MagicMock()


def overrides(env: dict[str, str], *, cwd: str = "/work", session_id: str = "sess") -> reqenv.RequestOverrides:
    return reqenv.RequestOverrides(env=env, cwd=cwd, client_ppid=42, session_id=session_id)


class TestProviderDetection:
    def test_neutral_provider_without_markers_defaults_claude_only_at_ingress(self) -> None:
        with reqenv.use_request(overrides({})):
            assert reqenv.provider() is None
            assert detect_provider("PreToolUse", {"tool_name": "Bash"}) == "claude"
            assert isinstance(current_adapter(), ClaudeCodeAdapter)

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("CURSOR_VERSION", "1.2.3"),
            ("CURSOR_PROJECT_DIR", "/repo"),
            ("CURSOR_TRANSCRIPT_PATH", "/tmp/t.jsonl"),
            ("CURSOR_PLUGIN_ROOT", "/plugin"),
            ("CURSOR_CODE_REMOTE", "1"),
            ("CURSOR_CONVERSATION_ID", "conv-1"),
            ("CURSOR_AGENT", "1"),
            ("CURSOR_TRACE_ID", "trace-123"),
        ],
    )
    def test_auto_detects_cursor_ide_from_env(self, key: str, value: str) -> None:
        with reqenv.use_request(overrides({key: value})):
            assert reqenv.provider() == "cursor"
            assert isinstance(current_adapter(), CursorIdeAdapter)

    def test_auto_detects_cursor_cloud_from_socket_over_ide_markers(self) -> None:
        env = {"CURSOR_VERSION": "1.0", "CURSOR_AGENT": "1", "CURSOR_AGENT_SOCKET": "/run/cursor/api.sock"}
        with reqenv.use_request(overrides(env)):
            assert reqenv.provider() == "cursor_cloud"
            assert isinstance(current_adapter(), CursorCloudAdapter)

    def test_auto_detects_cursor_cloud_from_default_socket_on_disk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sock = tmp_path / "api.sock"
        monkeypatch.setattr(reqenv, "DEFAULT_AGENT_SOCKET", str(sock))
        with reqenv.use_request(overrides({})):
            assert reqenv.provider() is None

        sock.touch()
        with reqenv.use_request(overrides({})):
            assert reqenv.provider() == "cursor_cloud"
            assert isinstance(current_adapter(), CursorCloudAdapter)

        with reqenv.use_request(overrides({"CURSOR_TRACE_ID": "trace-123"})):
            assert reqenv.provider() == "cursor_cloud"

        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "claude"})):
            assert reqenv.provider() == "claude"

    def test_no_live_guard_isolates_cloud_vm_socket_during_tests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAPT_HOOK_TEST_NO_LIVE", "1")
        monkeypatch.setattr(reqenv, "DEFAULT_AGENT_SOCKET", reqenv._LIVE_AGENT_SOCKET)
        with reqenv.use_request(overrides({})):
            assert reqenv.provider() is None

        monkeypatch.setattr(reqenv, "_default_cursor_socket_exists", lambda: True)
        with reqenv.use_request(overrides({})):
            assert reqenv.provider() == "cursor_cloud"

    @pytest.mark.parametrize("explicit", ["claude", "codex", "cursor", "cursor_cloud"])
    def test_explicit_provider_overrides_cursor_markers(self, explicit: str) -> None:
        env = {
            "CAPT_HOOK_PROVIDER": explicit,
            "CURSOR_AGENT_SOCKET": "/run/cursor/api.sock",
            "CURSOR_VERSION": "1.0",
        }
        with reqenv.use_request(overrides(env)):
            assert reqenv.provider() == explicit
            assert detect_provider("preToolUse", {"cursor_version": "1.0"}) == explicit

    def test_payload_and_event_sniffing_when_provider_unset(self) -> None:
        with reqenv.use_request(overrides({})):
            assert detect_provider("preToolUse", {}) == "cursor"
            assert detect_provider("PreToolUse", {"cursor_version": "0.50.0"}) == "cursor"
            assert detect_provider("PreToolUse", {}) == "claude"

    def test_resolve_project_dir_falls_back_to_cursor_project_dir(self) -> None:
        with reqenv.use_request(overrides({"CURSOR_PROJECT_DIR": "/cursor/proj"})):
            assert paths.resolve_project_dir() == "/cursor/proj"
        with reqenv.use_request(
            overrides({"CLAUDE_PROJECT_DIR": "/claude/proj", "CURSOR_PROJECT_DIR": "/cursor/proj"})
        ):
            assert paths.resolve_project_dir() == "/claude/proj"


class TestClaudeAndCodexCompatibility:
    def test_claude_adapter_is_identity_pass_through(self) -> None:
        raw = {"session_id": "s1", "cwd": "/repo", "tool_name": "Bash", "tool_input": {"command": "ls"}}
        normalized = ClaudeCodeAdapter().normalize("PreToolUse", raw)
        assert normalized.event is Event.PreToolUse
        assert normalized.raw is raw
        assert normalized.provider == "claude"

    def test_codex_adapter_preserves_codex_envelope_rules(self) -> None:
        adapter = CodexAdapter()
        assert adapter.format_output(Event.PostToolUse, HookResult(action=Action.block, message="bad")) == {
            "decision": "block",
            "reason": "bad",
        }
        assert adapter.format_output(
            Event.PreToolUse, HookResult(action=Action.rewrite, updated_input={"command": "rg foo"})
        ) == {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": {"command": "rg foo"},
            }
        }
        assert adapter.format_output(Event.PreToolUse, HookResult(action=Action.allow)) == {
            "hookSpecificOutput": {"hookEventName": "PreToolUse"}
        }


class TestCursorNormalization:
    @pytest.mark.parametrize(("cursor_event", "expected"), list(CURSOR_EVENT_MAP.items()))
    def test_resolves_all_cursor_camel_case_events(self, cursor_event: str, expected: Event) -> None:
        assert resolve_event_name(cursor_event) is expected
        assert CursorIdeAdapter().resolve_event(cursor_event) is expected

    @pytest.mark.parametrize(
        ("cursor_name", "expected"),
        [
            ("Shell", "Bash"),
            ("StrReplace", "Edit"),
            ("Delete", "Delete"),
            ("AskQuestion", "AskUserQuestion"),
            ("MCP:slack_send", "mcp__cursor__slack_send"),
            ("MCP:slack/slack_send", "mcp__slack__slack_send"),
            ("MCP:slack:slack_send", "mcp__slack__slack_send"),
            ("MCP:mcp__slack__slack_send", "mcp__slack__slack_send"),
            ("Read", "Read"),
        ],
    )
    def test_tool_name_aliases(self, cursor_name: str, expected: str) -> None:
        assert normalize_tool_name(cursor_name) == expected

    def test_normalizes_shell_pre_tool_use_to_bash_call(self) -> None:
        raw = {
            "conversation_id": "conv-42",
            "workspace_roots": ["/repo", "/other"],
            "tool_name": "Shell",
            "tool_input": {"command": "git status"},
        }
        normalized = CursorIdeAdapter().normalize("preToolUse", raw)
        assert normalized.event is Event.PreToolUse
        assert normalized.session_id == "conv-42"
        assert normalized.raw["cwd"] == "/repo"
        assert normalized.raw["tool_name"] == "Bash"
        evt = PreToolUseEvent(_raw=normalized.raw, ctx=make_context())
        assert isinstance(evt.input, BashCall)
        assert evt.command.raw == "git status"

    def test_normalizes_file_tools_and_preserves_original_keys(self) -> None:
        adapter = CursorIdeAdapter()

        edit_norm = adapter.normalize(
            "preToolUse",
            {
                "conversation_id": "c1",
                "workspace_roots": ["/repo"],
                "tool_name": "StrReplace",
                "tool_input": {"path": "/repo/a.py", "old_string": "x", "new_string": "y"},
            },
        )
        edit_evt = PreToolUseEvent(_raw=edit_norm.raw, ctx=make_context())
        assert isinstance(edit_evt.input, EditCall)
        assert edit_evt.file is not None and str(edit_evt.file.path) == "/repo/a.py"

        write_norm = adapter.normalize(
            "preToolUse",
            {
                "conversation_id": "c1",
                "tool_name": "Write",
                "tool_input": {"path": "/repo/b.py", "contents": "print(1)\n"},
            },
        )
        write_evt = PreToolUseEvent(_raw=write_norm.raw, ctx=make_context())
        assert isinstance(write_evt.input, WriteCall)
        assert write_evt.input.content == "print(1)\n"

        read_norm = adapter.normalize(
            "preToolUse",
            {"conversation_id": "c1", "tool_name": "Read", "tool_input": {"path": "/repo/a.py"}},
        )
        assert isinstance(PreToolUseEvent(_raw=read_norm.raw, ctx=make_context()).input, ReadCall)

        glob_norm = adapter.normalize(
            "preToolUse",
            {
                "conversation_id": "c1",
                "tool_name": "Glob",
                "tool_input": {"glob_pattern": "**/*.py", "target_directory": "/repo"},
            },
        )
        glob_evt = PreToolUseEvent(_raw=glob_norm.raw, ctx=make_context())
        assert isinstance(glob_evt.input, GlobCall)
        assert glob_evt.input.pattern == "**/*.py"

        del_norm = adapter.normalize(
            "preToolUse",
            {"conversation_id": "c1", "tool_name": "Delete", "tool_input": {"path": "/repo/old.py"}},
        )
        del_evt = PreToolUseEvent(_raw=del_norm.raw, ctx=make_context())
        assert del_evt.tool_name == "Delete"
        assert del_evt.file is not None and str(del_evt.file.path) == "/repo/old.py"

    def test_normalizes_before_shell_and_before_mcp_execution(self) -> None:
        adapter = CursorIdeAdapter()

        shell_norm = adapter.normalize(
            "beforeShellExecution",
            {"conversation_id": "c1", "command": "rm -rf /tmp/x", "cwd": "/repo"},
        )
        assert shell_norm.event is Event.PreToolUse
        assert shell_norm.raw["tool_name"] == "Bash"
        assert shell_norm.raw["tool_input"]["command"] == "rm -rf /tmp/x"

        mcp_norm = adapter.normalize(
            "beforeMCPExecution",
            {
                "conversation_id": "c1",
                "tool_name": "slack/slack_send",
                "tool_input": '{"channel_id": "C1", "text": "hello"}',
            },
        )
        assert mcp_norm.event is Event.PreToolUse
        assert mcp_norm.raw["tool_name"] == "mcp__slack__slack_send"
        assert mcp_norm.raw["tool_input"] == {"channel_id": "C1", "text": "hello"}

    def test_normalizes_post_tool_use_and_failure_outputs(self) -> None:
        adapter = CursorIdeAdapter()

        post_json = adapter.normalize(
            "postToolUse",
            {"conversation_id": "c1", "tool_name": "Shell", "tool_output": '{"exit_code": 0, "stdout": "ok"}'},
        )
        assert PostToolUseEvent(_raw=post_json.raw, ctx=make_context()).tool_response == {
            "exit_code": 0,
            "stdout": "ok",
        }

        post_text = adapter.normalize(
            "postToolUse",
            {"conversation_id": "c1", "tool_name": "Shell", "tool_output": "plain stdout"},
        )
        assert PostToolUseEvent(_raw=post_text.raw, ctx=make_context()).tool_response == "plain stdout"

        fail_norm = adapter.normalize(
            "postToolUseFailure",
            {"conversation_id": "c1", "tool_name": "Shell", "error_message": "ForbiddenException"},
        )
        fail_evt = PostToolUseFailureEvent(_raw=fail_norm.raw, ctx=make_context())
        assert fail_evt.error == "ForbiddenException"
        assert fail_evt.tool_name == "Bash"


class TestCursorEnvelopes:
    def test_pre_tool_use_envelopes_and_ask_degradation(self) -> None:
        adapter = CursorIdeAdapter()
        pre_ctx = adapter.normalize("preToolUse", {"tool_name": "Shell", "tool_input": {"command": "git push"}})
        shell_ctx = adapter.normalize("beforeShellExecution", {"command": "git push"})
        mcp_ctx = adapter.normalize("beforeMCPExecution", {"tool_name": "slack_send", "tool_input": {}})

        assert adapter.format_output(
            Event.PreToolUse, HookResult(action=Action.block, message="nope"), context=pre_ctx
        ) == {"permission": "deny", "user_message": "nope", "agent_message": "nope"}

        # preToolUse cannot enforce "ask", so confirm degrades explicitly to deny
        assert adapter.format_output(
            Event.PreToolUse, HookResult(action=Action.block, message="confirm?", confirm=True), context=pre_ctx
        ) == {"permission": "deny", "user_message": "confirm?", "agent_message": "confirm?"}

        # beforeShellExecution / beforeMCPExecution natively support "ask"
        assert adapter.format_output(
            Event.PreToolUse, HookResult(action=Action.block, message="confirm?", confirm=True), context=shell_ctx
        ) == {"permission": "ask", "user_message": "confirm?", "agent_message": "confirm?"}
        assert adapter.format_output(
            Event.PreToolUse, HookResult(action=Action.block, message="confirm?", confirm=True), context=mcp_ctx
        ) == {"permission": "ask", "user_message": "confirm?", "agent_message": "confirm?"}

        assert adapter.format_output(
            Event.PreToolUse, HookResult(action=Action.warn, message="heads up"), context=pre_ctx
        ) == {"permission": "allow", "agent_message": "heads up"}

    def test_pre_tool_use_rewrite_reverse_maps_cursor_keys(self) -> None:
        adapter = CursorIdeAdapter()

        shell_ctx = adapter.normalize("preToolUse", {"tool_name": "Shell", "tool_input": {"command": "grep foo"}})
        assert adapter.format_output(
            Event.PreToolUse,
            HookResult(action=Action.rewrite, updated_input={"command": "rg foo"}, note="use rg"),
            context=shell_ctx,
        ) == {"permission": "allow", "updated_input": {"command": "rg foo"}, "agent_message": "use rg"}

        write_ctx = adapter.normalize(
            "preToolUse", {"tool_name": "Write", "tool_input": {"path": "/repo/a.py", "contents": "old"}}
        )
        assert adapter.format_output(
            Event.PreToolUse,
            HookResult(action=Action.rewrite, updated_input={"file_path": "/repo/a.py", "content": "new"}),
            context=write_ctx,
        ) == {"permission": "allow", "updated_input": {"path": "/repo/a.py", "contents": "new"}}

        # beforeShellExecution cannot rewrite command
        before_shell = adapter.normalize("beforeShellExecution", {"command": "grep foo"})
        assert adapter.format_output(
            Event.PreToolUse,
            HookResult(action=Action.rewrite, updated_input={"command": "rg foo"}, note="use rg"),
            context=before_shell,
        ) == {"permission": "allow", "agent_message": "use rg"}

    def test_non_tool_event_envelopes(self) -> None:
        adapter = CursorIdeAdapter()

        assert adapter.format_output(Event.PostToolUse, HookResult(action=Action.warn, message="note")) == {
            "additional_context": "note"
        }
        assert adapter.format_output(Event.PostToolUseFailure, HookResult(action=Action.warn, message="retry")) == {
            "additional_context": "retry"
        }
        assert adapter.format_output(Event.UserPromptSubmit, HookResult(action=Action.block, message="blocked")) == {
            "continue": False,
            "user_message": "blocked",
        }
        assert adapter.format_output(Event.Stop, HookResult(action=Action.block, message="finish tests")) == {
            "followup_message": "finish tests"
        }
        assert adapter.format_output(Event.SubagentStop, HookResult(action=Action.warn, message="summarize")) == {
            "followup_message": "summarize"
        }
        assert adapter.format_output(Event.Stop, HookResult(action=Action.allow)) is None
        assert adapter.format_output(Event.PreCompact, HookResult(action=Action.warn, message="keep context")) == {
            "user_message": "keep context"
        }

        start_ctx = adapter.normalize("sessionStart", {"conversation_id": "conv-9"})
        assert adapter.format_output(
            Event.SessionStart, HookResult(action=Action.warn, message="welcome"), context=start_ctx
        ) == {"env": {"CAPT_HOOK_SESSION_ID": "conv-9"}, "additional_context": "welcome"}
        assert adapter.finalize_envelope(Event.SessionStart, None, context=start_ctx) == {
            "env": {"CAPT_HOOK_SESSION_ID": "conv-9"}
        }

    def test_denies_and_fail_open_helpers_recognize_cursor(self) -> None:
        assert denies({"permission": "deny"})
        assert denies({"continue": False})
        assert not denies({"permission": "allow"})
        assert not denies({"continue": True})

        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "cursor"})):
            fo = fail_open_envelope(Event.PreToolUse, "skipped")
            assert fo == {"permission": "allow", "user_message": "skipped", "agent_message": "skipped"}
            merged = with_warning(Event.PreToolUse, {"permission": "deny", "user_message": "blocked"}, "warn")
            assert merged == {"permission": "deny", "user_message": "blocked\n\nwarn"}


class _MetadataHandler(http.server.BaseHTTPRequestHandler):
    agent_id: str = "bc-test-agent-id"
    status_code: int = 200

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/v1/meta-data/agent/id":
            body = self.agent_id.encode("utf-8")
            self.send_response(self.status_code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass


class _UnixHTTPServer(socketserver.UnixStreamServer):
    allow_reuse_address = True


class TestCursorCloudAdapter:
    def test_fetches_bc_id_from_cursor_agent_socket(self) -> None:
        # macOS caps a unix socket path at 104 bytes and tmp_path under /var/folders runs past it.
        short = Path(tempfile.mkdtemp(prefix="cch", dir="/tmp"))
        sock_path = short / "api.sock"
        server = _UnixHTTPServer(str(sock_path), _MetadataHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            clear_socket_cache()
            with reqenv.use_request(overrides({"CURSOR_AGENT_SOCKET": str(sock_path)})):
                assert fetch_agent_id() == "bc-test-agent-id"
                norm = CursorCloudAdapter().normalize(
                    "preToolUse", {"tool_name": "Shell", "tool_input": {"command": "ls"}}
                )
                assert norm.session_id == "bc-test-agent-id"
                assert norm.provider == "cursor_cloud"
        finally:
            server.shutdown()
            server.server_close()
            shutil.rmtree(short, ignore_errors=True)

    def test_missing_socket_falls_back_gracefully(self, tmp_path: Path) -> None:
        missing = str(tmp_path / "nonexistent.sock")
        with reqenv.use_request(
            overrides({"CURSOR_AGENT_SOCKET": missing, "CURSOR_CONVERSATION_ID": "bc-env-fallback"})
        ):
            assert fetch_agent_id() is None
            norm = CursorCloudAdapter().normalize("preToolUse", {"tool_name": "Shell", "tool_input": {"command": "ls"}})
            assert norm.session_id == "bc-env-fallback"

    def test_redacted_http_mcp_tool_output_is_handled_gracefully(self) -> None:
        assert is_redacted_tool_output('{"redacted": true}')
        assert is_redacted_tool_output({"redacted": True})
        assert not is_redacted_tool_output({"redacted": True, "extra": 1})

        adapter = CursorCloudAdapter()
        norm = adapter.normalize(
            "postToolUse",
            {
                "conversation_id": "bc-1",
                "tool_name": "MCP:linear/get_issue",
                "tool_output": '{"redacted": true}',
            },
        )
        evt = PostToolUseEvent(_raw=norm.raw, ctx=make_context())
        assert evt.tool_response is None
        assert evt.tool_response_redacted is True

    def test_lazy_first_event_init_fires_once_when_session_start_absent(self, tmp_path: Path) -> None:
        started: list[str] = []

        @on(Event.SessionStart)
        def init_hook(evt: Any) -> HookResult | None:
            started.append(evt.session_id)
            return None

        hook(Event.PreToolUse, "no force push", block=True, only_if=[Runs("git", "push", "--force")])

        session_dir = ensure_session(
            reqenv.SessionId("bc-lazy-1") if hasattr(reqenv, "SessionId") else _sid("bc-lazy-1")
        )
        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "cursor_cloud"}, session_id="bc-lazy-1")):
            norm1 = normalize_event(
                "preToolUse", {"conversation_id": "bc-lazy-1", "tool_name": "Shell", "tool_input": {"command": "ls"}}
            )
            with use_dispatch(norm1):
                dispatch_event(tmp_path, norm1.event, norm1.raw, session_dir=session_dir)

            norm2 = normalize_event(
                "preToolUse", {"conversation_id": "bc-lazy-1", "tool_name": "Shell", "tool_input": {"command": "pwd"}}
            )
            with use_dispatch(norm2):
                dispatch_event(tmp_path, norm2.event, norm2.raw, session_dir=session_dir)

        assert started == ["bc-lazy-1"]

    def test_explicit_session_start_prevents_duplicate_lazy_init(self, tmp_path: Path) -> None:
        started: list[str] = []

        @on(Event.SessionStart)
        def init_hook(evt: Any) -> HookResult | None:
            started.append(evt.session_id)
            return None

        session_dir = ensure_session(_sid("bc-explicit-1"))
        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "cursor_cloud"}, session_id="bc-explicit-1")):
            start_norm = normalize_event("sessionStart", {"conversation_id": "bc-explicit-1"})
            with use_dispatch(start_norm):
                dispatch_event(tmp_path, start_norm.event, start_norm.raw, session_dir=session_dir)

            tool_norm = normalize_event(
                "preToolUse",
                {"conversation_id": "bc-explicit-1", "tool_name": "Shell", "tool_input": {"command": "ls"}},
            )
            with use_dispatch(tool_norm):
                dispatch_event(tmp_path, tool_norm.event, tool_norm.raw, session_dir=session_dir)

        assert started == ["bc-explicit-1"]


def _sid(value: str) -> Any:
    from cc_transcript.ids import SessionId

    return SessionId(value)


class TestHarnessCondition:
    def test_harness_condition_validation(self) -> None:
        with pytest.raises(ValueError, match="at least one"):
            Harness()
        with pytest.raises(ValueError, match="unsupported harness"):
            Harness("curser")

    def test_harness_condition_matches_providers_and_cursor_family(self) -> None:
        nudge("cursor only", events=Event.PreToolUse, only_if=[Harness("cursor")])
        nudge("cloud only", events=Event.PreToolUse, only_if=[Harness("cursor_cloud")])
        nudge("non-cursor", events=Event.PreToolUse, skip_if=[Harness("cursor")])

        evt = PreToolUseEvent(
            _raw={"session_id": "s", "tool_name": "Bash", "tool_input": {"command": "ls"}}, ctx=make_context()
        )

        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "claude"})):
            out = dispatch(Event.PreToolUse, evt)
            assert isinstance(out, dict)
            assert out["hookSpecificOutput"]["additionalContext"] == "non-cursor"

        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "cursor"})):
            out = dispatch(Event.PreToolUse, evt)
            assert out == {"permission": "allow", "agent_message": "cursor only"}

        with reqenv.use_request(overrides({"CAPT_HOOK_PROVIDER": "cursor_cloud"})):
            out = dispatch(Event.PreToolUse, evt)
            assert out == {"permission": "allow", "agent_message": "cursor only\n\ncloud only"}


@pytest.mark.usefixtures("isolate_modules")
class TestCursorEndToEndAndTesting:
    # A process imports a hooks dir once: a worker dispatched after the CLI imported `hooks.guard`
    # in the same test re-imports nothing and registers no hook, so each half gets its own test.
    def test_cli_run_with_cursor_event(self, tmp_path: Path) -> None:
        hooks_dir = tmp_path / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "guard.py").write_text(
            "from captain_hook import Event, Runs, hook\n"
            'hook(Event.PreToolUse, "Block force push", block=True, only_if=[Runs("git", "push", "--force")])\n'
        )
        payload = json.dumps(
            {
                "conversation_id": "conv-cli-1",
                "workspace_roots": [str(tmp_path)],
                "tool_name": "Shell",
                "tool_input": {"command": "git push --force"},
            }
        )
        from captain_hook.snapshots.client import CURRENT_CLIENT
        from captain_hook.testing.snapshots import FixtureOwner

        fixture = FixtureOwner()
        token = CURRENT_CLIENT.set(fixture.client)
        try:
            runner = CliRunner()
            result = runner.invoke(
                cli,
                ["--root", str(tmp_path), "--hooks", str(hooks_dir), "run", "preToolUse"],
                input=payload,
            )
            assert result.exit_code == 0, result.output
            output = json.loads(result.output.strip())
            assert output == {
                "permission": "deny",
                "user_message": "Block force push",
                "agent_message": "Block force push",
            }
        finally:
            CURRENT_CLIENT.reset(token)
            fixture.close()

    def test_worker_dispatch_with_cursor_event(self, tmp_path: Path) -> None:
        hooks_dir = tmp_path / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "guard.py").write_text(
            "from captain_hook import Event, Runs, hook\n"
            'hook(Event.PreToolUse, "Block force push", block=True, only_if=[Runs("git", "push", "--force")])\n'
        )
        payload = json.dumps(
            {
                "conversation_id": "conv-cli-1",
                "workspace_roots": [str(tmp_path)],
                "tool_name": "Shell",
                "tool_input": {"command": "git push --force"},
            }
        )
        from captain_hook.snapshots.client import CURRENT_CLIENT
        from captain_hook.testing.snapshots import FixtureOwner

        fixture = FixtureOwner()
        token = CURRENT_CLIENT.set(fixture.client)
        try:
            runtime = ProductRuntime(install_writer=False)
            req = EventRequest(
                id=1,
                event="preToolUse",
                root=str(tmp_path),
                cwd=str(tmp_path),
                env={"CURSOR_VERSION": "1.0.0"},
                payload_raw=payload,
                client_pid=1,
                client_ppid=1,
                deadline_unix_ms=0,
            )
            resp, _ = runtime.dispatch(req)
            assert resp.exit == 0
            assert json.loads(resp.stdout.strip()) == {
                "permission": "deny",
                "user_message": "Block force push",
                "agent_message": "Block force push",
            }
        finally:
            CURRENT_CLIENT.reset(token)
            fixture.close()

    def test_inline_tests_with_cursor_provider(self) -> None:
        hook(
            Event.PreToolUse,
            "Never force push",
            block=True,
            only_if=[Tool("Bash"), Runs("git", "push", "--force")],
            tests={
                Input(command="git push --force"): Block(pattern="Never force push"),
                Input(command="git push"): Allow(),
            },
        )
        rewrite_command(
            "grep $$$ARGS",
            "rg $$$ARGS",
            note="Prefer rg",
            tests={Input(command="grep foo bar.py"): Rewrite(command="rg foo bar.py")},
        )
        nudge(
            "Cursor only hint",
            events=Event.PreToolUse,
            only_if=[Tool("Edit"), FilePath("*.py"), Harness("cursor")],
            tests={
                Input(tool="Edit", file="a.py", old="x", content="y"): Warn(pattern="Cursor only hint"),
                Input(tool="Edit", file="a.py", old="x", content="y", env={"CAPT_HOOK_PROVIDER": "claude"}): Allow(),
            },
        )
        hook(
            Event.Stop,
            "Run tests before stopping",
            block=True,
            only_if=[Not(Harness("codex"))],
            tests={Input(): Block(pattern="Run tests")},
        )

        results = run_inline_tests(provider="cursor")
        assert results
        failures = [(name, detail) for name, status, _ok, detail in results if status != "pass"]
        assert not failures, failures

    def test_cli_test_provider_flag(self, tmp_path: Path) -> None:
        hooks_dir = tmp_path / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "sample.py").write_text(
            "from captain_hook import Allow, Block, Event, Input, Runs, hook\n"
            "hook(\n"
            "    Event.PreToolUse,\n"
            '    "Block force push. Push normally.",\n'
            "    block=True,\n"
            '    only_if=[Runs("git", "push", "--force")],\n'
            "    tests={\n"
            '        Input(command="git push --force"): Block(pattern="Block force push"),\n'
            '        Input(command="git status"): Allow(),\n'
            "    },\n"
            ")\n"
        )
        runner = CliRunner()
        res = runner.invoke(
            cli,
            ["--root", str(tmp_path), "--hooks", str(hooks_dir), "test", "--provider", "cursor"],
        )
        assert res.exit_code == 0, res.output
        assert "2 passed, 0 failed" in res.output

    def test_to_cursor_wire_round_trip(self) -> None:
        event_name, wire = to_cursor_wire(
            Event.PreToolUse,
            {
                "session_id": "s1",
                "cwd": "/repo",
                "tool_name": "Edit",
                "tool_input": {"file_path": "/repo/x.py", "old_string": "a", "new_string": "b"},
            },
        )
        assert event_name == "preToolUse"
        assert wire["tool_name"] == "StrReplace"
        assert wire["conversation_id"] == "s1"
        assert wire["workspace_roots"] == ["/repo"]
        assert wire["tool_input"]["path"] == "/repo/x.py"

        norm = adapter_for("cursor").normalize(event_name, wire)
        assert norm.raw["tool_name"] == "Edit"
        assert norm.raw["tool_input"]["file_path"] == "/repo/x.py"


class TestCursorPluginPackaging:
    def test_cursor_plugin_manifest_is_valid(self) -> None:
        manifest_path = REPO_ROOT / ".cursor-plugin" / "plugin.json"
        assert manifest_path.is_file()
        manifest = json.loads(manifest_path.read_text())
        assert manifest["name"] == "captain-hook"
        assert (REPO_ROOT / manifest["skills"]).is_dir()
        assert (REPO_ROOT / manifest["hooks"]).is_file()

    def test_cursor_hooks_json_is_valid(self) -> None:
        hooks_path = REPO_ROOT / "hooks" / "cursor-hooks.json"
        assert hooks_path.is_file()
        raw_text = hooks_path.read_text()
        assert "CAPT_HOOK_PROVIDER" not in raw_text
        assert "CAPT_HOOK_PROVIDER" not in (REPO_ROOT / ".cursor-plugin" / "plugin.json").read_text()
        config = json.loads(raw_text)
        assert config["version"] == 1
        hooks_map = config["hooks"]
        assert isinstance(hooks_map, dict)
        assert {"preToolUse", "beforeShellExecution", "beforeMCPExecution"} <= set(hooks_map)
        for event_name, entries in hooks_map.items():
            assert event_name in CURSOR_EVENT_MAP
            assert event_name[0].islower()
            assert isinstance(entries, list) and len(entries) == 1
            entry = entries[0]
            assert entry["command"] == f'"${{CURSOR_PLUGIN_ROOT}}/captain_hook/bin/hook" run {event_name}'
        assert hooks_map["stop"][0]["loop_limit"] is None
        assert hooks_map["subagentStop"][0]["loop_limit"] is None
