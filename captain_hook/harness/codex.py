from __future__ import annotations

import json
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from captain_hook.envelopes import Envelope, block_permission_envelope
from captain_hook.harness.claude_code import ClaudeCodeAdapter, build_v1_context, format_permission_decision
from captain_hook.harness.registry import NormalizedEvent, V1FrontendCall
from captain_hook.protocol.v1 import PROTOCOL_VERSION, HarnessName
from captain_hook.types import Action, Event, HookResult
from captain_hook.util import reqenv

if TYPE_CHECKING:
    from captain_hook.util.reqenv import Provider

CODEX_SHELL_TOOLS = frozenset({"exec_command", "shell", "shell_command"})


def _parse_iso_ms(value: object) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def _parse_codex_arguments(raw_args: object) -> dict[str, Any]:
    if isinstance(raw_args, Mapping):
        return dict(raw_args)
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
        except (json.JSONDecodeError, ValueError):
            return {}
        if isinstance(parsed, dict):
            return cast(dict[str, Any], parsed)
    return {}


def _normalize_codex_tool(name: str, tool_input: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    inp = dict(tool_input)
    if name in CODEX_SHELL_TOOLS:
        if "cmd" in inp and "command" not in inp:
            inp["command"] = inp.pop("cmd")
        return "Bash", inp
    return name, inp


def reverse_map_codex_tool_input(
    updated: Mapping[str, Any],
    original_tool_name: str | None,
    original_tool_input: Mapping[str, Any] | None,
) -> dict[str, Any]:
    mapped = dict(updated)
    uses_cmd = original_tool_name == "exec_command" or (
        original_tool_name in CODEX_SHELL_TOOLS
        and original_tool_input is not None
        and "cmd" in original_tool_input
        and "command" not in original_tool_input
    )
    if uses_cmd and "command" in mapped and "cmd" not in mapped:
        mapped["cmd"] = mapped.pop("command")
    return mapped


class CodexAdapter(ClaudeCodeAdapter):
    provider: Provider = "codex"
    harness_name: HarnessName = "codex"

    def to_v1_request(
        self,
        event_name: str,
        raw: dict[str, Any],
        *,
        request_id: str | None = None,
        cwd: str | None = None,
        root: str | None = None,
        timestamp_ms: int | None = None,
        mandatory: bool = False,
        client_pid: int | None = None,
        client_ppid: int | None = None,
        deadline_unix_ms: int | None = None,
        env: Mapping[str, str] | None = None,
        harness_version: str | None = None,
    ) -> V1FrontendCall:
        raw_type = raw.get("type")
        if raw_type in ("response_item", "item.completed", "event_msg"):
            return self._rollout_item_to_v1(
                raw,
                request_id=request_id,
                cwd=cwd,
                root=root,
                timestamp_ms=timestamp_ms,
                mandatory=mandatory,
                client_pid=client_pid,
                client_ppid=client_ppid,
                deadline_unix_ms=deadline_unix_ms,
                env=env,
                harness_version=harness_version,
            )
        normalized_raw = dict(raw)
        if isinstance(tool_name := normalized_raw.get("tool_name"), str) and tool_name in CODEX_SHELL_TOOLS:
            orig_inp = _parse_codex_arguments(normalized_raw.get("tool_input"))
            canonical, norm_inp = _normalize_codex_tool(tool_name, orig_inp)
            normalized_raw["tool_name"] = canonical
            normalized_raw["tool_input"] = norm_inp
            call = super().to_v1_request(
                event_name,
                normalized_raw,
                request_id=request_id,
                cwd=cwd,
                root=root,
                timestamp_ms=timestamp_ms,
                mandatory=mandatory,
                client_pid=client_pid,
                client_ppid=client_ppid,
                deadline_unix_ms=deadline_unix_ms,
                env=env,
                harness_version=harness_version,
            )
            if "native_tool_name" in call.request:
                call.request["native_tool_name"] = tool_name
            return replace(call, original_tool_name=tool_name, original_tool_input=orig_inp)
        return super().to_v1_request(
            event_name,
            normalized_raw,
            request_id=request_id,
            cwd=cwd,
            root=root,
            timestamp_ms=timestamp_ms,
            mandatory=mandatory,
            client_pid=client_pid,
            client_ppid=client_ppid,
            deadline_unix_ms=deadline_unix_ms,
            env=env,
            harness_version=harness_version,
        )

    def _rollout_item_to_v1(
        self,
        raw: dict[str, Any],
        *,
        request_id: str | None,
        cwd: str | None,
        root: str | None,
        timestamp_ms: int | None,
        mandatory: bool,
        client_pid: int | None,
        client_ppid: int | None,
        deadline_unix_ms: int | None,
        env: Mapping[str, str] | None,
        harness_version: str | None,
    ) -> V1FrontendCall:
        raw_sid = raw.get("session_id") or (env.get("CODEX_THREAD_ID") if env else None)
        ephemeral = not (isinstance(raw_sid, str) and bool(raw_sid))
        session_id = f"ephemeral-{uuid4().hex}" if ephemeral else cast(str, raw_sid)
        raw_cwd = raw.get("cwd")
        explicit_cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else (cwd or None)
        ephemeral_cwd = explicit_cwd is None
        effective_cwd = str(reqenv.cwd()) if explicit_cwd is None else explicit_cwd
        req_id = request_id or f"cdx-{uuid4().hex[:12]}"
        ts = timestamp_ms if timestamp_ms is not None else (_parse_iso_ms(raw.get("timestamp")) or int(time.time() * 1000))

        match raw.get("type"):
            case "response_item" if isinstance(payload := raw.get("payload"), Mapping) and payload.get("type") == "function_call":
                native_tool = str(payload["name"])
                orig_inp = _parse_codex_arguments(payload.get("arguments"))
                canonical_tool, norm_inp = _normalize_codex_tool(native_tool, orig_inp)
                context = build_v1_context(
                    harness="codex",
                    session_id=session_id,
                    cwd=effective_cwd,
                    timestamp_ms=ts,
                    native_event="PreToolUse",
                    harness_version=harness_version,
                    root=root,
                    client_pid=client_pid,
                    client_ppid=client_ppid,
                    deadline_unix_ms=deadline_unix_ms,
                    env=env,
                    mandatory=mandatory,
                )
                req: dict[str, Any] = {
                    "v": PROTOCOL_VERSION,
                    "type": "tool.before",
                    "id": req_id,
                    "context": context,
                    "tool_name": canonical_tool,
                    "tool_input": norm_inp,
                    "native_tool_name": native_tool,
                    "ask_capable": False,
                    "rewrite_capable": True,
                }
                if isinstance(call_id := payload.get("call_id"), str) and call_id:
                    req["tool_call_id"] = call_id
                return V1FrontendCall(
                    provider=self.provider,
                    event=Event.PreToolUse,
                    source_event="PreToolUse",
                    request=req,
                    original_tool_name=native_tool,
                    original_tool_input=orig_inp,
                    ephemeral_session=ephemeral,
                    ephemeral_cwd=ephemeral_cwd,
                    ask_capable=False,
                    rewrite_capable=True,
                )
            case "item.completed" if isinstance(item := raw.get("item"), Mapping) and item.get("type") == "command_execution":
                command = str(item.get("command") or "")
                output = str(item.get("aggregated_output") or "")
                exit_code = item.get("exit_code")
                is_error = isinstance(exit_code, int) and exit_code != 0
                event = Event.PostToolUseFailure if is_error else Event.PostToolUse
                context = build_v1_context(
                    harness="codex",
                    session_id=session_id,
                    cwd=effective_cwd,
                    timestamp_ms=ts,
                    native_event="PostToolUse",
                    harness_version=harness_version,
                    root=root,
                    client_pid=client_pid,
                    client_ppid=client_ppid,
                    deadline_unix_ms=deadline_unix_ms,
                    env=env,
                    mandatory=mandatory,
                )
                req = {
                    "v": PROTOCOL_VERSION,
                    "type": "tool.after",
                    "id": req_id,
                    "context": context,
                    "tool_name": "Bash",
                    "tool_input": {"command": command},
                    "native_tool_name": "command_execution",
                    "is_error": is_error,
                    "content": [{"type": "text", "text": output}],
                }
                if isinstance(item_id := item.get("id"), str) and item_id:
                    req["tool_call_id"] = item_id
                if isinstance(exit_code, int) and not isinstance(exit_code, bool):
                    req["exit_code"] = exit_code
                if is_error:
                    req["error"] = f"Exit code {exit_code}\n{output}" if output else f"Exit code {exit_code}"
                    req["is_interrupt"] = False
                else:
                    req["tool_response"] = {"stdout": output, "stderr": "", "interrupted": False}
                return V1FrontendCall(
                    provider=self.provider,
                    event=event,
                    source_event="PostToolUse",
                    request=req,
                    original_tool_name="command_execution",
                    original_tool_input={"command": command},
                    ephemeral_session=ephemeral,
                    ephemeral_cwd=ephemeral_cwd,
                )
            case "event_msg" if isinstance(payload := raw.get("payload"), Mapping) and payload.get("type") == "task_complete":
                context = build_v1_context(
                    harness="codex",
                    session_id=session_id,
                    cwd=effective_cwd,
                    timestamp_ms=ts,
                    native_event="Stop",
                    harness_version=harness_version,
                    root=root,
                    client_pid=client_pid,
                    client_ppid=client_ppid,
                    deadline_unix_ms=deadline_unix_ms,
                    env=env,
                    mandatory=mandatory,
                )
                req = {
                    "v": PROTOCOL_VERSION,
                    "type": "turn.stop",
                    "id": req_id,
                    "context": context,
                    "stop_hook_active": False,
                    "outcome": "completed",
                }
                if isinstance(msg := payload.get("last_agent_message"), str):
                    req["last_assistant_message"] = msg
                if isinstance(turn_id := payload.get("turn_id"), str) and turn_id:
                    req["turn_id"] = turn_id
                return V1FrontendCall(
                    provider=self.provider,
                    event=Event.Stop,
                    source_event="Stop",
                    request=req,
                    ephemeral_session=ephemeral,
                    ephemeral_cwd=ephemeral_cwd,
                )
            case _:
                raise ValueError(f"unsupported Codex rollout payload: {raw.get('type')!r}")

    def from_v1_response(self, response: Mapping[str, Any], call: V1FrontendCall) -> Envelope | None:
        resp_type = str(response["type"])
        sys_msg = response.get("system_message")
        envelope: Envelope | None = None

        match resp_type:
            case "tool.after.ok" if response.get("action") == "block":
                envelope = {"decision": "block", "reason": response.get("reason")}
            case "prompt.submit.ok" if response.get("action") == "block":
                envelope = {"decision": "block", "reason": response.get("reason")}
            case "tool.before.ok":
                match response.get("action"):
                    case "block":
                        envelope = block_permission_envelope("PreToolUse", cast(str | None, response.get("reason")))
                    case "rewrite":
                        hso: dict[str, Any] = {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "allow",
                            "updatedInput": reverse_map_codex_tool_input(
                                cast(Mapping[str, Any], response["updated_input"]),
                                call.original_tool_name,
                                call.original_tool_input,
                            ),
                        }
                        if isinstance(ctx := response.get("additional_context"), str) and ctx:
                            hso["additionalContext"] = ctx
                        envelope = {"hookSpecificOutput": hso}
                    case "allow":
                        if response.get("approve"):
                            hso = {"hookEventName": "PreToolUse"}
                            if isinstance(ctx := response.get("additional_context"), str) and ctx:
                                hso["additionalContext"] = ctx
                            envelope = {"hookSpecificOutput": hso}
                        elif isinstance(ctx := response.get("additional_context"), str) and ctx:
                            envelope = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": ctx}}
                    case "ask":
                        envelope = block_permission_envelope("PreToolUse", cast(str | None, response.get("reason")))
            case "permission.request.ok":
                envelope = super().from_v1_response(response, call)
                if (
                    isinstance(envelope, dict)
                    and isinstance(hso := envelope.get("hookSpecificOutput"), dict)
                    and isinstance(decision := hso.get("decision"), dict)
                    and isinstance(ui := decision.get("updatedInput"), Mapping)
                ):
                    decision["updatedInput"] = reverse_map_codex_tool_input(
                        ui, call.original_tool_name, call.original_tool_input
                    )
                return envelope
            case _:
                return super().from_v1_response(response, call)

        if isinstance(sys_msg, str) and sys_msg:
            base = envelope if isinstance(envelope, dict) else {}
            return base | {"systemMessage": sys_msg}
        return envelope

    def format_output(
        self, event: Event, result: HookResult, *, context: NormalizedEvent | None = None
    ) -> Envelope | None:
        if event is Event.ResourcePressure:
            return {"decision": "proceed"} if result.action in (Action.warn, Action.allow) else None
        if event in (Event.Stop | Event.SubagentStop):
            return {"decision": "block", "reason": result.message} if result.action is not Action.allow else None
        if event is Event.PreCompact:
            return {"decision": "block", "reason": result.message} if result.action is Action.block else result.message
        if event is Event.PermissionRequest:
            if result.action is Action.rewrite and result.updated_input is not None and context is not None:
                mapped = reverse_map_codex_tool_input(
                    result.updated_input, context.original_tool_name, context.original_tool_input
                )
                return format_permission_decision(replace(result, updated_input=mapped))
            return format_permission_decision(result)
        if event is Event.MessageDisplay:
            return (
                {"hookSpecificOutput": {"hookEventName": event.name, "displayContent": result.message}}
                if result.action is Action.rewrite
                else None
            )
        if event in (Event.PostToolUse | Event.UserPromptSubmit) and result.action is Action.block:
            return {"decision": "block", "reason": result.message}

        approval = {"permissionDecision": "allow"}
        match result.action:
            case Action.block:
                return block_permission_envelope(event.name, result.message)
            case Action.warn:
                return {"hookSpecificOutput": {"hookEventName": event.name, "additionalContext": result.message}}
            case Action.allow:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": event.name,
                        **({"additionalContext": result.message} if result.message else {}),
                    }
                }
            case Action.rewrite:
                updated = (
                    reverse_map_codex_tool_input(
                        result.updated_input, context.original_tool_name, context.original_tool_input
                    )
                    if result.updated_input is not None and context is not None
                    else result.updated_input
                )
                return {
                    "hookSpecificOutput": {
                        "hookEventName": event.name,
                        **approval,
                        "updatedInput": updated,
                        **({"additionalContext": result.note} if result.note else {}),
                    }
                }

    def attribute_envelope(
        self, event: Event, raw: dict[str, Any], envelope: Envelope | None
    ) -> Envelope | None:
        return envelope
