from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import jsonschema
import pytest
from referencing import Registry, Resource

from captain_hook.cli import _prepare_event_dispatch
from captain_hook.conditions import is_waiting
from captain_hook.events import SubagentStopEvent
from captain_hook.harness.registry import adapter_for, use_dispatch
from captain_hook.protocol.v1 import v1_request_to_dsl_raw
from captain_hook.tasks import Tasks
from captain_hook.types import Event
from captain_hook.util import reqenv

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
