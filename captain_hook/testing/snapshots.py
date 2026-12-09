from __future__ import annotations

import itertools
import os
import subprocess
import sys
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import TYPE_CHECKING, Any

from captain_hook.snapshots.client import (
    CORE_SCHEMA,
    CURRENT_CLIENT,
    SnapshotClient,
    SnapshotProtocolError,
    encode_frame,
    read_frame,
)
from captain_hook.snapshots.validation import checked, validator

if TYPE_CHECKING:
    from cc_transcript.snapshots import CallContext

    from captain_hook.snapshots.client import RemoteSession

BUILD = "fixture"


def empty_usage() -> dict[str, int]:
    return dict.fromkeys(validator("response").schema["$defs"]["Usage"]["properties"], 0)


def failure(request_id: str, status: str, reason: str, usage: dict[str, int] | None = None) -> dict[str, Any]:
    counts = empty_usage() | (usage or {})
    counter = "requests_cancelled" if status == "cancelled" else "requests_failed"
    counts[counter] = max(counts[counter], 1)
    return {
        "schema": CORE_SCHEMA,
        "id": request_id,
        "status": status,
        "complete": False,
        "data": None,
        "cursor": None,
        "reason": reason[:4096],
        "usage": counts,
    }


class FixtureOwner:
    def __init__(self) -> None:
        config = {name: field["default"] for name, field in validator("config").schema["properties"].items()}
        self.process = subprocess.Popen(
            [str(Path(sys.executable).with_name("cc-transcript-owner")), "--build", BUILD],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        # The owner answers each request on its own, so replies can arrive out of order. A reader
        # thread routes each reply to its caller by frame id, the way capt-hookd's snapshotOwner does,
        # so a foreground call never waits behind a background call still in flight. `lock` orders
        # writes to the pipe; `waiting` guards the waiter table, so the reader never blocks on a writer.
        self.lock = threading.Lock()
        self.waiting = threading.Lock()
        self.ids = itertools.count(1)
        self.waiters: dict[int, Future[dict[str, Any]]] = {}
        self.failure: SnapshotProtocolError | None = None
        self.process.stdin.write(
            encode_frame({"protocol": 1, "op": "hello", "build": BUILD, "snapshot_config": config})
        )
        self.process.stdin.flush()
        if read_frame(self.process.stdout) != {"protocol": 1, "op": "hello", "build": BUILD}:
            raise SnapshotProtocolError("fixture snapshot owner rejected its handshake")
        self.reader = threading.Thread(target=self.route_replies, name="fixture-owner-reader", daemon=True)
        self.reader.start()
        self.context: CallContext = {
            "claimant": "fixture",
            "admission": "hook",
            "authority": {"kind": "user", "effective_uid": str(os.getuid())},
            "registry_generation": "fixture",
        }
        self.client = SnapshotClient(self.exchange)

    def call(self, wrapper: dict[str, object], context: CallContext) -> dict[str, Any]:
        request = checked("host-request", wrapper)
        waiter: Future[dict[str, Any]] = Future()
        with self.lock:
            with self.waiting:
                if self.failure is not None:
                    raise self.failure
                frame_id = next(self.ids)
                self.waiters[frame_id] = waiter
            try:
                self.process.stdin.write(
                    encode_frame(
                        {
                            "protocol": 1,
                            "op": "snapshot_request",
                            "id": frame_id,
                            "snapshot": request,
                            "snapshot_context": context,
                        }
                    )
                )
                self.process.stdin.flush()
            except BaseException:
                with self.waiting:
                    self.waiters.pop(frame_id, None)
                raise
        reply = waiter.result()
        if reply["op"] != "snapshot_result":
            raise SnapshotProtocolError(str(reply.get("error", "fixture snapshot owner answered another request")))
        return checked("host-response", reply["snapshot"])

    def route_replies(self) -> None:
        try:
            while True:
                reply = read_frame(self.process.stdout)
                with self.waiting:
                    waiter = self.waiters.pop(reply.get("id"), None)
                if waiter is None:
                    raise SnapshotProtocolError("fixture snapshot owner answered an unknown request")
                waiter.set_result(reply)
        except SnapshotProtocolError as exc:
            self.fail(exc)
        except Exception as exc:
            self.fail(SnapshotProtocolError(f"fixture snapshot owner reply failed: {exc}"))

    def fail(self, failure: SnapshotProtocolError) -> None:
        with self.waiting:
            self.failure = failure
            waiters, self.waiters = self.waiters, {}
        for waiter in waiters.values():
            waiter.set_exception(failure)

    def exchange(self, wrapper: dict[str, object]) -> dict[str, Any]:
        return self.call(wrapper, self.context.copy())

    def client_for_context(self, **overrides: str) -> SnapshotClient:
        return SnapshotClient(lambda wrapper: self.call(wrapper, self.context | overrides))

    def load(self, path: str | Path, client: SnapshotClient | None = None) -> RemoteSession:
        from captain_hook.transcripts import load_transcript

        token = CURRENT_CLIENT.set(client or self.client)
        try:
            return load_transcript(path)
        finally:
            CURRENT_CLIENT.reset(token)

    def close(self) -> None:
        try:
            self.client.close()
        finally:
            self.process.stdin.close()
            self.process.wait()
            self.reader.join()
            self.process.stdout.close()


def fixture_transcript(path: str | Path) -> RemoteSession:
    """Read an explicit fixture through a private native owner without launching a helper."""
    fixture = FixtureOwner()
    return fixture.load(path)
