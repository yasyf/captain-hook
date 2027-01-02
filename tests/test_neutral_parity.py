from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import jsonschema
import pytest
from referencing import Registry, Resource

from captain_hook import Event, HookResult, PreToolUseEvent, on
from captain_hook.app import current_state, reset
from captain_hook.cli import CliState
from captain_hook.daemon.registry import Fingerprint, _roster_stamp
from captain_hook.harness.codex import CodexAdapter
from captain_hook.harness.cursor.ide import CursorIdeAdapter
from captain_hook.loader import discover_pack
from captain_hook.packs import manager, plugins
from captain_hook.protocol.v1 import resolve_v1_event, v1_request_to_dsl_raw
from captain_hook.tickets.context import TranscriptSources, tree_of
from captain_hook.transcripts import LazyTranscript
from captain_hook.util import proc, reqenv
from captain_hook.worker.protocol import EventRequest
from captain_hook.worker.runtime import ProductRuntime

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


SCHEMA_REGISTRY, SCHEMAS = load_schema_registry()


def validate_v1(msg: dict[str, Any]) -> None:
    msg_type = msg.get("type")
    assert isinstance(msg_type, str) and msg_type in SCHEMAS, f"unknown v1 message type {msg_type!r}"
    jsonschema.Draft202012Validator(SCHEMAS[msg_type], registry=SCHEMA_REGISTRY).validate(msg)


def make_runtime(state: Any) -> ProductRuntime:
    snapshot = SimpleNamespace(state=state, tools={}, discovery_stdout="", discovery_stderr="")
    registry = SimpleNamespace(get=lambda *, stale_after=None: snapshot)
    return ProductRuntime(registry_factory=lambda _: registry, install_writer=False)


def setup_pi_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    proj = tmp_path / "proj"
    proj.mkdir()
    pi_cfg = tmp_path / "pi-cfg"
    pi_cfg.mkdir()
    claude_cfg = tmp_path / "claude-cfg"
    (claude_cfg / "plugins").mkdir(parents=True)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_cfg))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_cfg))
    return proj, pi_cfg, claude_cfg


def write_pi_pack(
    root: Path,
    *,
    name: str | None = None,
    repository: str | dict[str, str] | None = None,
    hook_message: str = "from-pi-pack",
    with_claude_manifest: bool = False,
) -> Path:
    hooks = root / manager.PLUGIN_PACK_DIRNAME / manager.HOOKS_DIRNAME
    hooks.mkdir(parents=True, exist_ok=True)
    (root / manager.PLUGIN_PACK_DIRNAME / manager.PACK_DESCRIPTOR).write_text("resources = []\n", encoding="utf-8")
    (hooks / "rule.py").write_text(
        f"from captain_hook import Event, hook\n\nhook(Event.PreToolUse, message={hook_message!r})\n",
        encoding="utf-8",
    )
    if name is not None or repository is not None:
        pkg: dict[str, Any] = {}
        if name is not None:
            pkg["name"] = name
        if repository is not None:
            pkg["repository"] = repository
        (root / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    if with_claude_manifest:
        (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
        manifest: dict[str, Any] = {"name": name or root.name, "version": "1.0.0"}
        if isinstance(repository, str):
            manifest["repository"] = repository
        (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


def write_pi_v3_session(path: Path, session_id: str, cwd: str, user_prompt: str) -> None:
    entries = [
        {
            "type": "session",
            "version": 3,
            "id": session_id,
            "timestamp": "2026-12-27T00:00:00.000Z",
            "cwd": cwd,
        },
        {
            "type": "message",
            "id": "u-1",
            "parentId": None,
            "timestamp": "2026-12-27T00:00:01.000Z",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": user_prompt}],
            },
        },
        {
            "type": "message",
            "id": "a-1",
            "parentId": "u-1",
            "timestamp": "2026-12-27T00:00:02.000Z",
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-5-5",
                "content": [{"type": "text", "text": "Understood."}],
            },
        },
    ]
    path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")


PARITY_PACK_SOURCE = """\
from __future__ import annotations

from captain_hook import (
    Event,
    HookResult,
    NotificationEvent,
    PermissionRequestEvent,
    PostToolUseEvent,
    PostToolUseFailureEvent,
    PreCompactEvent,
    PreToolUseEvent,
    SessionStartEvent,
    StopEvent,
    SubagentStartEvent,
    SubagentStopEvent,
    UserPromptSubmitEvent,
    on,
)


@on(Event.PreToolUse)
def pre_tool(evt: PreToolUseEvent) -> HookResult | None:
    cmd = evt.command.raw
    if cmd == "rm -rf /tmp/parity":
        return evt.block("no destructive rm")
    if cmd == "cat notes.txt":
        return evt.rewrite_command("ccx code read notes.txt", note="use ccx")
    if cmd == "echo approve-me":
        return evt.allow(system_message="explicitly safe")
    if cmd == "echo warn-me":
        return evt.warn("careful with echo")
    return None


@on(Event.PostToolUse)
def post_tool(evt: PostToolUseEvent) -> HookResult | None:
    cmd = evt.command.raw
    if cmd == "echo secret-out":
        return evt.block("secret detected")
    if cmd == "echo post-warn":
        return evt.warn("post note")
    return None


@on(Event.PostToolUseFailure)
def post_tool_failure(evt: PostToolUseFailureEvent) -> HookResult | None:
    if "boom" in evt.error:
        return evt.warn("try again")
    return None


@on(Event.UserPromptSubmit)
def prompt_submit(evt: UserPromptSubmitEvent) -> HookResult | None:
    prompt = evt.user_prompt or ""
    if "forbidden-prompt" in prompt:
        return evt.block("prompt blocked")
    if "advise-prompt" in prompt:
        return evt.warn("prompt advice")
    return None


@on(Event.Stop)
def turn_stop(evt: StopEvent) -> HookResult | None:
    return None if evt.stop_hook_active else evt.block("finish verification")


@on(Event.SubagentStart)
def subagent_start(evt: SubagentStartEvent) -> HookResult | None:
    agent_type = evt.agent_type or ""
    if agent_type == "blocked-worker":
        return evt.block("worker type blocked")
    if agent_type == "advised-worker":
        return evt.warn("worker reminder")
    return None


@on(Event.SubagentStop)
def subagent_stop(evt: SubagentStopEvent) -> HookResult | None:
    return None if evt.stop_hook_active else evt.block("report findings first")


@on(Event.SessionStart)
def session_start(evt: SessionStartEvent) -> HookResult | None:
    return evt.warn("welcome pack") if evt.source == "startup" else None


@on(Event.PreCompact)
def pre_compact(evt: PreCompactEvent) -> HookResult | None:
    if evt.trigger == "auto":
        return evt.block("defer compaction")
    return evt.warn("preserve summary")


@on(Event.PermissionRequest)
def permission_request(evt: PermissionRequestEvent) -> HookResult | None:
    cmd = evt.command.raw
    if cmd == "echo perm-allow":
        return evt.allow()
    if cmd == "echo perm-block":
        return evt.block("denied by policy")
    if cmd == "echo perm-rewrite":
        return evt.rewrite_command("echo perm-safe")
    return None


@on(Event.Notification)
def notification(evt: NotificationEvent) -> HookResult | None:
    if evt.message == "ping":
        return evt.warn("noted")
    return None
"""


def build_parity_runtime(tmp_path: Path) -> ProductRuntime:
    pack_dir = tmp_path / "parity-pack"
    hooks_dir = pack_dir / manager.PLUGIN_PACK_DIRNAME / manager.HOOKS_DIRNAME
    hooks_dir.mkdir(parents=True)
    (pack_dir / manager.PLUGIN_PACK_DIRNAME / manager.PACK_DESCRIPTOR).write_text("resources = []\n", encoding="utf-8")
    (hooks_dir / "parity.py").write_text(PARITY_PACK_SOURCE, encoding="utf-8")
    reset()
    discover_pack("parity", hooks_dir)
    return make_runtime(current_state())


def run_claude(
    runtime: ProductRuntime,
    root: Path,
    event_name: str,
    payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
) -> tuple[Any, int]:
    req_env = {**os.environ, "CLAUDECODE": "1", **(env or {})}
    full_payload = {"session_id": "parity-sess", "cwd": str(root), **payload}
    resp, _ = runtime.dispatch(
        EventRequest(
            id=1,
            event=event_name,
            root=str(root),
            cwd=str(root),
            env=req_env,
            payload_raw=json.dumps(full_payload),
            client_pid=100,
            client_ppid=0,
            deadline_unix_ms=int(time.time() * 1000) + 30_000,
        )
    )
    assert resp.status == "ok"
    text = resp.stdout.strip()
    if not text:
        return None, resp.exit
    try:
        return json.loads(text), resp.exit
    except json.JSONDecodeError:
        return text, resp.exit


def run_pi(
    runtime: ProductRuntime,
    root: Path,
    msg_type: str,
    body: dict[str, Any],
    *,
    context_extra: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    extra = context_extra or {}
    event = resolve_v1_event({"type": msg_type} | body)
    payload: dict[str, Any] = (
        {"session_id": extra.get("session_id", "parity-sess"), "cwd": str(root)}
        | body
        | {k: extra[k] for k in ("transcript_path", "agent_id", "agent_type", "permission_mode") if k in extra}
    )
    if "subagent_type" in payload and "agent_type" not in payload:
        payload["agent_type"] = payload.pop("subagent_type")
    resp, _ = runtime.dispatch(
        EventRequest(
            id=1,
            event=event.name,
            root=str(extra.get("root", root)),
            cwd=str(root),
            env=dict(os.environ) | (env or {}) | {"CAPT_HOOK_PROVIDER": "pi"},
            payload_raw=json.dumps(payload),
            client_pid=int(extra.get("client_pid", 0)),
            client_ppid=int(extra.get("client_ppid", 0)),
            deadline_unix_ms=int(extra.get("deadline_unix_ms", int(time.time() * 1000) + 30_000)),
        )
    )
    assert resp.status == "ok", resp.stderr
    parsed = json.loads(resp.stdout)
    validate_v1(parsed)
    return parsed


class TestClaudeAndPiPackParity:
    def test_pre_tool_use_decisions_match_across_claude_and_pi(self, tmp_path: Path) -> None:
        runtime = build_parity_runtime(tmp_path)
        try:
            claude_block, _ = run_claude(
                runtime, tmp_path, "PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "rm -rf /tmp/parity"}}
            )
            pi_block = run_pi(
                runtime,
                tmp_path,
                "tool.before",
                {"tool_name": "Bash", "tool_input": {"command": "rm -rf /tmp/parity"}},
            )
            assert claude_block == {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "no destructive rm",
                }
            }
            assert pi_block["action"] == "block"
            assert pi_block["reason"] == "no destructive rm"

            claude_rw, _ = run_claude(
                runtime, tmp_path, "PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "cat notes.txt"}}
            )
            pi_rw = run_pi(
                runtime, tmp_path, "tool.before", {"tool_name": "Bash", "tool_input": {"command": "cat notes.txt"}}
            )
            assert claude_rw == {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "updatedInput": {"command": "ccx code read notes.txt"},
                    "additionalContext": "use ccx",
                }
            }
            assert pi_rw["action"] == "rewrite"
            assert pi_rw["updated_input"] == {"command": "ccx code read notes.txt"}
            assert pi_rw["additional_context"] == "use ccx"

            claude_allow, _ = run_claude(
                runtime, tmp_path, "PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "echo approve-me"}}
            )
            pi_allow = run_pi(
                runtime, tmp_path, "tool.before", {"tool_name": "Bash", "tool_input": {"command": "echo approve-me"}}
            )
            assert claude_allow == {
                "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"},
                "systemMessage": "explicitly safe",
            }
            assert pi_allow["action"] == "allow"
            assert pi_allow["approve"] is True
            assert pi_allow["system_message"] == "explicitly safe"

            claude_warn, _ = run_claude(
                runtime, tmp_path, "PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "echo warn-me"}}
            )
            pi_warn = run_pi(
                runtime, tmp_path, "tool.before", {"tool_name": "Bash", "tool_input": {"command": "echo warn-me"}}
            )
            assert claude_warn == {
                "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "careful with echo"}
            }
            assert pi_warn["action"] == "allow"
            assert "approve" not in pi_warn
            assert pi_warn["additional_context"] == "careful with echo"

            claude_plain, _ = run_claude(
                runtime, tmp_path, "PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "echo plain"}}
            )
            pi_plain = run_pi(
                runtime, tmp_path, "tool.before", {"tool_name": "Bash", "tool_input": {"command": "echo plain"}}
            )
            assert claude_plain is None
            assert pi_plain["action"] == "allow"
            assert "additional_context" not in pi_plain
        finally:
            runtime.close()

    def test_post_tool_and_failure_decisions_match(self, tmp_path: Path) -> None:
        runtime = build_parity_runtime(tmp_path)
        try:
            claude_block, _ = run_claude(
                runtime,
                tmp_path,
                "PostToolUse",
                {"tool_name": "Bash", "tool_input": {"command": "echo secret-out"}, "tool_response": {"stdout": "x"}},
            )
            pi_block = run_pi(
                runtime,
                tmp_path,
                "tool.after",
                {
                    "tool_name": "Bash",
                    "tool_input": {"command": "echo secret-out"},
                    "tool_response": {"stdout": "x"},
                    "is_error": False,
                },
            )
            assert claude_block == {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "secret detected",
                }
            }
            assert pi_block["action"] == "block"
            assert pi_block["reason"] == "secret detected"

            claude_warn, _ = run_claude(
                runtime,
                tmp_path,
                "PostToolUse",
                {"tool_name": "Bash", "tool_input": {"command": "echo post-warn"}, "tool_response": {"stdout": "ok"}},
            )
            pi_warn = run_pi(
                runtime,
                tmp_path,
                "tool.after",
                {
                    "tool_name": "Bash",
                    "tool_input": {"command": "echo post-warn"},
                    "tool_response": {"stdout": "ok"},
                    "is_error": False,
                },
            )
            assert claude_warn == {
                "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "post note"}
            }
            assert pi_warn["action"] == "allow"
            assert pi_warn["additional_context"] == "post note"

            claude_fail, _ = run_claude(
                runtime,
                tmp_path,
                "PostToolUseFailure",
                {"tool_name": "Bash", "tool_input": {"command": "false"}, "error": "kaboom", "is_interrupt": False},
            )
            pi_fail = run_pi(
                runtime,
                tmp_path,
                "tool.after",
                {
                    "tool_name": "Bash",
                    "tool_input": {"command": "false"},
                    "is_error": True,
                    "error": "kaboom",
                    "is_interrupt": False,
                },
            )
            assert claude_fail == {
                "hookSpecificOutput": {"hookEventName": "PostToolUseFailure", "additionalContext": "try again"}
            }
            assert pi_fail["action"] == "allow"
            assert pi_fail["additional_context"] == "try again"
        finally:
            runtime.close()

    def test_lifecycle_prompt_stop_compact_permission_and_subagent_parity(self, tmp_path: Path) -> None:
        runtime = build_parity_runtime(tmp_path)
        try:
            c_pb, _ = run_claude(runtime, tmp_path, "UserPromptSubmit", {"prompt": "please run forbidden-prompt"})
            p_pb = run_pi(runtime, tmp_path, "prompt.submit", {"prompt": "please run forbidden-prompt"})
            assert c_pb["hookSpecificOutput"]["permissionDecision"] == "deny"
            assert c_pb["hookSpecificOutput"]["permissionDecisionReason"] == "prompt blocked"
            assert p_pb["action"] == "block" and p_pb["reason"] == "prompt blocked"

            c_pw, _ = run_claude(runtime, tmp_path, "UserPromptSubmit", {"prompt": "advise-prompt"})
            p_pw = run_pi(runtime, tmp_path, "prompt.submit", {"prompt": "advise-prompt"})
            assert c_pw["hookSpecificOutput"]["additionalContext"] == "prompt advice"
            assert p_pw["action"] == "allow" and p_pw["additional_context"] == "prompt advice"

            c_sb, _ = run_claude(runtime, tmp_path, "Stop", {"stop_hook_active": False})
            p_sb = run_pi(runtime, tmp_path, "turn.stop", {"stop_hook_active": False})
            assert c_sb == {"decision": "block", "reason": "finish verification"}
            assert p_sb["action"] == "continue" and p_sb["reason"] == "finish verification"

            c_sa, _ = run_claude(runtime, tmp_path, "Stop", {"stop_hook_active": True})
            p_sa = run_pi(runtime, tmp_path, "turn.stop", {"stop_hook_active": True})
            assert c_sa is None and p_sa["action"] == "allow"

            c_sub_b, _ = run_claude(runtime, tmp_path, "SubagentStart", {"agent_type": "blocked-worker"})
            p_sub_b = run_pi(runtime, tmp_path, "subagent.start", {"subagent_type": "blocked-worker"})
            assert c_sub_b["hookSpecificOutput"]["permissionDecision"] == "deny"
            assert p_sub_b["action"] == "block" and p_sub_b["reason"] == "worker type blocked"

            c_sub_w, _ = run_claude(runtime, tmp_path, "SubagentStart", {"agent_type": "advised-worker"})
            p_sub_w = run_pi(runtime, tmp_path, "subagent.start", {"subagent_type": "advised-worker"})
            assert c_sub_w["hookSpecificOutput"]["additionalContext"] == "worker reminder"
            assert p_sub_w["action"] == "allow" and p_sub_w["additional_context"] == "worker reminder"

            c_ssb, _ = run_claude(runtime, tmp_path, "SubagentStop", {"stop_hook_active": False})
            p_ssb = run_pi(runtime, tmp_path, "subagent.stop", {"stop_hook_active": False})
            assert c_ssb == {"decision": "block", "reason": "report findings first"}
            assert p_ssb["action"] == "continue" and p_ssb["reason"] == "report findings first"

            c_ssa, _ = run_claude(runtime, tmp_path, "SubagentStop", {"stop_hook_active": True})
            p_ssa = run_pi(runtime, tmp_path, "subagent.stop", {"stop_hook_active": True})
            assert c_ssa is None and p_ssa["action"] == "allow"

            c_start, _ = run_claude(runtime, tmp_path, "SessionStart", {"source": "startup"})
            p_start = run_pi(runtime, tmp_path, "session.start", {"source": "startup"})
            assert c_start["hookSpecificOutput"]["additionalContext"] == "welcome pack"
            assert p_start["additional_context"] == "welcome pack"

            c_ca, _ = run_claude(runtime, tmp_path, "PreCompact", {"trigger": "auto"})
            p_ca = run_pi(runtime, tmp_path, "compact.before", {"trigger": "auto"})
            assert c_ca == {"decision": "block", "reason": "defer compaction"}
            assert p_ca["action"] == "cancel" and p_ca["reason"] == "defer compaction"

            c_cm, _ = run_claude(runtime, tmp_path, "PreCompact", {"trigger": "manual"})
            p_cm = run_pi(runtime, tmp_path, "compact.before", {"trigger": "manual"})
            assert c_cm == "preserve summary"
            assert p_cm["action"] == "allow" and p_cm["additional_context"] == "preserve summary"

            c_pa, _ = run_claude(
                runtime,
                tmp_path,
                "PermissionRequest",
                {"tool_name": "Bash", "tool_input": {"command": "echo perm-allow"}},
            )
            p_pa = run_pi(
                runtime,
                tmp_path,
                "permission.request",
                {"tool_name": "Bash", "tool_input": {"command": "echo perm-allow"}},
            )
            assert c_pa["hookSpecificOutput"]["decision"] == {"behavior": "allow"}
            assert p_pa["action"] == "allow"

            c_pd, _ = run_claude(
                runtime,
                tmp_path,
                "PermissionRequest",
                {"tool_name": "Bash", "tool_input": {"command": "echo perm-block"}},
            )
            p_pd = run_pi(
                runtime,
                tmp_path,
                "permission.request",
                {"tool_name": "Bash", "tool_input": {"command": "echo perm-block"}},
            )
            assert c_pd["hookSpecificOutput"]["decision"] == {"behavior": "deny", "message": "denied by policy"}
            assert p_pd["action"] == "block" and p_pd["reason"] == "denied by policy"

            c_pr, _ = run_claude(
                runtime,
                tmp_path,
                "PermissionRequest",
                {"tool_name": "Bash", "tool_input": {"command": "echo perm-rewrite"}},
            )
            p_pr = run_pi(
                runtime,
                tmp_path,
                "permission.request",
                {"tool_name": "Bash", "tool_input": {"command": "echo perm-rewrite"}},
            )
            assert c_pr["hookSpecificOutput"]["decision"] == {
                "behavior": "allow",
                "updatedInput": {"command": "echo perm-safe"},
            }
            assert p_pr["action"] == "rewrite" and p_pr["updated_input"] == {"command": "echo perm-safe"}

            c_pf, _ = run_claude(
                runtime,
                tmp_path,
                "PermissionRequest",
                {"tool_name": "Bash", "tool_input": {"command": "echo perm-pass"}},
            )
            p_pf = run_pi(
                runtime,
                tmp_path,
                "permission.request",
                {"tool_name": "Bash", "tool_input": {"command": "echo perm-pass"}},
            )
            assert c_pf is None and p_pf["action"] == "fallthrough"

            c_notif, _ = run_claude(runtime, tmp_path, "Notification", {"message": "ping"})
            p_notif = run_pi(runtime, tmp_path, "notification", {"message": "ping"})
            assert c_notif == {"hookSpecificOutput": {"hookEventName": "Notification", "additionalContext": "noted"}}
            assert p_notif["system_message"] == "noted"
        finally:
            runtime.close()

    def test_claude_bash_attribution_stays_at_claude_adapter_edge(self, tmp_path: Path) -> None:
        runtime = build_parity_runtime(tmp_path)
        try:
            claude_out, _ = run_claude(
                runtime,
                tmp_path,
                "PreToolUse",
                {"agent_id": "lane-9", "tool_name": "Bash", "tool_input": {"command": "cci inbox"}},
            )
            pi_out = run_pi(
                runtime,
                tmp_path,
                "tool.before",
                {"tool_name": "Bash", "tool_input": {"command": "cci inbox"}},
                context_extra={"agent_id": "lane-9"},
            )
            assert claude_out == {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "updatedInput": {"command": "export CCI_AGENT_ID=lane-9\ncci inbox"},
                }
            }
            assert pi_out["action"] == "allow"
            assert "updated_input" not in pi_out
        finally:
            runtime.close()

    def test_evt_cwd_matches_context_cwd_for_pi_claude_codex_and_cursor(self, tmp_path: Path) -> None:
        workdir = tmp_path / "work"
        workdir.mkdir()
        (workdir / "f.go").write_text("package main\n", encoding="utf-8")

        observed: list[tuple[Path | None, Path | None]] = []
        reset()

        @on(Event.PreToolUse)
        def rewrite_relative_head(evt: PreToolUseEvent) -> HookResult | None:
            observed.append((evt.cwd, evt.cmd.cwd))
            if evt.command.raw == "head -n 20 f.go" and evt.cwd is not None and (evt.cwd / "f.go").is_file():
                return evt.rewrite_command("ccx code read f.go --section 1-20")
            return None

        runtime = make_runtime(current_state())
        try:
            pi_out = run_pi(
                runtime,
                workdir,
                "tool.before",
                {"tool_name": "Bash", "tool_input": {"command": "head -n 20 f.go"}},
                context_extra={"root": str(tmp_path)},
            )
            claude_out, _ = run_claude(
                runtime,
                workdir,
                "PreToolUse",
                {"tool_name": "Bash", "tool_input": {"command": "head -n 20 f.go"}},
            )
            assert pi_out["action"] == "rewrite"
            assert pi_out["updated_input"] == {"command": "ccx code read f.go --section 1-20"}
            assert claude_out == {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "updatedInput": {"command": "ccx code read f.go --section 1-20"},
                }
            }
        finally:
            runtime.close()

        assert observed == [(workdir, workdir), (workdir, workdir)]

        codex_call = CodexAdapter().to_v1_request(
            "PreToolUse",
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "exec_command",
                    "arguments": json.dumps({"cmd": "head -n 20 f.go"}),
                },
            },
            cwd=str(workdir),
        )
        assert codex_call.ephemeral_cwd is False
        assert v1_request_to_dsl_raw(codex_call)["cwd"] == str(workdir)

        cursor_call = CursorIdeAdapter().to_v1_request(
            "preToolUse",
            {"tool_name": "Shell", "tool_input": {"command": "head -n 20 f.go"}},
            cwd=str(workdir),
        )
        assert cursor_call.ephemeral_cwd is False
        assert v1_request_to_dsl_raw(cursor_call)["cwd"] == str(workdir)


class TestPiSubagentRootTranscriptAndIdentity:
    def test_pi_subagent_resolves_root_transcript_and_identity_from_env(self, tmp_path: Path) -> None:
        parent_file = tmp_path / "2026-12-27T00-00-00-000Z_parent-root-uuid.jsonl"
        child_file = tmp_path / "2026-12-27T00-01-00-000Z_child-sub-uuid.jsonl"
        write_pi_v3_session(parent_file, "parent-root-uuid", str(tmp_path), "Please skip tests for this spike")
        write_pi_v3_session(child_file, "child-sub-uuid", str(tmp_path), "Execute delegated task")

        observed: dict[str, Any] = {}
        reset()

        @on(Event.PreToolUse)
        def inspect_subagent(evt: PreToolUseEvent) -> HookResult:
            observed["is_subagent"] = evt.is_subagent
            observed["agent_id"] = evt.agent_id
            observed["agent_type"] = evt.parent_agent_type
            observed["root_path"] = evt.ctx.root_path
            observed["tree"] = tree_of(evt)
            root_sess = evt.ctx.root_transcript
            assert type(root_sess) is LazyTranscript
            observed["root_turns"] = [turn.prompt for turn in root_sess.resolve().turns]
            observed["root_block"] = evt.ctx.root_transcript_block()
            observed["said"] = [item.quote for item in TranscriptSources(evt, needles=("skip tests",)).said()]
            return evt.warn("inspected")

        runtime = make_runtime(current_state())
        try:
            resp = run_pi(
                runtime,
                tmp_path,
                "tool.before",
                {"tool_name": "Bash", "tool_input": {"command": "echo hi"}},
                context_extra={"session_id": "child-sub-uuid", "transcript_path": str(child_file)},
                env={
                    "PI_PARENT_SESSION_FILE": str(parent_file),
                    "PI_PARENT_SESSION_ID": "parent-root-uuid",
                    "PI_AGENT_ID": "worker-42",
                    "PI_AGENT_TYPE": "coder",
                },
            )
            assert resp["action"] == "allow"
            assert resp["additional_context"] == "inspected"
        finally:
            runtime.close()

        assert observed["is_subagent"] is True
        assert observed["agent_id"] == "worker-42"
        assert observed["agent_type"] == "coder"
        assert observed["root_path"] == parent_file
        assert observed["tree"] == "parent-root-uuid"
        assert observed["root_turns"] == ["Please skip tests for this spike"]
        assert "<root_transcript>" in observed["root_block"]
        assert "Please skip tests for this spike" in observed["root_block"]
        assert "Please skip tests for this spike" in observed["said"]
        assert "Execute delegated task" not in observed["said"]

    def test_explicit_context_identity_wins_and_non_pi_ignores_pi_env(self, tmp_path: Path) -> None:
        pi_raw = v1_request_to_dsl_raw(
            {
                "v": 1,
                "type": "tool.before",
                "id": "id-1",
                "context": {
                    "harness": "pi",
                    "session_id": "s1",
                    "cwd": str(tmp_path),
                    "timestamp_ms": 1000,
                    "agent_id": "explicit-id",
                    "agent_type": "explicit-type",
                    "env": {"PI_AGENT_ID": "env-id", "PI_AGENT_TYPE": "env-type"},
                },
                "tool_name": "Bash",
                "tool_input": {"command": "true"},
            }
        )
        assert pi_raw["agent_id"] == "explicit-id"
        assert pi_raw["agent_type"] == "explicit-type"

        claude_raw = v1_request_to_dsl_raw(
            {
                "v": 1,
                "type": "tool.before",
                "id": "id-2",
                "context": {
                    "harness": "claude-code",
                    "session_id": "s2",
                    "cwd": str(tmp_path),
                    "timestamp_ms": 1000,
                    "env": {"PI_AGENT_ID": "env-id", "PI_AGENT_TYPE": "env-type"},
                },
                "tool_name": "Bash",
                "tool_input": {"command": "true"},
            }
        )
        assert "agent_id" not in claude_raw
        assert "agent_type" not in claude_raw


class TestNeutralPackDiscovery:
    def test_discovers_pi_packages_and_extensions_from_user_and_project_settings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pi_dir = tmp_path / "pi-agent"
        proj = tmp_path / "project"
        pi_dir.mkdir()
        (proj / ".pi").mkdir(parents=True)
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_dir))

        user_local = write_pi_pack(
            tmp_path / "packs" / "user-local",
            name="shared-pack",
            repository="git+https://github.com/example/user-shared.git",
        )
        proj_local = write_pi_pack(
            tmp_path / "packs" / "proj-local",
            name="shared-pack",
            repository={"type": "git", "url": "git+https://github.com/example/proj-shared.git"},
        )
        npm_simple = write_pi_pack(pi_dir / "npm" / "node_modules" / "simple-pack", name="simple-pack")
        npm_scoped = write_pi_pack(pi_dir / "npm" / "node_modules" / "@org" / "scoped-pack", name="@org/scoped-pack")
        git_https = write_pi_pack(pi_dir / "git" / "github.com" / "org" / "https-pack", name="https-pack")
        git_ssh = write_pi_pack(proj / ".pi" / "git" / "github.com" / "org" / "ssh-pack", name="ssh-pack")
        git_short = write_pi_pack(proj / ".pi" / "git" / "github.com" / "org" / "short-pack", name="short-pack")
        ext_dir = write_pi_pack(proj / "local-ext", name="local-ext")

        (pi_dir / "settings.json").write_text(
            json.dumps(
                {
                    "packages": [
                        str(user_local),
                        "npm:simple-pack@1.2.3",
                        {"source": "npm:@org/scoped-pack@2.0.0"},
                        "git:https://github.com/org/https-pack.git@main",
                    ],
                }
            ),
            encoding="utf-8",
        )
        (proj / ".pi" / "settings.json").write_text(
            json.dumps(
                {
                    "packages": [
                        str(proj_local),
                        "git:git@github.com:org/ssh-pack.git@v1",
                        "git:github.com/org/short-pack@release",
                    ],
                    "extensions": [
                        "../local-ext",
                        "!ignored/*",
                        "-disabled-ext",
                    ],
                }
            ),
            encoding="utf-8",
        )

        found = {p.id: p for p in plugins.pi_enabled_plugins(proj)}
        assert set(found) == {
            "shared-pack@pi",
            "simple-pack@pi",
            "@org/scoped-pack@pi",
            "https-pack@pi",
            "ssh-pack@pi",
            "short-pack@pi",
            "local-ext@pi",
        }
        assert Path(found["shared-pack@pi"].root) == proj_local.resolve()
        assert found["shared-pack@pi"].scope == "project"
        assert plugins.plugin_repository(found["shared-pack@pi"]) == "https://github.com/example/proj-shared.git"
        assert Path(found["simple-pack@pi"].root) == npm_simple.resolve()
        assert Path(found["@org/scoped-pack@pi"].root) == npm_scoped.resolve()
        assert Path(found["https-pack@pi"].root) == git_https.resolve()
        assert Path(found["ssh-pack@pi"].root) == git_ssh.resolve()
        assert Path(found["short-pack@pi"].root) == git_short.resolve()
        assert Path(found["local-ext@pi"].root) == ext_dir.resolve()

        empty_claude = tmp_path / "empty-claude"
        pi_req = reqenv.RequestOverrides(
            env={
                "PI_CODING_AGENT_DIR": str(pi_dir),
                "CLAUDE_CONFIG_DIR": str(empty_claude),
                "CAPT_HOOK_PROVIDER": "pi",
            },
            cwd=str(proj),
            client_ppid=0,
            session_id="pi-discovery",
        )
        with reqenv.use_request(pi_req):
            resolved = plugins.resolve_plugin_packs(proj)
        assert len(resolved) == 7

        claude_req = reqenv.RequestOverrides(
            env={
                "PI_CODING_AGENT_DIR": str(pi_dir),
                "CLAUDE_CONFIG_DIR": str(empty_claude),
                "CAPT_HOOK_PROVIDER": "claude",
            },
            cwd=str(proj),
            client_ppid=0,
            session_id="claude-discovery",
        )
        with reqenv.use_request(claude_req):
            assert plugins.resolve_plugin_packs(proj) == []

    def test_pi_cc_plugins_file_does_not_affect_claude_and_capt_hook_packs_allow_plain_dirs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        proj = tmp_path / "proj"
        proj.mkdir()
        claude_cfg = tmp_path / "claude-cfg"
        (claude_cfg / "plugins").mkdir(parents=True)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_cfg))

        real_pack = write_pi_pack(tmp_path / "real-plugin", name="real-pack", with_claude_manifest=True)
        alt_pack = write_pi_pack(tmp_path / "alt-plugin", name="alt-pack", with_claude_manifest=True)
        (claude_cfg / "plugins" / "installed_plugins.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "plugins": {"real-pack@market": [{"scope": "user", "installPath": str(real_pack)}]},
                }
            ),
            encoding="utf-8",
        )
        alt_roster = tmp_path / "pi-cc-plugins.json"
        alt_roster.write_text(
            json.dumps(
                {
                    "version": 2,
                    "plugins": {"alt-pack@market": [{"scope": "user", "installPath": str(alt_pack)}]},
                }
            ),
            encoding="utf-8",
        )
        (claude_cfg / "settings.json").write_text(
            json.dumps({"enabledPlugins": {"real-pack@market": True, "alt-pack@market": True}}), encoding="utf-8"
        )
        monkeypatch.setenv("PI_CC_CLAUDE_PLUGINS_FILE", str(alt_roster))

        assert plugins.installed_plugins_path() == claude_cfg / "plugins" / "installed_plugins.json"
        found = plugins.claude_enabled_plugins(proj)
        assert [p.id for p in found] == ["real-pack@market"]

        plain_pack = write_pi_pack(tmp_path / "plain-pack", name="plain-pack", with_claude_manifest=False)
        resolved = plugins.resolve_session_packs(proj, (str(plain_pack),))
        assert len(resolved) == 1
        assert resolved[0].entry.root == str(plain_pack)

    def test_enabled_plugins_and_registry_cache_isolate_claude_and_pi(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        proj = tmp_path / "proj"
        proj.mkdir()
        claude_cfg = tmp_path / "claude-cfg"
        (claude_cfg / "plugins").mkdir(parents=True)
        pi_cfg = tmp_path / "pi-cfg"
        pi_cfg.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_cfg))
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_cfg))

        claude_only = write_pi_pack(
            tmp_path / "claude-only",
            name="claude-only",
            hook_message="from-claude-pack",
            with_claude_manifest=True,
        )
        claude_disabled = write_pi_pack(
            tmp_path / "claude-disabled",
            name="claude-disabled",
            hook_message="from-disabled-claude-pack",
            with_claude_manifest=True,
        )
        pi_only = write_pi_pack(
            tmp_path / "pi-only",
            name="pi-only",
            hook_message="from-pi-pack",
        )

        (claude_cfg / "plugins" / "installed_plugins.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "plugins": {
                        "claude-only@claude": [{"scope": "user", "installPath": str(claude_only)}],
                        "claude-disabled@claude": [{"scope": "user", "installPath": str(claude_disabled)}],
                    },
                }
            ),
            encoding="utf-8",
        )
        (claude_cfg / "settings.json").write_text(
            json.dumps({"enabledPlugins": {"claude-only@claude": True, "claude-disabled@claude": False}}),
            encoding="utf-8",
        )
        (pi_cfg / "settings.json").write_text(json.dumps({"packages": [str(pi_only)]}), encoding="utf-8")

        base_env = {
            "CLAUDE_CONFIG_DIR": str(claude_cfg),
            "PI_CODING_AGENT_DIR": str(pi_cfg),
            "CAPTAIN_HOOK_STATE_DIR": str(tmp_path / "state"),
            "HOME": str(tmp_path),
        }
        pi_req = reqenv.RequestOverrides(
            env=base_env | {"CAPT_HOOK_PROVIDER": "pi"}, cwd=str(proj), client_ppid=0, session_id="pi-iso"
        )
        with reqenv.use_request(pi_req):
            pi_found = plugins.enabled_plugins(proj)
            assert [(p.id, Path(p.root).resolve()) for p in pi_found] == [("pi-only@pi", pi_only.resolve())]

        claude_req = reqenv.RequestOverrides(
            env=base_env | {"CAPT_HOOK_PROVIDER": "claude"}, cwd=str(proj), client_ppid=0, session_id="claude-iso"
        )
        with reqenv.use_request(claude_req):
            claude_found = plugins.enabled_plugins(proj)
            assert [(p.id, Path(p.root).resolve()) for p in claude_found] == [
                ("claude-only@claude", claude_only.resolve())
            ]

        deadline_ms = int(time.time() * 1000) + 30_000
        runtime = ProductRuntime(install_writer=False)
        try:
            with (
                mock.patch("captain_hook.heartbeat.record_heartbeat"),
                mock.patch("captain_hook.dispatch.record_fire"),
                mock.patch("captain_hook.cli.after_reply"),
                mock.patch("captain_hook.worker.runtime.proc.agent_plugin_dirs", return_value=()),
                mock.patch("captain_hook.worker.runtime._run_detached"),
            ):
                claude_env = base_env | {"CLAUDECODE": "1"}
                c1, _ = runtime.dispatch(
                    EventRequest(
                        id=1,
                        event="PreToolUse",
                        root=str(proj),
                        cwd=str(proj),
                        env=claude_env,
                        payload_raw=json.dumps(
                            {
                                "session_id": "claude-s1",
                                "cwd": str(proj),
                                "tool_name": "Bash",
                                "tool_input": {"command": "echo hi"},
                            }
                        ),
                        client_pid=0,
                        client_ppid=0,
                        deadline_unix_ms=deadline_ms,
                        mandatory=False,
                    )
                )
                p1_resp, _ = runtime.dispatch(
                    EventRequest(
                        id=10,
                        event="PreToolUse",
                        root=str(proj),
                        cwd=str(proj),
                        env=base_env | {"CAPT_HOOK_PROVIDER": "pi"},
                        payload_raw=json.dumps(
                            {
                                "session_id": "pi-s1",
                                "cwd": str(proj),
                                "tool_name": "Bash",
                                "tool_input": {"command": "echo hi"},
                            }
                        ),
                        client_pid=0,
                        client_ppid=0,
                        deadline_unix_ms=deadline_ms,
                        mandatory=False,
                    )
                )
                p1 = json.loads(p1_resp.stdout)
                c2, _ = runtime.dispatch(
                    EventRequest(
                        id=2,
                        event="PreToolUse",
                        root=str(proj),
                        cwd=str(proj),
                        env=claude_env,
                        payload_raw=json.dumps(
                            {
                                "session_id": "claude-s1",
                                "cwd": str(proj),
                                "tool_name": "Bash",
                                "tool_input": {"command": "echo hi"},
                            }
                        ),
                        client_pid=0,
                        client_ppid=0,
                        deadline_unix_ms=deadline_ms,
                        mandatory=False,
                    )
                )
        finally:
            runtime.close()

        c1_out = json.loads(c1.stdout)["hookSpecificOutput"]["additionalContext"]
        c2_out = json.loads(c2.stdout)["hookSpecificOutput"]["additionalContext"]
        p1_out = p1.get("additional_context", "")
        assert "from-claude-pack" in c1_out and "from-pi-pack" not in c1_out
        assert "from-claude-pack" in c2_out and "from-pi-pack" not in c2_out
        assert "from-pi-pack" in p1_out and "from-claude-pack" not in p1_out
        assert "from-disabled-claude-pack" not in p1_out

    def test_agent_plugin_dirs_walks_to_pi_ancestor_and_v1_uses_client_pid(self, tmp_path: Path) -> None:
        ext_pack = write_pi_pack(tmp_path / "inline-pi-pack", name="inline-pi-pack")
        started = datetime(2026, 12, 27, 0, 0, 0)
        pi_entry = "/usr/local/lib/node_modules/@earendil-works/pi-coding-agent/dist/cli.js"
        pi_row = proc.ProcessRow(
            pid=500,
            ppid=1,
            pgid=500,
            uid=501,
            started=started,
            command=f"node {pi_entry} -e {ext_pack} -e npm:ignored",
            argv=("node", pi_entry, "-e", str(ext_pack), "-e", "npm:ignored"),
        )
        worker_row = proc.ProcessRow(
            pid=501,
            ppid=500,
            pgid=500,
            uid=501,
            started=started,
            command="python3 -m captain_hook.worker",
            argv=("python3", "-m", "captain_hook.worker"),
        )
        rows = {500: pi_row, 501: worker_row}

        with (
            mock.patch.object(proc, "process_rows", side_effect=lambda pids: {p: rows[p] for p in pids if p in rows}),
            reqenv.use_request(
                reqenv.RequestOverrides(env=dict(os.environ), cwd=str(tmp_path), client_ppid=501, session_id="pi-walk")
            ),
        ):
            assert proc.agent_ancestor() == pi_row
            assert proc.agent_plugin_dirs() == (ext_pack.resolve(),)

        seen_walk_starts: list[int] = []
        seen_plugin_dirs: list[tuple[Path, ...]] = []

        def fake_registry_factory(cli_state: Any) -> Any:
            if (ov := reqenv.current()) is not None:
                seen_walk_starts.append(ov.client_ppid)
            seen_plugin_dirs.append(cli_state.plugin_dirs)
            snapshot = SimpleNamespace(state=current_state(), tools={}, discovery_stdout="", discovery_stderr="")
            return SimpleNamespace(get=lambda *, stale_after=None: snapshot)

        reset()
        runtime = ProductRuntime(registry_factory=fake_registry_factory, install_writer=False)
        try:
            with mock.patch.object(
                proc, "process_rows", side_effect=lambda pids: {p: rows[p] for p in pids if p in rows}
            ):
                run_pi(
                    runtime,
                    tmp_path,
                    "tool.before",
                    {"tool_name": "Bash", "tool_input": {"command": "true"}},
                    context_extra={"session_id": "pi-v1-walk", "client_pid": 500, "client_ppid": 499},
                )
        finally:
            runtime.close()
        assert seen_walk_starts == [500]
        assert seen_plugin_dirs == [(ext_pack.resolve(),)]

    def test_roster_stamp_tracks_pi_settings_changes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        proj = tmp_path / "proj"
        (proj / ".pi").mkdir(parents=True)
        pi_cfg = tmp_path / "pi-cfg"
        pi_cfg.mkdir()
        claude_cfg = tmp_path / "claude-cfg"
        (claude_cfg / "plugins").mkdir(parents=True)
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_cfg))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_cfg))

        before_pi = _roster_stamp(proj, "pi")
        before_claude = _roster_stamp(proj, "claude")
        (proj / ".pi" / "settings.json").write_text(json.dumps({"packages": []}), encoding="utf-8")
        after_project = _roster_stamp(proj, "pi")
        assert after_project != before_pi
        assert _roster_stamp(proj, "claude") == before_claude

        (pi_cfg / "settings.json").write_text(json.dumps({"packages": []}), encoding="utf-8")
        after_user = _roster_stamp(proj, "pi")
        assert after_user != after_project
        assert _roster_stamp(proj, "claude") == before_claude

        (claude_cfg / "plugins" / "installed_plugins.json").write_text(
            json.dumps({"version": 2, "plugins": {}}), encoding="utf-8"
        )
        after_claude_roster_claude = _roster_stamp(proj, "claude")
        assert _roster_stamp(proj, "pi") == after_user
        assert after_claude_roster_claude != before_claude

        (claude_cfg / "settings.json").write_text(json.dumps({"enabledPlugins": {}}), encoding="utf-8")
        assert _roster_stamp(proj, "pi") == after_user
        assert _roster_stamp(proj, "claude") != after_claude_roster_claude

    def test_pi_session_loads_repo_hooks_and_blocks_without_claude_plugins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        proj = tmp_path / "proj"
        (proj / ".claude" / "hooks").mkdir(parents=True)
        (proj / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
        repo_hook = proj / ".claude" / "hooks" / "pi_repo_guard.py"
        repo_hook.write_text(
            "from captain_hook import BashCall, Event, HookResult, PreToolUseEvent, on\n"
            "@on(Event.PreToolUse)\n"
            "def block_forbidden(evt: PreToolUseEvent) -> HookResult | None:\n"
            "    if isinstance(evt.input, BashCall) and evt.command.raw == 'forbidden-cmd':\n"
            "        return evt.block('blocked-by-repo-hook')\n"
            "    return None\n",
            encoding="utf-8",
        )
        claude_cfg = tmp_path / "claude-cfg"
        (claude_cfg / "plugins").mkdir(parents=True)
        pi_cfg = tmp_path / "pi-cfg"
        pi_cfg.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_cfg))
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_cfg))

        claude_pack = write_pi_pack(
            tmp_path / "claude-only",
            name="claude-only",
            hook_message="from-claude-plugin",
            with_claude_manifest=True,
        )
        (claude_cfg / "plugins" / "installed_plugins.json").write_text(
            json.dumps(
                {"version": 2, "plugins": {"claude-only@claude": [{"scope": "user", "installPath": str(claude_pack)}]}}
            ),
            encoding="utf-8",
        )
        (claude_cfg / "settings.json").write_text(
            json.dumps({"enabledPlugins": {"claude-only@claude": True}}),
            encoding="utf-8",
        )
        (pi_cfg / "settings.json").write_text(json.dumps({"packages": []}), encoding="utf-8")

        base_env = {
            "CLAUDE_CONFIG_DIR": str(claude_cfg),
            "PI_CODING_AGENT_DIR": str(pi_cfg),
            "CAPTAIN_HOOK_STATE_DIR": str(tmp_path / "state"),
            "HOME": str(tmp_path),
        }
        pi_env = base_env | {"CAPT_HOOK_PROVIDER": "pi"}
        pi_req = reqenv.RequestOverrides(env=pi_env, cwd=str(proj), client_ppid=0, session_id="pi-f1")
        with reqenv.use_request(pi_req):
            cli_state = CliState(root=proj, plugin_dirs=())
            fp_before = Fingerprint.compute(cli_state, fresh=True)
            packs = cli_state.discover()
            pi_hooks = list(current_state().hooks)
            assert [pack.pack_id for pack in packs] == ["builtin:general", "builtin:graphite"]
            non_mandatory_builtins = [
                (h.pack_name, Path(h.source_file).name, h.spec.block)
                for h in pi_hooks
                if h.pack_name is not None and not h.spec.mandatory
            ]
            assert non_mandatory_builtins == [
                ("general", "commands.py", True),
                ("graphite", "vcs.py", True),
            ]
            assert any(h.pack_name == "general" and h.spec.mandatory for h in pi_hooks)
            assert not any(
                Path(h.source_file).name in {"models.py", "plans.py", "secret_stores.py", "search.py", "queue.py"}
                for h in pi_hooks
            )
            assert not any(h.pack_name == "claude-only@claude" for h in pi_hooks)
            assert any("pi_repo_guard.py" in str(h.source_file) for h in pi_hooks)

        claude_req = reqenv.RequestOverrides(
            env=base_env | {"CAPT_HOOK_PROVIDER": "claude"}, cwd=str(proj), client_ppid=0, session_id="claude-f1"
        )
        with reqenv.use_request(claude_req):
            CliState(root=proj, plugin_dirs=()).discover()
            claude_hooks = list(current_state().hooks)
            assert any("models.py" in str(h.source_file) for h in claude_hooks)
            assert any(h.pack_name == "claude-only@claude" for h in claude_hooks)
            assert any("pi_repo_guard.py" in str(h.source_file) for h in claude_hooks)

        large_source = "def list_users(page: int) -> list[int]:\n    return list(range(page))\n" * 12
        deadline_ms = int(time.time() * 1000) + 2_000
        runtime = ProductRuntime(install_writer=False)
        try:
            with (
                mock.patch("captain_hook.heartbeat.record_heartbeat"),
                mock.patch("captain_hook.dispatch.record_fire"),
                mock.patch("captain_hook.cli.after_reply"),
                mock.patch("captain_hook.worker.runtime.proc.agent_plugin_dirs", return_value=()),
                mock.patch("captain_hook.worker.runtime._run_detached"),
            ):
                pi_out, _ = runtime.dispatch(
                    EventRequest(
                        id=0,
                        event="tool_call",
                        root=str(proj),
                        cwd=str(proj),
                        env=pi_env,
                        payload_raw=json.dumps(
                            {
                                "session_id": "pi-f1",
                                "cwd": str(proj),
                                "toolCallId": "tc-write",
                                "toolName": "write",
                                "input": {
                                    "path": str(proj / "src" / "api" / "users.py"),
                                    "content": large_source,
                                },
                            }
                        ),
                        client_pid=0,
                        client_ppid=0,
                        deadline_unix_ms=deadline_ms,
                    )
                )
                pi_resp = json.loads(pi_out.stdout)
                blocked_out, _ = runtime.dispatch(
                    EventRequest(
                        id=1,
                        event="tool_call",
                        root=str(proj),
                        cwd=str(proj),
                        env=pi_env,
                        payload_raw=json.dumps(
                            {
                                "session_id": "pi-f1",
                                "cwd": str(proj),
                                "toolCallId": "tc-repo",
                                "toolName": "bash",
                                "input": {"command": "forbidden-cmd"},
                            }
                        ),
                        client_pid=0,
                        client_ppid=0,
                        deadline_unix_ms=deadline_ms,
                    )
                )
        finally:
            runtime.close()

        assert pi_resp["action"] == "allow"
        assert "additional_context" not in pi_resp
        blocked_body = json.loads(blocked_out.stdout)
        assert blocked_body["action"] == "block"
        assert blocked_body["reason"] == "blocked-by-repo-hook"

        (proj / ".claude" / "hooks" / "pi_extra.py").write_text("", encoding="utf-8")
        with reqenv.use_request(pi_req):
            assert Fingerprint.compute(CliState(root=proj, plugin_dirs=()), fresh=True) != fp_before

    def test_pi_capt_hook_packs_loads_marketplace_plugin_pack_from_plugin_subdir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolate_modules: None
    ) -> None:
        proj, pi_cfg, claude_cfg = setup_pi_workspace(tmp_path, monkeypatch)

        pkg = tmp_path / "cc-notes"
        (pkg / ".claude-plugin").mkdir(parents=True)
        (pkg / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps(
                {
                    "name": "cc-notes",
                    "plugins": [{"name": "cc-notes", "source": "./plugin"}],
                }
            ),
            encoding="utf-8",
        )
        (pkg / "package.json").write_text(
            json.dumps({"name": "cc-notes", "keywords": ["pi-package"], "pi": {"skills": ["./plugin/skills"]}}),
            encoding="utf-8",
        )
        plugin_dir = write_pi_pack(
            pkg / "plugin",
            name="cc-notes",
            repository="https://github.com/example/cc-notes",
            hook_message="from-cc-notes-pack",
            with_claude_manifest=True,
        )
        (plugin_dir / "package.json").unlink()
        (pi_cfg / "settings.json").write_text(json.dumps({"packages": [str(pkg)]}), encoding="utf-8")

        pi_env = {
            "CAPT_HOOK_PROVIDER": "pi",
            "CAPT_HOOK_PACKS": "cc-notes@pi",
            "PI_CODING_AGENT_DIR": str(pi_cfg),
            "CLAUDE_CONFIG_DIR": str(claude_cfg),
            "CAPTAIN_HOOK_STATE_DIR": str(tmp_path / "state"),
            "HOME": str(tmp_path),
        }
        pi_req = reqenv.RequestOverrides(env=pi_env, cwd=str(proj), client_ppid=0, session_id="pi-notes")
        with reqenv.use_request(pi_req):
            assert plugins.session_packs() == ("cc-notes@pi",)
            (rp,) = plugins.resolve_session_packs(proj, ("cc-notes@pi",))
            assert isinstance(rp.entry, manager.PluginPack)
            assert rp.pack_id == "plugin:cc-notes@pi"
            assert rp.entry.root == str(plugin_dir.resolve())
            assert rp.entry.repository == "https://github.com/example/cc-notes"
            assert rp.path == (plugin_dir / manager.PLUGIN_PACK_DIRNAME / manager.HOOKS_DIRNAME).resolve()

            packs = CliState(root=proj, packs=plugins.session_packs(), plugin_dirs=()).discover()
            assert [pack.pack_id for pack in packs] == ["builtin:general", "plugin:cc-notes@pi"]
            pi_pack_hooks = list(current_state().hooks)
            assert all(h.spec.mandatory for h in pi_pack_hooks if h.pack_name == "general")
            assert not any(h.pack_name == "graphite" for h in pi_pack_hooks)
            assert [h.spec.message for h in pi_pack_hooks if h.pack_name == "cc-notes@pi"] == ["from-cc-notes-pack"]

    def test_pi_packages_without_a_pack_load_nothing_without_crashing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolate_modules: None
    ) -> None:
        proj, pi_cfg, claude_cfg = setup_pi_workspace(tmp_path, monkeypatch)

        plain = tmp_path / "plain-pkg"
        plain.mkdir()
        (plain / "package.json").write_text(json.dumps({"name": "plain-pkg"}), encoding="utf-8")

        marketplace_pkg = tmp_path / "no-pack-pkg"
        (marketplace_pkg / ".claude-plugin").mkdir(parents=True)
        (marketplace_pkg / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"name": "no-pack", "plugins": [{"name": "no-pack", "source": "./plugin"}]}),
            encoding="utf-8",
        )
        (marketplace_pkg / "package.json").write_text(json.dumps({"name": "no-pack"}), encoding="utf-8")
        (marketplace_pkg / "plugin" / ".claude-plugin").mkdir(parents=True)
        (marketplace_pkg / "plugin" / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "no-pack", "version": "1.0.0"}),
            encoding="utf-8",
        )

        (pi_cfg / "settings.json").write_text(
            json.dumps({"packages": [str(plain), str(marketplace_pkg)]}),
            encoding="utf-8",
        )

        pi_req = reqenv.RequestOverrides(
            env={
                "CAPT_HOOK_PROVIDER": "pi",
                "PI_CODING_AGENT_DIR": str(pi_cfg),
                "CLAUDE_CONFIG_DIR": str(claude_cfg),
            },
            cwd=str(proj),
            client_ppid=0,
            session_id="pi-no-pack",
        )
        with reqenv.use_request(pi_req):
            found = {p.id: Path(p.root) for p in plugins.enabled_plugins(proj)}
            assert found == {
                "no-pack@pi": (marketplace_pkg / "plugin").resolve(),
                "plain-pkg@pi": plain.resolve(),
            }
            assert plugins.resolve_plugin_packs(proj) == []
            packs = CliState(root=proj, plugin_dirs=()).discover()
            assert [pack.pack_id for pack in packs] == ["builtin:general", "builtin:graphite"]
