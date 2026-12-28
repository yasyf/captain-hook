from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from captain_hook.envelopes import Envelope
from captain_hook.harness.claude_code import ClaudeCodeAdapter
from captain_hook.harness.pi_transcript import normalize_pi_tool
from captain_hook.harness.registry import NormalizedEvent, V1FrontendCall
from captain_hook.protocol import v1
from captain_hook.types import Event, HookResult

if TYPE_CHECKING:
    from collections.abc import Sequence

    from captain_hook.util.reqenv import Provider

PI_EVENT_MAP: dict[str, Event] = {
    "session_start": Event.SessionStart,
    "session_shutdown": Event.SessionEnd,
    "input": Event.UserPromptSubmit,
    "tool_call": Event.PreToolUse,
    "tool_result": Event.PostToolUse,
    "session_before_compact": Event.PreCompact,
}


def reverse_map_pi_tool_input(
    updated: Mapping[str, Any], tool: str | None, orig: Mapping[str, Any] | None
) -> dict[str, Any]:
    out = dict(updated)
    if tool in ("read", "write", "edit") and "file_path" in out and "path" not in out:
        out["path"] = out.pop("file_path")
    if tool == "edit":
        keys = {"old_string": "oldText", "new_string": "newText"}
        if isinstance(edits := out.get("edits"), list):
            out["edits"] = [{keys.get(k, k): val for k, val in s.items()} for s in cast(list[dict[str, Any]], edits)]
        elif orig and isinstance(orig.get("edits"), list):
            if span := {keys[k]: out.pop(k) for k in keys if k in out}:
                out["edits"] = [span]
        else:
            out = {keys.get(k, k): val for k, val in out.items()}
    elif tool == "grep":
        for src, dst in (("-i", "ignoreCase"), ("-C", "context"), ("head_limit", "limit")):
            if src in out and dst not in out:
                out[dst] = out.pop(src)
    return out


class PiAdapter(ClaudeCodeAdapter):
    provider: Provider = "pi"
    harness_name: v1.HarnessName = "pi"

    def resolve_event(self, event_name: str) -> Event:
        return PI_EVENT_MAP[event_name] if event_name in PI_EVENT_MAP else Event[event_name]

    def normalize(self, event_name: str, raw: dict[str, Any]) -> NormalizedEvent:
        call = self.to_v1_request(event_name, raw)
        return call.as_normalized(v1.v1_request_to_dsl_raw(call))

    def to_v1_request(self, event_name: str, raw: dict[str, Any], **kwargs: Any) -> V1FrontendCall:
        event = self.resolve_event(event_name)
        merged = raw | (dict(cast(Mapping[str, Any], p)) if isinstance(p := raw.get("preparation"), Mapping) else {})
        renames = (
            ("previousSessionFile", "previous_session_file"),
            ("targetSessionFile", "target_session_file"),
            ("streamingBehavior", "streaming_behavior"),
            ("toolCallId", "tool_use_id"),
            ("parentToolCallId", "parent_tool_call_id"),
            ("customInstructions", "custom_instructions"),
            ("willRetry", "will_retry"),
            ("tokensBefore", "tokens_before"),
            ("firstKeptEntryId", "first_kept_entry_id"),
        )
        norm = dict(raw) | {dst: v for src, dst in renames if (v := merged.get(src)) not in (None, "")}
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
                        {"media_type": m, **({"data": i["data"]} if isinstance(i.get("data"), str) else {})}
                        for i in cast(list[dict[str, Any]], imgs)
                        if isinstance(i, Mapping) and isinstance(m := i.get("mimeType") or i.get("media_type"), str)
                    ]
            case Event.PreToolUse | Event.PostToolUse | Event.PostToolUseFailure:
                orig_tool = str(raw.get("toolName") or raw.get("tool_name") or "")
                raw_inp = raw.get("input") if "input" in raw else raw.get("tool_input")
                orig_inp = dict(cast(Mapping[str, Any], raw_inp)) if isinstance(raw_inp, Mapping) else {}
                norm["tool_name"], norm["tool_input"] = normalize_pi_tool(orig_tool, orig_inp)
                if event is not Event.PreToolUse and bool(raw.get("isError", event is Event.PostToolUseFailure)):
                    event = Event.PostToolUseFailure
            case Event.PreCompact if "reason" in raw:
                norm["trigger"] = raw["reason"]
        call = super().to_v1_request(event.name, norm, **kwargs)
        call.request["context"]["native_event"] = event_name
        if orig_tool:
            call.request["native_tool_name"] = orig_tool
        if call.request["type"] == "tool.after":
            if isinstance(blocks := raw.get("content"), list):
                call.request["content"] = [
                    {"type": "text", "text": b["text"]}
                    if b.get("type") == "text"
                    else {"type": "image", "data": b["data"], "mime_type": b.get("mimeType") or b["mime_type"]}
                    for b in cast(list[dict[str, Any]], blocks)
                    if isinstance(b, Mapping) and b.get("type") in ("text", "image")
                ]
            if "structuredContent" in raw:
                call.request["structured_content"] = raw["structuredContent"]
            if "details" in raw:
                call.request["details"] = raw["details"]
                if isinstance(d := raw["details"], Mapping):
                    if type(ec := cast(Mapping[str, Any], d).get("exitCode")) is int:
                        call.request["exit_code"] = ec
            if call.request["is_error"] and "error" not in raw:
                call.request.pop("error", None)
                call = replace(call, omitted_fields=call.omitted_fields - {"error"})
        return replace(call, source_event=event_name, original_tool_name=orig_tool, original_tool_input=orig_inp)

    def map_rewrite(
        self, response: Mapping[str, Any], tool: str | None, orig: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        out = dict(response)
        if out.get("action") == "rewrite" and isinstance(ui := out.get("updated_input"), Mapping):
            out["updated_input"] = reverse_map_pi_tool_input(cast(Mapping[str, Any], ui), tool, orig)
        return out

    def from_v1_response(self, response: Mapping[str, Any], call: V1FrontendCall) -> Envelope | None:
        return self.map_rewrite(response, call.original_tool_name, call.original_tool_input)

    def format_output(
        self, event: Event, result: HookResult, *, context: NormalizedEvent | None = None
    ) -> Envelope | None:
        if (req_type := v1.EVENT_TO_V1_TYPE.get(event)) is None:
            return None
        resp = v1.format_v1_response(req_type, "pi", result)
        return self.map_rewrite(resp, context.original_tool_name, context.original_tool_input) if context else resp

    def attach_notices(self, event: Event, envelope: Envelope | None, notices: Sequence[str]) -> Envelope | None:
        if not notices or (req_type := v1.EVENT_TO_V1_TYPE.get(event)) is None:
            return envelope
        base = dict(envelope) if isinstance(envelope, dict) else v1.format_v1_response(req_type, "pi", None)
        return v1.v1_with_warning(base, "\n\n".join(notices))

    def attribute_envelope(self, event: Event, raw: dict[str, Any], envelope: Envelope | None) -> Envelope | None:
        return envelope

    def denies(self, envelope: Envelope | None) -> bool:
        return isinstance(envelope, dict) and v1.v1_response_denies(envelope)

    def fail_open_envelope(self, event: Event, message: str) -> dict[str, Any]:
        req_type = v1.EVENT_TO_V1_TYPE.get(event)
        return v1.v1_fail_open_response(req_type, "pi", message) if req_type else {"system_message": message}

    def with_warning(self, event: Event, output: Envelope | None, message: str) -> Envelope:
        if isinstance(output, dict):
            return v1.v1_with_warning(output, message)
        return self.fail_open_envelope(event, message)
