from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from captain_hook.envelopes import Envelope
from captain_hook.harness.registry import NormalizedEvent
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


def normalize_pi_tool(raw_name: str, raw_input: Any) -> tuple[str, dict[str, Any]]:
    canonical = PI_TOOL_ALIASES.get(raw_name, raw_name)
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
    if context is None or context.original_tool_input is None:
        return dict(updated)
    orig = context.original_tool_input
    orig_tool = context.original_tool_name
    mapped = dict(updated)
    if "path" in orig and "file_path" not in orig and "file_path" in mapped:
        mapped["path"] = mapped.pop("file_path")
    if orig_tool == "edit":
        if "edits" in orig:
            if isinstance(raw_edits := mapped.get("edits"), list):
                mapped["edits"] = [reverse_pi_edit_span(item) for item in raw_edits]
            elif "old_string" in mapped or "new_string" in mapped:
                span = {"oldText": mapped.pop("old_string", ""), "newText": mapped.pop("new_string", "")}
                mapped["edits"] = [span]
        else:
            if "oldText" in orig and "old_string" in mapped:
                mapped["oldText"] = mapped.pop("old_string")
            if "newText" in orig and "new_string" in mapped:
                mapped["newText"] = mapped.pop("new_string")
    if orig_tool == "grep":
        if "ignoreCase" in orig and "-i" in mapped:
            mapped["ignoreCase"] = mapped.pop("-i")
        if "context" in orig and "-C" in mapped:
            mapped["context"] = mapped.pop("-C")
        if "limit" in orig and "head_limit" in mapped:
            mapped["limit"] = mapped.pop("head_limit")
    return mapped


def normalize_pi_tool_response(canonical_tool: str, raw: dict[str, Any]) -> Any:
    text = extract_pi_content_text(raw.get("content"))
    if canonical_tool == "Bash":
        structured = raw.get("structuredContent")
        output = structured.get("output") if isinstance(structured, dict) and isinstance(structured.get("output"), str) else text
        return {"stdout": output, "stderr": "", "interrupted": False}
    if raw.get("structuredContent") is not None:
        return raw["structuredContent"]
    return parse_json_payload(text)


def normalize_pi_tool_error(canonical_tool: str, raw: dict[str, Any]) -> str:
    text = extract_pi_content_text(raw.get("content")) if "content" in raw else str(raw.get("error") or "")
    if canonical_tool != "Bash" or text.startswith("Exit code "):
        return text
    exit_code: int | None = None
    structured = raw.get("structuredContent")
    if isinstance(structured, dict) and isinstance(code := structured.get("exit_code"), int):
        exit_code = code
    elif isinstance(details := raw.get("details"), dict) and isinstance(code := details.get("exitCode"), int):
        exit_code = code
    elif match := PI_EXIT_CODE_SUFFIX.search(text):
        exit_code = int(match.group(1))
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
        wire["toolName"] = CANONICAL_TO_PI_TOOL.get(tool_name, tool_name)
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
