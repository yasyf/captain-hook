from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, cast

from captain_hook.types import Action, Event, HookResult

if TYPE_CHECKING:
    from captain_hook.harness.registry import V1FrontendCall
    from captain_hook.util.reqenv import Provider
    from captain_hook.worker.protocol import GuardCompletion

PROTOCOL_VERSION = 1

EVENT_TIMEOUT_MS: dict[str, int] = {
    "session.start": 10_000,
    "prompt.submit": 10_000,
    "tool.after": 10_000,
    "subagent.start": 10_000,
    "subagent.stop": 10_000,
    "session.end": 2_000,
    "notification": 2_000,
    "tool.before": 30_000,
    "turn.stop": 30_000,
    "compact.before": 30_000,
    "permission.request": 300_000,
}


def default_timeout_ms(msg_type: str) -> int:
    return EVENT_TIMEOUT_MS.get(msg_type, 30_000)


def resolve_deadline_unix_ms(
    msg_type: str,
    deadline_unix_ms: int | None,
    *,
    now_ms: int | None = None,
) -> int:
    if deadline_unix_ms and deadline_unix_ms > 0:
        return int(deadline_unix_ms)
    base_ms = int(time.time() * 1000) if now_ms is None else now_ms
    return base_ms + default_timeout_ms(msg_type)


type HarnessName = Literal["pi", "claude-code", "cursor-ide", "cursor-cloud", "cursor-cli", "codex"]

type ErrorCode = Literal[
    "unsupported_version",
    "invalid_json",
    "invalid_request",
    "frame_too_large",
    "unknown_type",
    "unknown_tool",
    "timeout",
    "cancelled",
    "session_mismatch",
    "session_closing",
    "delivery_failed",
    "overloaded",
    "internal_error",
]

HARNESS_NAMES: frozenset[str] = frozenset({"pi", "claude-code", "cursor-ide", "cursor-cloud", "cursor-cli", "codex"})

HARNESS_TO_PROVIDER: dict[str, Provider] = {
    "pi": "pi",
    "claude-code": "claude",
    "codex": "codex",
    "cursor-ide": "cursor",
    "cursor-cli": "cursor",
    "cursor-cloud": "cursor_cloud",
}

PROVIDER_TO_HARNESS: dict[Provider, HarnessName] = {
    "pi": "pi",
    "claude": "claude-code",
    "codex": "codex",
    "cursor": "cursor-ide",
    "cursor_cloud": "cursor-cloud",
}

V1_EVENT_MAP: dict[str, Event] = {
    "session.start": Event.SessionStart,
    "session.end": Event.SessionEnd,
    "prompt.submit": Event.UserPromptSubmit,
    "tool.before": Event.PreToolUse,
    "tool.after": Event.PostToolUse,
    "turn.stop": Event.Stop,
    "compact.before": Event.PreCompact,
    "permission.request": Event.PermissionRequest,
    "subagent.start": Event.SubagentStart,
    "subagent.stop": Event.SubagentStop,
    "notification": Event.Notification,
}

EVENT_TO_V1_TYPE: dict[Event, str] = {
    Event.SessionStart: "session.start",
    Event.SessionEnd: "session.end",
    Event.UserPromptSubmit: "prompt.submit",
    Event.PreToolUse: "tool.before",
    Event.PostToolUse: "tool.after",
    Event.PostToolUseFailure: "tool.after",
    Event.Stop: "turn.stop",
    Event.PreCompact: "compact.before",
    Event.PermissionRequest: "permission.request",
    Event.SubagentStart: "subagent.start",
    Event.SubagentStop: "subagent.stop",
    Event.Notification: "notification",
}

V1_EVENT_TYPES: frozenset[str] = frozenset(V1_EVENT_MAP)
V1_SUPPORTED_EVENTS: Event = (
    Event.SessionStart
    | Event.SessionEnd
    | Event.UserPromptSubmit
    | Event.PreToolUse
    | Event.PostToolUse
    | Event.PostToolUseFailure
    | Event.Stop
    | Event.PreCompact
    | Event.PermissionRequest
    | Event.SubagentStart
    | Event.SubagentStop
    | Event.Notification
)


def is_v1_event(event_type: str) -> bool:
    return event_type in V1_EVENT_TYPES


def resolve_v1_event(msg: Mapping[str, Any]) -> Event:
    """Map one Protocol v1 neutral event request onto the DSL's ``Event`` enum."""
    event_type = msg.get("type")
    if not isinstance(event_type, str) or (mapped := V1_EVENT_MAP.get(event_type)) is None:
        raise KeyError(f"unsupported v1 event type: {event_type!r}")
    if event_type == "tool.after" and msg.get("is_error") is True:
        return Event.PostToolUseFailure
    return mapped


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def build_error(
    code: ErrorCode,
    message: str,
    *,
    request_id: str | None = None,
    retryable: bool = False,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    frame: dict[str, Any] = {
        "v": PROTOCOL_VERSION,
        "type": "error",
        "code": code,
        "message": message,
    }
    if request_id:
        frame["id"] = request_id
    if retryable:
        frame["retryable"] = True
    if details is not None:
        frame["details"] = details
    return frame


def _content_blocks_to_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence):
        return "\n".join(
            block["text"]
            for block in content
            if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str)
        )
    return ""


def v1_request_to_dsl_raw(
    msg: Mapping[str, Any] | V1FrontendCall,
    *,
    ephemeral_session: bool = False,
    ephemeral_cwd: bool = False,
    agent_transcript_path: str | None = None,
    omitted_fields: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Translate a validated Protocol v1 event request into the canonical DSL ``raw`` dict."""
    if not isinstance(msg, Mapping):
        ephemeral_session = msg.ephemeral_session
        ephemeral_cwd = msg.ephemeral_cwd
        agent_transcript_path = msg.agent_transcript_path
        omitted_fields = msg.omitted_fields
        msg = msg.request
    ctx = cast(Mapping[str, Any], msg["context"])
    raw: dict[str, Any] = {} if ephemeral_cwd else {"cwd": ctx["cwd"]}
    if not ephemeral_session:
        raw["session_id"] = ctx["session_id"]
    if isinstance(tp := ctx.get("transcript_path"), str) and tp:
        raw["transcript_path"] = tp
    if agent_transcript_path:
        raw["agent_transcript_path"] = agent_transcript_path
    if isinstance(pm := ctx.get("permission_mode"), str) and pm:
        raw["permission_mode"] = pm
    raw_env = ctx.get("env")
    pi_env: Mapping[str, Any] = (
        cast(Mapping[str, Any], raw_env) if ctx.get("harness") == "pi" and isinstance(raw_env, Mapping) else {}
    )
    if isinstance(agent_id := ctx.get("agent_id") or pi_env.get("PI_AGENT_ID"), str) and agent_id:
        raw["agent_id"] = agent_id
    if isinstance(agent_type := ctx.get("agent_type") or pi_env.get("PI_AGENT_TYPE"), str) and agent_type:
        raw["agent_type"] = agent_type

    match cast(str, msg["type"]):
        case "session.start":
            raw["source"] = msg["source"]
            if (prev := msg.get("previous_session_file")) is not None:
                raw["previous_session_file"] = prev
        case "session.end":
            raw["reason"] = msg["reason"]
            if (target := msg.get("target_session_file")) is not None:
                raw["target_session_file"] = target
        case "prompt.submit":
            raw["prompt"] = msg["prompt"]
            for key in ("source", "images", "streaming_behavior", "is_meta", "origin_server"):
                if (val := msg.get(key)) is not None:
                    raw[key] = val
        case "tool.before":
            if msg.get("tool_name"):
                raw["tool_name"] = msg["tool_name"]
            raw["tool_input"] = dict(cast(Mapping[str, Any], msg["tool_input"]))
            if isinstance(call_id := msg.get("tool_call_id"), str) and call_id:
                raw["tool_use_id"] = call_id
            if isinstance(parent_id := msg.get("parent_tool_call_id"), str) and parent_id:
                raw["parent_tool_call_id"] = parent_id
            if isinstance(native := msg.get("native_tool_name"), str) and native:
                raw["native_tool_name"] = native
        case "tool.after":
            if msg.get("tool_name"):
                raw["tool_name"] = msg["tool_name"]
            raw["tool_input"] = dict(cast(Mapping[str, Any], msg["tool_input"]))
            if isinstance(call_id := msg.get("tool_call_id"), str) and call_id:
                raw["tool_use_id"] = call_id
            if isinstance(parent_id := msg.get("parent_tool_call_id"), str) and parent_id:
                raw["parent_tool_call_id"] = parent_id
            if isinstance(native := msg.get("native_tool_name"), str) and native:
                raw["native_tool_name"] = native
            if msg["is_error"]:
                err = msg.get("error")
                if not isinstance(err, str):
                    text = _content_blocks_to_text(msg.get("content"))
                    code = msg.get("exit_code")
                    if (
                        msg["tool_name"] == "Bash"
                        and _is_int(code)
                        and not text.startswith("Exit code ")
                    ):
                        err = f"Exit code {code}\n{text}" if text else f"Exit code {code}"
                    else:
                        err = text
                raw["error"] = err
                raw["is_interrupt"] = bool(msg.get("is_interrupt", False))
            elif msg.get("tool_response_redacted"):
                raw["tool_response_redacted"] = True
                raw["tool_response"] = None
            elif "tool_response" in msg:
                raw["tool_response"] = msg["tool_response"]
            elif "structured_content" in msg:
                raw["tool_response"] = msg["structured_content"]
            elif "content" in msg:
                text = _content_blocks_to_text(msg["content"])
                if msg["tool_name"] == "Bash":
                    raw["tool_response"] = {"stdout": text, "stderr": "", "interrupted": False}
                else:
                    raw["tool_response"] = text
        case "turn.stop":
            raw["stop_hook_active"] = bool(msg["stop_hook_active"])
            for key in ("outcome", "last_assistant_message", "turn_id", "background_tasks", "session_crons"):
                if (val := msg.get(key)) is not None:
                    raw[key] = val
        case "compact.before":
            raw["trigger"] = msg["trigger"]
            for key in ("custom_instructions", "will_retry", "tokens_before", "first_kept_entry_id"):
                if (val := msg.get(key)) is not None:
                    raw[key] = val
        case "permission.request":
            if msg.get("tool_name"):
                raw["tool_name"] = msg["tool_name"]
            raw["tool_input"] = dict(cast(Mapping[str, Any], msg["tool_input"]))
            if isinstance(call_id := msg.get("tool_call_id"), str) and call_id:
                raw["tool_use_id"] = call_id
            if isinstance(suggestions := msg.get("permission_suggestions"), list):
                raw["permission_suggestions"] = suggestions
            if isinstance(prompt_msg := msg.get("prompt_message"), str):
                raw["prompt_message"] = prompt_msg
        case "subagent.start":
            if isinstance(stype := msg.get("subagent_type"), str) and stype:
                raw["agent_type"] = stype
            if isinstance(sid := msg.get("subagent_id"), str) and sid:
                raw["agent_id"] = sid
            for key in ("prompt", "model"):
                if (val := msg.get(key)) is not None:
                    raw[key] = val
        case "subagent.stop":
            raw["stop_hook_active"] = bool(msg["stop_hook_active"])
            if isinstance(stype := msg.get("subagent_type"), str) and stype:
                raw["agent_type"] = stype
            if isinstance(sid := msg.get("subagent_id"), str) and sid:
                raw["agent_id"] = sid
            if isinstance(stp := msg.get("subagent_transcript_path"), str) and stp:
                raw["agent_transcript_path"] = stp
            for key in ("outcome", "last_assistant_message", "background_tasks", "session_crons"):
                if (val := msg.get(key)) is not None:
                    raw[key] = val
        case "notification":
            raw["message"] = msg["message"]
            if isinstance(ntype := msg.get("notification_type"), str) and ntype:
                raw["notification_type"] = ntype
            if isinstance(title := msg.get("title"), str):
                raw["title"] = title
    for field in omitted_fields:
        raw.pop(field, None)
    return raw


def _join_text(*parts: str | None) -> str | None:
    non_empty = [part for part in parts if part]
    return "\n\n".join(non_empty) if non_empty else None


def result_context(result: HookResult) -> str | None:
    return result.note if result.action is Action.rewrite else result.message


def format_v1_response(
    req_type: str,
    req_id: str,
    result: HookResult | None,
    *,
    notices: Sequence[str] = (),
    ask_capable: bool = False,
    guard: GuardCompletion = "",
    stderr: str = "",
    elapsed_ms: float | None = None,
    session_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Encode a combined DSL verdict into a strict Protocol v1 ``<event>.ok`` response."""
    resp: dict[str, Any] = {
        "v": PROTOCOL_VERSION,
        "type": f"{req_type}.ok",
        "id": req_id,
    }
    notice_text = _join_text(*notices)

    match req_type:
        case "session.start":
            if result is not None and result.action is not Action.block and (ctx := result_context(result)):
                resp["additional_context"] = ctx
            if session_env:
                resp["env"] = dict(session_env)
        case "session.end" | "notification":
            if result is not None and (ctx := result_context(result)):
                notice_text = _join_text(ctx, notice_text)
        case "prompt.submit":
            if result is None:
                resp["action"] = "allow"
            elif result.action is Action.block:
                resp["action"] = "block"
                resp["reason"] = result.message or "Blocked by capt-hook"
            elif result.action is Action.rewrite and isinstance(
                prompt := (result.updated_input or {}).get("prompt"), str
            ):
                resp["action"] = "transform"
                resp["transformed_prompt"] = prompt
                if result.note:
                    resp["additional_context"] = result.note
            else:
                resp["action"] = "allow"
                if ctx := result_context(result):
                    resp["additional_context"] = ctx
        case "tool.before":
            if result is None:
                resp["action"] = "allow"
            else:
                match result.action:
                    case Action.block:
                        resp["action"] = "ask" if result.confirm and ask_capable else "block"
                        resp["reason"] = result.message or "Blocked by capt-hook"
                    case Action.rewrite if result.updated_input is not None:
                        resp["action"] = "rewrite"
                        resp["updated_input"] = dict(result.updated_input)
                        if result.approve:
                            resp["approve"] = True
                        if result.note:
                            resp["additional_context"] = result.note
                    case Action.rewrite:
                        resp["action"] = "allow"
                        if result.approve:
                            resp["approve"] = True
                        if result.note:
                            resp["additional_context"] = result.note
                    case Action.allow:
                        resp["action"] = "allow"
                        resp["approve"] = True
                        if result.message:
                            resp["additional_context"] = result.message
                    case Action.warn:
                        resp["action"] = "allow"
                        if result.message:
                            resp["additional_context"] = result.message
        case "tool.after":
            if result is None:
                resp["action"] = "allow"
            elif result.action is Action.block:
                resp["action"] = "block"
                resp["reason"] = result.message or "Blocked by capt-hook"
            else:
                resp["action"] = "allow"
                if ctx := result_context(result):
                    resp["additional_context"] = ctx
        case "turn.stop" | "subagent.stop":
            if result is None or result.action is Action.allow:
                resp["action"] = "allow"
            else:
                resp["action"] = "continue"
                resp["reason"] = result.message or "Continue working before stopping."
        case "compact.before":
            if result is None:
                resp["action"] = "allow"
            elif result.action is Action.block:
                resp["action"] = "cancel"
                if result.message:
                    resp["reason"] = result.message
            else:
                resp["action"] = "allow"
                if ctx := (result.note or result.message) if result.action is Action.rewrite else result.message:
                    resp["additional_context"] = ctx
        case "permission.request":
            if result is None or result.action is Action.warn:
                resp["action"] = "fallthrough"
            else:
                match result.action:
                    case Action.allow:
                        resp["action"] = "allow"
                    case Action.rewrite if result.updated_input is not None:
                        resp["action"] = "rewrite"
                        resp["updated_input"] = dict(result.updated_input)
                    case Action.rewrite:
                        resp["action"] = "allow"
                    case Action.block:
                        resp["action"] = "block"
                        resp["reason"] = result.message or "Denied by capt-hook"
        case "subagent.start":
            if result is None:
                resp["action"] = "allow"
            elif result.action is Action.block:
                resp["action"] = "block"
                resp["reason"] = result.message or "Blocked by capt-hook"
            else:
                resp["action"] = "allow"
                if ctx := result_context(result):
                    resp["additional_context"] = ctx
        case _:
            raise KeyError(f"unsupported v1 event type: {req_type!r}")

    if notice_text:
        resp["system_message"] = notice_text
    if guard:
        resp["guard"] = guard
    if stderr:
        resp["stderr"] = stderr
    if elapsed_ms is not None:
        resp["elapsed_ms"] = round(max(0.0, elapsed_ms), 3)
    return resp


def v1_response_denies(resp: Mapping[str, Any]) -> bool:
    return resp.get("action") in ("block", "cancel", "continue")


def v1_fail_open_response(
    req_type: str,
    req_id: str,
    message: str,
    *,
    stderr: str = "",
    elapsed_ms: float | None = None,
) -> dict[str, Any]:
    resp = format_v1_response(
        req_type,
        req_id,
        None
        if req_type in ("turn.stop", "subagent.stop", "permission.request", "session.end", "notification")
        else HookResult(action=Action.warn, message=message),
        notices=(message,),
        stderr=stderr,
        elapsed_ms=elapsed_ms,
    )
    return resp


def v1_with_warning(resp: dict[str, Any], message: str) -> dict[str, Any]:
    out = dict(resp)
    existing = out.get("system_message")
    out["system_message"] = f"{existing}\n\n{message}" if isinstance(existing, str) and existing else message
    return out
