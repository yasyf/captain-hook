from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import jsonschema
import pytest
from referencing import Registry, Resource

from captain_hook.conditions import is_waiting
from captain_hook.events import SubagentStopEvent
from captain_hook.harness.registry import adapter_for
from captain_hook.protocol.v1 import v1_request_to_dsl_raw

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
