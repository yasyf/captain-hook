from __future__ import annotations

import argparse
import itertools
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, cast

from loguru import logger

from captain_hook.protocol.v1 import (
    MAX_CONTROL_FRAME_BYTES,
    MAX_EVENT_REQUEST_BYTES,
    MAX_EVENT_RESPONSE_BYTES,
    MAX_UDS_PATH_BYTES,
    HarnessName,
    ProtocolError,
    build_error,
    build_health_ok,
    build_hello_ok,
    decode_v1_frame,
    read_ndjson_frame,
    resolve_v1_event,
    write_ndjson_frame,
)
from captain_hook.worker.runtime import ProductRuntime
from captain_hook.worker.service import MAX_PENDING_CLEANUPS, admitted_snapshot_clients

if TYPE_CHECKING:
    from collections.abc import Callable

    type Background = Callable[[], None]

DEFAULT_REQUEST_THREADS = 8
MANDATORY_REQUEST_THREADS = 4
BACKGROUND_THREADS = 4
CLEANUP_THREADS = 2
DRAIN_TIMEOUT_SECONDS = 5.0


class LocalSnapshotOwner:
    """Lazy per-worker native ``cc-transcript-owner`` process backing standalone v1 snapshot clients."""

    def __init__(self, *, build: str) -> None:
        self._build = build
        self._lifecycle = threading.Lock()
        self._write_lock = threading.Lock()
        self._waiting = threading.Lock()
        self._ids = itertools.count(1)
        self._waiters: dict[int, Future[dict[str, Any]]] = {}
        self._process: subprocess.Popen[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._failure: Exception | None = None
        self._closed = False
        self._context: dict[str, Any] = {
            "claimant": f"v1-worker-{os.getpid()}",
            "admission": "hook",
            "authority": {"kind": "user", "effective_uid": str(os.getuid())},
            "registry_generation": build,
        }

    def _ensure_started(self) -> subprocess.Popen[bytes]:
        from captain_hook.snapshots.client import EvidenceIncomplete, SnapshotProtocolError, encode_frame, read_frame
        from captain_hook.snapshots.validation import validator

        with self._lifecycle:
            if self._closed:
                raise EvidenceIncomplete("cancelled", "snapshot transport is closed")
            if self._process is not None:
                return self._process
            config = {name: field["default"] for name, field in validator("config").schema["properties"].items()}
            proc = subprocess.Popen(
                [str(Path(sys.executable).with_name("cc-transcript-owner")), "--build", self._build],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            if proc.stdin is None or proc.stdout is None:
                proc.kill()
                raise SnapshotProtocolError("snapshot owner did not create pipes")
            proc.stdin.write(
                encode_frame({"protocol": 1, "op": "hello", "build": self._build, "snapshot_config": config})
            )
            proc.stdin.flush()
            if read_frame(proc.stdout) != {"protocol": 1, "op": "hello", "build": self._build}:
                proc.stdin.close()
                proc.wait(timeout=5)
                proc.stdout.close()
                raise SnapshotProtocolError("snapshot owner rejected its handshake")
            self._process = proc
            self._reader = threading.Thread(target=self._route_replies, args=(proc,), name="v1-snapshot-reader", daemon=True)
            self._reader.start()
            return proc

    def _route_replies(self, proc: subprocess.Popen[bytes]) -> None:
        from captain_hook.snapshots.client import EvidenceIncomplete, SnapshotProtocolError, read_frame

        assert proc.stdout is not None
        try:
            while True:
                reply = read_frame(proc.stdout)
                with self._waiting:
                    waiter = self._waiters.pop(reply.get("id"), None)
                if waiter is None:
                    raise SnapshotProtocolError("snapshot owner answered an unknown request")
                waiter.set_result(reply)
        except Exception as exc:
            failure = (
                EvidenceIncomplete("cancelled", "snapshot transport is closed")
                if self._closed
                else exc
                if isinstance(exc, SnapshotProtocolError)
                else SnapshotProtocolError(f"snapshot owner reply failed: {exc}")
            )
            self._fail(failure)

    def _fail(self, failure: Exception) -> None:
        with self._waiting:
            self._failure = failure
            waiters, self._waiters = self._waiters, {}
        for waiter in waiters.values():
            if not waiter.done():
                waiter.set_exception(failure)

    def exchange(
        self,
        wrapper: dict[str, object],
        *,
        foreground: bool = False,
        cleanup: bool = False,
        expires_unix_ms: int | None = None,
    ) -> dict[str, Any]:
        from captain_hook.snapshots.client import CLEANUP_SECONDS, EvidenceIncomplete, SnapshotProtocolError, encode_frame
        from captain_hook.snapshots.validation import checked
        from captain_hook.util import reqenv

        nested = wrapper.get("request")
        if cleanup and (not isinstance(nested, dict) or nested.get("operation") != "release"):
            raise SnapshotProtocolError("cleanup transport is reserved for release requests")
        if not cleanup:
            reqenv.checkpoint()
        deadline = nested.get("deadline_unix_ms") if isinstance(nested, dict) else None
        expires = (
            time.time() + CLEANUP_SECONDS
            if cleanup
            else min(time.time() + 120, deadline / 1000)
            if type(deadline) is int
            else time.time() + 120
        )
        if foreground and (remaining := reqenv.seconds_left()) is not None:
            expires = min(expires, time.time() + remaining)
        if expires_unix_ms is not None:
            expires = min(expires, expires_unix_ms / 1000)

        proc = self._ensure_started()
        assert proc.stdin is not None
        request = checked("host-request", wrapper)
        waiter: Future[dict[str, Any]] = Future()
        with self._write_lock:
            with self._waiting:
                if self._closed:
                    raise EvidenceIncomplete("cancelled", "snapshot transport is closed")
                if self._failure is not None:
                    raise self._failure
                frame_id = next(self._ids)
                self._waiters[frame_id] = waiter
            try:
                proc.stdin.write(
                    encode_frame(
                        {
                            "protocol": 1,
                            "op": "snapshot_request",
                            "id": frame_id,
                            "snapshot": request,
                            "snapshot_context": self._context.copy(),
                        }
                    )
                )
                proc.stdin.flush()
            except BaseException:
                with self._waiting:
                    self._waiters.pop(frame_id, None)
                raise

        try:
            while True:
                if not cleanup:
                    reqenv.checkpoint()
                left = expires - time.time()
                if left <= 0:
                    raise EvidenceIncomplete("deadline", "snapshot transport deadline elapsed")
                try:
                    reply = waiter.result(timeout=min(left, 0.05))
                    break
                except TimeoutError:
                    continue
        finally:
            with self._waiting:
                self._waiters.pop(frame_id, None)

        if reply["op"] != "snapshot_result":
            raise SnapshotProtocolError(str(reply.get("error", "snapshot owner answered another request")))
        return checked("host-response", reply["snapshot"])

    def close(self) -> None:
        from captain_hook.snapshots.client import EvidenceIncomplete

        with self._lifecycle:
            if self._closed:
                return
            self._closed = True
            proc, self._process = self._process, None
            reader, self._reader = self._reader, None
        self._fail(EvidenceIncomplete("cancelled", "snapshot transport is closed"))
        if proc is not None:
            if proc.stdin is not None:
                proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            if reader is not None:
                reader.join(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()


def worker_version() -> str:
    try:
        return pkg_version("capt-hook")
    except PackageNotFoundError:
        return "0.0.0"


class _ConnectionState:
    def __init__(self, writer: BinaryIO) -> None:
        self.writer = writer
        self.write_lock = threading.Lock()
        self.closed = False
        self.session_id: str | None = None
        self.harness: HarnessName | None = None
        self.pending: set[Future[None]] = set()
        self.pending_lock = threading.Lock()

    def send(self, frame: Mapping[str, Any], *, max_bytes: int = MAX_EVENT_RESPONSE_BYTES) -> None:
        with self.write_lock:
            if self.closed:
                return
            try:
                write_ndjson_frame(self.writer, frame, max_bytes=max_bytes)
            except ProtocolError as exc:
                req_id = raw_id if isinstance(raw_id := frame.get("id"), str) and raw_id else None
                write_ndjson_frame(
                    self.writer,
                    build_error(exc.code, exc.message, request_id=req_id, details=exc.details),
                    max_bytes=MAX_CONTROL_FRAME_BYTES,
                )
            except (BrokenPipeError, OSError):
                self.closed = True


class V1WorkerServer:
    """Protocol v1 NDJSON event worker over stdio pipes or a Unix domain socket."""

    def __init__(
        self,
        runtime: ProductRuntime | None = None,
        *,
        version: str | None = None,
        request_threads: int = DEFAULT_REQUEST_THREADS,
        mandatory_threads: int = MANDATORY_REQUEST_THREADS,
        background_threads: int = BACKGROUND_THREADS,
    ) -> None:
        self._runtime = runtime if runtime is not None else ProductRuntime()
        self._owns_runtime = runtime is None
        self._version = worker_version() if version is None else version
        self._started = time.monotonic()
        self._request_pool = ThreadPoolExecutor(max_workers=request_threads, thread_name_prefix="v1-req")
        self._mandatory_pool = ThreadPoolExecutor(max_workers=mandatory_threads, thread_name_prefix="v1-mandatory")
        self._background_pool = ThreadPoolExecutor(max_workers=background_threads, thread_name_prefix="v1-bg")
        self._cleanup_pool = ThreadPoolExecutor(max_workers=CLEANUP_THREADS, thread_name_prefix="v1-cleanup")
        self._cleanup_slots = threading.BoundedSemaphore(MAX_PENDING_CLEANUPS)
        self._snapshot_owner = LocalSnapshotOwner(build=self._version)
        self._in_flight = 0
        self._in_flight_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._server_socket: socket.socket | None = None
        self._socket_path: Path | None = None

    def _adjust_in_flight(self, delta: int) -> None:
        with self._in_flight_lock:
            self._in_flight += delta

    def _is_idle(self) -> bool:
        with self._in_flight_lock:
            return self._in_flight == 0

    def _uptime_ms(self) -> int:
        return int((time.monotonic() - self._started) * 1000)

    def serve_stream(self, reader: BinaryIO, writer: BinaryIO) -> None:
        """Serve one Protocol v1 NDJSON byte stream until EOF or a version-mismatch close."""
        conn = _ConnectionState(writer)
        try:
            while not self._stop_event.is_set():
                try:
                    raw = read_ndjson_frame(reader, max_bytes=MAX_EVENT_REQUEST_BYTES)
                except ProtocolError as exc:
                    conn.send(exc.to_frame(), max_bytes=MAX_CONTROL_FRAME_BYTES)
                    if exc.close_connection:
                        break
                    continue
                except OSError:
                    break
                if raw is None:
                    break
                try:
                    msg = decode_v1_frame(raw)
                except ProtocolError as exc:
                    conn.send(exc.to_frame(), max_bytes=MAX_CONTROL_FRAME_BYTES)
                    if exc.close_connection:
                        break
                    continue
                msg_type = cast(str, msg["type"])
                req_id = cast(str, msg["id"])
                if msg_type == "hello":
                    client = cast(Mapping[str, Any], msg["client"])
                    if isinstance(sid := client.get("session_id"), str) and sid:
                        conn.session_id = sid
                    if isinstance(harness := client.get("harness"), str):
                        conn.harness = cast(HarnessName, harness)
                    conn.send(build_hello_ok(req_id, version=self._version), max_bytes=MAX_CONTROL_FRAME_BYTES)
                    continue
                if msg_type == "health.ping":
                    conn.send(
                        build_health_ok(
                            req_id,
                            session_id=conn.session_id,
                            harness=conn.harness,
                            idle=self._is_idle(),
                            uptime_ms=self._uptime_ms(),
                        ),
                        max_bytes=MAX_CONTROL_FRAME_BYTES,
                    )
                    continue
                ctx = cast(Mapping[str, Any], msg["context"])
                conn.session_id = str(ctx["session_id"])
                conn.harness = cast(HarnessName, ctx["harness"])
                received = time.perf_counter()
                pool = self._mandatory_pool if self._runtime.guarded_v1(msg) else self._request_pool
                self._adjust_in_flight(1)
                future = pool.submit(self._run_event, conn, msg, received)
                with conn.pending_lock:
                    conn.pending.add(future)
                future.add_done_callback(lambda done, state=conn: self._complete_pending(state, done))
        finally:
            self._wait_pending(conn)
            with conn.write_lock:
                conn.closed = True

    def _complete_pending(self, conn: _ConnectionState, future: Future[None]) -> None:
        with conn.pending_lock:
            conn.pending.discard(future)

    def _wait_pending(self, conn: _ConnectionState) -> None:
        while True:
            with conn.pending_lock:
                pending = list(conn.pending)
            if not pending:
                return
            for future in pending:
                future.result()

    def _schedule_cleanup(self, cleanup: Callable[[], None]) -> None:
        if not self._cleanup_slots.acquire(blocking=False):
            cleanup()
            return

        def run() -> None:
            try:
                cleanup()
            finally:
                self._cleanup_slots.release()

        self._cleanup_pool.submit(run)

    def _run_event(self, conn: _ConnectionState, msg: dict[str, Any], received: float) -> None:
        req_id = cast(str, msg["id"])
        event_name = resolve_v1_event(msg).name or str(msg["type"])
        background: Background | None = None
        close_pending: Callable[[], None] | None = None
        try:
            with admitted_snapshot_clients(
                event_name,
                foreground_exchange=lambda value, expires: self._snapshot_owner.exchange(
                    value, foreground=True, expires_unix_ms=expires
                ),
                background_exchange=lambda value: self._snapshot_owner.exchange(value),
                cleanup_exchange=lambda value: self._snapshot_owner.exchange(value, cleanup=True),
            ) as cleanup:
                close_pending = cleanup
                response, background = self._runtime.dispatch_v1(msg, received=received)
            conn.send(response)
        except Exception as exc:
            logger.opt(exception=True).error("v1 worker failed while handling event")
            conn.send(
                build_error("internal_error", f"{type(exc).__name__}: {exc}", request_id=req_id),
                max_bytes=MAX_CONTROL_FRAME_BYTES,
            )
            if close_pending is not None:
                self._schedule_cleanup(close_pending)
            return
        finally:
            self._adjust_in_flight(-1)
        if background is not None:
            self._background_pool.submit(self._run_background, background, close_pending)
        elif close_pending is not None:
            self._schedule_cleanup(close_pending)

    @staticmethod
    def _run_background(background: Background, cleanup: Callable[[], None] | None) -> None:
        try:
            background()
        except Exception:
            logger.exception("v1 worker background task failed")
        finally:
            if cleanup is not None:
                cleanup()

    def bind_uds(self, socket_path: Path) -> socket.socket:
        """Validate path length, create a 0700 parent directory, and bind a 0600 Unix domain socket."""
        path_bytes = str(socket_path).encode("utf-8")
        if len(path_bytes) > MAX_UDS_PATH_BYTES:
            raise ValueError(
                f"UDS socket path exceeds {MAX_UDS_PATH_BYTES} UTF-8 bytes ({len(path_bytes)} bytes): {socket_path}"
            )
        parent = socket_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
        if socket_path.exists() or socket_path.is_symlink():
            if stat.S_ISSOCK(os.lstat(socket_path).st_mode):
                socket_path.unlink()
            else:
                raise FileExistsError(f"refusing to overwrite non-socket path: {socket_path}")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            sock.bind(str(socket_path))
        finally:
            os.umask(old_umask)
        os.chmod(socket_path, 0o600)
        sock.listen(32)
        self._server_socket = sock
        self._socket_path = socket_path
        return sock

    def serve_uds(self, socket_path: Path) -> None:
        """Listen on *socket_path* and serve concurrent Protocol v1 clients until stopped."""
        sock = self.bind_uds(socket_path)
        sock.settimeout(0.5)
        client_threads: list[threading.Thread] = []
        try:
            while not self._stop_event.is_set():
                try:
                    client_sock, _ = sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                thread = threading.Thread(target=self._serve_client_socket, args=(client_sock,), daemon=True)
                thread.start()
                client_threads.append(thread)
        finally:
            for thread in client_threads:
                thread.join(timeout=DRAIN_TIMEOUT_SECONDS)
            self.close()

    def _serve_client_socket(self, client_sock: socket.socket) -> None:
        try:
            reader = client_sock.makefile("rb", buffering=65536)
            writer = client_sock.makefile("wb", buffering=0)
            try:
                self.serve_stream(reader, writer)
            finally:
                reader.close()
                writer.close()
        finally:
            client_sock.close()

    def stop(self) -> None:
        self._stop_event.set()
        if (sock := self._server_socket) is not None:
            try:
                sock.close()
            except OSError:
                pass

    def close(self) -> None:
        self.stop()
        self._request_pool.shutdown(wait=True)
        self._mandatory_pool.shutdown(wait=True)
        self._background_pool.shutdown(wait=True)
        self._cleanup_pool.shutdown(wait=True)
        self._snapshot_owner.close()
        if self._socket_path is not None:
            try:
                if self._socket_path.exists():
                    self._socket_path.unlink()
            except OSError:
                pass
            self._socket_path = None
        if self._owns_runtime:
            self._runtime.close()


def _install_signal_handlers(server: V1WorkerServer) -> None:
    if threading.current_thread() is not threading.main_thread():
        return

    def _handle(_signum: int, _frame: object) -> None:
        server.stop()

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)


def isolate_stdio() -> tuple[BinaryIO, BinaryIO]:
    """Isolate fd 1 for NDJSON protocol frames and redirect process stdout to stderr."""
    sys.stdout.flush()
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    reader = os.fdopen(os.dup(0), "rb", buffering=65536)
    writer = os.fdopen(proto_fd, "wb", buffering=0)
    return reader, writer


def serve_stdio(*, runtime: ProductRuntime | None = None) -> None:
    """Run the Protocol v1 worker over isolated NDJSON stdio until stdin closes."""
    reader, writer = isolate_stdio()
    server = V1WorkerServer(runtime=runtime)
    _install_signal_handlers(server)
    try:
        server.serve_stream(reader, writer)
    finally:
        server.close()
        reader.close()
        writer.close()


def serve_uds(socket_path: Path, *, runtime: ProductRuntime | None = None) -> None:
    """Run the Protocol v1 worker on a 0600 Unix domain socket until stopped."""
    server = V1WorkerServer(runtime=runtime)
    _install_signal_handlers(server)
    server.serve_uds(socket_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m captain_hook.worker.v1")
    parser.add_argument("--socket", type=Path, default=None, help="Unix domain socket path (default: stdio)")
    args = parser.parse_args(argv)
    if args.socket is not None:
        serve_uds(args.socket)
    else:
        serve_stdio()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
