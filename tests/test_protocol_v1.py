from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from referencing import Registry, Resource

from captain_hook import Event
from captain_hook.harness.registry import adapter_for
from captain_hook.protocol.v1 import (
    HARNESS_TO_PROVIDER,
    resolve_v1_event,
    v1_request_to_dsl_raw,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_DIR = REPO_ROOT / "tests" / "fixtures" / "protocol_v1" / "schema"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "protocol_v1" / "fixtures"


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


class TestProtocolV1Goldens:
    @pytest.mark.parametrize("fixture_path", sorted(FIXTURES_DIR.glob("*.json")), ids=lambda p: p.name)
    def test_all_golden_fixtures_validate_against_v1_schemas(self, fixture_path: Path) -> None:
        data = json.loads(fixture_path.read_text(encoding="utf-8"))
        match data["fixture_kind"]:
            case "frontend_roundtrip":
                req = data["neutral_request"]
                validate_v1_message(req)
                validate_v1_message(data["neutral_response"])
                assert isinstance(resolve_v1_event(req), Event)
                raw = v1_request_to_dsl_raw(req)
                assert raw["session_id"] == req["context"]["session_id"]
                assert raw["cwd"] == req["context"]["cwd"]
            case "message_stream":
                for msg in data["messages"]:
                    validate_v1_message(msg)
                    if not msg["type"].endswith(".ok") and msg["type"] != "error":
                        assert isinstance(resolve_v1_event(msg), Event)
                        raw = v1_request_to_dsl_raw(msg)
                        assert raw["session_id"] == msg["context"]["session_id"]
                        assert raw["cwd"] == msg["context"]["cwd"]
            case kind:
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
