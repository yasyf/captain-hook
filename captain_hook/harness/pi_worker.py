from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from captain_hook.daemon.context import install_context_io
from captain_hook.worker.__main__ import bound_transcript_parse_pool, skip_bundled_cli_version_probe
from captain_hook.worker.protocol import EventRequest
from captain_hook.worker.runtime import ProductRuntime

if TYPE_CHECKING:
    from typing import TextIO

MAX_REQUEST_WORKERS = 8
MAX_BACKGROUND_WORKERS = 4


class PiWorker:
    """Persistent NDJSON stdio bridge running :class:`ProductRuntime` for a pi session."""

    def __init__(self, input_stream: TextIO, output_stream: TextIO, *, runtime: ProductRuntime | None = None) -> None:
        self._input = input_stream
        self._output = output_stream
        self._runtime = runtime or ProductRuntime()
        self._write_lock = threading.Lock()
        self._requests = ThreadPoolExecutor(max_workers=MAX_REQUEST_WORKERS, thread_name_prefix="pi-hook-req")
        self._background = ThreadPoolExecutor(max_workers=MAX_BACKGROUND_WORKERS, thread_name_prefix="pi-hook-bg")

    def run(self) -> None:
        try:
            for line in self._input:
                if not line.strip():
                    continue
                msg = json.loads(line)
                self._requests.submit(self._handle, msg)
        finally:
            self._requests.shutdown(wait=True)
            self._background.shutdown(wait=True)
            self._runtime.close()

    def _handle(self, msg: dict[str, Any]) -> None:
        started = time.perf_counter()
        req_id = msg["id"]
        payload = msg.get("payload", {})
        payload_raw = payload if isinstance(payload, str) else json.dumps(payload)
        env = {str(k): str(v) for k, v in (msg.get("env") or {}).items()}
        env.setdefault("CAPT_HOOK_PROVIDER", "pi")
        cwd = str(msg.get("cwd") or os.getcwd())
        root = str(msg.get("root") or cwd)
        request = EventRequest(
            id=int(req_id),
            event=str(msg["event"]),
            root=root,
            cwd=cwd,
            env=env,
            payload_raw=payload_raw,
            client_pid=int(msg.get("client_pid") or os.getppid()),
            client_ppid=int(msg.get("client_ppid") or os.getppid()),
            deadline_unix_ms=int(msg.get("deadline_unix_ms") or 0),
        )
        response, background = self._runtime.dispatch(request)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        envelope: object = None
        if response.stdout.strip():
            envelope = json.loads(response.stdout)
        reply = {
            "id": req_id,
            "status": response.status,
            "envelope": envelope,
            "stderr": response.stderr,
            "exit": response.exit,
            "elapsed_ms": elapsed_ms,
        }
        with self._write_lock:
            self._output.write(json.dumps(reply) + "\n")
            self._output.flush()
        if background is not None:
            self._background.submit(background)


def main() -> None:
    protocol_output = os.fdopen(os.dup(sys.stdout.fileno()), "w", buffering=1)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    bound_transcript_parse_pool()
    skip_bundled_cli_version_probe()
    install_context_io()
    try:
        PiWorker(sys.stdin, protocol_output).run()
    finally:
        protocol_output.close()


if __name__ == "__main__":
    main()
