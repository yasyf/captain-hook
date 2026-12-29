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
from captain_hook.confirm import CONFIRMED, Confirm
from captain_hook.harness.claude_code import ClaudeCodeAdapter
from captain_hook.protocol.v1 import V1_SUPPORTED_EVENTS, format_v1_response
from captain_hook.snapshots.client import EvidenceIncomplete
from captain_hook.types import Action, Event, HookResult, HookSpec, RegisteredHook
from captain_hook.worker.protocol import EventRequest
from captain_hook.worker.runtime import ProductRuntime

REPO_ROOT = Path(__file__).resolve().parent.parent
GOLDEN_PATH = REPO_ROOT / "tests" / "fixtures" / "claude_code_output_main.golden.json"
SCHEMA_DIR = REPO_ROOT / "tests" / "fixtures" / "protocol_v1" / "schema"
GOLDEN: dict[str, Any] = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))

SESSION_ID = "golden-sess"
FIXED_CWD = "/work"
FUTURE_DEADLINE_MS = 4_102_444_800_000

PURE_OUTCOMES = (
    "none",
    "block",
    "block_no_message",
    "block_confirm",
    "warn",
    "warn_no_message",
    "allow",
    "allow_with_message",
    "rewrite",
    "rewrite_approved",
    "rewrite_no_note",
    "rewrite_message_only",
    "notice_only",
    "block_with_notice",
    "allow_with_notice",
    "warn_with_notice",
    "block_plus_advisory_on_deny",
    "rewrite_plus_allow_plus_warn",
)
RUNTIME_ONLY_OUTCOMES = (
    "fail_open_gap",
    "fail_open_with_verdict",
    "mandatory_skip_fail_open",
)
ALL_WORKER_CASES = [
    pytest.param(event, outcome, id=f"{event.name}-{outcome}")
    for event in Event
    for outcome in (*PURE_OUTCOMES, *RUNTIME_ONLY_OUTCOMES)
]
ALL_CLI_CASES = [
    pytest.param(event, outcome, id=f"{event.name}-{outcome}")
    for event in Event
    if event is not Event.ResourcePressure
    for outcome in PURE_OUTCOMES
]


def _base_payload(event: Event) -> dict[str, Any]:
    raw: dict[str, Any] = {"session_id": SESSION_ID, "cwd": FIXED_CWD}
    match event:
        case Event.PreToolUse:
            raw |= {"tool_name": "Bash", "tool_input": {"command": "echo hi"}, "tool_use_id": "tu-1"}
        case Event.PostToolUse:
            raw |= {
                "tool_name": "Bash",
                "tool_input": {"command": "echo hi"},
                "tool_use_id": "tu-1",
                "tool_response": {"stdout": "hi", "stderr": "", "interrupted": False},
            }
        case Event.PostToolUseFailure:
            raw |= {
                "tool_name": "Bash",
                "tool_input": {"command": "false"},
                "tool_use_id": "tu-2",
                "error": "Exit code 1",
                "is_interrupt": False,
            }
        case Event.UserPromptSubmit:
            raw |= {"prompt": "hello"}
        case Event.Stop:
            raw |= {"stop_hook_active": False, "last_assistant_message": "done"}
        case Event.SubagentStop:
            raw |= {
                "stop_hook_active": False,
                "agent_id": "sub-1",
                "agent_type": "worker",
                "last_assistant_message": "done",
            }
        case Event.SubagentStart:
            raw |= {"agent_id": "sub-1", "agent_type": "worker"}
        case Event.PreCompact:
            raw |= {"trigger": "auto"}
        case Event.Notification:
            raw |= {"message": "ping", "notification_type": "info", "title": "Notice"}
        case Event.SessionStart:
            raw |= {"source": "startup"}
        case Event.SessionEnd:
            raw |= {"reason": "logout"}
        case Event.PermissionRequest:
            raw |= {"tool_name": "Bash", "tool_input": {"command": "echo hi"}, "tool_use_id": "tu-3"}
        case Event.MessageDisplay:
            raw |= {"message": "hello"}
        case Event.ResourcePressure:
            raw |= {"metric": "cpu", "level": "high"}
    return raw


def _build_hooks(event: Event, outcome: str) -> list[RegisteredHook]:
    def reg(
        name: str,
        handler: Any,
        *,
        advisory_on_deny: bool = False,
        mandatory: bool = False,
    ) -> RegisteredHook:
        return RegisteredHook(
            spec=HookSpec(events=event, advisory_on_deny=advisory_on_deny, mandatory=mandatory),
            handler=handler,
            name=name,
            source_file=f"/hooks/{name}.py",
            pack_name="general" if mandatory else None,
        )

    match outcome:
        case "none":
            return [reg("noop", lambda evt: None)]
        case "block":
            return [reg("blk", lambda evt: HookResult(action=Action.block, message="blocked message"))]
        case "block_no_message":
            return [reg("blk_empty", lambda evt: HookResult(action=Action.block, message=None))]
        case "block_confirm":
            return [
                reg(
                    "blk_confirm",
                    lambda evt: HookResult(
                        action=Action.block,
                        message="confirm message",
                        confirm=Confirm(rule="needs confirmation"),
                    ),
                )
            ]
        case "warn":
            return [reg("wrn", lambda evt: HookResult(action=Action.warn, message="warn message"))]
        case "warn_no_message":
            return [reg("wrn_empty", lambda evt: HookResult(action=Action.warn, message=None))]
        case "allow":
            return [reg("alw", lambda evt: HookResult(action=Action.allow))]
        case "allow_with_message":
            return [reg("alw_msg", lambda evt: HookResult(action=Action.allow, message="allow message"))]
        case "rewrite":
            return [
                reg(
                    "rw",
                    lambda evt: HookResult(
                        action=Action.rewrite, updated_input={"command": "safe"}, note="rewrite note"
                    ),
                )
            ]
        case "rewrite_approved":
            return [
                reg(
                    "rw_ok",
                    lambda evt: HookResult(
                        action=Action.rewrite,
                        updated_input={"command": "safe"},
                        note="rewrite note",
                        approve=True,
                    ),
                )
            ]
        case "rewrite_no_note":
            return [reg("rw_plain", lambda evt: HookResult(action=Action.rewrite, updated_input={"command": "safe"}))]
        case "rewrite_message_only":
            return [reg("rw_msg", lambda evt: HookResult(action=Action.rewrite, message="rewritten display"))]
        case "notice_only":
            return [reg("ntc", lambda evt: HookResult(action=Action.warn, message=None, system_message="user notice"))]
        case "block_with_notice":
            return [
                reg(
                    "blk_ntc",
                    lambda evt: HookResult(action=Action.block, message="blocked message", system_message="user notice"),
                )
            ]
        case "allow_with_notice":
            return [reg("alw_ntc", lambda evt: HookResult(action=Action.allow, system_message="user notice"))]
        case "warn_with_notice":
            return [
                reg(
                    "wrn_ntc",
                    lambda evt: HookResult(action=Action.warn, message="warn message", system_message="user notice"),
                )
            ]
        case "block_plus_advisory_on_deny":
            return [
                reg("blk", lambda evt: HookResult(action=Action.block, message="blocked message")),
                reg(
                    "adv",
                    lambda evt: HookResult(action=Action.warn, message="advisory note"),
                    advisory_on_deny=True,
                ),
            ]
        case "rewrite_plus_allow_plus_warn":
            return [
                reg(
                    "rw",
                    lambda evt: HookResult(
                        action=Action.rewrite, updated_input={"command": "safe"}, note="rewrite note"
                    ),
                ),
                reg("alw", lambda evt: HookResult(action=Action.allow)),
                reg("wrn", lambda evt: HookResult(action=Action.warn, message="extra warn")),
            ]
        case "fail_open_gap":

            def raise_gap(evt: object) -> None:
                raise EvidenceIncomplete("retained_limit", "capacity occupied")

            return [reg("gap_hook", raise_gap)]
        case "fail_open_with_verdict":

            def raise_gap(evt: object) -> None:
                raise EvidenceIncomplete("retained_limit", "capacity occupied")

            return [
                reg("wrn", lambda evt: HookResult(action=Action.warn, message="warn message")),
                reg("gap_hook", raise_gap),
            ]
        case "mandatory_skip_fail_open":

            def explode(evt: object) -> None:
                raise RuntimeError("boom")

            return [reg("guard_boom", explode, mandatory=True)]
        case _:
            raise ValueError(outcome)


def _fake_decide(self: object, state: object, questions: object, **kwargs: object) -> object:
    return SimpleNamespace(answers=CONFIRMED)


def _run_worker_case(tmp_path: Path, event: Event, outcome: str, payload: dict[str, Any]) -> dict[str, Any]:
    state_dir = tmp_path / f"rt-{event.name}-{outcome}"
    state_dir.mkdir(parents=True, exist_ok=True)
    state = app.State(hooks=_build_hooks(event, outcome))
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
            patch("captain_hook.events.BaseHookEvent.decide", _fake_decide),
            patch("captain_hook.heartbeat.record_heartbeat"),
            patch("captain_hook.dispatch.record_fire"),
            patch("captain_hook.cli.after_reply"),
            patch("captain_hook.worker.runtime.plugins.session_packs", return_value=()),
            patch("captain_hook.worker.runtime.proc.agent_plugin_dirs", return_value=()),
            patch("captain_hook.worker.runtime._run_detached"),
        ):
            response, _ = runtime.dispatch(
                EventRequest(
                    id=1,
                    event=event.name,
                    root=str(tmp_path),
                    cwd=FIXED_CWD,
                    env={
                        "CAPT_HOOK_PROVIDER": "claude",
                        "CAPTAIN_HOOK_STATE_DIR": str(state_dir),
                        "HOME": str(state_dir),
                    },
                    payload_raw=json.dumps(payload),
                    client_pid=0,
                    client_ppid=0,
                    deadline_unix_ms=FUTURE_DEADLINE_MS,
                    mandatory=False,
                )
            )
    finally:
        runtime.close()
    return {"status": response.status, "exit": response.exit, "stdout": response.stdout}


def _run_cli_case(tmp_path: Path, event: Event, outcome: str, payload: dict[str, Any]) -> str:
    state_dir = tmp_path / f"cli-{event.name}-{outcome}"
    state_dir.mkdir(parents=True, exist_ok=True)
    hooks = _build_hooks(event, outcome)
    stdout_buf = io.StringIO()
    stdin_buf = io.StringIO(json.dumps(payload))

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
        patch("captain_hook.daemon.decision_writer.install", return_value=None),
        patch("captain_hook.daemon.decision_writer.uninstall"),
        patch("captain_hook.events.BaseHookEvent.decide", _fake_decide),
        patch("captain_hook.heartbeat.record_heartbeat"),
        patch("captain_hook.dispatch.record_fire"),
        patch("captain_hook.cli.after_reply"),
        patch("captain_hook.cli._run_session_start_maintenance"),
        patch("captain_hook.snapshots.client.client_scope") as mock_scope,
        patch.object(sys, "stdin", stdin_buf),
        patch.object(sys, "stdout", stdout_buf),
    ):
        mock_scope.return_value.__enter__.return_value = SimpleNamespace(bind_tool_registry=lambda _: None)
        run_event(CliState(root=tmp_path), event.name)
    return stdout_buf.getvalue()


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


def test_golden_covers_every_event_and_outcome() -> None:
    expected_events = {event.name for event in Event}
    assert set(GOLDEN["worker"]) == expected_events
    assert set(GOLDEN["cli"]) == expected_events - {"ResourcePressure"}
    for event_name, cases in GOLDEN["worker"].items():
        assert set(cases) == set((*PURE_OUTCOMES, *RUNTIME_ONLY_OUTCOMES)), event_name
    for event_name, cases in GOLDEN["cli"].items():
        assert set(cases) == set(PURE_OUTCOMES), event_name


@pytest.mark.parametrize(("event", "outcome"), ALL_WORKER_CASES)
def test_worker_claude_output_matches_main_golden(tmp_path: Path, event: Event, outcome: str) -> None:
    actual = _run_worker_case(tmp_path, event, outcome, _base_payload(event))
    assert actual == GOLDEN["worker"][event.name][outcome]


@pytest.mark.parametrize(("event", "outcome"), ALL_CLI_CASES)
def test_cli_claude_output_matches_main_golden(tmp_path: Path, event: Event, outcome: str) -> None:
    actual = _run_cli_case(tmp_path, event, outcome, _base_payload(event))
    assert actual == GOLDEN["cli"][event.name][outcome]


@pytest.mark.parametrize("outcome", ("none", "warn", "allow", "rewrite", "block"))
def test_subagent_attribution_matches_main_golden(tmp_path: Path, outcome: str) -> None:
    payload = {
        "session_id": SESSION_ID,
        "cwd": FIXED_CWD,
        "agent_id": "lane-1",
        "agent_type": "worker",
        "tool_name": "Bash",
        "tool_input": {"command": "cci inbox"},
        "tool_use_id": "tu-sub",
    }
    assert _run_worker_case(tmp_path, Event.PreToolUse, outcome, payload) == GOLDEN["attribution"][outcome]["worker"]
    assert _run_cli_case(tmp_path, Event.PreToolUse, outcome, payload) == GOLDEN["attribution"][outcome]["cli"]


def test_pre_tool_use_ask_maps_to_main_deny_envelope() -> None:
    expected = GOLDEN["pre_tool_use_confirm_direct"]
    assert expected == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "confirm first",
        }
    }
    adapter = ClaudeCodeAdapter()
    direct = adapter.format_output(
        Event.PreToolUse,
        HookResult(action=Action.block, message="confirm first", confirm=Confirm(rule="confirm rule")),
    )
    assert direct == expected

    call = adapter.to_v1_request(
        "PreToolUse",
        {"session_id": SESSION_ID, "cwd": FIXED_CWD, "tool_name": "Bash", "tool_input": {"command": "rm -rf /tmp/x"}},
    )
    v1_ask = format_v1_response(
        "tool.before",
        call.request["id"],
        HookResult(action=Action.block, message="confirm first", confirm=Confirm(rule="confirm rule")),
        ask_capable=True,
    )
    assert v1_ask["action"] == "ask"
    assert adapter.from_v1_response(v1_ask, call) == expected


@pytest.mark.parametrize("event", sorted(V1_SUPPORTED_EVENTS, key=lambda e: e.name))
def test_claude_uses_neutral_dispatch_and_formats_natively(tmp_path: Path, event: Event) -> None:
    to_v1_calls: list[str] = []
    neutral_calls: list[Event] = []
    from_v1_calls: list[str] = []
    orig_to_v1 = ClaudeCodeAdapter.to_v1_request
    orig_neutral = ProductRuntime._dispatch_neutral
    orig_from_v1 = ClaudeCodeAdapter.from_v1_response

    def spy_to_v1(self: ClaudeCodeAdapter, event_name: str, raw: dict[str, Any], **kwargs: Any) -> Any:
        to_v1_calls.append(event_name)
        return orig_to_v1(self, event_name, raw, **kwargs)

    def spy_neutral(self: ProductRuntime, **kwargs: Any) -> Any:
        neutral_calls.append(kwargs["event"])
        return orig_neutral(self, **kwargs)

    def spy_from_v1(self: ClaudeCodeAdapter, response: Any, call: Any) -> Any:
        from_v1_calls.append(str(response["type"]))
        return orig_from_v1(self, response, call)

    with (
        patch.object(ClaudeCodeAdapter, "to_v1_request", spy_to_v1),
        patch.object(ProductRuntime, "_dispatch_neutral", spy_neutral),
        patch.object(ClaudeCodeAdapter, "from_v1_response", spy_from_v1),
    ):
        assert _run_worker_case(tmp_path, event, "allow", _base_payload(event)) == GOLDEN["worker"][event.name]["allow"]
        assert _run_cli_case(tmp_path, event, "allow", _base_payload(event)) == GOLDEN["cli"][event.name]["allow"]

    assert to_v1_calls == [event.name, event.name]
    assert neutral_calls == [event]
    assert from_v1_calls == []


def test_v1_rewrite_without_input_never_emits_empty_updated_input() -> None:
    registry, schemas = _load_v1_schemas()
    result = HookResult(action=Action.rewrite, updated_input=None, note="keep input", approve=True)
    for req_type in ("tool.before", "permission.request"):
        resp = format_v1_response(req_type, "r-1", result)
        jsonschema.Draft202012Validator(schemas[f"{req_type}.ok"], registry=registry).validate(resp)
        assert resp["action"] == "allow"
        assert "updated_input" not in resp
        if req_type == "tool.before":
            assert resp["approve"] is True
            assert resp["additional_context"] == "keep input"


@pytest.mark.parametrize(
    ("req_type", "field"),
    [
        ("session.start", "additional_context"),
        ("prompt.submit", "additional_context"),
        ("tool.after", "additional_context"),
        ("subagent.start", "additional_context"),
        ("compact.before", "additional_context"),
        ("notification", "system_message"),
        ("session.end", "system_message"),
    ],
)
def test_v1_preserves_rewrite_notes_and_cofiring_warns(req_type: str, field: str) -> None:
    registry, schemas = _load_v1_schemas()
    result = HookResult(
        action=Action.rewrite,
        updated_input={"command": "safe"},
        note="rewrite note\n\nextra warn",
        approve=True,
    )
    resp = format_v1_response(req_type, "r-2", result)
    jsonschema.Draft202012Validator(schemas[f"{req_type}.ok"], registry=registry).validate(resp)
    assert resp[field] == "rewrite note\n\nextra warn"


def test_v1_session_start_block_does_not_inject_additional_context() -> None:
    registry, schemas = _load_v1_schemas()
    resp = format_v1_response("session.start", "r-3", HookResult(action=Action.block, message="blocked message"))
    jsonschema.Draft202012Validator(schemas["session.start.ok"], registry=registry).validate(resp)
    assert "additional_context" not in resp


def test_pi_dispatch_stays_strict_protocol_v1(tmp_path: Path) -> None:
    registry, schemas = _load_v1_schemas()
    state = app.State(
        hooks=[
            RegisteredHook(
                spec=HookSpec(events=Event.SessionStart | Event.PreToolUse | Event.PostToolUse),
                handler=lambda evt: HookResult(action=Action.allow, message="allowed", system_message="notice"),
                name="allow_all",
                source_file="/hooks/allow_all.py",
            )
        ]
    )
    fake_registry = SimpleNamespace(
        get=lambda **_: SimpleNamespace(state=state, tools={}, discovery_stdout="", discovery_stderr="")
    )
    runtime = ProductRuntime(
        registry_factory=lambda *_: fake_registry,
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
            for idx, event in enumerate((Event.SessionStart, Event.PreToolUse, Event.PostToolUse), start=1):
                resp, _ = runtime.dispatch(
                    EventRequest(
                        id=idx,
                        event=event.name,
                        root=str(tmp_path),
                        cwd=FIXED_CWD,
                        env={
                            "CAPT_HOOK_PROVIDER": "pi",
                            "CAPTAIN_HOOK_STATE_DIR": str(tmp_path),
                            "HOME": str(tmp_path),
                        },
                        payload_raw=json.dumps(_base_payload(event)),
                        client_pid=0,
                        client_ppid=0,
                        deadline_unix_ms=FUTURE_DEADLINE_MS,
                    )
                )
                assert resp.status == "ok", resp.stderr
                v1_resp = json.loads(resp.stdout)
                resp_type = v1_resp["type"]
                jsonschema.Draft202012Validator(schemas[resp_type], registry=registry).validate(v1_resp)
    finally:
        runtime.close()
