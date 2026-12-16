from __future__ import annotations

from captain_hook.harness.claude_code import ClaudeCodeAdapter
from captain_hook.harness.codex import CodexAdapter
from captain_hook.harness.cursor import CursorCloudAdapter, CursorCommonAdapter, CursorIdeAdapter
from captain_hook.harness.pi import PiAdapter
from captain_hook.harness.registry import (
    HarnessAdapter,
    NormalizedEvent,
    adapter_for,
    current_adapter,
    current_dispatch,
    detect_provider,
    normalize_event,
    resolve_event_name,
    use_dispatch,
)

__all__ = [
    "ClaudeCodeAdapter",
    "CodexAdapter",
    "CursorCloudAdapter",
    "CursorCommonAdapter",
    "CursorIdeAdapter",
    "HarnessAdapter",
    "NormalizedEvent",
    "PiAdapter",
    "adapter_for",
    "current_adapter",
    "current_dispatch",
    "detect_provider",
    "normalize_event",
    "resolve_event_name",
    "use_dispatch",
]
