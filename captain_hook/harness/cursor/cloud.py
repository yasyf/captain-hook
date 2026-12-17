from __future__ import annotations

import http.client
import os
import socket
from pathlib import Path
from typing import TYPE_CHECKING, Any

from captain_hook.harness.cursor.common import CursorCommonAdapter
from captain_hook.harness.registry import NormalizedEvent
from captain_hook.protocol.v1 import HarnessName
from captain_hook.types import Event
from captain_hook.util import reqenv

if TYPE_CHECKING:
    from captain_hook.util.reqenv import Provider

DEFAULT_AGENT_SOCKET = reqenv.DEFAULT_AGENT_SOCKET
AGENT_ID_PATH = "/v1/meta-data/agent/id"
SOCKET_TIMEOUT_SECONDS = 0.5
LAZY_INIT_MARKER = ".cursor-cloud-initialized"

_BC_ID_CACHE: dict[str, str] = {}


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = SOCKET_TIMEOUT_SECONDS) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def clear_socket_cache() -> None:
    _BC_ID_CACHE.clear()


def fetch_agent_id(socket_path: str | None = None) -> str | None:
    path = socket_path or reqenv.getenv("CURSOR_AGENT_SOCKET") or reqenv.DEFAULT_AGENT_SOCKET
    if not path:
        return None
    if (cached := _BC_ID_CACHE.get(path)) is not None:
        return cached
    conn: _UnixHTTPConnection | None = None
    try:
        conn = _UnixHTTPConnection(path)
        conn.request("GET", AGENT_ID_PATH)
        response = conn.getresponse()
        if response.status != 200:
            return None
        body = response.read().decode("utf-8", errors="replace").strip()
    except (OSError, http.client.HTTPException):
        return None
    finally:
        if conn is not None:
            conn.close()
    if not body:
        return None
    _BC_ID_CACHE[path] = body
    return body


def is_redacted_tool_output(value: Any) -> bool:
    if isinstance(value, dict):
        return value.get("redacted") is True and len(value) == 1
    if isinstance(value, str):
        return value.strip() in ('{"redacted":true}', '{"redacted": true}')
    return False


def mark_session_initialized(session_dir: Path | None) -> None:
    if session_dir is None:
        return
    try:
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / LAZY_INIT_MARKER).touch(exist_ok=True)
    except OSError:
        pass


def claim_lazy_init(session_dir: Path | None) -> bool:
    if session_dir is None:
        return False
    marker = session_dir / LAZY_INIT_MARKER
    try:
        session_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        return True
    except FileExistsError:
        return False
    except OSError:
        return False


class CursorCloudAdapter(CursorCommonAdapter):
    provider: Provider = "cursor_cloud"
    harness_name: HarnessName = "cursor-cloud"

    def normalize(self, event_name: str, raw: dict[str, Any]) -> NormalizedEvent:
        normalized = super().normalize(event_name, raw)
        data = dict(normalized.raw)

        if not raw.get("session_id") and not raw.get("conversation_id"):
            if bc_id := fetch_agent_id():
                data["session_id"] = bc_id
        elif not data.get("session_id"):
            if bc_id := fetch_agent_id():
                data["session_id"] = bc_id

        if normalized.event is Event.PostToolUse and (
            is_redacted_tool_output(raw.get("tool_output")) or is_redacted_tool_output(data.get("tool_response"))
        ):
            data["tool_response_redacted"] = True
            data["tool_response"] = None

        session_env = normalized.session_env
        if normalized.event is Event.SessionStart and isinstance(sid := data.get("session_id"), str) and sid:
            session_env = {"CAPT_HOOK_SESSION_ID": sid}

        return NormalizedEvent(
            provider=self.provider,
            event=normalized.event,
            raw=data,
            source_event=normalized.source_event,
            original_tool_name=normalized.original_tool_name,
            original_tool_input=normalized.original_tool_input,
            session_env=session_env,
        )
