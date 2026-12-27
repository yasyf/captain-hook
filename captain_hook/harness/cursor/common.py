from __future__ import annotations

import json
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from captain_hook.envelopes import Envelope
from captain_hook.harness.claude_code import build_v1_context
from captain_hook.harness.registry import NormalizedEvent, V1FrontendCall
from captain_hook.protocol.v1 import PROTOCOL_VERSION, HarnessName
from captain_hook.types import TOOL_EVENTS, Action, Event, HookResult
from captain_hook.util import reqenv

if TYPE_CHECKING:
    from collections.abc import Sequence

    from captain_hook.util.reqenv import Provider

CURSOR_EVENT_MAP: dict[str, Event] = {
    "preToolUse": Event.PreToolUse,
    "postToolUse": Event.PostToolUse,
    "postToolUseFailure": Event.PostToolUseFailure,
    "beforeShellExecution": Event.PreToolUse,
    "afterShellExecution": Event.PostToolUse,
    "beforeMCPExecution": Event.PreToolUse,
    "afterMCPExecution": Event.PostToolUse,
    "beforeSubmitPrompt": Event.UserPromptSubmit,
    "stop": Event.Stop,
    "subagentStart": Event.SubagentStart,
    "subagentStop": Event.SubagentStop,
    "sessionStart": Event.SessionStart,
    "sessionEnd": Event.SessionEnd,
    "preCompact": Event.PreCompact,
}

CANONICAL_TO_CURSOR_EVENT: dict[Event, str] = {
    Event.PreToolUse: "preToolUse",
    Event.PostToolUse: "postToolUse",
    Event.PostToolUseFailure: "postToolUseFailure",
    Event.UserPromptSubmit: "beforeSubmitPrompt",
    Event.Stop: "stop",
    Event.SubagentStart: "subagentStart",
    Event.SubagentStop: "subagentStop",
    Event.SessionStart: "sessionStart",
    Event.SessionEnd: "sessionEnd",
    Event.PreCompact: "preCompact",
}

ASK_CAPABLE_EVENTS = frozenset({"beforeShellExecution", "beforeMCPExecution"})

CURSOR_TOOL_ALIASES: dict[str, str] = {
    "Shell": "Bash",
    "StrReplace": "Edit",
    "Delete": "Delete",
    "AskQuestion": "AskUserQuestion",
}

CANONICAL_TO_CURSOR_TOOL: dict[str, str] = {
    "Bash": "Shell",
    "Edit": "StrReplace",
    "AskUserQuestion": "AskQuestion",
}


def is_cursor_event(event_name: str) -> bool:
    return event_name in CURSOR_EVENT_MAP


def normalize_tool_name(name: str) -> str:
    if (mapped := CURSOR_TOOL_ALIASES.get(name)) is not None:
        return mapped
    if name.startswith("MCP:"):
        rest = name[4:]
        if rest.startswith("mcp__"):
            return rest
        if "/" in rest:
            server, tool = rest.split("/", 1)
            return f"mcp__{server}__{tool}"
        if ":" in rest:
            server, tool = rest.split(":", 1)
            return f"mcp__{server}__{tool}"
        return f"mcp__cursor__{rest}"
    return name


def parse_json_payload(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped or stripped[0] not in "{[":
        return value
    try:
        parsed = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return value
    return parsed if isinstance(parsed, dict | list) else value


def normalize_tool_input(canonical_tool: str, raw_input: Any) -> dict[str, Any]:
    parsed = parse_json_payload(raw_input) if isinstance(raw_input, str) else raw_input
    if not isinstance(parsed, dict):
        return {}
    inp: dict[str, Any] = dict(parsed)
    if canonical_tool in ("Edit", "Read", "Delete") and "path" in inp and "file_path" not in inp:
        inp["file_path"] = inp.pop("path")
    elif canonical_tool == "Write":
        if "path" in inp and "file_path" not in inp:
            inp["file_path"] = inp.pop("path")
        if "contents" in inp and "content" not in inp:
            inp["content"] = inp.pop("contents")
    elif canonical_tool == "Glob":
        if "glob_pattern" in inp and "pattern" not in inp:
            inp["pattern"] = inp.pop("glob_pattern")
        if "target_directory" in inp and "path" not in inp:
            inp["path"] = inp.pop("target_directory")
    return inp


def reverse_map_tool_input(updated: dict[str, Any] | None, context: NormalizedEvent | None) -> dict[str, Any]:
    if updated is None:
        return {}
    if context is None or context.original_tool_input is None:
        return dict(updated)
    orig = context.original_tool_input
    mapped = dict(updated)
    if "path" in orig and "file_path" not in orig and "file_path" in mapped:
        mapped["path"] = mapped.pop("file_path")
    if "contents" in orig and "content" not in orig and "content" in mapped:
        mapped["contents"] = mapped.pop("content")
    if "glob_pattern" in orig and "pattern" not in orig and "pattern" in mapped:
        mapped["glob_pattern"] = mapped.pop("pattern")
    if "target_directory" in orig and "path" not in orig and "path" in mapped:
        mapped["target_directory"] = mapped.pop("path")
    return mapped


def to_cursor_wire(event: Event, raw: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    source_event = CANONICAL_TO_CURSOR_EVENT.get(event, event.name)
    wire: dict[str, Any] = dict(raw)
    if "session_id" in wire:
        wire["conversation_id"] = wire.pop("session_id")
    if "cwd" in wire and wire["cwd"]:
        wire["workspace_roots"] = [wire.pop("cwd")]
    if isinstance(tool_name := wire.get("tool_name"), str):
        if tool_name in CANONICAL_TO_CURSOR_TOOL:
            wire["tool_name"] = CANONICAL_TO_CURSOR_TOOL[tool_name]
        elif tool_name.startswith("mcp__"):
            parts = tool_name.split("__", 2)
            wire["tool_name"] = f"MCP:{parts[1]}/{parts[2]}" if len(parts) == 3 else f"MCP:{tool_name}"
        if isinstance(inp := wire.get("tool_input"), dict):
            cursor_inp = dict(inp)
            if tool_name in ("Edit", "Read", "Delete") and "file_path" in cursor_inp and "path" not in cursor_inp:
                cursor_inp["path"] = cursor_inp.pop("file_path")
            elif tool_name == "Write":
                if "file_path" in cursor_inp and "path" not in cursor_inp:
                    cursor_inp["path"] = cursor_inp.pop("file_path")
                if "content" in cursor_inp and "contents" not in cursor_inp:
                    cursor_inp["contents"] = cursor_inp.pop("content")
            elif tool_name == "Glob":
                if "pattern" in cursor_inp and "glob_pattern" not in cursor_inp:
                    cursor_inp["glob_pattern"] = cursor_inp.pop("pattern")
                if "path" in cursor_inp and "target_directory" not in cursor_inp:
                    cursor_inp["target_directory"] = cursor_inp.pop("path")
            wire["tool_input"] = cursor_inp
    if "tool_response" in wire:
        resp = wire.pop("tool_response")
        wire["tool_output"] = resp if isinstance(resp, str) else json.dumps(resp)
    if event is Event.PostToolUseFailure and "error" in wire:
        wire["error_message"] = wire.pop("error")
    return source_event, wire


class CursorCommonAdapter:
    provider: Provider = "cursor"
    harness_name: HarnessName = "cursor-ide"

    def resolve_event(self, event_name: str) -> Event:
        if (mapped := CURSOR_EVENT_MAP.get(event_name)) is not None:
            return mapped
        return Event[event_name]

    def normalize(self, event_name: str, raw: dict[str, Any]) -> NormalizedEvent:
        event = self.resolve_event(event_name)
        data: dict[str, Any] = dict(raw)

        sid = (
            data.get("session_id")
            or data.get("conversation_id")
            or reqenv.getenv("CURSOR_CONVERSATION_ID")
            or reqenv.getenv("CAPT_HOOK_SESSION_ID")
        )
        if isinstance(sid, str) and sid:
            data["session_id"] = sid

        if not data.get("cwd"):
            roots = data.get("workspace_roots")
            if isinstance(roots, list) and roots and isinstance(roots[0], str):
                data["cwd"] = roots[0]
            elif proj := reqenv.getenv("CURSOR_PROJECT_DIR") or reqenv.getenv("CLAUDE_PROJECT_DIR"):
                data["cwd"] = proj

        if not data.get("transcript_path") and (tp := reqenv.getenv("CURSOR_TRANSCRIPT_PATH")):
            data["transcript_path"] = tp

        original_tool_name: str | None = None
        original_tool_input: dict[str, Any] | None = None

        if event_name in ("beforeShellExecution", "afterShellExecution"):
            original_tool_name = "Shell"
            shell_input: dict[str, Any] = {"command": data.get("command", "")}
            if "cwd" in data:
                shell_input["cwd"] = data["cwd"]
            original_tool_input = dict(shell_input)
            data["tool_name"] = "Bash"
            data["tool_input"] = shell_input
            if event_name == "afterShellExecution" and "tool_response" not in data and "output" in data:
                data["tool_response"] = parse_json_payload(data["output"])
        elif event_name in ("beforeMCPExecution", "afterMCPExecution"):
            raw_mcp = str(data.get("tool_name") or "")
            original_tool_name = raw_mcp if raw_mcp.startswith("MCP:") else f"MCP:{raw_mcp}"
            canonical = normalize_tool_name(original_tool_name)
            parsed_inp = normalize_tool_input(canonical, data.get("tool_input"))
            original_tool_input = dict(parsed_inp)
            data["tool_name"] = canonical
            data["tool_input"] = parsed_inp
            if event_name == "afterMCPExecution" and "tool_response" not in data:
                if "result_json" in data:
                    data["tool_response"] = parse_json_payload(data["result_json"])
                elif "tool_output" in data:
                    data["tool_response"] = parse_json_payload(data["tool_output"])
        elif event in TOOL_EVENTS or event is Event.PermissionRequest:
            if isinstance(raw_tool := data.get("tool_name"), str):
                original_tool_name = raw_tool
                canonical = normalize_tool_name(raw_tool)
                data["tool_name"] = canonical
                raw_inp = data.get("tool_input")
                parsed_orig = parse_json_payload(raw_inp) if isinstance(raw_inp, str) else raw_inp
                original_tool_input = dict(parsed_orig) if isinstance(parsed_orig, dict) else None
                data["tool_input"] = normalize_tool_input(canonical, parsed_orig)
            if "tool_output" in data and "tool_response" not in data:
                raw_out = data["tool_output"]
                parsed_out = parse_json_payload(raw_out)
                if data.get("tool_name") == "Bash" and isinstance(raw_out, str) and not (
                    isinstance(parsed_out, dict) and "stdout" in parsed_out
                ):
                    data["tool_response"] = raw_out
                else:
                    data["tool_response"] = parsed_out
            if event is Event.PostToolUseFailure and "error" not in data:
                data["error"] = str(data.get("error_message") or "")

        if event in (Event.SubagentStart | Event.SubagentStop):
            if "agent_type" not in data and "subagent_type" in data:
                data["agent_type"] = data["subagent_type"]
            if "agent_id" not in data and "subagent_id" in data:
                data["agent_id"] = data["subagent_id"]

        session_env: dict[str, str] | None = None
        if event is Event.SessionStart:
            data.setdefault("source", "startup")
            if isinstance(session_id := data.get("session_id"), str) and session_id:
                session_env = {"CAPT_HOOK_SESSION_ID": session_id}
        elif event is Event.SessionEnd:
            data.setdefault("reason", "other")

        return NormalizedEvent(
            provider=self.provider,
            event=event,
            raw=data,
            source_event=event_name,
            original_tool_name=original_tool_name,
            original_tool_input=original_tool_input,
            session_env=session_env,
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
        normalized = self.normalize(resolved_name, raw)
        data = normalized.raw
        event = normalized.event
        raw_sid = data.get("session_id")
        ephemeral = not (isinstance(raw_sid, str) and bool(raw_sid))
        session_id = f"ephemeral-{uuid4().hex}" if ephemeral else cast(str, raw_sid)
        norm_cwd = data.get("cwd")
        explicit_cwd = norm_cwd if isinstance(norm_cwd, str) and norm_cwd else (cwd or None)
        ephemeral_cwd = explicit_cwd is None
        effective_cwd = str(reqenv.cwd()) if explicit_cwd is None else explicit_cwd
        req_id = request_id or f"cur-{uuid4().hex[:12]}"
        ts = int(time.time() * 1000) if timestamp_ms is None else timestamp_ms
        version = harness_version or (cv if isinstance(cv := raw.get("cursor_version"), str) and cv else None)
        context = build_v1_context(
            harness=self.harness_name,
            session_id=session_id,
            cwd=effective_cwd,
            timestamp_ms=ts,
            native_event=resolved_name,
            harness_version=version,
            root=root or effective_cwd,
            transcript_path=tp if isinstance(tp := data.get("transcript_path"), str) and tp else None,
            client_pid=client_pid,
            client_ppid=client_ppid,
            deadline_unix_ms=deadline_unix_ms,
            env=env,
            permission_mode=pm if isinstance(pm := data.get("permission_mode"), str) and pm else None,
            agent_id=aid if isinstance(aid := data.get("agent_id"), str) and aid else None,
            agent_type=at if isinstance(at := data.get("agent_type"), str) and at else None,
            mandatory=mandatory,
        )
        req: dict[str, Any] = {"v": PROTOCOL_VERSION, "id": req_id, "context": context}
        ask_capable = resolved_name in ASK_CAPABLE_EVENTS
        rewrite_capable = resolved_name not in ASK_CAPABLE_EVENTS
        native_tool = (
            "Shell"
            if resolved_name in ("beforeShellExecution", "afterShellExecution")
            else (rt if isinstance(rt := raw.get("tool_name"), str) and rt else normalized.original_tool_name)
        )

        match event:
            case Event.SessionStart:
                req["type"] = "session.start"
                req["source"] = str(data.get("source") or "startup")
            case Event.SessionEnd:
                req["type"] = "session.end"
                req["reason"] = str(data.get("reason") or "other")
            case Event.UserPromptSubmit:
                req["type"] = "prompt.submit"
                req["prompt"] = str(data.get("prompt") or "")
                for key in ("source", "images", "is_meta", "origin_server"):
                    if (val := data.get(key)) is not None:
                        req[key] = val
            case Event.PreToolUse:
                req["type"] = "tool.before"
                req["tool_name"] = str(data.get("tool_name") or "")
                req["tool_input"] = dict(data["tool_input"]) if isinstance(data.get("tool_input"), Mapping) else {}
                if native_tool:
                    req["native_tool_name"] = native_tool
                if isinstance(tid := data.get("tool_use_id"), str) and tid:
                    req["tool_call_id"] = tid
                req["ask_capable"] = ask_capable
                req["rewrite_capable"] = rewrite_capable
            case Event.PostToolUse | Event.PostToolUseFailure:
                req["type"] = "tool.after"
                req["tool_name"] = str(data.get("tool_name") or "")
                req["tool_input"] = dict(data["tool_input"]) if isinstance(data.get("tool_input"), Mapping) else {}
                if native_tool:
                    req["native_tool_name"] = native_tool
                if isinstance(tid := data.get("tool_use_id"), str) and tid:
                    req["tool_call_id"] = tid
                if event is Event.PostToolUseFailure:
                    req["is_error"] = True
                    req["error"] = str(data.get("error") or "")
                    req["is_interrupt"] = bool(data.get("is_interrupt", False))
                else:
                    req["is_error"] = False
                    if data.get("tool_response_redacted"):
                        req["tool_response"] = {"redacted": True}
                        req["tool_response_redacted"] = True
                    elif "tool_response" in data:
                        req["tool_response"] = data["tool_response"]
            case Event.Stop:
                req["type"] = "turn.stop"
                req["stop_hook_active"] = bool(data.get("stop_hook_active", False))
                for key in ("last_assistant_message", "outcome", "turn_id", "background_tasks", "session_crons"):
                    if (val := data.get(key)) is not None:
                        req[key] = val
            case Event.PreCompact:
                req["type"] = "compact.before"
                req["trigger"] = str(data.get("trigger") or "auto")
                if (ci := data.get("custom_instructions")) is not None:
                    req["custom_instructions"] = ci
            case Event.PermissionRequest:
                req["type"] = "permission.request"
                req["tool_name"] = str(data.get("tool_name") or "")
                req["tool_input"] = dict(data["tool_input"]) if isinstance(data.get("tool_input"), Mapping) else {}
                if native_tool:
                    req["native_tool_name"] = native_tool
                if isinstance(tid := data.get("tool_use_id"), str) and tid:
                    req["tool_call_id"] = tid
                if isinstance(suggestions := data.get("permission_suggestions"), list):
                    req["permission_suggestions"] = suggestions
            case Event.SubagentStart:
                req["type"] = "subagent.start"
                req["subagent_type"] = str(data.get("agent_type") or "")
                if isinstance(aid := data.get("agent_id"), str) and aid:
                    req["subagent_id"] = aid
                for key in ("prompt", "model"):
                    if (val := data.get(key)) is not None:
                        req[key] = val
            case Event.SubagentStop:
                req["type"] = "subagent.stop"
                req["stop_hook_active"] = bool(data.get("stop_hook_active", False))
                if isinstance(aid := data.get("agent_id"), str) and aid:
                    req["subagent_id"] = aid
                if isinstance(stype := data.get("agent_type"), str) and stype:
                    req["subagent_type"] = stype
                if isinstance(stp := data.get("agent_transcript_path"), str) and stp:
                    req["subagent_transcript_path"] = stp
                for key in ("outcome", "last_assistant_message", "background_tasks", "session_crons"):
                    if (val := data.get(key)) is not None:
                        req[key] = val
            case Event.Notification:
                req["type"] = "notification"
                req["message"] = str(data.get("message") or "")
                if isinstance(ntype := data.get("notification_type"), str) and ntype:
                    req["notification_type"] = ntype
                if isinstance(title := data.get("title"), str) and title:
                    req["title"] = title
            case _:
                raise ValueError(f"event {event.name!r} has no Protocol v1 representation")

        return V1FrontendCall(
            provider=self.provider,
            event=event,
            source_event=resolved_name,
            request=req,
            original_tool_name=normalized.original_tool_name,
            original_tool_input=normalized.original_tool_input,
            session_env=normalized.session_env,
            ephemeral_session=ephemeral,
            ephemeral_cwd=ephemeral_cwd,
            ask_capable=ask_capable,
            rewrite_capable=rewrite_capable,
        )

    def from_v1_response(self, response: Mapping[str, Any], call: V1FrontendCall) -> Envelope | None:
        resp_type = str(response["type"])
        sys_msg = response.get("system_message")
        norm_ctx = call.as_normalized({})
        envelope: dict[str, Any] | None = None

        match resp_type:
            case "tool.before.ok":
                match response.get("action"):
                    case "block":
                        reason = response.get("reason")
                        envelope = {"permission": "deny"} | (
                            {"user_message": reason, "agent_message": reason} if reason else {}
                        )
                    case "ask":
                        reason = response.get("reason")
                        perm = "ask" if call.ask_capable else "deny"
                        envelope = {"permission": perm} | (
                            {"user_message": reason, "agent_message": reason} if reason else {}
                        )
                    case "rewrite":
                        mapped = reverse_map_tool_input(
                            cast(dict[str, Any] | None, response.get("updated_input")), norm_ctx
                        )
                        ctx = response.get("additional_context")
                        envelope = (
                            {"permission": "allow"}
                            | ({"updated_input": mapped} if call.rewrite_capable else {})
                            | ({"agent_message": ctx} if isinstance(ctx, str) and ctx else {})
                        )
                    case "allow":
                        ctx = response.get("additional_context")
                        if response.get("approve") or (isinstance(ctx, str) and ctx):
                            envelope = {"permission": "allow"} | (
                                {"agent_message": ctx} if isinstance(ctx, str) and ctx else {}
                            )
            case "permission.request.ok":
                match response.get("action"):
                    case "block":
                        reason = response.get("reason")
                        envelope = {"permission": "deny"} | (
                            {"user_message": reason, "agent_message": reason} if reason else {}
                        )
                    case "allow":
                        envelope = {"permission": "allow"}
                    case "rewrite":
                        envelope = {
                            "permission": "allow",
                            "updated_input": reverse_map_tool_input(
                                cast(dict[str, Any] | None, response.get("updated_input")), norm_ctx
                            ),
                        }
                    case "fallthrough":
                        envelope = None
            case "tool.after.ok":
                if response.get("action") == "block":
                    reason = response.get("reason")
                    envelope = {"additional_context": reason} if isinstance(reason, str) and reason else None
                elif isinstance(ctx := response.get("additional_context"), str) and ctx:
                    envelope = {"additional_context": ctx}
            case "prompt.submit.ok":
                if response.get("action") == "block":
                    reason = response.get("reason")
                    envelope = {"continue": False} | ({"user_message": reason} if reason else {})
                elif isinstance(ctx := response.get("additional_context"), str) and ctx:
                    envelope = {"continue": True, "user_message": ctx}
            case "turn.stop.ok" | "subagent.stop.ok":
                if response.get("action") == "continue" and isinstance(reason := response.get("reason"), str) and reason:
                    envelope = {"followup_message": reason}
            case "compact.before.ok":
                if response.get("action") == "cancel" and isinstance(reason := response.get("reason"), str) and reason:
                    envelope = {"user_message": reason}
                elif isinstance(ctx := response.get("additional_context"), str) and ctx:
                    envelope = {"user_message": ctx}
            case "session.start.ok":
                out: dict[str, Any] = {}
                env_map = response.get("env") or call.session_env
                if isinstance(env_map, Mapping) and env_map:
                    out["env"] = dict(env_map)
                if isinstance(ctx := response.get("additional_context"), str) and ctx:
                    out["additional_context"] = ctx
                envelope = out or None
            case "subagent.start.ok":
                if response.get("action") == "block":
                    reason = response.get("reason")
                    envelope = {"decision": "deny"} | ({"reason": reason} if reason else {})
                elif isinstance(ctx := response.get("additional_context"), str) and ctx:
                    envelope = {"additional_context": ctx}
            case "session.end.ok" | "notification.ok":
                envelope = None

        if isinstance(sys_msg, str) and sys_msg:
            if envelope is None:
                return {"user_message": sys_msg}
            existing = envelope.get("user_message")
            if existing == sys_msg:
                return envelope
            combined = f"{existing}\n\n{sys_msg}" if existing else sys_msg
            return envelope | {"user_message": combined}
        return envelope

    def format_output(
        self, event: Event, result: HookResult, *, context: NormalizedEvent | None = None
    ) -> Envelope | None:
        if event is Event.ResourcePressure:
            return {"decision": "proceed"} if result.action in (Action.warn, Action.allow) else None

        if event is Event.PreToolUse:
            source = context.source_event if context is not None else "preToolUse"
            ask_capable = source in ASK_CAPABLE_EVENTS
            rewrite_capable = source not in ASK_CAPABLE_EVENTS
            match result.action:
                case Action.block:
                    permission = "ask" if result.confirm and ask_capable else "deny"
                    return {"permission": permission} | (
                        {"user_message": result.message, "agent_message": result.message} if result.message else {}
                    )
                case Action.rewrite:
                    mapped = reverse_map_tool_input(result.updated_input, context)
                    return (
                        {"permission": "allow"}
                        | ({"updated_input": mapped} if rewrite_capable else {})
                        | ({"agent_message": result.note} if result.note else {})
                    )
                case Action.warn | Action.allow:
                    return {"permission": "allow"} | ({"agent_message": result.message} if result.message else {})

        if event is Event.PermissionRequest:
            match result.action:
                case Action.block:
                    return {"permission": "deny"} | (
                        {"user_message": result.message, "agent_message": result.message} if result.message else {}
                    )
                case Action.allow:
                    return {"permission": "allow"}
                case Action.rewrite:
                    return {
                        "permission": "allow",
                        "updated_input": reverse_map_tool_input(result.updated_input, context),
                    }
                case Action.warn:
                    return None

        if event in (Event.PostToolUse | Event.PostToolUseFailure):
            return {"additional_context": result.message} if result.message else None

        if event is Event.UserPromptSubmit:
            if result.action is Action.block:
                return {"continue": False} | ({"user_message": result.message} if result.message else {})
            return {"continue": True, "user_message": result.message} if result.message else None

        if event in (Event.Stop | Event.SubagentStop):
            return (
                {"followup_message": result.message} if result.action is not Action.allow and result.message else None
            )

        if event is Event.PreCompact:
            return {"user_message": result.message} if result.message else None

        if event is Event.SessionStart:
            out: dict[str, Any] = {}
            if context is not None and context.session_env:
                out["env"] = dict(context.session_env)
            if result.message:
                out["additional_context"] = result.message
            return out or None

        if event is Event.SubagentStart:
            if result.action is Action.block:
                return {"decision": "deny"} | ({"reason": result.message} if result.message else {})
            return {"additional_context": result.message} if result.message else None

        return {"additional_context": result.message} if result.message else None

    def finalize_envelope(
        self, event: Event, envelope: Envelope | None, *, context: NormalizedEvent | None = None
    ) -> Envelope | None:
        if event is Event.SessionStart and context is not None and context.session_env:
            if envelope is None:
                return {"env": dict(context.session_env)}
            if isinstance(envelope, dict) and "env" not in envelope:
                return {"env": dict(context.session_env)} | envelope
        return envelope

    def attach_notices(self, event: Event, envelope: Envelope | None, notices: Sequence[str]) -> Envelope | None:
        if not notices:
            return envelope
        joined = "\n\n".join(notices)
        if not isinstance(envelope, dict):
            return {"user_message": joined}
        existing = envelope.get("user_message")
        combined = f"{existing}\n\n{joined}" if existing else joined
        return envelope | {"user_message": combined}

    def attribute_envelope(
        self, event: Event, raw: dict[str, Any], envelope: Envelope | None
    ) -> Envelope | None:
        return envelope

    def denies(self, envelope: Envelope | None) -> bool:
        if not isinstance(envelope, dict):
            return False
        return (
            envelope.get("permission") == "deny"
            or envelope.get("continue") is False
            or envelope.get("decision") == "deny"
        )

    def fail_open_envelope(self, event: Event, message: str) -> dict[str, Any]:
        if event is Event.PreToolUse:
            return {"permission": "allow", "user_message": message, "agent_message": message}
        if event is Event.UserPromptSubmit:
            return {"continue": True, "user_message": message}
        if event in (Event.Stop | Event.SubagentStop):
            return {"user_message": message}
        return {"additional_context": message, "user_message": message}

    def with_warning(self, event: Event, output: Envelope | None, message: str) -> Envelope:
        if not isinstance(output, dict):
            return self.fail_open_envelope(event, message)
        notice = "\n\n".join(part for part in (output.get("user_message"), message) if part)
        return output | {"user_message": notice}
