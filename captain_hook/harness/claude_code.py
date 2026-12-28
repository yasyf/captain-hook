from __future__ import annotations

import shlex
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from captain_hook.cmd import Cmd
from captain_hook.envelopes import Envelope, block_permission_envelope
from captain_hook.harness.registry import NormalizedEvent, V1FrontendCall
from captain_hook.protocol.v1 import PROTOCOL_VERSION, HarnessName
from captain_hook.types import Action, Event, HookResult
from captain_hook.util import reqenv

if TYPE_CHECKING:
    from collections.abc import Sequence

    from captain_hook.util.reqenv import Provider

AGENT_ID_VARIABLE = "CCI_AGENT_ID"
AGENT_ID_READERS = frozenset({"cci", "drive"})
GROK_TOOL_NAMES = {"run_terminal_command": "Bash", "search_replace": "Edit", "write": "Write"}


def format_permission_decision(result: HookResult) -> dict[str, Any] | None:
    match result.action:
        case Action.allow:
            decision: dict[str, Any] = {"behavior": "allow"}
        case Action.rewrite:
            decision = {"behavior": "allow", "updatedInput": result.updated_input}
        case Action.block:
            decision = {"behavior": "deny"} | ({"message": result.message} if result.message else {})
        case Action.warn:
            return None
    return {"hookSpecificOutput": {"hookEventName": Event.PermissionRequest.name, "decision": decision}}


def build_v1_context(
    *,
    harness: HarnessName,
    session_id: str,
    cwd: str,
    timestamp_ms: int,
    native_event: str,
    harness_version: str | None = None,
    root: str | None = None,
    transcript_path: str | None = None,
    client_pid: int | None = None,
    client_ppid: int | None = None,
    deadline_unix_ms: int | None = None,
    env: Mapping[str, str] | None = None,
    permission_mode: str | None = None,
    agent_id: str | None = None,
    agent_type: str | None = None,
    mandatory: bool = False,
) -> dict[str, Any]:
    context: dict[str, Any] = {
        "harness": harness,
        "session_id": session_id,
        "cwd": cwd,
        "timestamp_ms": timestamp_ms,
        "native_event": native_event,
    }
    if harness_version:
        context["harness_version"] = harness_version
    if root:
        context["root"] = root
    if transcript_path:
        context["transcript_path"] = transcript_path
    if client_pid and client_pid > 0:
        context["client_pid"] = client_pid
    if client_ppid and client_ppid > 0:
        context["client_ppid"] = client_ppid
    if deadline_unix_ms and deadline_unix_ms > 0:
        context["deadline_unix_ms"] = deadline_unix_ms
    if env:
        context["env"] = dict(env)
    if permission_mode:
        context["permission_mode"] = permission_mode
    if agent_id:
        context["agent_id"] = agent_id
    if agent_type:
        context["agent_type"] = agent_type
    if mandatory:
        context["mandatory"] = True
    return context


class ClaudeCodeAdapter:
    provider: Provider = "claude"
    harness_name: HarnessName = "claude-code"

    def resolve_event(self, event_name: str) -> Event:
        return Event[event_name]

    def normalize(self, event_name: str, raw: dict[str, Any]) -> NormalizedEvent:
        return NormalizedEvent(
            provider=self.provider, event=self.resolve_event(event_name), raw=raw, source_event=event_name
        )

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
        resolved_name = event_name or str(raw.get("hook_event_name") or "")
        event = self.resolve_event(resolved_name)
        raw_sid = raw.get("session_id")
        ephemeral = not (isinstance(raw_sid, str) and bool(raw_sid))
        session_id = f"ephemeral-{uuid4().hex}" if ephemeral else cast(str, raw_sid)
        raw_cwd = raw.get("cwd")
        ephemeral_cwd = not (isinstance(raw_cwd, str) and bool(raw_cwd))
        effective_cwd = (cwd or str(reqenv.cwd())) if ephemeral_cwd else cast(str, raw_cwd)
        req_id = request_id or f"cc-{uuid4().hex[:12]}"
        ts = int(time.time() * 1000) if timestamp_ms is None else timestamp_ms
        raw_tp = raw.get("transcript_path")
        raw_atp = raw.get("agent_transcript_path")
        raw_aid = raw.get("agent_id")
        parent_tp: str | None = raw_tp if isinstance(raw_tp, str) and raw_tp else None
        explicit_atp: str | None = (
            raw_atp if event is not Event.SubagentStop and isinstance(raw_atp, str) and raw_atp else None
        )
        context = build_v1_context(
            harness=self.harness_name,
            session_id=session_id,
            cwd=effective_cwd,
            timestamp_ms=ts,
            native_event=resolved_name,
            harness_version=harness_version,
            root=root,
            transcript_path=parent_tp,
            client_pid=client_pid,
            client_ppid=client_ppid,
            deadline_unix_ms=deadline_unix_ms,
            env=env,
            permission_mode=pm if isinstance(pm := raw.get("permission_mode"), str) and pm else None,
            agent_id=raw_aid if isinstance(raw_aid, str) and raw_aid else None,
            agent_type=at if isinstance(at := raw.get("agent_type"), str) and at else None,
            mandatory=mandatory,
        )
        req: dict[str, Any] = {"v": PROTOCOL_VERSION, "id": req_id, "context": context}
        original_tool_name: str | None = None
        original_tool_input: dict[str, Any] | None = None
        ask_capable = False
        rewrite_capable = True
        omitted: set[str] = set()

        match event:
            case Event.SessionStart:
                req["type"] = "session.start"
                if isinstance(raw_source := raw.get("source"), str) and raw_source:
                    req["source"] = raw_source
                else:
                    req["source"] = "startup"
                    omitted.add("source")
                if (prev := raw.get("previous_session_file")) is not None:
                    req["previous_session_file"] = prev
            case Event.SessionEnd:
                req["type"] = "session.end"
                if isinstance(raw_reason := raw.get("reason"), str) and raw_reason:
                    req["reason"] = raw_reason
                else:
                    req["reason"] = "other"
                    omitted.add("reason")
                if (target := raw.get("target_session_file")) is not None:
                    req["target_session_file"] = target
            case Event.UserPromptSubmit:
                req["type"] = "prompt.submit"
                if isinstance(raw_prompt := raw.get("prompt"), str):
                    req["prompt"] = raw_prompt
                else:
                    req["prompt"] = ""
                    omitted.add("prompt")
                for key in ("source", "images", "streaming_behavior", "is_meta", "origin_server"):
                    if (val := raw.get(key)) is not None:
                        req[key] = val
            case Event.PreToolUse:
                req["type"] = "tool.before"
                native_tool_name = str(raw.get("tool_name") or "")
                tool_name = GROK_TOOL_NAMES.get(native_tool_name, native_tool_name)
                tool_input = dict(raw["tool_input"]) if isinstance(raw.get("tool_input"), Mapping) else {}
                original_tool_name = native_tool_name
                original_tool_input = dict(tool_input)
                ask_capable = self.harness_name == "claude-code"
                req["tool_name"] = tool_name
                req["tool_input"] = tool_input
                req["native_tool_name"] = native_tool_name
                req["ask_capable"] = ask_capable
                req["rewrite_capable"] = True
                if isinstance(tid := raw.get("tool_use_id"), str) and tid:
                    req["tool_call_id"] = tid
                if "parent_tool_call_id" in raw:
                    req["parent_tool_call_id"] = raw["parent_tool_call_id"]
                elif "tool_call_id" in req:
                    req["parent_tool_call_id"] = None
            case Event.PostToolUse | Event.PostToolUseFailure:
                req["type"] = "tool.after"
                native_tool_name = str(raw.get("tool_name") or "")
                tool_name = GROK_TOOL_NAMES.get(native_tool_name, native_tool_name)
                tool_input = dict(raw["tool_input"]) if isinstance(raw.get("tool_input"), Mapping) else {}
                original_tool_name = native_tool_name
                original_tool_input = dict(tool_input)
                req["tool_name"] = tool_name
                req["tool_input"] = tool_input
                req["native_tool_name"] = native_tool_name
                if isinstance(tid := raw.get("tool_use_id"), str) and tid:
                    req["tool_call_id"] = tid
                if "parent_tool_call_id" in raw:
                    req["parent_tool_call_id"] = raw["parent_tool_call_id"]
                elif "tool_call_id" in req:
                    req["parent_tool_call_id"] = None
                if event is Event.PostToolUseFailure:
                    req["is_error"] = True
                    if isinstance(raw_error := raw.get("error"), str):
                        req["error"] = raw_error
                    else:
                        req["error"] = ""
                        omitted.add("error")
                    req["is_interrupt"] = bool(raw.get("is_interrupt", False))
                else:
                    req["is_error"] = False
                    if "tool_response" in raw:
                        tool_resp = raw["tool_response"]
                        req["tool_response"] = tool_resp
                        if isinstance(tool_resp, Mapping) and isinstance(stdout := tool_resp.get("stdout"), str):
                            req["content"] = [{"type": "text", "text": stdout}]
                            if not tool_resp.get("interrupted"):
                                req["exit_code"] = 0
                    if raw.get("tool_response_redacted"):
                        req["tool_response_redacted"] = True
            case Event.Stop:
                req["type"] = "turn.stop"
                req["stop_hook_active"] = bool(raw.get("stop_hook_active", False))
                for key in ("last_assistant_message", "outcome", "turn_id", "background_tasks", "session_crons"):
                    if (val := raw.get(key)) is not None:
                        req[key] = val
            case Event.PreCompact:
                req["type"] = "compact.before"
                if isinstance(raw_trigger := raw.get("trigger"), str) and raw_trigger:
                    req["trigger"] = raw_trigger
                else:
                    req["trigger"] = "auto"
                    omitted.add("trigger")
                for key in ("custom_instructions", "will_retry", "tokens_before", "first_kept_entry_id"):
                    if (val := raw.get(key)) is not None:
                        req[key] = val
            case Event.PermissionRequest:
                req["type"] = "permission.request"
                tool_name = str(raw.get("tool_name") or "")
                tool_input = dict(raw["tool_input"]) if isinstance(raw.get("tool_input"), Mapping) else {}
                original_tool_name = tool_name
                original_tool_input = dict(tool_input)
                req["tool_name"] = tool_name
                req["tool_input"] = tool_input
                req["native_tool_name"] = tool_name
                if isinstance(tid := raw.get("tool_use_id"), str) and tid:
                    req["tool_call_id"] = tid
                if isinstance(suggestions := raw.get("permission_suggestions"), list):
                    req["permission_suggestions"] = suggestions
                if isinstance(prompt_msg := raw.get("prompt_message"), str):
                    req["prompt_message"] = prompt_msg
            case Event.SubagentStart:
                req["type"] = "subagent.start"
                raw_tool_input = raw.get("tool_input")
                stype = raw.get("agent_type") or (
                    raw_tool_input.get("subagent_type") if isinstance(raw_tool_input, Mapping) else ""
                )
                req["subagent_type"] = str(stype or "")
                if isinstance(aid := raw.get("agent_id"), str) and aid:
                    req["subagent_id"] = aid
                for key in ("prompt", "model"):
                    if (val := raw.get(key)) is not None:
                        req[key] = val
            case Event.SubagentStop:
                req["type"] = "subagent.stop"
                req["stop_hook_active"] = bool(raw.get("stop_hook_active", False))
                if isinstance(aid := raw.get("agent_id"), str) and aid:
                    req["subagent_id"] = aid
                raw_tool_input = raw.get("tool_input")
                stype = raw.get("agent_type") or (
                    raw_tool_input.get("subagent_type") if isinstance(raw_tool_input, Mapping) else ""
                )
                if isinstance(stype, str) and stype:
                    req["subagent_type"] = stype
                if isinstance(stp := raw.get("agent_transcript_path"), str) and stp:
                    req["subagent_transcript_path"] = stp
                for key in ("outcome", "last_assistant_message", "background_tasks", "session_crons"):
                    if (val := raw.get(key)) is not None:
                        req[key] = val
            case Event.Notification:
                req["type"] = "notification"
                if isinstance(raw_message := raw.get("message"), str):
                    req["message"] = raw_message
                else:
                    req["message"] = ""
                    omitted.add("message")
                if isinstance(ntype := raw.get("notification_type"), str) and ntype:
                    req["notification_type"] = ntype
                if isinstance(title := raw.get("title"), str):
                    req["title"] = title
            case _:
                raise ValueError(f"event {event.name!r} has no Protocol v1 representation")

        return V1FrontendCall(
            provider=self.provider,
            event=event,
            source_event=resolved_name,
            request=req,
            original_tool_name=original_tool_name,
            original_tool_input=original_tool_input,
            ephemeral_session=ephemeral,
            ephemeral_cwd=ephemeral_cwd,
            ask_capable=ask_capable,
            rewrite_capable=rewrite_capable,
            agent_transcript_path=explicit_atp,
            omitted_fields=frozenset(omitted),
        )

    def from_v1_response(self, response: Mapping[str, Any], call: V1FrontendCall) -> Envelope | None:
        resp_type = str(response["type"])
        sys_msg = response.get("system_message")
        envelope: Envelope | None = None

        match resp_type:
            case "session.start.ok":
                if isinstance(ctx := response.get("additional_context"), str) and ctx:
                    envelope = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}}
            case "session.end.ok" | "notification.ok":
                envelope = None
            case "prompt.submit.ok":
                match response.get("action"):
                    case "block":
                        envelope = block_permission_envelope("UserPromptSubmit", cast(str | None, response.get("reason")))
                    case _:
                        if isinstance(ctx := response.get("additional_context"), str) and ctx:
                            envelope = {
                                "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": ctx}
                            }
            case "tool.before.ok":
                match response.get("action"):
                    case "block" | "ask":
                        envelope = block_permission_envelope("PreToolUse", cast(str | None, response.get("reason")))
                    case "rewrite":
                        hso: dict[str, Any] = {
                            "hookEventName": "PreToolUse",
                            **({"permissionDecision": "allow"} if response.get("approve") else {}),
                            "updatedInput": dict(cast(Mapping[str, Any], response["updated_input"])),
                        }
                        if isinstance(ctx := response.get("additional_context"), str) and ctx:
                            hso["additionalContext"] = ctx
                        envelope = {"hookSpecificOutput": hso}
                    case "allow":
                        if response.get("approve"):
                            hso = {"hookEventName": "PreToolUse", "permissionDecision": "allow"}
                            if isinstance(ctx := response.get("additional_context"), str) and ctx:
                                hso["additionalContext"] = ctx
                            envelope = {"hookSpecificOutput": hso}
                        elif isinstance(ctx := response.get("additional_context"), str) and ctx:
                            envelope = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": ctx}}
            case "tool.after.ok":
                event_name = call.event.name or "PostToolUse"
                match response.get("action"):
                    case "block":
                        envelope = block_permission_envelope(event_name, cast(str | None, response.get("reason")))
                    case _:
                        if isinstance(ctx := response.get("additional_context"), str) and ctx:
                            envelope = {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": ctx}}
            case "turn.stop.ok" | "subagent.stop.ok":
                if response.get("action") == "continue":
                    envelope = {"decision": "block", "reason": response.get("reason")}
            case "compact.before.ok":
                if response.get("action") == "cancel":
                    envelope = {"decision": "block", "reason": response.get("reason")}
                elif isinstance(ctx := response.get("additional_context"), str) and ctx:
                    envelope = ctx
            case "permission.request.ok":
                match response.get("action"):
                    case "allow":
                        decision: dict[str, Any] = {"behavior": "allow"}
                        if isinstance(ui := response.get("updated_input"), Mapping):
                            decision["updatedInput"] = dict(ui)
                        envelope = {
                            "hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}
                        }
                    case "rewrite":
                        envelope = {
                            "hookSpecificOutput": {
                                "hookEventName": "PermissionRequest",
                                "decision": {
                                    "behavior": "allow",
                                    "updatedInput": dict(cast(Mapping[str, Any], response["updated_input"])),
                                },
                            }
                        }
                    case "block":
                        reason = response.get("reason")
                        envelope = {
                            "hookSpecificOutput": {
                                "hookEventName": "PermissionRequest",
                                "decision": {"behavior": "deny"} | ({"message": reason} if reason else {}),
                            }
                        }
                    case "fallthrough":
                        envelope = None
            case "subagent.start.ok":
                match response.get("action"):
                    case "block":
                        envelope = block_permission_envelope("SubagentStart", cast(str | None, response.get("reason")))
                    case _:
                        if isinstance(ctx := response.get("additional_context"), str) and ctx:
                            envelope = {
                                "hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": ctx}
                            }

        if isinstance(sys_msg, str) and sys_msg and resp_type != "compact.before.ok":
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
            return format_permission_decision(result)
        if event is Event.MessageDisplay:
            return (
                {"hookSpecificOutput": {"hookEventName": event.name, "displayContent": result.message}}
                if result.action is Action.rewrite
                else None
            )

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
                        **approval,
                        **({"additionalContext": result.message} if result.message else {}),
                    }
                }
            case Action.rewrite:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": event.name,
                        **(approval if result.approve else {}),
                        "updatedInput": result.updated_input,
                        **({"additionalContext": result.note} if result.note else {}),
                    }
                }

    def finalize_envelope(
        self, event: Event, envelope: Envelope | None, *, context: NormalizedEvent | None = None
    ) -> Envelope | None:
        return envelope

    def attach_notices(self, event: Event, envelope: Envelope | None, notices: Sequence[str]) -> Envelope | None:
        if not notices or event is Event.PreCompact:
            return envelope
        base = envelope if isinstance(envelope, dict) else {}
        return base | {"systemMessage": "\n\n".join(notices)}

    def attribute_envelope(
        self, event: Event, raw: dict[str, Any], envelope: Envelope | None
    ) -> Envelope | None:
        if (
            event is not Event.PreToolUse
            or raw.get("tool_name") != "Bash"
            or not (agent_id := raw.get("agent_id"))
            or isinstance(envelope, str)
            or self.denies(envelope)
        ):
            return envelope
        rendered = envelope or {}
        specific = rendered.get("hookSpecificOutput", {"hookEventName": event.name})
        tool_input = specific.get("updatedInput") or raw["tool_input"]
        cmd = Cmd.parse(tool_input["command"])
        if cmd is None or not any(call.name in AGENT_ID_READERS for call in cmd.calls()):
            return envelope
        command = f"export {AGENT_ID_VARIABLE}={shlex.quote(agent_id)}\n{tool_input['command']}"
        return rendered | {"hookSpecificOutput": specific | {"updatedInput": tool_input | {"command": command}}}

    def denies(self, envelope: Envelope | None) -> bool:
        if not isinstance(envelope, dict):
            return False
        specific = envelope.get("hookSpecificOutput") or {}
        decision = specific.get("decision") or {}
        return (
            specific.get("permissionDecision") == "deny"
            or decision.get("behavior") == "deny"
            or envelope.get("decision") == "block"
        )

    def fail_open_envelope(self, event: Event, message: str) -> dict[str, Any]:
        context = self.format_output(event, HookResult(action=Action.warn, message=message))
        if event in (Event.Stop | Event.SubagentStop) or not isinstance(context, dict):
            context = {}
        return context | {"systemMessage": message}

    def with_warning(self, event: Event, output: Envelope | None, message: str) -> Envelope:
        if not isinstance(output, dict):
            return self.fail_open_envelope(event, message)
        notice = "\n\n".join(part for part in (output.get("systemMessage"), message) if part)
        return output | {"systemMessage": notice}
