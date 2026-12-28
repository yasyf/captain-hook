from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import jsonschema
import pytest
from cc_transcript.query import Session
from referencing import Registry, Resource

from captain_hook import app
from captain_hook.cli import CliState, run_event
from captain_hook.context import HookContext
from captain_hook.harness.claude_code import ClaudeCodeAdapter
from captain_hook.protocol.v1 import V1_SUPPORTED_EVENTS, resolve_v1_event, v1_request_to_dsl_raw
from captain_hook.session import SessionStore
from captain_hook.testing import Allow, Input
from captain_hook.testing.helpers import run_inline_tests
from captain_hook.types import Event, HookSpec, RegisteredHook
from captain_hook.util import reqenv
from captain_hook.worker.protocol import EventRequest
from captain_hook.worker.runtime import ProductRuntime

REPO_ROOT = Path(__file__).resolve().parent.parent
GOLDEN_PATH = REPO_ROOT / "tests" / "fixtures" / "claude_code_ingress_main.golden.json"
SCHEMA_DIR = REPO_ROOT / "tests" / "fixtures" / "protocol_v1" / "schema"
GOLDEN: dict[str, Any] = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))

RUNNER_CWD = "/runner/synthetic-cwd"
FUTURE_DEADLINE_MS = 4_102_444_800_000

ALL_INGRESS_CASES = [
    pytest.param(event_name, variant_name, case["raw"], case["expected"], id=f"{event_name}-{variant_name}")
    for event_name, variants in sorted(GOLDEN["events"].items())
    for variant_name, case in sorted(variants.items())
]

SCHEMA_VALID_CASES = [
    pytest.param(event_name, variant_name, case["raw"], id=f"{event_name}-{variant_name}")
    for event_name, variants in sorted(GOLDEN["events"].items())
    for variant_name, case in sorted(variants.items())
    if not (
        variant_name == "minimal"
        and event_name in ("PreToolUse", "PostToolUse", "PermissionRequest", "SubagentStart")
    )
]


def _extract_dsl_fields(evt: Any) -> dict[str, Any]:
    raw = evt._raw
    out: dict[str, Any] = {
        "event": evt.event.name,
        "has_session_id": "session_id" in raw,
        "session_id": raw.get("session_id"),
        "cwd": str(evt.cwd) if evt.cwd is not None else None,
        "transcript_path": str(evt.transcript_path) if evt.transcript_path is not None else None,
        "agent_transcript_path": raw.get("agent_transcript_path"),
        "permission_mode": evt.permission_mode,
        "agent_id": evt.agent_id,
        "is_subagent": evt.is_subagent,
        "parent_agent_type": evt.parent_agent_type,
        "agent_type": evt.agent_type,
        "tool_use_id": evt.tool_use_id,
        "user_prompt": evt.user_prompt,
        "stop_hook_active": evt.stop_hook_active,
        "has_background_work": evt.has_background_work,
        "background_tasks": [
            {
                "id": t.id,
                "type": t.type,
                "status": t.status,
                "description": t.description,
                "command": t.command,
            }
            for t in evt.background_tasks
        ],
        "session_crons": [
            {
                "id": c.id,
                "schedule": c.schedule,
                "recurring": c.recurring,
                "prompt": c.prompt,
            }
            for c in evt.session_crons
        ],
        "tool_name": evt.tool_name,
        "tool_input": dict(evt._tool_input),
        "cmd_raw": evt.cmd.raw,
        "cmd_cwd": str(evt.cmd.cwd) if evt.cmd.cwd is not None else None,
        "file": str(evt.file.path) if evt.file is not None else None,
        "content": evt.content,
        "old": evt.old,
    }
    match evt.event.name:
        case "SessionStart":
            out["has_source"] = "source" in raw
            out["source"] = raw.get("source")
        case "SessionEnd":
            out["has_reason"] = "reason" in raw
            out["reason"] = raw.get("reason")
        case "UserPromptSubmit":
            origin = evt.harness_origin
            out["harness_origin"] = {"kind": origin.kind, "via": origin.via} if origin is not None else None
            out["source"] = raw.get("source")
            out["is_meta"] = raw.get("is_meta")
            out["origin_server"] = raw.get("origin_server")
            out["images"] = raw.get("images")
        case "PostToolUse":
            out["tool_response"] = evt.tool_response
            out["tool_response_redacted"] = evt.tool_response_redacted
        case "PostToolUseFailure":
            out["has_error"] = "error" in raw
            out["error"] = raw.get("error")
            out["is_interrupt"] = evt.is_interrupt
        case "Stop" | "SubagentStop":
            out["last_assistant_message"] = raw.get("last_assistant_message")
        case "PreCompact":
            out["trigger"] = evt.trigger
            out["custom_instructions"] = evt.custom_instructions
        case "PermissionRequest":
            out["permission_suggestions"] = evt.permission_suggestions
        case "Notification":
            out["message"] = evt.message
            out["title"] = evt.title
            out["notification_type"] = evt.notification_type
    return out


def _load_v1_schemas() -> tuple[Registry[Any], dict[str, dict[str, Any]]]:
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


def _capture_worker_evt(
    tmp_path: Path,
    event: Event,
    payload: dict[str, Any],
    *,
    client_ppid: int = 0,
    inspector: Any = _extract_dsl_fields,
) -> Any:
    seen: list[Any] = []

    def capture(evt: Any) -> None:
        seen.append(inspector(evt))

    state_dir = tmp_path / f"rt-{event.name}"
    state_dir.mkdir(parents=True, exist_ok=True)
    state = app.State(
        hooks=[
            RegisteredHook(
                spec=HookSpec(events=event, skip_planning_agents=False),
                handler=capture,
                name="capture",
                source_file="/hooks/capture.py",
                pack_name=None,
            )
        ]
    )
    registry = SimpleNamespace(
        get=lambda **_: SimpleNamespace(state=state, tools={}, discovery_stdout="", discovery_stderr="")
    )
    runtime = ProductRuntime(
        registry_factory=lambda *_: registry,
        transcript_loader=lambda _path: Session(()),
        install_writer=False,
    )
    try:
        with (
            patch("captain_hook.heartbeat.record_heartbeat"),
            patch("captain_hook.dispatch.record_fire"),
            patch("captain_hook.cli.after_reply"),
            patch("captain_hook.worker.runtime.plugins.session_packs", return_value=()),
            patch("captain_hook.worker.runtime.proc.agent_plugin_dirs", return_value=()),
            patch("captain_hook.worker.runtime._run_detached"),
        ):
            runtime.dispatch(
                EventRequest(
                    id=1,
                    event=event.name,
                    root=str(tmp_path),
                    cwd=RUNNER_CWD,
                    env={
                        "CAPT_HOOK_PROVIDER": "claude",
                        "CAPTAIN_HOOK_STATE_DIR": str(state_dir),
                        "HOME": str(state_dir),
                    },
                    payload_raw=json.dumps(payload),
                    client_pid=0,
                    client_ppid=client_ppid,
                    deadline_unix_ms=FUTURE_DEADLINE_MS,
                    mandatory=False,
                )
            )
    finally:
        runtime.close()
    assert len(seen) == 1
    return seen[0]


def _capture_cli_evt(tmp_path: Path, event: Event, payload: dict[str, Any]) -> dict[str, Any]:
    seen: list[dict[str, Any]] = []

    def capture(evt: Any) -> None:
        seen.append(_extract_dsl_fields(evt))

    state_dir = tmp_path / f"cli-{event.name}"
    state_dir.mkdir(parents=True, exist_ok=True)
    hooks = [
        RegisteredHook(
            spec=HookSpec(events=event, skip_planning_agents=False),
            handler=capture,
            name="capture",
            source_file="/hooks/capture.py",
            pack_name=None,
        )
    ]

    def fake_discover(self: CliState, **kwargs: object) -> list[object]:
        app.reset()
        app._state.hooks.extend(hooks)
        return []

    env_patch = {
        "CAPT_HOOK_PROVIDER": "claude",
        "CAPTAIN_HOOK_STATE_DIR": str(state_dir),
        "HOME": str(state_dir),
    }
    with (
        patch.dict(os.environ, env_patch),
        patch.object(CliState, "discover", fake_discover),
        patch("captain_hook.cli.pack_tool_specs", return_value={}),
        patch("captain_hook.cli.setup_logging"),
        patch("captain_hook.transcripts.load_transcript", lambda _path: Session(())),
        patch("captain_hook.daemon.decision_writer.install", return_value=None),
        patch("captain_hook.daemon.decision_writer.uninstall"),
        patch("captain_hook.heartbeat.record_heartbeat"),
        patch("captain_hook.dispatch.record_fire"),
        patch("captain_hook.cli.after_reply"),
        patch("captain_hook.cli._run_session_start_maintenance"),
        patch("captain_hook.snapshots.client.client_scope") as mock_scope,
        patch.object(sys, "stdin", io.StringIO(json.dumps(payload))),
        patch.object(sys, "stdout", io.StringIO()),
    ):
        mock_scope.return_value.__enter__.return_value = SimpleNamespace(bind_tool_registry=lambda _: None)
        run_event(CliState(root=tmp_path), event.name)
    assert len(seen) == 1
    return seen[0]


def test_ingress_golden_covers_every_v1_claude_event() -> None:
    assert set(GOLDEN["events"]) == {event.name for event in V1_SUPPORTED_EVENTS}


@pytest.mark.parametrize(("event_name", "variant_name", "raw", "expected"), ALL_INGRESS_CASES)
def test_claude_v1_round_trip_matches_main_golden(
    event_name: str,
    variant_name: str,
    raw: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    adapter = ClaudeCodeAdapter()
    call = adapter.to_v1_request(event_name, dict(raw), cwd=RUNNER_CWD)
    event = resolve_v1_event(call.request)
    assert event is Event[event_name]
    roundtrip_raw = v1_request_to_dsl_raw(call)
    ctx = HookContext(session=SessionStore(None), transcript=Session(()), settings=None)
    evt = event.event_class(_raw=roundtrip_raw, ctx=ctx)
    assert _extract_dsl_fields(evt) == expected, f"{event_name}/{variant_name}"


@pytest.mark.parametrize(("event_name", "variant_name", "raw"), SCHEMA_VALID_CASES)
def test_claude_v1_requests_validate_against_schema(
    event_name: str,
    variant_name: str,
    raw: dict[str, Any],
) -> None:
    registry, schemas = _load_v1_schemas()
    call = ClaudeCodeAdapter().to_v1_request(event_name, dict(raw), cwd=RUNNER_CWD)
    req_type = call.request["type"]
    jsonschema.Draft202012Validator(schemas[req_type], registry=registry).validate(call.request)


@pytest.mark.parametrize(("event_name", "variant_name", "raw", "expected"), ALL_INGRESS_CASES)
def test_worker_claude_ingress_matches_main_golden(
    tmp_path: Path,
    event_name: str,
    variant_name: str,
    raw: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    actual = _capture_worker_evt(tmp_path, Event[event_name], raw)
    assert actual == expected, f"worker {event_name}/{variant_name}"


@pytest.mark.parametrize(("event_name", "variant_name", "raw", "expected"), ALL_INGRESS_CASES)
def test_cli_claude_ingress_matches_main_golden(
    tmp_path: Path,
    event_name: str,
    variant_name: str,
    raw: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    actual = _capture_cli_evt(tmp_path, Event[event_name], raw)
    assert actual == expected, f"cli {event_name}/{variant_name}"


@pytest.mark.parametrize("event_name", ("SubagentStart", "SubagentStop"))
def test_subagent_legacy_tool_input_agent_type_round_trips(event_name: str) -> None:
    raw: dict[str, Any] = {
        "agent_id": "sub-legacy",
        "tool_input": {"subagent_type": "Explore"},
        **({"stop_hook_active": False} if event_name == "SubagentStop" else {}),
    }
    call = ClaudeCodeAdapter().to_v1_request(event_name, raw, cwd=RUNNER_CWD)
    roundtrip_raw = v1_request_to_dsl_raw(call)
    ctx = HookContext(session=SessionStore(None), transcript=Session(()), settings=None)
    evt = Event[event_name].event_class(_raw=roundtrip_raw, ctx=ctx)
    assert evt.agent_type == "Explore"
    assert evt.cwd is None


@pytest.mark.parametrize(
    ("event_name", "grok_name", "canonical"),
    [
        pytest.param("PreToolUse", "run_terminal_command", "Bash", id="pre-shell"),
        pytest.param("PreToolUse", "search_replace", "Edit", id="pre-edit"),
        pytest.param("PostToolUse", "write", "Write", id="post-write"),
    ],
)
def test_grok_tool_names_dispatch_as_claude_tools(event_name: str, grok_name: str, canonical: str) -> None:
    raw: dict[str, Any] = {"session_id": "grok", "tool_name": grok_name, "tool_input": {"command": "ls"}}
    call = ClaudeCodeAdapter().to_v1_request(event_name, raw, cwd=RUNNER_CWD)
    assert (call.request["tool_name"], call.request["native_tool_name"]) == (canonical, grok_name)
    assert v1_request_to_dsl_raw(call)["tool_name"] == canonical


@pytest.mark.parametrize("skip_flag", (False, True))
def test_skip_permissions_preserved_across_worker_and_inline_dispatch(
    tmp_path: Path,
    skip_flag: bool,
) -> None:
    seen_ppid: list[int] = []

    def fake_skip() -> bool:
        ov = reqenv.current()
        assert ov is not None
        seen_ppid.append(ov.client_ppid)
        return skip_flag

    payload = {
        "permission_mode": "bypassPermissions" if skip_flag else "default",
        "tool_name": "Write",
        "tool_input": {"file_path": "../../tmp/x.py", "content": "x"},
    }
    with patch("captain_hook.util.proc.claude_skip_permissions", fake_skip):
        observed = _capture_worker_evt(
            tmp_path,
            Event.PreToolUse,
            payload,
            client_ppid=4242,
            inspector=lambda evt: (evt.skip_permissions, evt.permission_mode, evt.cwd),
        )
    assert observed == (skip_flag, payload["permission_mode"], None)
    assert seen_ppid == [4242]

    observed_inline: list[tuple[bool, str | None, Path | None, str]] = []

    def handler(evt: Any) -> None:
        observed_inline.append((evt.skip_permissions, evt.permission_mode, evt.cwd, evt.cmd.raw))

    entry = RegisteredHook(
        spec=HookSpec(
            events=Event.PreToolUse,
            tests={
                Input(
                    command="go vet ./...",
                    skip_permissions=skip_flag,
                    permission_mode="bypassPermissions" if skip_flag else "default",
                ): Allow(),
            },
        ),
        handler=handler,
        name="check_ingress",
        source_file="/hooks/check_ingress.py",
    )
    app.reset()
    try:
        app._state.hooks.append(entry)
        results = run_inline_tests(provider="claude")
    finally:
        app.reset()
    assert results and all(passed for _, _, passed, _ in results), results
    assert observed_inline == [
        (skip_flag, "bypassPermissions" if skip_flag else "default", None, "go vet ./..."),
    ]
