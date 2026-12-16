from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from captain_hook.types import Event
from captain_hook.util import reqenv

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from captain_hook.envelopes import Envelope
    from captain_hook.types import HookResult
    from captain_hook.util.reqenv import Provider


@dataclass(frozen=True, slots=True)
class NormalizedEvent:
    """Canonical hook event and raw payload normalized by a harness adapter."""

    provider: Provider
    event: Event
    raw: dict[str, Any]
    source_event: str
    original_tool_name: str | None = None
    original_tool_input: dict[str, Any] | None = None
    session_env: dict[str, str] | None = None

    @property
    def session_id(self) -> str | None:
        sid = self.raw.get("session_id")
        return sid if isinstance(sid, str) and sid else None


class HarnessAdapter(Protocol):
    provider: Provider

    def resolve_event(self, event_name: str) -> Event: ...

    def normalize(self, event_name: str, raw: dict[str, Any]) -> NormalizedEvent: ...

    def format_output(
        self, event: Event, result: HookResult, *, context: NormalizedEvent | None = None
    ) -> Envelope | None: ...

    def finalize_envelope(
        self, event: Event, envelope: Envelope | None, *, context: NormalizedEvent | None = None
    ) -> Envelope | None: ...

    def attach_notices(self, event: Event, envelope: Envelope | None, notices: Sequence[str]) -> Envelope | None: ...

    def denies(self, envelope: Envelope | None) -> bool: ...

    def fail_open_envelope(self, event: Event, message: str) -> dict[str, Any]: ...

    def with_warning(self, event: Event, output: Envelope | None, message: str) -> Envelope: ...


_CURRENT_DISPATCH: ContextVar[NormalizedEvent | None] = ContextVar("captain_hook_harness_dispatch", default=None)
_ADAPTERS: dict[Provider, HarnessAdapter] | None = None


def _registry() -> dict[Provider, HarnessAdapter]:
    global _ADAPTERS
    if _ADAPTERS is None:
        from captain_hook.harness.claude_code import ClaudeCodeAdapter
        from captain_hook.harness.codex import CodexAdapter
        from captain_hook.harness.cursor.cloud import CursorCloudAdapter
        from captain_hook.harness.cursor.ide import CursorIdeAdapter
        from captain_hook.harness.pi import PiAdapter

        _ADAPTERS = {
            "claude": ClaudeCodeAdapter(),
            "codex": CodexAdapter(),
            "cursor": CursorIdeAdapter(),
            "cursor_cloud": CursorCloudAdapter(),
            "pi": PiAdapter(),
        }
    return _ADAPTERS


def adapter_for(provider: Provider) -> HarnessAdapter:
    return _registry()[provider]


def detect_provider(event_name: str | None = None, raw: Mapping[str, Any] | None = None) -> Provider:
    detected = reqenv.provider()
    if reqenv.is_explicit_provider():
        return detected
    from captain_hook.harness.cursor.common import is_cursor_event
    from captain_hook.harness.pi import is_pi_event

    if event_name is not None and is_pi_event(event_name):
        return "pi"
    if detected != "claude":
        return detected
    if (event_name is not None and is_cursor_event(event_name)) or (
        isinstance(raw, Mapping) and "cursor_version" in raw
    ):
        return "cursor"
    return "claude"


def current_dispatch() -> NormalizedEvent | None:
    return _CURRENT_DISPATCH.get()


def current_adapter() -> HarnessAdapter:
    detected = reqenv.provider()
    if reqenv.is_explicit_provider() or detected != "claude":
        return adapter_for(detected)
    if (dispatch := _CURRENT_DISPATCH.get()) is not None:
        return adapter_for(dispatch.provider)
    return adapter_for("claude")


@contextmanager
def use_dispatch(normalized: NormalizedEvent) -> Generator[NormalizedEvent]:
    token = _CURRENT_DISPATCH.set(normalized)
    try:
        yield normalized
    finally:
        _CURRENT_DISPATCH.reset(token)


def resolve_event_name(event_name: str) -> Event:
    try:
        return Event[event_name]
    except KeyError:
        from captain_hook.harness.cursor.common import CURSOR_EVENT_MAP
        from captain_hook.harness.pi import PI_EVENT_MAP

        if (mapped := CURSOR_EVENT_MAP.get(event_name)) is not None:
            return mapped
        if (mapped := PI_EVENT_MAP.get(event_name)) is not None:
            return mapped
        raise


def normalize_event(event_name: str, raw: dict[str, Any]) -> NormalizedEvent:
    provider = detect_provider(event_name, raw)
    return adapter_for(provider).normalize(event_name, raw)
