from __future__ import annotations

import json
import re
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

PI_EVENT_MAP: dict[str, Event] = {
    "tool_call": Event.PreToolUse,
    "tool_result": Event.PostToolUse,
    "tool_result_error": Event.PostToolUseFailure,
    "input": Event.UserPromptSubmit,
    "before_agent_start": Event.UserPromptSubmit,
    "agent_before_settle": Event.Stop,
    "agent_end": Event.Stop,
    "session_start": Event.SessionStart,
    "session_shutdown": Event.SessionEnd,
    "session_before_compact": Event.PreCompact,
}

CANONICAL_TO_PI_EVENT: dict[Event, str] = {
    Event.PreToolUse: "tool_call",
    Event.PostToolUse: "tool_result",
    Event.PostToolUseFailure: "tool_result_error",
    Event.UserPromptSubmit: "input",
    Event.Stop: "agent_before_settle",
    Event.SessionStart: "session_start",
    Event.SessionEnd: "session_shutdown",
    Event.PreCompact: "session_before_compact",
}

PI_TOOL_ALIASES: dict[str, str] = {
    "bash": "Bash",
    "powershell": "Bash",
    "read": "Read",
    "write": "Write",
    "edit": "Edit",
    "grep": "Grep",
    "find": "Glob",
    "ls": "LS",
}

CANONICAL_TO_PI_TOOL: dict[str, str] = {
    "Bash": "bash",
    "Read": "read",
    "Write": "write",
    "Edit": "edit",
    "MultiEdit": "edit",
    "Grep": "grep",
    "Glob": "find",
    "LS": "ls",
}

SESSION_START_REASON_MAP: dict[str, str] = {
    "startup": "startup",
    "new": "clear",
    "resume": "resume",
    "fork": "resume",
    "reload": "resume",
}

INPUT_SOURCE_MAP: dict[str, str] = {
    "interactive": "user",
    "rpc": "rpc",
    "extension": "extension",
}

PI_EXIT_CODE_SUFFIX = re.compile(r"(?:^|\n)Command exited with code (\d+)\s*$")
CLAUDE_EXIT_CODE_PREFIX = re.compile(r"\AExit code (\d+)(?:\n(.*))?\Z", re.DOTALL)


def is_pi_event(event_name: str) -> bool:
    return event_name in PI_EVENT_MAP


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


def extract_pi_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        )
    return ""


def normalize_pi_edit_span(span: Any) -> dict[str, Any]:
    if not isinstance(span, dict):
        return {}
    out = dict(span)
    if "oldText" in out and "old_string" not in out:
        out["old_string"] = out.pop("oldText")
    if "newText" in out and "new_string" not in out:
        out["new_string"] = out.pop("newText")
    return out


def reverse_pi_edit_span(span: Any) -> dict[str, Any]:
    if not isinstance(span, dict):
        return {}
    out = dict(span)
    if "old_string" in out and "oldText" not in out:
        out["oldText"] = out.pop("old_string")
    if "new_string" in out and "newText" not in out:
        out["newText"] = out.pop("new_string")
    return out


def normalize_pi_mcp_tool(raw_name: str) -> str:
    if not raw_name.startswith("mcp__"):
        return raw_name
    parts = raw_name.split("__", 2)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        return raw_name
    server, tool = parts[1], parts[2]
    if "-" not in server and "_" in server and not server.startswith("plugin_"):
        return f"mcp__{server.replace('_', '-')}__{tool}"
    return raw_name


def to_pi_mcp_tool(tool_name: str) -> str:
    if not tool_name.startswith("mcp__"):
        return tool_name
    parts = tool_name.split("__", 2)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        return tool_name
    server, tool = parts[1], parts[2]
    if "-" in server and "_" not in server:
        return f"mcp__{server.replace('-', '_')}__{tool}"
    return tool_name


def normalize_pi_tool(raw_name: str, raw_input: Any) -> tuple[str, dict[str, Any]]:
    canonical = PI_TOOL_ALIASES.get(raw_name) or normalize_pi_mcp_tool(raw_name)
    parsed = parse_json_payload(raw_input) if isinstance(raw_input, str) else raw_input
    if not isinstance(parsed, dict):
        return canonical, {}
    inp: dict[str, Any] = dict(parsed)
    if canonical in ("Read", "Write"):
        if "path" in inp and "file_path" not in inp:
            inp["file_path"] = inp.pop("path")
        return canonical, inp
    if canonical == "Edit":
        if "path" in inp and "file_path" not in inp:
            inp["file_path"] = inp.pop("path")
        raw_edits = inp.get("edits")
        if isinstance(raw_edits, list) and len(raw_edits) == 1 and isinstance(raw_edits[0], dict):
            span = normalize_pi_edit_span(raw_edits[0])
            inp.pop("edits")
            inp.update(span)
            return "Edit", inp
        if isinstance(raw_edits, list):
            inp["edits"] = [normalize_pi_edit_span(item) for item in raw_edits]
            return "MultiEdit", inp
        if "oldText" in inp and "old_string" not in inp:
            inp["old_string"] = inp.pop("oldText")
        if "newText" in inp and "new_string" not in inp:
            inp["new_string"] = inp.pop("newText")
        return "Edit", inp
    if canonical == "Grep":
        if "ignoreCase" in inp and "-i" not in inp:
            inp["-i"] = inp.pop("ignoreCase")
        if "context" in inp and "-C" not in inp:
            inp["-C"] = inp.pop("context")
        if "limit" in inp and "head_limit" not in inp:
            inp["head_limit"] = inp.pop("limit")
        return canonical, inp
    return canonical, inp


def reverse_map_pi_tool_input(updated: dict[str, Any] | None, context: NormalizedEvent | None) -> dict[str, Any]:
    if updated is None:
        return {}
    if context is None:
        return dict(updated)
    orig = context.original_tool_input or {}
    orig_tool = context.original_tool_name
    mapped = dict(updated)
    uses_path = orig_tool in ("read", "write", "edit") or ("path" in orig and "file_path" not in orig)
    if uses_path and "file_path" in mapped:
        mapped["path"] = mapped.pop("file_path")
    if orig_tool == "edit":
        if "edits" in orig:
            if isinstance(raw_edits := mapped.get("edits"), list):
                mapped["edits"] = [reverse_pi_edit_span(item) for item in raw_edits]
            elif "old_string" in mapped or "new_string" in mapped:
                span = {"oldText": mapped.pop("old_string", ""), "newText": mapped.pop("new_string", "")}
                mapped["edits"] = [span]
        else:
            if "old_string" in mapped:
                mapped["oldText"] = mapped.pop("old_string")
            if "new_string" in mapped:
                mapped["newText"] = mapped.pop("new_string")
    if orig_tool == "grep":
        if "-i" in mapped:
            mapped["ignoreCase"] = mapped.pop("-i")
        if "-C" in mapped:
            mapped["context"] = mapped.pop("-C")
        if "head_limit" in mapped:
            mapped["limit"] = mapped.pop("head_limit")
    return mapped


def extract_pi_exit_code(raw: Mapping[str, Any]) -> int | None:
    structured = raw.get("structuredContent")
    if isinstance(structured, Mapping) and isinstance(code := structured.get("exit_code"), int) and not isinstance(
        code, bool
    ):
        return code
    details = raw.get("details")
    if isinstance(details, Mapping) and isinstance(code := details.get("exitCode"), int) and not isinstance(code, bool):
        return code
    text = extract_pi_content_text(raw.get("content"))
    if match := PI_EXIT_CODE_SUFFIX.search(text):
        return int(match.group(1))
    return None


def normalize_pi_tool_response(canonical_tool: str, raw: dict[str, Any]) -> Any:
    text = extract_pi_content_text(raw.get("content"))
    if canonical_tool == "Bash":
        structured = raw.get("structuredContent")
        output = (
            structured.get("output")
            if isinstance(structured, dict) and isinstance(structured.get("output"), str)
            else text
        )
        return {"stdout": output, "stderr": "", "interrupted": False}
    if raw.get("structuredContent") is not None:
        return raw["structuredContent"]
    return parse_json_payload(text)


def normalize_pi_tool_error(canonical_tool: str, raw: dict[str, Any]) -> str:
    text = extract_pi_content_text(raw.get("content")) if "content" in raw else str(raw.get("error") or "")
    if canonical_tool != "Bash" or text.startswith("Exit code "):
        return text
    exit_code = extract_pi_exit_code(raw)
    if exit_code is None:
        return text
    return f"Exit code {exit_code}\n{text}" if text else f"Exit code {exit_code}"


def to_pi_wire(event: Event, raw: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    source_event = CANONICAL_TO_PI_EVENT.get(event, event.name)
    wire: dict[str, Any] = dict(raw)
    if "session_id" in wire:
        wire["sessionId"] = wire.pop("session_id")
    if "transcript_path" in wire:
        wire["sessionFile"] = wire.pop("transcript_path")
    if "tool_use_id" in wire:
        wire["toolCallId"] = wire.pop("tool_use_id")
    if isinstance(tool_name := wire.pop("tool_name", None), str):
        wire["toolName"] = CANONICAL_TO_PI_TOOL.get(tool_name) or to_pi_mcp_tool(tool_name)
        if isinstance(inp := wire.pop("tool_input", None), dict):
            pi_inp = dict(inp)
            if tool_name in ("Read", "Write") and "file_path" in pi_inp and "path" not in pi_inp:
                pi_inp["path"] = pi_inp.pop("file_path")
            elif tool_name == "Edit":
                if "file_path" in pi_inp and "path" not in pi_inp:
                    pi_inp["path"] = pi_inp.pop("file_path")
                if "old_string" in pi_inp or "new_string" in pi_inp:
                    pi_inp["edits"] = [
                        {"oldText": pi_inp.pop("old_string", ""), "newText": pi_inp.pop("new_string", "")}
                    ]
            elif tool_name == "MultiEdit":
                if "file_path" in pi_inp and "path" not in pi_inp:
                    pi_inp["path"] = pi_inp.pop("file_path")
                if isinstance(edits := pi_inp.get("edits"), list):
                    pi_inp["edits"] = [reverse_pi_edit_span(e) for e in edits]
            elif tool_name == "Grep":
                if "-i" in pi_inp and "ignoreCase" not in pi_inp:
                    pi_inp["ignoreCase"] = pi_inp.pop("-i")
                if "-C" in pi_inp and "context" not in pi_inp:
                    pi_inp["context"] = pi_inp.pop("-C")
                if "head_limit" in pi_inp and "limit" not in pi_inp:
                    pi_inp["limit"] = pi_inp.pop("head_limit")
            wire["input"] = pi_inp
    if "tool_response" in wire:
        resp = wire.pop("tool_response")
        if isinstance(resp, dict) and "stdout" in resp:
            text = str(resp["stdout"])
        elif isinstance(resp, str):
            text = resp
        else:
            text = json.dumps(resp)
        wire["content"] = [{"type": "text", "text": text}]
        wire["isError"] = False
    if event is Event.PostToolUseFailure:
        wire["isError"] = True
        if isinstance(err := wire.pop("error", None), str):
            if match := CLAUDE_EXIT_CODE_PREFIX.match(err):
                code = int(match.group(1))
                body = match.group(2) or ""
                suffix = f"Command exited with code {code}"
                wire["content"] = [{"type": "text", "text": f"{body}\n\n{suffix}" if body else suffix}]
                wire["structuredContent"] = {"exit_code": code, "output": body}
            else:
                wire["content"] = [{"type": "text", "text": err}]
    if event is Event.UserPromptSubmit:
        if "prompt" in wire:
            wire["text"] = wire.pop("prompt")
        if wire.get("source") == "user":
            wire["source"] = "interactive"
    if event is Event.SessionStart and "source" in wire:
        src = wire.pop("source")
        wire["reason"] = "new" if src == "clear" else src
    return source_event, wire


class PiAdapter:
    """Harness adapter for the pi coding agent (``@earendil-works/pi-coding-agent``)."""

    provider: Provider = "pi"
    harness_name: HarnessName = "pi"

    def resolve_event(self, event_name: str) -> Event:
        if (mapped := PI_EVENT_MAP.get(event_name)) is not None:
            return mapped
        return Event[event_name]

    def normalize(self, event_name: str, raw: dict[str, Any]) -> NormalizedEvent:
        event = self.resolve_event(event_name)
        if event_name == "tool_result" and raw.get("isError") is True:
            event = Event.PostToolUseFailure
        data: dict[str, Any] = dict(raw)

        sid = (
            data.get("session_id")
            or data.get("sessionId")
            or reqenv.getenv("PI_SESSION_ID")
            or reqenv.getenv("CAPT_HOOK_SESSION_ID")
        )
        if isinstance(sid, str) and sid:
            data["session_id"] = sid

        if not data.get("cwd"):
            if proj := reqenv.getenv("PI_PROJECT_DIR") or reqenv.getenv("CLAUDE_PROJECT_DIR"):
                data["cwd"] = proj

        if not data.get("transcript_path"):
            if isinstance(sf := data.get("sessionFile"), str) and sf:
                data["transcript_path"] = sf
            elif sf_env := reqenv.getenv("PI_SESSION_FILE"):
                data["transcript_path"] = sf_env

        if "tool_use_id" not in data and isinstance(tid := data.get("toolCallId"), str) and tid:
            data["tool_use_id"] = tid

        original_tool_name: str | None = None
        original_tool_input: dict[str, Any] | None = None

        if event in TOOL_EVENTS or event is Event.PermissionRequest:
            raw_tool = data.get("toolName") if "toolName" in data else data.get("tool_name")
            if isinstance(raw_tool, str):
                original_tool_name = raw_tool
                raw_inp = data.get("input") if "input" in data else data.get("tool_input")
                parsed_orig = parse_json_payload(raw_inp) if isinstance(raw_inp, str) else raw_inp
                original_tool_input = dict(parsed_orig) if isinstance(parsed_orig, dict) else None
                canonical, normalized_inp = normalize_pi_tool(raw_tool, parsed_orig)
                data["tool_name"] = canonical
                data["tool_input"] = normalized_inp
            if event is Event.PostToolUse and "tool_response" not in data and "content" in data:
                data["tool_response"] = normalize_pi_tool_response(str(data.get("tool_name") or ""), data)
            if event is Event.PostToolUseFailure and "error" not in data:
                data["error"] = normalize_pi_tool_error(str(data.get("tool_name") or ""), data)

        if event is Event.UserPromptSubmit:
            if "prompt" not in data:
                if isinstance(text := data.get("text"), str):
                    data["prompt"] = text
                elif isinstance(msg := data.get("message"), dict):
                    data["prompt"] = extract_pi_content_text(msg.get("content"))
            if isinstance(src := data.get("source"), str) and src in INPUT_SOURCE_MAP:
                data["source"] = INPUT_SOURCE_MAP[src]

        if event is Event.SessionStart:
            raw_reason = data.get("reason")
            if "source" not in data:
                data["source"] = (
                    SESSION_START_REASON_MAP.get(str(raw_reason), str(raw_reason)) if raw_reason else "startup"
                )
        elif event is Event.SessionEnd:
            data.setdefault("reason", "other")
        elif event is Event.Stop:
            data.setdefault("stop_hook_active", bool(data.get("stopHookActive", False)))

        return NormalizedEvent(
            provider=self.provider,
            event=event,
            raw=data,
            source_event=event_name,
            original_tool_name=original_tool_name,
            original_tool_input=original_tool_input,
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
        normalized = self.normalize(event_name, raw)
        data = normalized.raw
        event = normalized.event
        raw_sid = data.get("session_id")
        ephemeral = not (isinstance(raw_sid, str) and bool(raw_sid))
        session_id = f"ephemeral-{uuid4().hex}" if ephemeral else cast(str, raw_sid)
        norm_cwd = data.get("cwd")
        ephemeral_cwd = not (isinstance(norm_cwd, str) and bool(norm_cwd))
        effective_cwd = (cwd or str(reqenv.cwd())) if ephemeral_cwd else cast(str, norm_cwd)
        req_id = request_id or f"pi-{uuid4().hex[:12]}"
        ts = int(time.time() * 1000) if timestamp_ms is None else timestamp_ms
        context = build_v1_context(
            harness="pi",
            session_id=session_id,
            cwd=effective_cwd,
            timestamp_ms=ts,
            native_event=event_name,
            harness_version=harness_version,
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

        match event:
            case Event.SessionStart:
                req["type"] = "session.start"
                req["source"] = str(data.get("source") or "startup")
                if isinstance(prev := raw.get("previousSessionFile"), str):
                    req["previous_session_file"] = prev
            case Event.SessionEnd:
                req["type"] = "session.end"
                req["reason"] = str(data.get("reason") or "other")
                if isinstance(target := raw.get("targetSessionFile"), str):
                    req["target_session_file"] = target
            case Event.UserPromptSubmit:
                req["type"] = "prompt.submit"
                req["prompt"] = str(data.get("prompt") or "")
                if isinstance(src := data.get("source"), str) and src:
                    req["source"] = src
                for key in ("images", "streaming_behavior", "is_meta", "origin_server"):
                    if (val := data.get(key)) is not None:
                        req[key] = val
            case Event.PreToolUse:
                req["type"] = "tool.before"
                req["tool_name"] = str(data.get("tool_name") or "")
                req["tool_input"] = dict(data["tool_input"]) if isinstance(data.get("tool_input"), Mapping) else {}
                if normalized.original_tool_name:
                    req["native_tool_name"] = normalized.original_tool_name
                if isinstance(tid := data.get("tool_use_id"), str) and tid:
                    req["tool_call_id"] = tid
                    req["parent_tool_call_id"] = raw.get("parentToolCallId")
                req["ask_capable"] = True
                req["rewrite_capable"] = True
            case Event.PostToolUse | Event.PostToolUseFailure:
                req["type"] = "tool.after"
                req["tool_name"] = str(data.get("tool_name") or "")
                req["tool_input"] = dict(data["tool_input"]) if isinstance(data.get("tool_input"), Mapping) else {}
                if normalized.original_tool_name:
                    req["native_tool_name"] = normalized.original_tool_name
                if isinstance(tid := data.get("tool_use_id"), str) and tid:
                    req["tool_call_id"] = tid
                    req["parent_tool_call_id"] = raw.get("parentToolCallId")
                if isinstance(content := raw.get("content"), list):
                    req["content"] = content
                if "structuredContent" in raw and raw["structuredContent"] is not None:
                    req["structured_content"] = raw["structuredContent"]
                if "details" in raw and raw["details"] is not None:
                    req["details"] = raw["details"]
                if (exit_code := extract_pi_exit_code(raw)) is not None:
                    req["exit_code"] = exit_code
                if isinstance(dur := raw.get("durationMs"), int | float) and not isinstance(dur, bool):
                    req["duration_ms"] = dur
                if event is Event.PostToolUseFailure:
                    req["is_error"] = True
                    req["error"] = str(data.get("error") or "")
                    req["is_interrupt"] = bool(data.get("is_interrupt", False))
                else:
                    req["is_error"] = False
                    if "tool_response" in data:
                        req["tool_response"] = data["tool_response"]
            case Event.Stop:
                req["type"] = "turn.stop"
                req["stop_hook_active"] = bool(data.get("stop_hook_active", False))
                for key in ("outcome", "last_assistant_message", "turn_id", "background_tasks", "session_crons"):
                    if (val := data.get(key)) is not None:
                        req[key] = val
            case Event.PreCompact:
                req["type"] = "compact.before"
                req["trigger"] = str(raw.get("reason") or data.get("trigger") or "auto")
                if (ci := raw.get("customInstructions") or data.get("custom_instructions")) is not None:
                    req["custom_instructions"] = ci
                if isinstance(wr := raw.get("willRetry"), bool):
                    req["will_retry"] = wr
                if isinstance(tb := raw.get("tokensBefore"), int) and not isinstance(tb, bool):
                    req["tokens_before"] = tb
                if isinstance(fk := raw.get("firstKeptEntryId"), str) and fk:
                    req["first_kept_entry_id"] = fk
            case Event.PermissionRequest:
                req["type"] = "permission.request"
                req["tool_name"] = str(data.get("tool_name") or "")
                req["tool_input"] = dict(data["tool_input"]) if isinstance(data.get("tool_input"), Mapping) else {}
                if normalized.original_tool_name:
                    req["native_tool_name"] = normalized.original_tool_name
                if isinstance(tid := data.get("tool_use_id"), str) and tid:
                    req["tool_call_id"] = tid
            case Event.SubagentStart:
                req["type"] = "subagent.start"
                req["subagent_type"] = str(data.get("agent_type") or "")
                if isinstance(aid := data.get("agent_id"), str) and aid:
                    req["subagent_id"] = aid
            case Event.SubagentStop:
                req["type"] = "subagent.stop"
                req["stop_hook_active"] = bool(data.get("stop_hook_active", False))
                if isinstance(aid := data.get("agent_id"), str) and aid:
                    req["subagent_id"] = aid
                if isinstance(stype := data.get("agent_type"), str) and stype:
                    req["subagent_type"] = stype
                for key in ("outcome", "last_assistant_message", "background_tasks", "session_crons"):
                    if (val := data.get(key)) is not None:
                        req[key] = val
            case Event.Notification:
                req["type"] = "notification"
                req["message"] = str(data.get("message") or "")
            case _:
                raise ValueError(f"event {event.name!r} has no Protocol v1 representation")

        return V1FrontendCall(
            provider=self.provider,
            event=event,
            source_event=event_name,
            request=req,
            original_tool_name=normalized.original_tool_name,
            original_tool_input=normalized.original_tool_input,
            ephemeral_session=ephemeral,
            ephemeral_cwd=ephemeral_cwd,
            ask_capable=True,
            rewrite_capable=True,
        )

    def from_v1_response(self, response: Mapping[str, Any], call: V1FrontendCall) -> Envelope | None:
        resp_type = str(response["type"])
        sys_msg = response.get("system_message")
        norm_ctx = call.as_normalized({})
        envelope: dict[str, Any] | None = None

        match resp_type:
            case "tool.before.ok":
                match response.get("action"):
                    case "block" | "ask":
                        reason = response.get("reason")
                        envelope = {"block": True} | ({"reason": reason} if reason else {})
                    case "rewrite":
                        mapped = reverse_map_pi_tool_input(
                            cast(dict[str, Any] | None, response.get("updated_input")), norm_ctx
                        )
                        ctx = response.get("additional_context")
                        envelope = {"updatedInput": mapped} | (
                            {"additionalContext": ctx} if isinstance(ctx, str) and ctx else {}
                        )
                    case "allow":
                        if isinstance(ctx := response.get("additional_context"), str) and ctx:
                            envelope = {"additionalContext": ctx}
            case "tool.after.ok":
                match response.get("action"):
                    case "block":
                        reason = response.get("reason")
                        envelope = {"block": True} | (
                            {"reason": reason, "additionalContext": reason} if reason else {}
                        )
                    case "replace":
                        envelope = {"content": response["replacement_content"]}
                        if "replacement_structured_content" in response:
                            envelope["structuredContent"] = response["replacement_structured_content"]
                        if "replacement_details" in response:
                            envelope["details"] = response["replacement_details"]
                        if "replacement_is_error" in response:
                            envelope["isError"] = response["replacement_is_error"]
                        if isinstance(ctx := response.get("additional_context"), str) and ctx:
                            envelope["additionalContext"] = ctx
                    case "allow":
                        if isinstance(ctx := response.get("additional_context"), str) and ctx:
                            envelope = {"additionalContext": ctx}
            case "prompt.submit.ok":
                match response.get("action"):
                    case "block":
                        reason = response.get("reason")
                        envelope = {"block": True} | ({"reason": reason} if reason else {})
                    case "transform":
                        envelope = {"transformedPrompt": response["transformed_prompt"]}
                        if isinstance(ctx := response.get("additional_context"), str) and ctx:
                            envelope["additionalContext"] = ctx
                    case "allow":
                        if isinstance(ctx := response.get("additional_context"), str) and ctx:
                            envelope = {"additionalContext": ctx}
            case "turn.stop.ok" | "subagent.stop.ok":
                if response.get("action") == "continue":
                    reason = response.get("reason")
                    envelope = {"block": True, "continue": True} | ({"reason": reason} if reason else {})
            case "compact.before.ok":
                match response.get("action"):
                    case "cancel":
                        reason = response.get("reason")
                        envelope = {"cancel": True} | ({"reason": reason} if reason else {})
                    case "replace":
                        envelope = {"compaction": response["compaction"]}
                        if isinstance(ctx := response.get("additional_context"), str) and ctx:
                            envelope["additionalContext"] = ctx
                    case "allow":
                        if isinstance(ctx := response.get("additional_context"), str) and ctx:
                            envelope = {"additionalContext": ctx}
            case "permission.request.ok":
                match response.get("action"):
                    case "block":
                        reason = response.get("reason")
                        envelope = {"block": True} | ({"reason": reason} if reason else {})
                    case "rewrite":
                        envelope = {
                            "updatedInput": reverse_map_pi_tool_input(
                                cast(dict[str, Any] | None, response.get("updated_input")), norm_ctx
                            )
                        }
                    case "allow":
                        envelope = {"allow": True}
                    case "fallthrough":
                        envelope = None
            case "session.start.ok":
                out: dict[str, Any] = {}
                if isinstance(ctx := response.get("additional_context"), str) and ctx:
                    out["additionalContext"] = ctx
                if isinstance(env_map := response.get("env"), Mapping) and env_map:
                    out["env"] = dict(env_map)
                envelope = out or None
            case "subagent.start.ok":
                if response.get("action") == "block":
                    reason = response.get("reason")
                    envelope = {"block": True} | ({"reason": reason} if reason else {})
                elif isinstance(ctx := response.get("additional_context"), str) and ctx:
                    envelope = {"additionalContext": ctx}
            case "session.end.ok" | "notification.ok":
                envelope = None

        if isinstance(sys_msg, str) and sys_msg:
            return (envelope or {}) | {"systemMessage": sys_msg}
        return envelope

    def format_output(
        self, event: Event, result: HookResult, *, context: NormalizedEvent | None = None
    ) -> Envelope | None:
        if event is Event.ResourcePressure:
            return {"decision": "proceed"} if result.action in (Action.warn, Action.allow) else None

        if event is Event.PreToolUse:
            match result.action:
                case Action.block:
                    return {"block": True} | ({"reason": result.message} if result.message else {})
                case Action.rewrite:
                    mapped = reverse_map_pi_tool_input(result.updated_input, context)
                    return {"updatedInput": mapped} | ({"additionalContext": result.note} if result.note else {})
                case Action.warn | Action.allow:
                    return {"additionalContext": result.message} if result.message else None

        if event in (Event.PostToolUse | Event.PostToolUseFailure):
            if result.action is Action.block:
                return {"block": True} | (
                    {"reason": result.message, "additionalContext": result.message} if result.message else {}
                )
            return {"additionalContext": result.message} if result.message else None

        if event is Event.UserPromptSubmit:
            if result.action is Action.block:
                return {"block": True} | ({"reason": result.message} if result.message else {})
            return {"additionalContext": result.message} if result.message else None

        if event in (Event.Stop | Event.SubagentStop):
            if result.action is Action.allow:
                return None
            return {"block": True, "continue": True} | ({"reason": result.message} if result.message else {})

        if event is Event.PreCompact:
            if result.action is Action.block:
                return {"cancel": True} | ({"reason": result.message} if result.message else {})
            return {"additionalContext": result.message} if result.message else None

        if event is Event.PermissionRequest:
            match result.action:
                case Action.block:
                    return {"block": True} | ({"reason": result.message} if result.message else {})
                case Action.rewrite:
                    return {"updatedInput": reverse_map_pi_tool_input(result.updated_input, context)}
                case Action.allow:
                    return {"allow": True}
                case Action.warn:
                    return None

        return {"additionalContext": result.message} if result.message else None

    def finalize_envelope(
        self, event: Event, envelope: Envelope | None, *, context: NormalizedEvent | None = None
    ) -> Envelope | None:
        return envelope

    def attach_notices(self, event: Event, envelope: Envelope | None, notices: Sequence[str]) -> Envelope | None:
        if not notices:
            return envelope
        joined = "\n\n".join(notices)
        if not isinstance(envelope, dict):
            return {"systemMessage": joined}
        existing = envelope.get("systemMessage")
        combined = f"{existing}\n\n{joined}" if existing else joined
        return envelope | {"systemMessage": combined}

    def attribute_envelope(
        self, event: Event, raw: dict[str, Any], envelope: Envelope | None
    ) -> Envelope | None:
        return envelope

    def denies(self, envelope: Envelope | None) -> bool:
        if not isinstance(envelope, dict):
            return False
        return envelope.get("block") is True or envelope.get("cancel") is True

    def fail_open_envelope(self, event: Event, message: str) -> dict[str, Any]:
        if event in (Event.Stop | Event.SubagentStop):
            return {"systemMessage": message}
        return {"additionalContext": message, "systemMessage": message}

    def with_warning(self, event: Event, output: Envelope | None, message: str) -> Envelope:
        if not isinstance(output, dict):
            return self.fail_open_envelope(event, message)
        notice = "\n\n".join(part for part in (output.get("systemMessage"), message) if part)
        return output | {"systemMessage": notice}
