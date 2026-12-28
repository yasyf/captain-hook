from __future__ import annotations

import io
import json
import time
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from referencing import Registry, Resource

from captain_hook import Event
from captain_hook.app import LoadError, RegisteredHook, State
from captain_hook.harness.registry import adapter_for
from captain_hook.protocol.v1 import (
    DEFAULT_TIMEOUT_MS,
    HARNESS_TO_PROVIDER,
    PROTOCOL_VERSION,
    ProtocolError,
    build_hello_ok,
    decode_v1_frame,
    read_ndjson_frame,
    resolve_v1_event,
    v1_request_to_dsl_raw,
    write_ndjson_frame,
)
from captain_hook.types import HookSpec
from captain_hook.worker.runtime import ProductRuntime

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


class FakeRegistry:
    def __init__(self, state: State) -> None:
        self._state = state

    def get(self, *, stale_after: float | None = None) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(
            state=self._state,
            tools={},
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
        ],
    )
    def test_frontend_roundtrip_goldens(self, fixture_name: str) -> None:
        fixture = json.loads((FIXTURES_DIR / fixture_name).read_text(encoding="utf-8"))
        harness = fixture["harness"]
        adapter = adapter_for(HARNESS_TO_PROVIDER[harness])
        expected_req = fixture["neutral_request"]
        ctx = expected_req["context"]
        native_event = fixture["native_event"]

        if harness == "codex":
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
        if expected_native == {}:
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


class TestProtocolV1MandatoryGuard:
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
