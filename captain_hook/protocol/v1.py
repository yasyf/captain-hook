from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, BinaryIO, Literal, cast

from captain_hook.types import Action, Event, HookResult

if TYPE_CHECKING:
    from captain_hook.harness.registry import V1FrontendCall
    from captain_hook.util.reqenv import Provider
    from captain_hook.worker.protocol import GuardCompletion

PROTOCOL_VERSION = 1
MAX_EVENT_REQUEST_BYTES = 32 * 1024 * 1024
MAX_EVENT_RESPONSE_BYTES = 1 * 1024 * 1024
MAX_CONTROL_FRAME_BYTES = 64 * 1024
MAX_UDS_PATH_BYTES = 103
DEFAULT_TIMEOUT_MS = 30_000

EVENT_TIMEOUT_MS: dict[str, int] = {
    "hello": 5_000,
    "health.ping": 5_000,
    "tools.list": 5_000,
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
    "message.deliver": 10_000,
    "tools.call": 120_000,
}


def default_timeout_ms(msg_type: str) -> int:
    return EVENT_TIMEOUT_MS.get(msg_type, DEFAULT_TIMEOUT_MS)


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

WORKER_NAME = "capt-hook-worker"
WORKER_ROLE = "event_worker"
WORKER_CAPABILITIES: tuple[str, ...] = (
    "events.permission_request",
    "events.subagent",
    "events.notification",
)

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
V1_CONTROL_TYPES: frozenset[str] = frozenset({"hello", "health.ping"})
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


class ProtocolError(Exception):
    """Structured Protocol v1 framing or validation failure."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        request_id: str | None = None,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
        close_connection: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.request_id = request_id
        self.retryable = retryable
        self.details = details
        self.close_connection = close_connection

    def to_frame(self) -> dict[str, Any]:
        return build_error(
            self.code,
            self.message,
            request_id=self.request_id,
            retryable=self.retryable,
            details=self.details,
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


def _non_empty_str(value: object) -> bool:
    return isinstance(value, str) and len(value) > 0


def read_ndjson_frame(stream: BinaryIO, *, max_bytes: int = MAX_EVENT_REQUEST_BYTES) -> bytes | None:
    """Read one LF-delimited UTF-8 NDJSON frame from *stream*, stripping at most one preceding CR."""
    while True:
        chunk = stream.readline(max_bytes + 2)
        if not chunk:
            return None
        if chunk.endswith(b"\n"):
            line = chunk[:-1]
            if line.endswith(b"\r"):
                line = line[:-1]
            if len(line) > max_bytes:
                raise ProtocolError(
                    "frame_too_large",
                    f"frame exceeds maximum size of {max_bytes} bytes",
                    details={"max_bytes": max_bytes},
                )
        elif len(chunk) >= max_bytes + 2:
            while True:
                discard = stream.readline(65536)
                if not discard or discard.endswith(b"\n"):
                    break
            raise ProtocolError(
                "frame_too_large",
                f"frame exceeds maximum size of {max_bytes} bytes",
                details={"max_bytes": max_bytes},
            )
        else:
            line = chunk[:-1] if chunk.endswith(b"\r") else chunk
            if len(line) > max_bytes:
                raise ProtocolError(
                    "frame_too_large",
                    f"frame exceeds maximum size of {max_bytes} bytes",
                    details={"max_bytes": max_bytes},
                )
        if line.strip(b" \t"):
            return line


def write_ndjson_frame(
    stream: BinaryIO,
    frame: Mapping[str, Any],
    *,
    max_bytes: int = MAX_EVENT_RESPONSE_BYTES,
) -> None:
    """Serialize *frame* as compact single-line UTF-8 JSON terminated by ASCII LF."""
    encoded = json.dumps(frame, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > max_bytes:
        raise ProtocolError(
            "frame_too_large",
            f"outgoing frame ({len(encoded)} bytes) exceeds maximum size of {max_bytes} bytes",
            details={"bytes": len(encoded), "max_bytes": max_bytes},
        )
    stream.write(encoded + b"\n")
    stream.flush()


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


def build_hello_ok(
    request_id: str,
    *,
    version: str,
    pid: int | None = None,
    max_frame_bytes: int = MAX_EVENT_REQUEST_BYTES,
    default_timeout_ms: int = DEFAULT_TIMEOUT_MS,
) -> dict[str, Any]:
    return {
        "v": PROTOCOL_VERSION,
        "type": "hello.ok",
        "id": request_id,
        "selected_v": PROTOCOL_VERSION,
        "server": {
            "name": WORKER_NAME,
            "version": version,
            "pid": os.getpid() if pid is None else pid,
            "role": WORKER_ROLE,
        },
        "capabilities": list(WORKER_CAPABILITIES),
        "limits": {
            "max_frame_bytes": max_frame_bytes,
            "default_timeout_ms": default_timeout_ms,
        },
    }


def build_health_ok(
    request_id: str,
    *,
    pid: int | None = None,
    session_id: str | None = None,
    harness: HarnessName | None = None,
    idle: bool | None = None,
    uptime_ms: int | None = None,
) -> dict[str, Any]:
    frame: dict[str, Any] = {
        "v": PROTOCOL_VERSION,
        "type": "health.ok",
        "id": request_id,
        "ok": True,
        "pid": os.getpid() if pid is None else pid,
    }
    if session_id:
        frame["session_id"] = session_id
    if harness is not None:
        frame["harness"] = harness
    if idle is not None:
        frame["idle"] = idle
    if uptime_ms is not None:
        frame["uptime_ms"] = max(0, int(uptime_ms))
    return frame


def _validate_hello(msg: Mapping[str, Any], req_id: str) -> None:
    min_v = msg.get("min_v")
    max_v = msg.get("max_v")
    if not _is_int(min_v) or not _is_int(max_v) or cast(int, min_v) < 1 or cast(int, max_v) < cast(int, min_v):
        raise ProtocolError("invalid_request", "hello requires integer min_v >= 1 and max_v >= min_v", request_id=req_id)
    if cast(int, min_v) > PROTOCOL_VERSION or cast(int, max_v) < PROTOCOL_VERSION:
        raise ProtocolError(
            "unsupported_version",
            f"protocol version range [{min_v}, {max_v}] does not include {PROTOCOL_VERSION}",
            request_id=req_id,
            details={"supported_min_v": PROTOCOL_VERSION, "supported_max_v": PROTOCOL_VERSION},
            close_connection=True,
        )
    client = msg.get("client")
    if not isinstance(client, Mapping):
        raise ProtocolError("invalid_request", "hello requires client object", request_id=req_id)
    if not _non_empty_str(client.get("name")) or not _non_empty_str(client.get("version")):
        raise ProtocolError("invalid_request", "hello.client requires non-empty name and version", request_id=req_id)
    client_pid = client.get("pid")
    if not _is_int(client_pid) or cast(int, client_pid) < 1:
        raise ProtocolError("invalid_request", "hello.client.pid must be an integer >= 1", request_id=req_id)
    if (harness := client.get("harness")) is not None and harness not in HARNESS_NAMES:
        raise ProtocolError("invalid_request", f"unknown harness in hello.client: {harness!r}", request_id=req_id)


def _validate_context(context: object, req_id: str) -> Mapping[str, Any]:
    if not isinstance(context, Mapping):
        raise ProtocolError("invalid_request", "event request requires context object", request_id=req_id)
    if context.get("harness") not in HARNESS_NAMES:
        raise ProtocolError("invalid_request", f"invalid context.harness: {context.get('harness')!r}", request_id=req_id)
    if not _non_empty_str(context.get("session_id")):
        raise ProtocolError("invalid_request", "context.session_id must be a non-empty string", request_id=req_id)
    if not _non_empty_str(context.get("cwd")):
        raise ProtocolError("invalid_request", "context.cwd must be a non-empty string", request_id=req_id)
    ts = context.get("timestamp_ms")
    if not _is_int(ts) or cast(int, ts) < 0:
        raise ProtocolError("invalid_request", "context.timestamp_ms must be a non-negative integer", request_id=req_id)
    if (env := context.get("env")) is not None:
        if not isinstance(env, Mapping) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
            raise ProtocolError("invalid_request", "context.env must map strings to strings", request_id=req_id)
    if (mandatory := context.get("mandatory")) is not None and not isinstance(mandatory, bool):
        raise ProtocolError("invalid_request", "context.mandatory must be a boolean", request_id=req_id)
    return cast(Mapping[str, Any], context)


def _validate_event_body(event_type: str, msg: Mapping[str, Any], req_id: str) -> None:
    match event_type:
        case "session.start":
            if not _non_empty_str(msg.get("source")):
                raise ProtocolError("invalid_request", "session.start requires non-empty source", request_id=req_id)
        case "session.end":
            if not _non_empty_str(msg.get("reason")):
                raise ProtocolError("invalid_request", "session.end requires non-empty reason", request_id=req_id)
        case "prompt.submit":
            if not isinstance(msg.get("prompt"), str):
                raise ProtocolError("invalid_request", "prompt.submit requires string prompt", request_id=req_id)
        case "tool.before" | "permission.request":
            if not _non_empty_str(msg.get("tool_name")):
                raise ProtocolError("invalid_request", f"{event_type} requires non-empty tool_name", request_id=req_id)
            if not isinstance(msg.get("tool_input"), Mapping):
                raise ProtocolError("invalid_request", f"{event_type} requires object tool_input", request_id=req_id)
        case "tool.after":
            if not _non_empty_str(msg.get("tool_name")):
                raise ProtocolError("invalid_request", "tool.after requires non-empty tool_name", request_id=req_id)
            if not isinstance(msg.get("tool_input"), Mapping):
                raise ProtocolError("invalid_request", "tool.after requires object tool_input", request_id=req_id)
            if not isinstance(msg.get("is_error"), bool):
                raise ProtocolError("invalid_request", "tool.after requires boolean is_error", request_id=req_id)
        case "turn.stop" | "subagent.stop":
            if not isinstance(msg.get("stop_hook_active"), bool):
                raise ProtocolError(
                    "invalid_request", f"{event_type} requires boolean stop_hook_active", request_id=req_id
                )
        case "compact.before":
            if not _non_empty_str(msg.get("trigger")):
                raise ProtocolError("invalid_request", "compact.before requires non-empty trigger", request_id=req_id)
        case "subagent.start":
            if not isinstance(msg.get("subagent_type"), str):
                raise ProtocolError("invalid_request", "subagent.start requires string subagent_type", request_id=req_id)
        case "notification":
            if not isinstance(msg.get("message"), str):
                raise ProtocolError("invalid_request", "notification requires string message", request_id=req_id)


def decode_v1_frame(raw: bytes) -> dict[str, Any]:
    """Decode and validate one Protocol v1 request or control frame."""
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ProtocolError("invalid_json", f"malformed JSON frame: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ProtocolError("invalid_request", "frame must be a JSON object")
    msg = cast(dict[str, Any], parsed)
    req_id = raw_id if _non_empty_str(raw_id := msg.get("id")) else None
    version = msg.get("v")
    if not _is_int(version):
        raise ProtocolError("invalid_request", "frame requires integer v", request_id=req_id)
    if version != PROTOCOL_VERSION:
        raise ProtocolError(
            "unsupported_version",
            f"unsupported protocol version {version}; only v={PROTOCOL_VERSION} is supported",
            request_id=req_id,
            details={"supported_min_v": PROTOCOL_VERSION, "supported_max_v": PROTOCOL_VERSION},
            close_connection=True,
        )
    msg_type = msg.get("type")
    if not _non_empty_str(msg_type):
        raise ProtocolError("invalid_request", "frame requires non-empty string type", request_id=req_id)
    if req_id is None:
        raise ProtocolError("invalid_request", f"{msg_type} requires non-empty string id")
    if msg_type in V1_CONTROL_TYPES:
        if len(raw) > MAX_CONTROL_FRAME_BYTES:
            raise ProtocolError(
                "frame_too_large",
                f"control frame exceeds {MAX_CONTROL_FRAME_BYTES} bytes",
                request_id=req_id,
                details={"max_bytes": MAX_CONTROL_FRAME_BYTES},
            )
        if msg_type == "hello":
            _validate_hello(msg, req_id)
        return msg
    if msg_type in V1_EVENT_TYPES:
        _validate_context(msg.get("context"), req_id)
        _validate_event_body(cast(str, msg_type), msg, req_id)
        return msg
    raise ProtocolError("unknown_type", f"unknown message type: {msg_type!r}", request_id=req_id)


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
