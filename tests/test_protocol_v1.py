from __future__ import annotations

import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from referencing import Registry, Resource

from captain_hook import Event
from captain_hook.app import LoadError, RegisteredHook, State
from captain_hook.types import HookSpec
from captain_hook.harness.registry import adapter_for
from captain_hook.protocol.v1 import (
    DEFAULT_TIMEOUT_MS,
    HARNESS_TO_PROVIDER,
    MAX_CONTROL_FRAME_BYTES,
    MAX_UDS_PATH_BYTES,
    PROTOCOL_VERSION,
    ProtocolError,
    build_hello_ok,
    decode_v1_frame,
    format_v1_response,
    read_ndjson_frame,
    resolve_v1_event,
    v1_request_to_dsl_raw,
    write_ndjson_frame,
)
from captain_hook.worker.runtime import ProductRuntime
from captain_hook.worker.v1 import V1WorkerServer

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_DIR = REPO_ROOT / "tests" / "fixtures" / "protocol_v1" / "schema"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "protocol_v1" / "fixtures"
UPSTREAM_PROTOCOL_DIR = Path.home() / "Code" / "pi-core-spike" / "protocol"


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


def validate_v1_message(msg: dict[str, Any]) -> None:
    msg_type = msg.get("type")
    assert isinstance(msg_type, str) and msg_type in SCHEMAS, f"no schema for message type {msg_type!r}"
    validator = jsonschema.Draft202012Validator(SCHEMAS[msg_type], registry=REGISTRY)
    validator.validate(msg)


def send_frame(sock: socket.socket, payload: dict[str, Any]) -> dict[str, Any]:
    sock.sendall(json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n")
    buf = bytearray()
    while not buf.endswith(b"\n"):
        chunk = sock.recv(65536)
        assert chunk, "unexpected EOF from v1 worker"
        buf.extend(chunk)
    return json.loads(buf.decode("utf-8"))


class FakeRegistry:
    def __init__(self, state: State) -> None:
        self._state = state

    def get(self, *, stale_after: float | None = None) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(
            state=self._state,
            tools=(),
            discovery_stdout="",
            discovery_stderr="",
        )


class TestProtocolV1Goldens:
    def test_fixtures_match_upstream_spec_when_present(self) -> None:
        if not UPSTREAM_PROTOCOL_DIR.is_dir():
            pytest.skip("upstream pi-core-spike spec repo not present")
        for sub in ("schema", "fixtures"):
            upstream = UPSTREAM_PROTOCOL_DIR / sub
            local = REPO_ROOT / "tests" / "fixtures" / "protocol_v1" / sub
            upstream_files = sorted(p.name for p in upstream.glob("*.json"))
            local_files = sorted(p.name for p in local.glob("*.json"))
            assert local_files == upstream_files
            for name in upstream_files:
                assert (local / name).read_bytes() == (upstream / name).read_bytes()

    @pytest.mark.parametrize("fixture_path", sorted(FIXTURES_DIR.glob("*.json")), ids=lambda p: p.name)
    def test_all_golden_fixtures_validate_against_v1_schemas(self, fixture_path: Path) -> None:
        data = json.loads(fixture_path.read_text(encoding="utf-8"))
        kind = data["fixture_kind"]
        if kind == "frontend_roundtrip":
            validate_v1_message(data["neutral_request"])
            validate_v1_message(data["neutral_response"])
            decoded = decode_v1_frame(json.dumps(data["neutral_request"]).encode("utf-8"))
            assert decoded["type"] == data["neutral_request"]["type"]
            event = resolve_v1_event(decoded)
            assert isinstance(event, Event)
            raw = v1_request_to_dsl_raw(decoded)
            assert raw["session_id"] == data["neutral_request"]["context"]["session_id"]
            assert raw["cwd"] == data["neutral_request"]["context"]["cwd"]
        elif kind == "message_stream":
            for msg in data["messages"]:
                validate_v1_message(msg)
                if msg["type"] in ("hello", "health.ping") or (
                    not msg["type"].endswith(".ok")
                    and msg["type"] not in ("error", "tools.list", "tools.call", "tools.progress", "tools.result", "tools.cancel", "tools.changed", "message.deliver", "message.ack", "session.registry")
                ):
                    decode_v1_frame(json.dumps(msg).encode("utf-8"))
        elif kind == "registry_and_delivery":
            registry_validator = jsonschema.Draft202012Validator(SCHEMAS["session.registry"], registry=REGISTRY)
            registry_validator.validate(data["registry"])
            validate_v1_message(data["neutral_request"])
            validate_v1_message(data["neutral_response"])
        else:
            pytest.fail(f"unexpected fixture_kind: {kind!r}")

    @pytest.mark.parametrize(
        "fixture_name",
        [
            "claude-code-session-start.json",
            "claude-code-tool-before-bash.json",
            "claude-code-tool-after-bash.json",
            "codex-tool-before-exec.json",
            "codex-tool-after-failure.json",
            "codex-turn-stop.json",
            "cursor-ide-tool-before-strreplace.json",
            "cursor-ide-before-shell-ask.json",
            "cursor-cloud-tool-after-mcp-redacted.json",
            "pi-tool-before-read.json",
            "pi-tool-after-bash.json",
        ],
    )
    def test_frontend_roundtrip_goldens(self, fixture_name: str) -> None:
        fixture = json.loads((FIXTURES_DIR / fixture_name).read_text(encoding="utf-8"))
        harness = fixture["harness"]
        adapter = adapter_for(HARNESS_TO_PROVIDER[harness])
        expected_req = fixture["neutral_request"]
        ctx = expected_req["context"]
        native_event = fixture["native_event"]

        if harness == "pi":
            event_name = native_event["event"]
            raw_payload = dict(native_event["payload"])
        elif harness == "codex":
            event_name = ctx["native_event"]
            raw_payload = dict(native_event)
            raw_payload.setdefault("session_id", ctx["session_id"])
            raw_payload.setdefault("cwd", ctx["cwd"])
        else:
            event_name = native_event["hook_event_name"]
            raw_payload = dict(native_event)

        call = adapter.to_v1_request(
            event_name,
            raw_payload,
            request_id=expected_req["id"],
            cwd=ctx["cwd"],
            root=ctx.get("root"),
            timestamp_ms=ctx["timestamp_ms"],
            mandatory=bool(ctx.get("mandatory", False)),
            client_pid=ctx.get("client_pid"),
            client_ppid=ctx.get("client_ppid"),
            deadline_unix_ms=ctx.get("deadline_unix_ms"),
            env=ctx.get("env"),
            harness_version=ctx.get("harness_version"),
        )
        validate_v1_message(call.request)

        actual_req = dict(call.request)
        if "tool_call_id" in expected_req and "tool_call_id" not in actual_req:
            actual_req["tool_call_id"] = expected_req["tool_call_id"]
        assert actual_req == expected_req

        actual_native = adapter.from_v1_response(fixture["neutral_response"], call)
        expected_native = fixture["native_response"]
        if harness == "pi":
            if expected_req["type"] == "tool.before":
                assert actual_native == {
                    "updatedInput": expected_native["mutated_input"],
                    "additionalContext": expected_native["stashed_context"],
                }
            else:
                assert actual_native == {"additionalContext": fixture["neutral_response"]["additional_context"]}
        elif expected_native == {}:
            assert actual_native is None
        else:
            assert actual_native == expected_native


class TestNdjsonAndValidation:
    def test_strict_lf_preserves_unicode_line_separators(self) -> None:
        payload = {"v": 1, "type": "health.ping", "id": "u\u2028\u2029"}
        buf = io.BytesIO()
        write_ndjson_frame(buf, payload)
        raw = buf.getvalue()
        assert raw.count(b"\n") == 1
        assert raw.endswith(b"\n")
        buf.seek(0)
        frame_bytes = read_ndjson_frame(buf)
        assert frame_bytes is not None
        assert decode_v1_frame(frame_bytes) == payload

    def test_strips_single_cr_before_lf_only(self) -> None:
        raw = b'{"v":1,"type":"health.ping","id":"cr1"}\r\n'
        frame_bytes = read_ndjson_frame(io.BytesIO(raw))
        assert frame_bytes is not None
        assert decode_v1_frame(frame_bytes) == {"v": 1, "type": "health.ping", "id": "cr1"}

    def test_frame_too_large_rejected(self) -> None:
        oversized = b'{"v":1,"type":"health.ping","id":"' + b"a" * 200 + b'"}\n'
        with pytest.raises(ProtocolError) as exc:
            read_ndjson_frame(io.BytesIO(oversized), max_bytes=64)
        assert exc.value.code == "frame_too_large"

    def test_invalid_json_and_protocol_errors(self) -> None:
        with pytest.raises(ProtocolError) as exc:
            frame_bytes = read_ndjson_frame(io.BytesIO(b"{not-json\n"))
            assert frame_bytes is not None
            decode_v1_frame(frame_bytes)
        assert exc.value.code == "invalid_json"

        with pytest.raises(ProtocolError) as exc:
            decode_v1_frame(json.dumps({"v": 2, "type": "health.ping", "id": "bad-v"}).encode("utf-8"))
        assert exc.value.code == "unsupported_version"

        with pytest.raises(ProtocolError) as exc:
            decode_v1_frame(
                json.dumps(
                    {
                        "v": 1,
                        "type": "hello",
                        "id": "h-bad",
                        "min_v": 2,
                        "max_v": 3,
                        "client": {"name": "c", "version": "1", "pid": 1},
                    }
                ).encode("utf-8")
            )
        assert exc.value.code == "unsupported_version"
        assert exc.value.close_connection is True

        with pytest.raises(ProtocolError) as exc:
            decode_v1_frame(json.dumps({"v": 1, "type": "bogus.event", "id": "u1"}).encode("utf-8"))
        assert exc.value.code == "unknown_type"

        with pytest.raises(ProtocolError) as exc:
            decode_v1_frame(
                json.dumps(
                    {
                        "v": 1,
                        "type": "tool.before",
                        "id": "t1",
                        "context": {"harness": "pi", "session_id": "s", "cwd": "/x", "timestamp_ms": 1},
                    }
                ).encode("utf-8")
            )
        assert exc.value.code == "invalid_request"

    def test_hello_ok_validates_against_schema(self) -> None:
        ok = build_hello_ok("h1", version="12.122.23", pid=1234)
        validate_v1_message(ok)
        assert ok["selected_v"] == PROTOCOL_VERSION
        assert ok["limits"]["default_timeout_ms"] == DEFAULT_TIMEOUT_MS


class TestV1WorkerStdioAndUds:
    def _write_test_hooks(self, root: Path) -> None:
        hooks_dir = root / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "v1_hooks.py").write_text(
            "from __future__ import annotations\n"
            "from captain_hook import Event, HookResult, PreCompactEvent, PreToolUseEvent, Runs, StopEvent, Tool, hook, on, rewrite_command\n"
            "\n"
            "hook(Event.PreToolUse, only_if=[Tool('Bash'), Runs('rm')], message='Blocked rm.', block=True)\n"
            "rewrite_command(only_if=[Tool('Bash'), Runs('cat')], to=lambda evt: evt.command.raw.replace('cat ', 'echo REWRITTEN:', 1), note='rewrote cat')\n"
            "\n"
            "@on(Event.PreToolUse, only_if=[Tool('Bash'), Runs('noisy')])\n"
            "def noisy_stdout(evt: PreToolUseEvent) -> HookResult:\n"
            "    print('STRAY_STDOUT_MUST_NOT_CORRUPT_PROTOCOL')\n"
            "    return evt.warn('noisy checked')\n"
            "\n"
            "@on(Event.Stop)\n"
            "def stop_once(evt: StopEvent) -> HookResult | None:\n"
            "    return None if evt.stop_hook_active else evt.block('Keep going.')\n"
            "\n"
            "@on(Event.PreCompact)\n"
            "def hold_compact(evt: PreCompactEvent) -> HookResult:\n"
            "    return evt.block('Hold compact.')\n",
            encoding="utf-8",
        )

    def test_stdio_worker_lifecycle_isolation_and_mandatory_guard(self, tmp_path: Path) -> None:
        self._write_test_hooks(tmp_path)
        claude_cfg = tmp_path / "empty-claude"
        claude_cfg.mkdir()
        proc = subprocess.Popen(
            [sys.executable, "-m", "captain_hook.worker.v1"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        def rpc(frame: dict[str, Any]) -> dict[str, Any]:
            write_ndjson_frame(proc.stdin, frame)
            reply_bytes = read_ndjson_frame(proc.stdout)
            assert reply_bytes is not None
            reply = json.loads(reply_bytes.decode("utf-8"))
            validate_v1_message(reply)
            return reply

        env = {"CLAUDE_CONFIG_DIR": str(claude_cfg), "PI_PROJECT_DIR": str(tmp_path)}
        try:
            hello = rpc(
                {
                    "v": 1,
                    "type": "hello",
                    "id": "h-1",
                    "min_v": 1,
                    "max_v": 1,
                    "client": {"name": "test-client", "version": "1.0.0", "pid": os.getpid(), "harness": "pi"},
                }
            )
            assert hello["type"] == "hello.ok"
            assert hello["selected_v"] == 1

            ping = rpc({"v": 1, "type": "health.ping", "id": "p-1"})
            assert ping["type"] == "health.ok"
            assert ping["ok"] is True

            ctx = {
                "harness": "pi",
                "session_id": "v1-stdio-s1",
                "cwd": str(tmp_path),
                "root": str(tmp_path),
                "timestamp_ms": int(time.time() * 1000),
                "env": env,
                "mandatory": True,
            }
            blocked = rpc(
                {
                    "v": 1,
                    "type": "tool.before",
                    "id": "tb-block",
                    "context": ctx,
                    "tool_name": "Bash",
                    "tool_input": {"command": "rm -rf /tmp/x"},
                    "ask_capable": True,
                    "rewrite_capable": True,
                }
            )
            assert blocked["action"] == "block"
            assert blocked["reason"] == "Blocked rm."
            assert blocked["guard"] == "completed"

            rewritten = rpc(
                {
                    "v": 1,
                    "type": "tool.before",
                    "id": "tb-rw",
                    "context": ctx,
                    "tool_name": "Bash",
                    "tool_input": {"command": "cat foo.txt"},
                    "ask_capable": True,
                    "rewrite_capable": True,
                }
            )
            assert rewritten["action"] == "rewrite"
            assert rewritten["updated_input"] == {"command": "echo REWRITTEN:foo.txt"}
            assert rewritten["additional_context"] == "rewrote cat"
            assert rewritten["guard"] == "completed"

            noisy = rpc(
                {
                    "v": 1,
                    "type": "tool.before",
                    "id": "tb-noisy",
                    "context": ctx,
                    "tool_name": "Bash",
                    "tool_input": {"command": "noisy arg"},
                }
            )
            assert noisy["action"] == "allow"
            assert noisy["additional_context"] == "noisy checked"
            assert noisy["guard"] == "completed"

            stopped = rpc(
                {
                    "v": 1,
                    "type": "turn.stop",
                    "id": "ts-1",
                    "context": {**ctx, "mandatory": False},
                    "stop_hook_active": False,
                }
            )
            assert stopped["action"] == "continue"
            assert stopped["reason"] == "Keep going."

            compacted = rpc(
                {
                    "v": 1,
                    "type": "compact.before",
                    "id": "cb-1",
                    "context": {**ctx, "mandatory": False},
                    "trigger": "auto",
                }
            )
            assert compacted["action"] == "cancel"
            assert compacted["reason"] == "Hold compact."

            proc.stdin.close()
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
        assert proc.returncode == 0

    def test_short_lived_connection_without_hello_and_uds_permissions(self) -> None:
        short_dir = Path(tempfile.mkdtemp(prefix="chv1-"))
        try:
            sock_dir = short_dir / "run"
            sock_path = sock_dir / "w.sock"
            assert len(str(sock_path).encode("utf-8")) <= MAX_UDS_PATH_BYTES

            state = State()
            state.hooks.append(
                RegisteredHook(
                    spec=HookSpec(events=Event.PreToolUse, mandatory=True),
                    name="ok_guard",
                    source_file="/hooks/ok_guard.py",
                    pack_name="general",
                    handler=lambda evt: None,
                )
            )
            runtime = ProductRuntime(registry_factory=lambda _: FakeRegistry(state), install_writer=False)
            server = V1WorkerServer(runtime=runtime)
            thread = threading.Thread(target=server.serve_uds, args=(sock_path,), daemon=True)
            thread.start()
            deadline = time.monotonic() + 5.0
            while not sock_path.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert sock_path.exists()
            assert stat.S_IMODE(sock_dir.stat().st_mode) == 0o700
            assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(str(sock_path))
                reply = send_frame(
                    client,
                    {
                        "v": 1,
                        "type": "tool.before",
                        "id": "uds-1",
                        "context": {
                            "harness": "pi",
                            "session_id": "uds-sess",
                            "cwd": str(short_dir),
                            "root": str(short_dir),
                            "timestamp_ms": int(time.time() * 1000),
                            "mandatory": True,
                        },
                        "tool_name": "Bash",
                        "tool_input": {"command": "echo ok"},
                    },
                )
                validate_v1_message(reply)
                assert reply["action"] == "allow"
                assert reply["guard"] == "completed"

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as bad_client:
                bad_client.connect(str(sock_path))
                err = send_frame(
                    bad_client,
                    {
                        "v": 1,
                        "type": "hello",
                        "id": "bad-ver",
                        "min_v": 9,
                        "max_v": 10,
                        "client": {"name": "old", "version": "0", "pid": 1},
                    },
                )
                validate_v1_message(err)
                assert err["type"] == "error"
                assert err["code"] == "unsupported_version"
                assert bad_client.recv(1024) == b""

            server.stop()
            thread.join(timeout=5.0)
            runtime.close()
        finally:
            shutil.rmtree(short_dir, ignore_errors=True)

    def test_uds_rejects_path_longer_than_103_bytes(self) -> None:
        too_long = Path("/tmp") / ("a" * 105) / "v1.sock"
        server = V1WorkerServer(runtime=ProductRuntime(install_writer=False))
        try:
            with pytest.raises(ValueError, match="103"):
                server.serve_uds(too_long)
        finally:
            server.close()

    def test_mandatory_guard_omitted_when_guard_pack_has_load_error(self, tmp_path: Path) -> None:
        state = State()
        state.hooks.append(
            RegisteredHook(
                spec=HookSpec(events=Event.PreToolUse, mandatory=True),
                name="ok_guard",
                source_file="/hooks/ok_guard.py",
                pack_name="general",
                handler=lambda evt: None,
            )
        )
        state.load_errors.append(LoadError("/hooks/broken.py", ImportError("broken guard"), pack="general"))
        runtime = ProductRuntime(registry_factory=lambda _: FakeRegistry(state), install_writer=False)
        try:
            resp, _ = runtime.dispatch_v1(
                {
                    "v": 1,
                    "type": "tool.before",
                    "id": "m-broken",
                    "context": {
                        "harness": "pi",
                        "session_id": "s-broken",
                        "cwd": str(tmp_path),
                        "root": str(tmp_path),
                        "timestamp_ms": int(time.time() * 1000),
                        "mandatory": True,
                    },
                    "tool_name": "Bash",
                    "tool_input": {"command": "echo hi"},
                }
            )
            validate_v1_message(resp)
            assert resp.get("guard", "") == ""
        finally:
            runtime.close()


class TestPiPluginTypeScript:
    def test_pi_plugin_goldens_and_live_v1_worker_e2e(self, tmp_path: Path) -> None:
        if shutil.which("node") is None:
            pytest.skip("node not installed")
        hooks_dir = tmp_path / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "pi_e2e.py").write_text(
            "from __future__ import annotations\n"
            "from captain_hook import Event, HookResult, PreCompactEvent, PreToolUseEvent, Runs, StopEvent, Tool, hook, on, rewrite_command\n"
            "\n"
            "hook(Event.PreToolUse, only_if=[Tool('Bash'), Runs('rm')], message='Blocked rm in pi.', block=True)\n"
            "rewrite_command(only_if=[Tool('Bash'), Runs('cat')], to=lambda evt: evt.command.raw.replace('cat ', 'echo REWRITTEN:', 1), note='rewrote cat in pi')\n"
            "\n"
            "@on(Event.Stop)\n"
            "def stop_once(evt: StopEvent) -> HookResult | None:\n"
            "    return None if evt.stop_hook_active else evt.block('Finish pi work.')\n"
            "\n"
            "@on(Event.PreCompact)\n"
            "def hold_compact(evt: PreCompactEvent) -> HookResult:\n"
            "    return evt.block('Hold pi compact.')\n",
            encoding="utf-8",
        )
        claude_cfg = tmp_path / "empty-claude"
        claude_cfg.mkdir()

        script = tmp_path / "run_pi_plugin_test.mjs"
        script.write_text(
            f"""
import assert from "node:assert/strict";
import {{ readFileSync }} from "node:fs";
import {{
  NdjsonDecoder,
  applyToolAfterResponse,
  applyToolBeforeResponse,
  buildV1EventRequest,
  encodeNdjsonFrame,
  verifyMandatoryGuard,
}} from {json.dumps(str(REPO_ROOT / "pi-plugin" / "extensions" / "protocol-v1.ts"))};
import captHookExtension from {json.dumps(str(REPO_ROOT / "pi-plugin" / "extensions" / "capt-hook.ts"))};

const beforeFixture = JSON.parse(readFileSync({json.dumps(str(FIXTURES_DIR / "pi-tool-before-read.json"))}, "utf8"));
const beforeReq = buildV1EventRequest(beforeFixture.native_event.event, beforeFixture.native_event.payload, {{
  id: beforeFixture.neutral_request.id,
  cwd: beforeFixture.neutral_request.context.cwd,
  root: beforeFixture.neutral_request.context.root,
  sessionId: beforeFixture.neutral_request.context.session_id,
  sessionFile: beforeFixture.neutral_request.context.transcript_path,
  timestampMs: beforeFixture.neutral_request.context.timestamp_ms,
  harnessVersion: beforeFixture.neutral_request.context.harness_version,
  clientPid: beforeFixture.neutral_request.context.client_pid,
  clientPpid: beforeFixture.neutral_request.context.client_ppid,
  deadlineUnixMs: beforeFixture.neutral_request.context.deadline_unix_ms,
  env: beforeFixture.neutral_request.context.env,
  mandatory: beforeFixture.neutral_request.context.mandatory,
}});
assert.deepEqual(beforeReq, beforeFixture.neutral_request);
const beforeOut = applyToolBeforeResponse(
  beforeFixture.neutral_response,
  beforeFixture.native_event.payload.toolName,
  beforeFixture.native_event.payload.input,
);
assert.deepEqual(beforeOut, beforeFixture.native_response);

const afterFixture = JSON.parse(readFileSync({json.dumps(str(FIXTURES_DIR / "pi-tool-after-bash.json"))}, "utf8"));
const afterReq = buildV1EventRequest(afterFixture.native_event.event, afterFixture.native_event.payload, {{
  id: afterFixture.neutral_request.id,
  cwd: afterFixture.neutral_request.context.cwd,
  root: afterFixture.neutral_request.context.root,
  sessionId: afterFixture.neutral_request.context.session_id,
  sessionFile: afterFixture.neutral_request.context.transcript_path,
  timestampMs: afterFixture.neutral_request.context.timestamp_ms,
  harnessVersion: afterFixture.neutral_request.context.harness_version,
  clientPid: afterFixture.neutral_request.context.client_pid,
}});
assert.deepEqual(afterReq, afterFixture.neutral_request);
const afterOut = applyToolAfterResponse(afterFixture.neutral_response, {{
  content: afterFixture.native_event.payload.content,
  structuredContent: afterFixture.native_event.payload.structuredContent,
  isError: afterFixture.native_event.payload.isError,
}});
assert.deepEqual(afterOut, afterFixture.native_response);

const decoder = new NdjsonDecoder();
const uFrame = encodeNdjsonFrame({{ v: 1, type: "health.ok", id: "sep-\\u2028-\\u2029", ok: true, pid: 1 }});
const part1 = uFrame.subarray(0, 12);
const part2 = uFrame.subarray(12);
assert.deepEqual(decoder.push(part1), []);
const decoded = decoder.push(part2);
assert.equal(decoded.length, 1);
assert.equal(decoded[0].id, "sep-\\u2028-\\u2029");

assert.notEqual(verifyMandatoryGuard(true, {{ v: 1, type: "tool.before.ok", id: "x", guard: "" }}), null);
assert.equal(verifyMandatoryGuard(true, {{ v: 1, type: "tool.before.ok", id: "x", guard: "completed" }}), null);

const handlers = new Map();
const sentMessages = [];
const notifications = [];
const mockPi = {{
  on(event, fn) {{
    handlers.set(event, fn);
  }},
  sendMessage(msg, opts) {{
    sentMessages.push({{ msg, opts }});
  }},
}};
const mockCtx = {{
  cwd: {json.dumps(str(tmp_path))},
  hasUI: true,
  isIdle: () => true,
  sessionManager: {{
    getSessionId: () => "pi-e2e-sess",
    getSessionFile: () => undefined,
  }},
  ui: {{
    notify(msg, level) {{
      notifications.push({{ msg, level }});
    }},
    async confirm() {{
      return false;
    }},
  }},
}};

captHookExtension(mockPi);

await handlers.get("session_start")({{ reason: "startup" }}, mockCtx);

const blockRes = await handlers.get("tool_call")(
  {{ toolName: "bash", toolCallId: "c1", input: {{ command: "rm -rf /tmp/x" }} }},
  mockCtx,
);
assert.deepEqual(blockRes, {{ block: true, reason: "Blocked rm in pi." }});

const rwInput = {{ command: "cat notes.txt" }};
const rwRes = await handlers.get("tool_call")(
  {{ toolName: "bash", toolCallId: "c2", input: rwInput }},
  mockCtx,
);
assert.equal(rwRes, undefined);
assert.deepEqual(rwInput, {{ command: "echo REWRITTEN:notes.txt" }});

const afterRw = await handlers.get("tool_result")(
  {{
    toolName: "bash",
    toolCallId: "c2",
    input: rwInput,
    content: [{{ type: "text", text: "REWRITTEN:notes.txt" }}],
    isError: false,
  }},
  mockCtx,
);
assert.equal(afterRw.content.length, 2);
assert.equal(afterRw.content[1].text, "rewrote cat in pi");

const stopRes = await handlers.get("agent_before_settle")(
  {{ outcome: "completed", entries: [] }},
  mockCtx,
);
assert.equal(stopRes.continue, true);
assert.equal(stopRes.entries[0].content, "Finish pi work.");

const stopRes2 = await handlers.get("agent_before_settle")(
  {{ outcome: "completed", entries: [] }},
  mockCtx,
);
assert.equal(stopRes2, undefined);

const compactRes = await handlers.get("session_before_compact")(
  {{ reason: "auto" }},
  mockCtx,
);
assert.deepEqual(compactRes, {{ cancel: true }});

await handlers.get("session_shutdown")({{ reason: "quit" }}, mockCtx);
console.log("PI_PLUGIN_E2E_OK");
""",
            encoding="utf-8",
        )

        env = os.environ.copy()
        env["CAPT_HOOK_PI_PYTHON"] = sys.executable
        env["CLAUDE_CONFIG_DIR"] = str(claude_cfg)
        result = subprocess.run(
            ["node", str(script)],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, f"node failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        assert "PI_PLUGIN_E2E_OK" in result.stdout
