from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, cast

from captain_hook.envelopes import Envelope
from captain_hook.harness.claude_code import ClaudeCodeAdapter
from captain_hook.harness.pi_transcript import PI_EDIT_KEYS, PI_GREP_KEYS, normalize_pi_tool
from captain_hook.harness.registry import V1FrontendCall, resolve_event_name
from captain_hook.protocol import v1
from captain_hook.types import Event
from captain_hook.util.reqenv import Provider

PI_EVENT_MAP: dict[str, Event] = {
    "session_start": Event.SessionStart,
    "session_shutdown": Event.SessionEnd,
    "input": Event.UserPromptSubmit,
    "tool_call": Event.PreToolUse,
    "tool_result": Event.PostToolUse,
    "session_before_compact": Event.PreCompact,
}

EDIT_KEYS = {v: k for k, v in PI_EDIT_KEYS.items()}
GREP_KEYS = {v: k for k, v in PI_GREP_KEYS.items()}
CAMEL_RE = re.compile(r"([A-Z])")


def reverse_map_pi_tool_input(
    updated: Mapping[str, Any], tool: str | None, orig: Mapping[str, Any] | None
) -> dict[str, Any]:
    out = dict(updated)
    if tool in ("read", "write", "edit") and "file_path" in out and "path" not in out:
        out["path"] = out.pop("file_path")
    if tool == "edit":
        if isinstance(edits := out.get("edits"), list):
            out["edits"] = [
                {EDIT_KEYS.get(k, k): val for k, val in s.items()} for s in cast(list[dict[str, Any]], edits)
            ]
        elif orig and isinstance(orig.get("edits"), list):
            if span := {EDIT_KEYS[k]: out.pop(k) for k in EDIT_KEYS if k in out}:
                out["edits"] = [span]
        else:
            out = {EDIT_KEYS.get(k, k): val for k, val in out.items()}
    elif tool == "grep":
        for src, dst in GREP_KEYS.items():
            if src in out and dst not in out:
                out[dst] = out.pop(src)
    return out


class PiAdapter(ClaudeCodeAdapter):
    provider: Provider = "pi"
    harness_name: v1.HarnessName = "pi"

    def to_v1_request(self, event_name: str, raw: dict[str, Any], **kwargs: Any) -> V1FrontendCall:
        event = resolve_event_name(event_name)
        prep = raw.get("preparation")
        items = (*raw.items(), *cast(Mapping[str, Any], prep).items()) if isinstance(prep, Mapping) else raw.items()
        norm: dict[str, Any] = {CAMEL_RE.sub(r"_\1", k).lower(): v for k, v in items if v not in (None, "")} | raw
        if tid := raw.get("toolCallId"):
            norm["tool_use_id"] = tid
        orig_tool: str | None = None
        orig_inp: dict[str, Any] | None = None
        match event:
            case Event.SessionStart if (reason := raw.get("reason")) is not None:
                norm["source"] = "clear" if reason == "new" else reason
            case Event.UserPromptSubmit:
                if isinstance(raw.get("text"), str):
                    norm["prompt"] = raw["text"]
                if norm.get("source") == "interactive":
                    norm["source"] = "user"
                if norm.get("streaming_behavior") == "followUp":
                    norm["streaming_behavior"] = "follow_up"
                if isinstance(imgs := raw.get("images"), list):
                    norm["images"] = [
                        {"media_type": m} | ({"data": d} if isinstance(d := i.get("data"), str) else {})
                        for i in cast(list[dict[str, Any]], imgs)
                        if isinstance(i, Mapping) and isinstance(m := i.get("mimeType") or i.get("media_type"), str)
                    ]
            case Event.PreToolUse | Event.PostToolUse | Event.PostToolUseFailure:
                orig_tool = str(norm.get("tool_name") or "")
                raw_inp = raw.get("input", raw.get("tool_input"))
                orig_inp = dict(cast(Mapping[str, Any], raw_inp)) if isinstance(raw_inp, Mapping) else {}
                norm["tool_name"], norm["tool_input"] = normalize_pi_tool(orig_tool, orig_inp)
                if event is not Event.PreToolUse and raw.get("isError", event is Event.PostToolUseFailure):
                    event = Event.PostToolUseFailure
            case Event.PreCompact if "reason" in raw:
                norm["trigger"] = raw["reason"]
        call = super().to_v1_request(event.name, norm, **kwargs)
        req = call.request
        req["context"]["native_event"] = event_name
        if orig_tool:
            req["native_tool_name"] = orig_tool
        ask_capable = req["type"] == "tool.before"
        if ask_capable:
            req["ask_capable"] = True
        omitted = call.omitted_fields
        if req["type"] == "tool.after":
            if isinstance(blocks := raw.get("content"), list):
                req["content"] = [
                    {"type": "text", "text": b["text"]}
                    if b.get("type") == "text"
                    else {"type": "image", "data": b["data"], "mime_type": b["mimeType"]}
                    for b in cast(list[dict[str, Any]], blocks)
                    if isinstance(b, Mapping) and b.get("type") in ("text", "image")
                ]
            if "structuredContent" in raw:
                req["structured_content"] = raw["structuredContent"]
            if "details" in raw:
                req["details"] = raw["details"]
                if (
                    isinstance(d := raw["details"], Mapping)
                    and type(ec := cast(Mapping[str, Any], d).get("exitCode")) is int
                ):
                    req["exit_code"] = ec
            if req["is_error"] and "error" not in raw:
                req.pop("error", None)
                omitted -= {"error"}
        return replace(
            call,
            source_event=event_name,
            original_tool_name=orig_tool,
            original_tool_input=orig_inp,
            ask_capable=ask_capable,
            omitted_fields=omitted,
            startup_unborn=event is Event.UserPromptSubmit and raw.get("startup_unborn") is True,
        )

    def from_v1_response(self, response: Mapping[str, Any], call: V1FrontendCall) -> Envelope | None:
        out = dict(response)
        if out.get("action") == "rewrite" and isinstance(ui := out.get("updated_input"), Mapping):
            out["updated_input"] = reverse_map_pi_tool_input(
                cast(Mapping[str, Any], ui), call.original_tool_name, call.original_tool_input
            )
        return out

    def attribute_envelope(self, event: Event, raw: dict[str, Any], envelope: Envelope | None) -> Envelope | None:
        return envelope

    def denies(self, envelope: Envelope | None) -> bool:
        return isinstance(envelope, dict) and v1.v1_response_denies(envelope)
