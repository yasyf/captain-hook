from __future__ import annotations

from typing import TYPE_CHECKING

from captain_hook.envelopes import Envelope, block_permission_envelope
from captain_hook.harness.claude_code import ClaudeCodeAdapter, format_permission_decision
from captain_hook.types import Action, Event, HookResult

if TYPE_CHECKING:
    from captain_hook.harness.registry import NormalizedEvent
    from captain_hook.util.reqenv import Provider


class CodexAdapter(ClaudeCodeAdapter):
    provider: Provider = "codex"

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
                return {
                    "hookSpecificOutput": {
                        "hookEventName": event.name,
                        **approval,
                        "updatedInput": result.updated_input,
                        **({"additionalContext": result.note} if result.note else {}),
                    }
                }
