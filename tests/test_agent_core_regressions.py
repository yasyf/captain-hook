from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import jsonschema
import pytest
from referencing import Registry, Resource

from captain_hook.app import RegisteredHook, State
from captain_hook.cli import _prepare_event_dispatch
from captain_hook.conditions import is_waiting
from captain_hook.events import SubagentStopEvent
from captain_hook.harness.pi import reverse_map_pi_tool_input
from captain_hook.harness.registry import NormalizedEvent, adapter_for, use_dispatch
from captain_hook.protocol.v1 import (
    EVENT_TIMEOUT_MS,
    default_timeout_ms,
    resolve_deadline_unix_ms,
    v1_request_to_dsl_raw,
)
from captain_hook.snapshots.client import CURRENT_CLIENT, EvidenceIncomplete
from captain_hook.tasks import Tasks
from captain_hook.testing.snapshots import FixtureOwner
from captain_hook.transcripts import load_transcript, needle_forms, scan_excerpt, tail_transcript
from captain_hook.types import Action, Event, HookResult, HookSpec
from captain_hook.util import reqenv
from captain_hook.worker.runtime import ProductRuntime
from captain_hook.worker.v1 import V1WorkerServer

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_DIR = REPO_ROOT / "tests" / "fixtures" / "protocol_v1" / "schema"


def load_schema_registry() -> tuple[Registry[Any], dict[str, dict[str, Any]]]:
    resources: list[tuple[str, Resource[Any]]] = []
    schemas: dict[str, dict[str, Any]] = {}
    for schema_path in sorted(SCHEMA_DIR.glob("*.schema.json")):
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        name = schema_path.name.removesuffix(".schema.json")
        schemas[name] = schema
        resource = Resource.from_contents(schema)
        if "$id" in schema:
            resources.append((schema["$id"], resource))
        resources.append((schema_path.name, resource))
    return Registry().with_resources(resources), schemas


REGISTRY, SCHEMAS = load_schema_registry()


def validate_v1(msg: dict[str, Any]) -> None:
    validator = jsonschema.Draft202012Validator(SCHEMAS[msg["type"]], registry=REGISTRY)
    validator.validate(msg)


class TestSubagentStopBackgroundWork:
    @pytest.mark.parametrize(
        ("field", "payload"),
        [
            ("background_tasks", [{"id": "bg-1", "type": "shell", "status": "running"}]),
            ("session_crons", [{"id": "cron-1", "schedule": "* * * * *", "recurring": True, "prompt": "check"}]),
        ],
    )
    def test_claude_subagent_stop_preserves_background_work(
        self, tmp_path: Path, field: str, payload: list[dict[str, Any]]
    ) -> None:
        adapter = adapter_for("claude")
        raw = {
            "session_id": "s-bg",
            "cwd": str(tmp_path),
            "transcript_path": str(tmp_path / "parent.jsonl"),
            "agent_id": "worker-1",
            "agent_type": "worker",
            "agent_transcript_path": str(tmp_path / "parent" / "subagents" / "agent-worker-1.jsonl"),
            "stop_hook_active": False,
            field: payload,
        }
        call = adapter.to_v1_request("SubagentStop", raw, request_id="ss-bg", timestamp_ms=1000)
        validate_v1(call.request)
        assert call.request[field] == payload

        roundtrip = v1_request_to_dsl_raw(call.request)
        assert roundtrip[field] == payload
        evt = SubagentStopEvent(_raw=roundtrip, ctx=cast(Any, None))
        assert evt.has_background_work is True
        assert is_waiting(evt) is True

    def test_cursor_and_pi_subagent_stop_preserve_background_work(self, tmp_path: Path) -> None:
        tasks = [{"id": "bg-1", "type": "shell", "status": "running"}]
        crons = [{"id": "cron-1", "schedule": "* * * * *", "recurring": True, "prompt": "check"}]
        for provider, event_name in (("cursor", "subagentStop"), ("pi", "SubagentStop")):
            call = adapter_for(provider).to_v1_request(
                event_name,
                {
                    "session_id": "s-bg",
                    "conversation_id": "s-bg",
                    "cwd": str(tmp_path),
                    "stop_hook_active": False,
                    "background_tasks": tasks,
                    "session_crons": crons,
                },
                request_id="ss-bg",
                timestamp_ms=1000,
            )
            validate_v1(call.request)
            roundtrip = v1_request_to_dsl_raw(call.request)
            assert roundtrip["background_tasks"] == tasks
            assert roundtrip["session_crons"] == crons


class TestClaudeParentAndLaneTranscriptPaths:
    def test_subagent_tool_event_keeps_parent_path_for_tasks_and_loads_lane(self, tmp_path: Path) -> None:
        from cc_transcript.query import Session

        parent = tmp_path / "parent.jsonl"
        lane = tmp_path / "parent" / "subagents" / "agent-a.jsonl"
        lane.parent.mkdir(parents=True)
        (lane.parent / "agent-a.meta.json").write_text(json.dumps({"teamName": "shared-team"}), encoding="utf-8")

        raw = {
            "session_id": "s",
            "cwd": str(tmp_path),
            "agent_id": "a",
            "agent_type": "worker",
            "transcript_path": str(parent),
            "tool_name": "Bash",
            "tool_input": {"command": "true"},
            "tool_use_id": "t1",
            "permission_mode": "plan",
        }
        adapter = adapter_for("claude")
        call = adapter.to_v1_request("PreToolUse", raw, request_id="r1", timestamp_ms=1000)
        validate_v1(call.request)
        assert call.request["context"]["transcript_path"] == str(parent)

        roundtrip = v1_request_to_dsl_raw(call.request)
        assert roundtrip["transcript_path"] == str(parent)
        with reqenv.use_request(
            reqenv.RequestOverrides(env={"CAPT_HOOK_PROVIDER": "claude"}, cwd=str(tmp_path), client_ppid=0, session_id="s")
        ):
            assert Tasks.list_id("s", Path(roundtrip["transcript_path"])) == "shared-team"
            loaded: list[Path] = []

            def fake_loader(path: str | Path | None) -> Session:
                assert path is not None
                loaded.append(Path(path))
                return Session(())

            with use_dispatch(call.as_normalized(roundtrip)):
                evt, transcript, _, _ = _prepare_event_dispatch(
                    tmp_path,
                    Event.PreToolUse,
                    roundtrip,
                    session_dir=None,
                    transcript_loader=fake_loader,
                )
                try:
                    assert evt.transcript_path == parent
                    assert evt.ctx.root_path == parent
                    _ = evt.ctx.t.events
                    assert loaded == [lane]
                finally:
                    transcript.release()

    def test_explicit_agent_transcript_path_preserves_parent_and_beats_derivation(self, tmp_path: Path) -> None:
        from cc_transcript.query import Session

        parent = tmp_path / "parent.jsonl"
        explicit_lane = tmp_path / "custom-agent.jsonl"
        meta_dir = tmp_path / "parent" / "subagents"
        meta_dir.mkdir(parents=True)
        (meta_dir / "agent-tm1.meta.json").write_text(json.dumps({"teamName": "shared-team"}), encoding="utf-8")

        raw = {
            "session_id": "s",
            "cwd": str(tmp_path),
            "agent_id": "tm1",
            "transcript_path": str(parent),
            "agent_transcript_path": str(explicit_lane),
            "tool_name": "Bash",
            "tool_input": {"command": "echo hi"},
        }
        adapter = adapter_for("claude")
        call = adapter.to_v1_request("PreToolUse", raw, request_id="r2", timestamp_ms=1000)
        validate_v1(call.request)
        assert call.request["context"]["transcript_path"] == str(parent)
        assert call.agent_transcript_path == str(explicit_lane)

        roundtrip = v1_request_to_dsl_raw(call.request)
        if call.agent_transcript_path:
            roundtrip["agent_transcript_path"] = call.agent_transcript_path
        loaded: list[Path] = []

        def fake_loader(path: str | Path | None) -> Session:
            assert path is not None
            loaded.append(Path(path))
            return Session(())

        with (
            reqenv.use_request(
                reqenv.RequestOverrides(
                    env={"CAPT_HOOK_PROVIDER": "claude"}, cwd=str(tmp_path), client_ppid=0, session_id="s"
                )
            ),
            use_dispatch(call.as_normalized(roundtrip)),
        ):
            assert Tasks.list_id("s", Path(roundtrip["transcript_path"])) == "shared-team"
            evt, transcript, _, _ = _prepare_event_dispatch(
                tmp_path,
                Event.PreToolUse,
                roundtrip,
                session_dir=None,
                transcript_loader=fake_loader,
            )
            try:
                assert evt.transcript_path == parent
                assert evt.ctx.root_path == parent
                _ = evt.ctx.t.events
                assert loaded == [explicit_lane]
            finally:
                transcript.release()


class TestTranscriptFormatAdmission:
    @pytest.mark.parametrize("first_record_pad", [64, 4 * 1024 * 1024])
    def test_claude_tail_does_not_open_or_sniff_first_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_record_pad: int
    ) -> None:
        transcript = tmp_path / f"claude-{first_record_pad}.jsonl"
        first = json.dumps(
            {
                "type": "user",
                "uuid": "u1",
                "sessionId": "s-tail",
                "timestamp": "2026-12-16T00:00:00Z",
                "message": {"role": "user", "content": "x" * first_record_pad},
            }
        )
        second = json.dumps(
            {
                "type": "user",
                "uuid": "u2",
                "sessionId": "s-tail",
                "timestamp": "2026-12-16T00:00:01Z",
                "message": {"role": "user", "content": "recent tail prompt"},
            }
        )
        transcript.write_text(f"{first}\n{second}\n", encoding="utf-8")

        opened: list[Path] = []
        real_open = Path.open

        def tracked_open(self: Path, *args: Any, **kwargs: Any) -> Any:
            if self == transcript:
                opened.append(self)
            return real_open(self, *args, **kwargs)

        owner = FixtureOwner()
        token = CURRENT_CLIENT.set(owner.client)
        try:
            monkeypatch.setattr(Path, "open", tracked_open)
            with reqenv.use_request(
                reqenv.RequestOverrides(
                    env={"CAPT_HOOK_PROVIDER": "claude"}, cwd=str(tmp_path), client_ppid=0, session_id="s-tail"
                )
            ):
                session = tail_transcript(transcript, 1)
            assert opened == []
            assert len(session.events) == 1
        finally:
            CURRENT_CLIENT.reset(token)
            owner.close()

    def test_claude_load_without_client_fails_without_sniffing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        transcript = tmp_path / "claude.jsonl"
        transcript.write_text('{"type":"user","message":{"role":"user","content":"hi"}}\n', encoding="utf-8")
        opened: list[Path] = []
        real_open = Path.open

        def tracked_open(self: Path, *args: Any, **kwargs: Any) -> Any:
            if self == transcript:
                opened.append(self)
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", tracked_open)
        with reqenv.use_request(
            reqenv.RequestOverrides(
                env={"CAPT_HOOK_PROVIDER": "claude"}, cwd=str(tmp_path), client_ppid=0, session_id="s-no-client"
            )
        ):
            with pytest.raises(EvidenceIncomplete, match="admitted snapshot client"):
                load_transcript(transcript)
        assert opened == []

    def test_claude_scan_excerpt_opens_file_once_without_sniffing_first_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        transcript = tmp_path / "claude-excerpt.jsonl"
        first = json.dumps(
            {
                "type": "user",
                "uuid": "u1",
                "sessionId": "s-ex",
                "timestamp": "2026-12-16T00:00:00Z",
                "message": {"role": "user", "content": "a" * (512 * 1024)},
            }
        )
        last = json.dumps(
            {
                "type": "user",
                "uuid": "u2",
                "sessionId": "s-ex",
                "timestamp": "2026-12-16T00:00:01Z",
                "message": {"role": "user", "content": "needle_marker_tail"},
            }
        )
        transcript.write_text(f"{first}\n{last}\n", encoding="utf-8")

        opens = 0
        real_open = Path.open

        def tracked_open(self: Path, *args: Any, **kwargs: Any) -> Any:
            nonlocal opens
            if self == transcript:
                opens += 1
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", tracked_open)
        with reqenv.use_request(
            reqenv.RequestOverrides(
                env={"CAPT_HOOK_PROVIDER": "claude"}, cwd=str(tmp_path), client_ppid=0, session_id="s-ex"
            )
        ):
            session = scan_excerpt(transcript, frozenset((needle_forms("needle_marker_tail"),)), tail_bytes=4096)
        assert opens == 1
        assert len(session.events) == 1


class TestStandaloneV1WorkerSnapshotAdmission:
    def _write_claude_transcript(self, path: Path) -> None:
        lines = [
            json.dumps(
                {
                    "type": "user",
                    "uuid": "u1",
                    "sessionId": "s-v1-snap",
                    "timestamp": "2026-12-16T00:00:00Z",
                    "message": {"role": "user", "content": "check snapshot admission"},
                }
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "uuid": "a1",
                    "parentUuid": "u1",
                    "sessionId": "s-v1-snap",
                    "timestamp": "2026-12-16T00:00:01Z",
                    "message": {"role": "assistant", "model": "claude", "content": [{"type": "text", "text": "ok"}]},
                }
            ),
        ]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _make_runtime(self, bg_seen: list[int], bg_done: threading.Event) -> ProductRuntime:
        from types import SimpleNamespace

        state = State()

        def read_sync(evt: Any) -> HookResult:
            count = len(evt.ctx.t.events)
            return HookResult(action=Action.warn, message=f"events={count}")

        def read_async(evt: Any) -> None:
            bg_seen.append(len(evt.ctx.t.events))
            bg_done.set()

        state.hooks.append(
            RegisteredHook(
                spec=HookSpec(events=Event.PreToolUse),
                name="sync_transcript_reader",
                source_file="/hooks/sync_reader.py",
                handler=read_sync,
            )
        )
        state.hooks.append(
            RegisteredHook(
                spec=HookSpec(events=Event.PreToolUse, async_=True),
                name="async_transcript_reader",
                source_file="/hooks/async_reader.py",
                handler=read_async,
            )
        )
        registry = SimpleNamespace(
            get=lambda **_: SimpleNamespace(state=state, tools={}, discovery_stdout="", discovery_stderr="")
        )
        return ProductRuntime(registry_factory=lambda _: registry, install_writer=False)

    def test_stdio_stream_admits_foreground_and_background_snapshot_clients(self, tmp_path: Path) -> None:
        transcript = tmp_path / "claude.jsonl"
        self._write_claude_transcript(transcript)
        bg_seen: list[int] = []
        bg_done = threading.Event()
        runtime = self._make_runtime(bg_seen, bg_done)
        server = V1WorkerServer(runtime=runtime, version="test")
        request = {
            "v": 1,
            "type": "tool.before",
            "id": "snap-stdio",
            "context": {
                "harness": "claude-code",
                "session_id": "s-v1-snap",
                "cwd": str(tmp_path),
                "root": str(tmp_path),
                "transcript_path": str(transcript),
                "timestamp_ms": int(time.time() * 1000),
            },
            "tool_name": "Bash",
            "tool_input": {"command": "echo hi"},
        }
        out = io.BytesIO()
        try:
            server.serve_stream(io.BytesIO(json.dumps(request).encode("utf-8") + b"\n"), out)
            assert bg_done.wait(timeout=5.0)
        finally:
            server.close()
            runtime.close()
        reply = json.loads(out.getvalue().decode("utf-8"))
        validate_v1(reply)
        assert reply["type"] == "tool.before.ok"
        assert reply["action"] == "allow"
        assert reply["additional_context"] == "events=2"
        assert bg_seen == [2]

    def test_uds_transport_admits_snapshot_clients(self) -> None:
        short_dir = Path(tempfile.mkdtemp(prefix="chsnap-"))
        try:
            transcript = short_dir / "claude.jsonl"
            self._write_claude_transcript(transcript)
            sock_path = short_dir / "run" / "w.sock"
            bg_seen: list[int] = []
            bg_done = threading.Event()
            runtime = self._make_runtime(bg_seen, bg_done)
            server = V1WorkerServer(runtime=runtime, version="test")
            thread = threading.Thread(target=server.serve_uds, args=(sock_path,), daemon=True)
            thread.start()
            deadline = time.monotonic() + 5.0
            while not sock_path.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert sock_path.exists()

            request = {
                "v": 1,
                "type": "tool.before",
                "id": "snap-uds",
                "context": {
                    "harness": "claude-code",
                    "session_id": "s-v1-snap",
                    "cwd": str(short_dir),
                    "root": str(short_dir),
                    "transcript_path": str(transcript),
                    "timestamp_ms": int(time.time() * 1000),
                },
                "tool_name": "Bash",
                "tool_input": {"command": "echo hi"},
            }
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(str(sock_path))
                client.sendall(json.dumps(request).encode("utf-8") + b"\n")
                buf = bytearray()
                while not buf.endswith(b"\n"):
                    chunk = client.recv(65536)
                    assert chunk
                    buf.extend(chunk)
            reply = json.loads(buf.decode("utf-8"))
            validate_v1(reply)
            assert reply["type"] == "tool.before.ok"
            assert reply["additional_context"] == "events=2"
            assert bg_done.wait(timeout=5.0)
            assert bg_seen == [2]

            server.stop()
            thread.join(timeout=5.0)
            runtime.close()
        finally:
            shutil.rmtree(short_dir, ignore_errors=True)


class TestPiPluginStderrAndProtocolFixes:
    def test_stdio_worker_drains_large_stderr_without_deadlock(self, tmp_path: Path) -> None:
        node = shutil.which("node")
        assert node is not None
        hooks_dir = tmp_path / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "noisy.py").write_text(
            "import sys\n"
            "from captain_hook import Event, HookResult, on\n\n"
            "@on(Event.PreToolUse)\n"
            "def noisy(evt):\n"
            "    sys.stderr.write('X' * 262144 + '\\n')\n"
            "    sys.stderr.flush()\n"
            "    return evt.warn('survived large stderr')\n",
            encoding="utf-8",
        )
        claude_cfg = tmp_path / "empty-claude"
        claude_cfg.mkdir()
        script = tmp_path / "run_stderr_drain.mjs"
        script.write_text(
            f"""
import assert from "node:assert/strict";
import captHookExtension from {json.dumps(str(REPO_ROOT / "pi-plugin" / "extensions" / "capt-hook.ts"))};

const handlers = new Map();
const mockPi = {{
  on(event, fn) {{
    handlers.set(event, fn);
  }},
  sendMessage() {{}},
}};
const mockCtx = {{
  cwd: {json.dumps(str(tmp_path))},
  hasUI: false,
  isIdle: () => true,
  sessionManager: {{
    getSessionId: () => "pi-stderr-drain",
    getSessionFile: () => undefined,
  }},
  ui: {{
    notify() {{}},
  }},
}};
captHookExtension(mockPi);
await handlers.get("session_start")({{}}, mockCtx);
const res = await handlers.get("tool_call")(
  {{ toolCallId: "tc-1", toolName: "bash", input: {{ command: "echo ok" }} }},
  mockCtx,
);
assert.equal(res, undefined);
const after = await handlers.get("tool_result")(
  {{
    toolCallId: "tc-1",
    toolName: "bash",
    input: {{ command: "echo ok" }},
    content: [{{ type: "text", text: "ok" }}],
    isError: false,
  }},
  mockCtx,
);
assert.ok(after);
assert.equal(after.content[1].text, "survived large stderr");
await handlers.get("session_shutdown")({{}}, mockCtx);
""",
            encoding="utf-8",
        )
        env = {
            **os.environ,
            "CAPT_HOOK_PI_PYTHON": sys.executable,
            "CLAUDE_CONFIG_DIR": str(claude_cfg),
            "PYTHONPATH": str(REPO_ROOT),
        }
        proc = subprocess.run(
            [node, str(script)],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        assert proc.stderr.count("X") >= 262144

    def test_tool_after_block_forces_is_error_true(self, tmp_path: Path) -> None:
        node = shutil.which("node")
        assert node is not None
        script = tmp_path / "run_tool_after_block.mjs"
        script.write_text(
            f"""
import assert from "node:assert/strict";
import {{ applyToolAfterResponse }} from {json.dumps(str(REPO_ROOT / "pi-plugin" / "extensions" / "protocol-v1.ts"))};

const event = {{
  content: [{{ type: "text", text: "raw output" }}],
  details: {{ exitCode: 0 }},
  structuredContent: {{ ok: true }},
  isError: false,
}};

const blocked = applyToolAfterResponse(
  {{ v: 1, type: "tool.after.ok", id: "1", action: "block", reason: "secret leaked" }},
  event,
);
assert.deepEqual(blocked, {{
  content: [
    {{ type: "text", text: "raw output" }},
    {{ type: "text", text: "secret leaked" }},
  ],
  details: {{ exitCode: 0 }},
  structuredContent: {{ ok: true }},
  isError: true,
}});

const blockedWithoutReason = applyToolAfterResponse(
  {{ v: 1, type: "tool.after.ok", id: "2", action: "block" }},
  event,
);
assert.deepEqual(blockedWithoutReason, {{
  content: [{{ type: "text", text: "raw output" }}],
  details: {{ exitCode: 0 }},
  structuredContent: {{ ok: true }},
  isError: true,
}});

const allowed = applyToolAfterResponse(
  {{ v: 1, type: "tool.after.ok", id: "3", action: "allow", additional_context: "fyi" }},
  event,
);
assert.equal(allowed.isError, false);
""",
            encoding="utf-8",
        )
        proc = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=15, check=False)
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    def test_pi_grep_added_options_reverse_mapped_in_python_and_ts(self, tmp_path: Path) -> None:
        node = shutil.which("node")
        assert node is not None
        context = NormalizedEvent(
            provider="pi",
            event=Event.PreToolUse,
            raw={},
            source_event="tool_call",
            original_tool_name="grep",
            original_tool_input={"pattern": "needle"},
        )
        rewritten = {
            "pattern": "needle",
            "-i": True,
            "-C": 3,
            "head_limit": 25,
        }
        mapped = reverse_map_pi_tool_input(rewritten, context)
        assert mapped == {
            "pattern": "needle",
            "ignoreCase": True,
            "context": 3,
            "limit": 25,
        }
        context_without_orig = NormalizedEvent(
            provider="pi",
            event=Event.PreToolUse,
            raw={},
            source_event="tool_call",
            original_tool_name="grep",
            original_tool_input=None,
        )
        assert reverse_map_pi_tool_input(rewritten, context_without_orig) == {
            "pattern": "needle",
            "ignoreCase": True,
            "context": 3,
            "limit": 25,
        }

        script = tmp_path / "run_grep_reverse_map.mjs"
        script.write_text(
            f"""
import assert from "node:assert/strict";
import {{
  applyToolBeforeResponse,
  reverseMapPiToolInput,
}} from {json.dumps(str(REPO_ROOT / "pi-plugin" / "extensions" / "protocol-v1.ts"))};

const rewritten = {{ pattern: "needle", "-i": true, "-C": 3, head_limit: 25 }};
assert.deepEqual(reverseMapPiToolInput(rewritten, "grep", {{ pattern: "needle" }}), {{
  pattern: "needle",
  ignoreCase: true,
  context: 3,
  limit: 25,
}});
assert.deepEqual(reverseMapPiToolInput(rewritten, "grep", null), {{
  pattern: "needle",
  ignoreCase: true,
  context: 3,
  limit: 25,
}});

const outcome = applyToolBeforeResponse(
  {{ v: 1, type: "tool.before.ok", id: "g1", action: "rewrite", updated_input: rewritten }},
  "grep",
  {{ pattern: "needle" }},
);
assert.deepEqual(outcome, {{
  mutated_input: {{
    pattern: "needle",
    ignoreCase: true,
    context: 3,
    limit: 25,
  }},
}});
""",
            encoding="utf-8",
        )
        proc = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=15, check=False)
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"


class TestProtocolV1DefaultDeadlines:
    @pytest.mark.parametrize(
        ("msg_type", "expected_ms", "event", "extra"),
        [
            ("session.end", 2_000, Event.SessionEnd, {"reason": "logout"}),
            ("notification", 2_000, Event.Notification, {"message": "ping"}),
            ("session.start", 10_000, Event.SessionStart, {"source": "startup"}),
            ("prompt.submit", 10_000, Event.UserPromptSubmit, {"prompt": "hi"}),
            ("tool.after", 10_000, Event.PostToolUse, {"tool_name": "Bash", "tool_input": {"command": "ls"}, "is_error": False}),
            ("subagent.start", 10_000, Event.SubagentStart, {"agent_id": "a1", "subagent_type": "worker"}),
            ("subagent.stop", 10_000, Event.SubagentStop, {"agent_id": "a1", "stop_hook_active": False}),
            ("tool.before", 30_000, Event.PreToolUse, {"tool_name": "Bash", "tool_input": {"command": "ls"}}),
            ("turn.stop", 30_000, Event.Stop, {"stop_hook_active": False}),
            ("compact.before", 30_000, Event.PreCompact, {"trigger": "auto"}),
            ("permission.request", 300_000, Event.PermissionRequest, {"tool_name": "Bash", "tool_input": {"command": "ls"}}),
        ],
    )
    @pytest.mark.parametrize("wire_deadline", [None, 0])
    def test_runtime_applies_event_default_deadline_when_omitted_or_zero(
        self,
        tmp_path: Path,
        msg_type: str,
        expected_ms: int,
        event: Event,
        extra: dict[str, Any],
        wire_deadline: int | None,
    ) -> None:
        assert EVENT_TIMEOUT_MS[msg_type] == expected_ms
        assert default_timeout_ms(msg_type) == expected_ms
        seen_left: list[float | None] = []

        def record_deadline(evt: Any) -> HookResult:
            seen_left.append(reqenv.seconds_left())
            return HookResult(action=Action.allow)

        state = State(
            hooks=[RegisteredHook(spec=HookSpec(events=event), handler=record_deadline, name="deadline-probe")]
        )
        registry = SimpleNamespace(
            get=lambda **_: SimpleNamespace(state=state, tools={}, discovery_stdout="", discovery_stderr="")
        )
        runtime = ProductRuntime(
            registry_factory=lambda *_: registry,
            transcript_loader=lambda _path: None,
            install_writer=False,
        )
        context: dict[str, Any] = {
            "harness": "claude-code",
            "session_id": "s-deadline",
            "cwd": str(tmp_path),
            "root": str(tmp_path),
            "timestamp_ms": int(time.time() * 1000),
        }
        if wire_deadline is not None:
            context["deadline_unix_ms"] = wire_deadline
        request = {
            "v": 1,
            "type": msg_type,
            "id": f"dl-{msg_type}-{wire_deadline}",
            "context": context,
            **extra,
        }
        try:
            resp, _ = runtime.dispatch_v1(request)
        finally:
            runtime.close()
        validate_v1(resp)
        assert len(seen_left) == 1
        left = seen_left[0]
        assert left is not None
        expected_s = expected_ms / 1000.0
        assert expected_s - 1.0 <= left <= expected_s + 0.5

    def test_runtime_honors_explicit_positive_deadline(self, tmp_path: Path) -> None:
        explicit = int((time.time() + 45.0) * 1000)
        assert resolve_deadline_unix_ms("session.end", explicit, now_ms=1000) == explicit
        seen_left: list[float | None] = []

        def record_deadline(evt: Any) -> HookResult:
            seen_left.append(reqenv.seconds_left())
            return HookResult(action=Action.allow)

        state = State(
            hooks=[RegisteredHook(spec=HookSpec(events=Event.SessionEnd), handler=record_deadline, name="explicit")]
        )
        registry = SimpleNamespace(
            get=lambda **_: SimpleNamespace(state=state, tools={}, discovery_stdout="", discovery_stderr="")
        )
        runtime = ProductRuntime(
            registry_factory=lambda *_: registry,
            transcript_loader=lambda _path: None,
            install_writer=False,
        )
        try:
            resp, _ = runtime.dispatch_v1(
                {
                    "v": 1,
                    "type": "session.end",
                    "id": "dl-explicit",
                    "context": {
                        "harness": "claude-code",
                        "session_id": "s-deadline",
                        "cwd": str(tmp_path),
                        "root": str(tmp_path),
                        "timestamp_ms": int(time.time() * 1000),
                        "deadline_unix_ms": explicit,
                    },
                    "reason": "logout",
                }
            )
        finally:
            runtime.close()
        validate_v1(resp)
        assert seen_left[0] is not None
        assert 43.5 <= seen_left[0] <= 45.5

    def test_pi_plugin_sender_uses_per_event_default_timeouts(self, tmp_path: Path) -> None:
        node = shutil.which("node")
        assert node is not None
        short_dir = Path(tempfile.mkdtemp(prefix="ch-pi-dl-"))
        sock_path = short_dir / "v1.sock"
        script = tmp_path / "run_pi_deadlines.mjs"
        script.write_text(
            f"""
import assert from "node:assert/strict";
import {{ createServer }} from "node:net";
import {{
  EVENT_TIMEOUT_MS,
  NdjsonDecoder,
  defaultTimeoutMs,
  encodeNdjsonFrame,
}} from {json.dumps(str(REPO_ROOT / "pi-plugin" / "extensions" / "protocol-v1.ts"))};
import captHookExtension from {json.dumps(str(REPO_ROOT / "pi-plugin" / "extensions" / "capt-hook.ts"))};

assert.equal(EVENT_TIMEOUT_MS["hello"], 5_000);
assert.equal(EVENT_TIMEOUT_MS["session.end"], 2_000);
assert.equal(EVENT_TIMEOUT_MS["notification"], 2_000);
assert.equal(EVENT_TIMEOUT_MS["session.start"], 10_000);
assert.equal(EVENT_TIMEOUT_MS["prompt.submit"], 10_000);
assert.equal(EVENT_TIMEOUT_MS["tool.after"], 10_000);
assert.equal(EVENT_TIMEOUT_MS["tool.before"], 30_000);
assert.equal(EVENT_TIMEOUT_MS["turn.stop"], 30_000);
assert.equal(EVENT_TIMEOUT_MS["compact.before"], 30_000);
assert.equal(EVENT_TIMEOUT_MS["permission.request"], 300_000);
assert.equal(EVENT_TIMEOUT_MS["tools.call"], 120_000);
assert.equal(defaultTimeoutMs("session_shutdown"), 2_000);
assert.equal(defaultTimeoutMs("session_start"), 10_000);
assert.equal(defaultTimeoutMs("input"), 10_000);
assert.equal(defaultTimeoutMs("tool_result"), 10_000);
assert.equal(defaultTimeoutMs("tool_call"), 30_000);
assert.equal(defaultTimeoutMs("agent_end"), 30_000);
assert.equal(defaultTimeoutMs("session_before_compact"), 30_000);

const seenBudgets = new Map();
const server = createServer((sock) => {{
  const dec = new NdjsonDecoder();
  sock.on("data", (chunk) => {{
    for (const msg of dec.push(chunk)) {{
      if (msg.type === "hello") {{
        sock.write(encodeNdjsonFrame({{
          v: 1,
          type: "hello.ok",
          id: msg.id,
          selected_v: 1,
          server: {{ name: "test", version: "1", pid: process.pid }},
          capabilities: [],
        }}));
      }} else {{
        const budgetMs = msg.context.deadline_unix_ms - msg.context.timestamp_ms;
        seenBudgets.set(msg.type, budgetMs);
        const ok = msg.type === "tool.before" || msg.type === "tool.after"
          ? {{ v: 1, type: `${{msg.type}}.ok`, id: msg.id, action: "allow" }}
          : {{ v: 1, type: `${{msg.type}}.ok`, id: msg.id }};
        sock.write(encodeNdjsonFrame(ok));
      }}
    }}
  }});
}});

await new Promise((resolve) => server.listen({json.dumps(str(sock_path))}, resolve));
process.env.CAPT_HOOK_V1_SOCKET = {json.dumps(str(sock_path))};

const handlers = new Map();
const mockPi = {{
  on(event, fn) {{
    handlers.set(event, fn);
  }},
  sendMessage() {{}},
}};
const mockCtx = {{
  cwd: {json.dumps(str(tmp_path))},
  hasUI: false,
  isIdle: () => true,
  sessionManager: {{
    getSessionId: () => "pi-dl-sess",
    getSessionFile: () => undefined,
  }},
  ui: {{ notify() {{}} }},
}};
captHookExtension(mockPi);
await handlers.get("session_start")({{}}, mockCtx);
await handlers.get("tool_call")({{ toolCallId: "t1", toolName: "bash", input: {{ command: "ls" }} }}, mockCtx);
await handlers.get("tool_result")({{ toolCallId: "t1", toolName: "bash", input: {{ command: "ls" }}, content: [], isError: false }}, mockCtx);
await handlers.get("session_shutdown")({{ reason: "exit" }}, mockCtx);
await new Promise((resolve) => server.close(resolve));

for (const [type, expected] of [
  ["session.start", 10_000],
  ["tool.before", 30_000],
  ["tool.after", 10_000],
  ["session.end", 2_000],
]) {{
  const actual = seenBudgets.get(type);
  assert.ok(actual !== undefined, `missing budget for ${{type}}`);
  assert.ok(Math.abs(actual - expected) <= 500, `budget for ${{type}} was ${{actual}}, expected ~${{expected}}`);
}}
""",
            encoding="utf-8",
        )
        try:
            proc = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=15, check=False)
            assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        finally:
            shutil.rmtree(short_dir, ignore_errors=True)


class TestIncrementalPiTranscript:
    def _pi_line(self, obj: dict[str, Any]) -> str:
        return json.dumps(obj) + "\n"

    def _make_message(self, entry_id: str, parent_id: str | None, role: str, text: str) -> dict[str, Any]:
        return {
            "type": "message",
            "id": entry_id,
            "parentId": parent_id,
            "timestamp": "2026-12-16T00:00:00Z",
            "message": {
                "role": role,
                "content": [{"type": "text", "text": text}],
            },
        }

    def test_append_ingests_only_new_bytes_and_serves_bounded_tail(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from captain_hook import transcripts as transcripts_mod
        from captain_hook.harness import pi_transcript

        path = tmp_path / "pi-session.jsonl"
        lines = [
            self._pi_line(
                {
                    "type": "session",
                    "version": 3,
                    "id": "pi-inc-1",
                    "cwd": str(tmp_path),
                    "timestamp": "2026-12-16T00:00:00Z",
                }
            )
        ]
        prev: str | None = None
        for idx in range(250):
            u_id = f"u-{idx}"
            a_id = f"a-{idx}"
            lines.append(self._pi_line(self._make_message(u_id, prev, "user", f"prompt {idx}")))
            lines.append(self._pi_line(self._make_message(a_id, u_id, "assistant", f"reply {idx}")))
            prev = a_id
        path.write_text("".join(lines), encoding="utf-8")

        initial = pi_transcript.load_pi_transcript(path, tail=10)
        assert len(initial.events) == 10
        assert list(initial.events) == pi_transcript.parse_pi_transcript_bytes(path.read_bytes())[-10:]

        loads_calls = 0
        parse_bytes_sizes: list[int] = []
        lifted_lengths: list[int] = []
        real_loads = pi_transcript.orjson.loads
        real_parse = pi_transcript.parse_events_from_bytes
        real_lift = transcripts_mod.lift_session

        def counting_loads(data: bytes | bytearray | memoryview | str) -> Any:
            nonlocal loads_calls
            loads_calls += 1
            return real_loads(data)

        def counting_parse(raw: bytes) -> Any:
            parse_bytes_sizes.append(len(raw))
            return real_parse(raw)

        def counting_lift(events: Any, *, path: Path | None = None) -> Any:
            lifted_lengths.append(len(events))
            return real_lift(events, path=path)

        monkeypatch.setattr(pi_transcript, "orjson", SimpleNamespace(loads=counting_loads, dumps=pi_transcript.orjson.dumps, JSONDecodeError=pi_transcript.orjson.JSONDecodeError))
        monkeypatch.setattr(pi_transcript, "parse_events_from_bytes", counting_parse)
        monkeypatch.setattr(transcripts_mod, "lift_session", counting_lift)

        with path.open("a", encoding="utf-8") as handle:
            handle.write(self._pi_line(self._make_message("u-250", prev, "user", "brand new prompt")))

        after_append = pi_transcript.load_pi_transcript(path, tail=10)
        assert loads_calls == 1
        assert len(parse_bytes_sizes) == 1
        assert parse_bytes_sizes[0] < 1024
        assert lifted_lengths == [10]
        assert len(after_append.events) == 10
        assert list(after_append.events) == pi_transcript.parse_pi_transcript_bytes(path.read_bytes())[-10:]

        loads_calls = 0
        parse_bytes_sizes.clear()
        lifted_lengths.clear()
        cached_hit = pi_transcript.load_pi_transcript(path, tail=10)
        assert cached_hit is after_append
        assert loads_calls == 0
        assert parse_bytes_sizes == []
        assert lifted_lengths == []

    def test_partial_line_branch_switch_truncation_and_replacement(self, tmp_path: Path) -> None:
        from captain_hook.harness.pi_transcript import load_pi_transcript, parse_pi_transcript_bytes

        path = tmp_path / "pi-branch.jsonl"
        header = self._pi_line(
            {
                "type": "session",
                "version": 3,
                "id": "pi-branch-1",
                "cwd": str(tmp_path),
                "timestamp": "2026-12-16T00:00:00Z",
            }
        )
        e1 = self._pi_line(self._make_message("e1", None, "user", "root prompt"))
        e2 = self._pi_line(self._make_message("e2", "e1", "assistant", "branch A reply"))
        e3 = self._pi_line(self._make_message("e3", "e2", "user", "branch A follow-up"))
        path.write_text(header + e1 + e2 + e3, encoding="utf-8")

        assert list(load_pi_transcript(path).events) == parse_pi_transcript_bytes(path.read_bytes())

        e4 = self._pi_line(self._make_message("e4", "e3", "assistant", "partial then complete"))
        split = len(e4) // 2
        with path.open("a", encoding="utf-8") as handle:
            handle.write(e4[:split])
        assert len(load_pi_transcript(path).events) == 3

        with path.open("a", encoding="utf-8") as handle:
            handle.write(e4[split:])
        assert list(load_pi_transcript(path).events) == parse_pi_transcript_bytes(path.read_bytes())
        assert len(load_pi_transcript(path).events) == 4

        e5 = self._pi_line(self._make_message("e5", "e1", "assistant", "switched to branch B"))
        with path.open("a", encoding="utf-8") as handle:
            handle.write(e5)
        switched = load_pi_transcript(path)
        assert list(switched.events) == parse_pi_transcript_bytes(path.read_bytes())
        assert len(switched.events) == 2

        path.write_text(header + e1, encoding="utf-8")
        truncated = load_pi_transcript(path)
        assert list(truncated.events) == parse_pi_transcript_bytes(path.read_bytes())
        assert len(truncated.events) == 1

        replacement = tmp_path / "pi-branch-new.jsonl"
        e_new = self._pi_line(self._make_message("n1", None, "user", "atomic replacement"))
        replacement.write_text(header + e_new, encoding="utf-8")
        replacement.replace(path)
        replaced = load_pi_transcript(path)
        assert list(replaced.events) == parse_pi_transcript_bytes(path.read_bytes())
        assert len(replaced.events) == 1


class TestClaudeCodeAskParity:
    def test_v1_ask_maps_to_claude_deny_envelope(self) -> None:
        adapter = adapter_for("claude")
        call = adapter.to_v1_request(
            "PreToolUse",
            {"session_id": "s-ask", "cwd": "/w", "tool_name": "Bash", "tool_input": {"command": "rm -rf /"}},
            request_id="ask-1",
            cwd="/w",
            root="/w",
        )
        reply = {"v": 1, "type": "tool.before.ok", "id": "ask-1", "action": "ask", "reason": "confirm first"}
        validate_v1(reply)
        envelope = adapter.from_v1_response(reply, call)
        assert envelope == {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": "confirm first",
            }
        }


class TestCodexRewriteReverseMapping:
    def test_direct_hook_exec_command_preserves_metadata_and_reverse_maps_cmd(self, tmp_path: Path) -> None:
        codex = adapter_for("codex")
        call = codex.to_v1_request(
            "PreToolUse",
            {
                "session_id": "s-cdx-direct",
                "cwd": str(tmp_path),
                "tool_name": "exec_command",
                "tool_input": {"cmd": "echo old", "workdir": str(tmp_path)},
            },
            request_id="cdx-1",
            timestamp_ms=1000,
        )
        validate_v1(call.request)
        assert call.request["tool_name"] == "Bash"
        assert call.request["tool_input"] == {"command": "echo old", "workdir": str(tmp_path)}
        assert call.request["native_tool_name"] == "exec_command"
        assert call.original_tool_name == "exec_command"
        assert call.original_tool_input == {"cmd": "echo old", "workdir": str(tmp_path)}

        reply = {
            "v": 1,
            "type": "tool.before.ok",
            "id": "cdx-1",
            "action": "rewrite",
            "approve": True,
            "updated_input": {"command": "echo new", "workdir": str(tmp_path)},
            "additional_context": "rewrote cmd",
        }
        validate_v1(reply)
        assert codex.from_v1_response(reply, call) == {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": {"cmd": "echo new", "workdir": str(tmp_path)},
                "additionalContext": "rewrote cmd",
            }
        }

    def test_rollout_exec_command_reverse_maps_cmd(self, tmp_path: Path) -> None:
        codex = adapter_for("codex")
        call = codex.to_v1_request(
            "PreToolUse",
            {
                "type": "response_item",
                "session_id": "s-cdx-rollout",
                "cwd": str(tmp_path),
                "payload": {
                    "type": "function_call",
                    "name": "exec_command",
                    "arguments": json.dumps({"cmd": "echo old"}),
                    "call_id": "call_1",
                },
            },
            request_id="cdx-2",
            timestamp_ms=1000,
        )
        validate_v1(call.request)
        assert call.original_tool_name == "exec_command"
        assert call.original_tool_input == {"cmd": "echo old"}

        reply = {
            "v": 1,
            "type": "tool.before.ok",
            "id": "cdx-2",
            "action": "rewrite",
            "updated_input": {"command": "echo new"},
        }
        validate_v1(reply)
        assert codex.from_v1_response(reply, call) == {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": {"cmd": "echo new"},
            }
        }

    @pytest.mark.parametrize(
        ("tool_name", "tool_input", "expected_key"),
        [
            ("exec_command", {"cmd": "echo old"}, "cmd"),
            ("exec_command", {}, "cmd"),
            ("shell", {"cmd": "echo old"}, "cmd"),
            ("shell_command", {"cmd": "echo old"}, "cmd"),
            ("shell", {"command": "echo old"}, "command"),
            ("Bash", {"command": "echo old"}, "command"),
        ],
    )
    def test_reverse_mapping_respects_native_tool_and_input_shape(
        self, tmp_path: Path, tool_name: str, tool_input: dict[str, Any], expected_key: str
    ) -> None:
        codex = adapter_for("codex")
        call = codex.to_v1_request(
            "PreToolUse",
            {"session_id": "s-shape", "cwd": str(tmp_path), "tool_name": tool_name, "tool_input": tool_input},
            request_id="cdx-shape",
            timestamp_ms=1000,
        )
        reply = {
            "v": 1,
            "type": "tool.before.ok",
            "id": "cdx-shape",
            "action": "rewrite",
            "updated_input": {"command": "echo rewritten"},
        }
        validate_v1(reply)
        out = codex.from_v1_response(reply, call)
        assert out == {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": {expected_key: "echo rewritten"},
            }
        }

    def test_permission_request_exec_command_rewrite_reverse_maps_cmd(self, tmp_path: Path) -> None:
        codex = adapter_for("codex")
        call = codex.to_v1_request(
            "PermissionRequest",
            {
                "session_id": "s-perm",
                "cwd": str(tmp_path),
                "tool_name": "exec_command",
                "tool_input": {"cmd": "echo old"},
            },
            request_id="cdx-perm",
            timestamp_ms=1000,
        )
        reply = {
            "v": 1,
            "type": "permission.request.ok",
            "id": "cdx-perm",
            "action": "rewrite",
            "updated_input": {"command": "echo safe"},
        }
        validate_v1(reply)
        assert codex.from_v1_response(reply, call) == {
            "hookSpecificOutput": {
                "hookEventName": "PermissionRequest",
                "decision": {"behavior": "allow", "updatedInput": {"cmd": "echo safe"}},
            }
        }

    @pytest.mark.parametrize(
        "payload",
        [
            {"session_id": "s-rt", "tool_name": "exec_command", "tool_input": {"cmd": "echo old"}},
            {
                "type": "response_item",
                "session_id": "s-rt",
                "payload": {
                    "type": "function_call",
                    "name": "exec_command",
                    "arguments": '{"cmd": "echo old"}',
                    "call_id": "call_rt",
                },
            },
        ],
        ids=["direct", "rollout"],
    )
    def test_runtime_dispatch_reverse_maps_codex_exec_command_rewrite(
        self, tmp_path: Path, payload: dict[str, Any]
    ) -> None:
        from captain_hook.worker.protocol import EventRequest

        state = State(
            hooks=[
                RegisteredHook(
                    spec=HookSpec(events=Event.PreToolUse),
                    handler=lambda evt: HookResult(
                        action=Action.rewrite,
                        updated_input=dict(evt.input.raw) | {"command": "echo safe"},
                        note="rewritten",
                    ),
                    name="rewrite-codex",
                )
            ]
        )
        registry = SimpleNamespace(
            get=lambda **_: SimpleNamespace(state=state, tools={}, discovery_stdout="", discovery_stderr="")
        )
        runtime = ProductRuntime(
            registry_factory=lambda *_: registry,
            transcript_loader=lambda _path: None,
            install_writer=False,
        )
        try:
            response, _ = runtime.dispatch(
                EventRequest(
                    id=1,
                    event="PreToolUse",
                    root=str(tmp_path),
                    cwd=str(tmp_path),
                    env={"CAPT_HOOK_PROVIDER": "codex"},
                    payload_raw=json.dumps(payload | {"cwd": str(tmp_path)}),
                    client_pid=0,
                    client_ppid=0,
                    deadline_unix_ms=int(time.time() * 1000) + 30_000,
                )
            )
        finally:
            runtime.close()
        assert response.status == "ok"
        assert response.exit == 0
        assert json.loads(response.stdout) == {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": {"cmd": "echo safe"},
                "additionalContext": "rewritten",
            }
        }


