from __future__ import annotations

from typing import TYPE_CHECKING, Any

from captain_hook.envelopes import Envelope, block_permission_envelope
from captain_hook.harness.registry import NormalizedEvent
from captain_hook.types import Action, Event, HookResult

if TYPE_CHECKING:
    from collections.abc import Sequence

    from captain_hook.util.reqenv import Provider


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


class ClaudeCodeAdapter:
    provider: Provider = "claude"

    def resolve_event(self, event_name: str) -> Event:
        return Event[event_name]

    def normalize(self, event_name: str, raw: dict[str, Any]) -> NormalizedEvent:
        return NormalizedEvent(
            provider=self.provider, event=self.resolve_event(event_name), raw=raw, source_event=event_name
        )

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
