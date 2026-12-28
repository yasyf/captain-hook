from __future__ import annotations

import contextvars
import json
import os
import threading
import time
import traceback
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from loguru import logger

from captain_hook import app
from captain_hook.cli import EVENT_NAMES, dispatch_event, dispatch_event_verdict
from captain_hook.daemon import decision_writer
from captain_hook.daemon.context import RequestBuffers, capture_output, request_scope
from captain_hook.daemon.registry import Registry
from captain_hook.dispatch import (
    attributed,
    closed_verdict,
    denies,
    envelope_text,
    format_output,
    mandatory_completions,
)
from captain_hook.dispatch_metrics import collect_dispatch, measured_call, note_session
from captain_hook.packs import manager, plugins
from captain_hook.protocol.v1 import (
    HARNESS_TO_PROVIDER,
    ErrorCode,
    build_error,
    format_v1_response,
    resolve_deadline_unix_ms,
    resolve_v1_event,
    v1_fail_open_response,
    v1_request_to_dsl_raw,
    v1_response_denies,
    v1_with_warning,
)
from captain_hook.session import ensure_session
from captain_hook.snapshots.client import CURRENT_CLIENT, EvidenceIncomplete, fails_open
from captain_hook.transcripts import load_transcript
from captain_hook.types import Event, HookResult, RegisteredHook
from captain_hook.util import proc, reqenv
from captain_hook.worker.fail_open import ALL_HOOKS, fail_open_envelope, tally_fail_open, with_warning
from captain_hook.worker.protocol import GUARD_COMPLETED, EventRequest, EventResponse, GuardCompletion
from captain_hook.worker.service import BACKGROUND_SNAPSHOT_CLIENT

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from typing import Protocol

    type Background = Callable[[], None]

    from captain_hook.cli import CliState
    from captain_hook.dispatch import Envelope
    from captain_hook.harness.registry import HarnessAdapter, NormalizedEvent

    class RegistryLike(Protocol):
        def get(self, *, stale_after: float | None = None) -> Any: ...


PROMPT_REBUILD_WAIT_SECONDS = 2.0


@dataclass(frozen=True, slots=True)
class _Client:
    ppid: int


@dataclass(frozen=True, slots=True)
class _ScopedRequest:
    env: dict[str, str]
    cwd: str
    client: _Client
    deadline_unix_ms: int
    abandon: threading.Event


@dataclass(frozen=True, slots=True)
class NeutralOutcome:
    req_type: str
    req_id: str
    event: Event
    result: HookResult | None
    notices: tuple[str, ...] = ()
    had_verdict: bool = False
    unfinished: tuple[RegisteredHook, ...] = ()
    unfinished_cause: str = ""
    fail_open_warning: str | None = None
    ask_capable: bool = False
    session_env: Mapping[str, str] | None = None
    guard: GuardCompletion = ""
    stderr: str = ""
    elapsed_ms: float | None = None


@dataclass(frozen=True, slots=True)
class NeutralError:
    code: ErrorCode
    message: str
    req_id: str
    stderr: str = ""
    exit_code: int | None = None


def encode_v1_outcome(outcome: NeutralOutcome | NeutralError) -> dict[str, Any]:
    if isinstance(outcome, NeutralError):
        details: dict[str, Any] = {"stderr": outcome.stderr}
        if outcome.exit_code is not None:
            details["exit"] = outcome.exit_code
        return build_error(outcome.code, outcome.message, request_id=outcome.req_id, details=details)
    if outcome.unfinished:
        base = (
            format_v1_response(
                outcome.req_type,
                outcome.req_id,
                outcome.result,
                notices=outcome.notices,
                ask_capable=outcome.ask_capable,
                session_env=outcome.session_env,
            )
            if outcome.result is not None or outcome.notices
            else None
        )
        resp = mandatory_skip_v1(outcome.req_type, outcome.req_id, base, outcome.unfinished, outcome.unfinished_cause)
    else:
        resp = format_v1_response(
            outcome.req_type,
            outcome.req_id,
            outcome.result,
            notices=outcome.notices,
            ask_capable=outcome.ask_capable,
            session_env=outcome.session_env,
        )
    if outcome.fail_open_warning:
        resp = (
            v1_with_warning(resp, outcome.fail_open_warning)
            if outcome.had_verdict
            else v1_fail_open_response(outcome.req_type, outcome.req_id, outcome.fail_open_warning)
        )
    if outcome.guard:
        resp["guard"] = outcome.guard
    if outcome.stderr:
        resp["stderr"] = outcome.stderr
    if outcome.elapsed_ms is not None:
        resp["elapsed_ms"] = round(max(0.0, outcome.elapsed_ms), 3)
    return resp


def format_claude_outcome(
    outcome: NeutralOutcome,
    adapter: HarnessAdapter,
    normalized: NormalizedEvent,
) -> Envelope | None:
    output = (
        adapter.format_output(outcome.event, outcome.result, context=normalized)
        if outcome.result is not None
        else None
    )
    output = adapter.attach_notices(outcome.event, output, outcome.notices)
    if outcome.unfinished:
        output = mandatory_skip(outcome.event, output, outcome.unfinished, outcome.unfinished_cause)
    if outcome.fail_open_warning:
        output = adapter.with_warning(outcome.event, output, outcome.fail_open_warning)
    return attributed(outcome.event, normalized.raw, output)


class ProductRuntime:
    def __init__(
        self,
        *,
        registry_factory: Callable[[CliState], RegistryLike] = Registry,
        dispatcher: Callable[..., tuple[Envelope | None, Background]] = dispatch_event,
        transcript_loader: Callable[..., Any] = load_transcript,
        install_writer: bool = True,
    ) -> None:
        self._registry_factory = registry_factory
        self._dispatcher = dispatcher
        self._transcript_loader = transcript_loader
        self._registries: dict[tuple[str, str, tuple[str, ...] | None, tuple[Path, ...]], RegistryLike] = {}
        self._registries_guard = threading.Lock()
        self._guarded_events: dict[tuple[str, str], frozenset[str]] = {}
        self._writer = decision_writer.install() if install_writer else None

    def guarded(self, request: EventRequest) -> bool:
        """Whether *request* takes the reserved lane: the client flagged it, or the loaded registry guards its event."""
        if request.mandatory:
            return True
        from captain_hook.harness.registry import detect_provider, resolve_event_name

        with reqenv.use_request(
            reqenv.RequestOverrides(env=request.env, cwd=request.cwd, client_ppid=request.client_ppid, session_id="")
        ):
            scope = "pi" if detect_provider(request.event) == "pi" else "claude"
        guarded = self._guarded_events.get((request.root, scope), frozenset())
        if request.event in guarded:
            return True
        try:
            return resolve_event_name(request.event).name in guarded
        except KeyError:
            return False

    def guarded_v1(self, msg: Mapping[str, Any]) -> bool:
        """Whether a Protocol v1 request takes the reserved mandatory lane."""
        ctx = msg.get("context")
        if isinstance(ctx, Mapping) and ctx.get("mandatory") is True:
            return True
        if not isinstance(ctx, Mapping):
            return False
        root = str(ctx.get("root") or ctx.get("cwd") or "")
        scope = "pi" if ctx.get("harness") == "pi" else "claude"
        guarded = self._guarded_events.get((root, scope), frozenset())
        if not guarded:
            return False
        try:
            return resolve_v1_event(msg).name in guarded
        except KeyError:
            return False

    def dispatch_v1(
        self,
        msg: Mapping[str, Any],
        *,
        env_override: dict[str, str] | None = None,
        abandon: threading.Event | None = None,
        ephemeral_session: bool = False,
        session_env: Mapping[str, str] | None = None,
        received: float | None = None,
        discovery_stdout: list[str] | None = None,
    ) -> tuple[dict[str, Any], Background | None]:
        """Dispatch one validated Protocol v1 neutral event request and return its ``<event>.ok`` or ``error`` frame."""
        started = time.perf_counter()
        arrival = started if received is None else received
        req_type = str(msg["type"])
        req_id = str(msg["id"])
        ctx = cast(Mapping[str, Any], msg["context"])
        root = str(ctx.get("root") or ctx["cwd"])
        abandoned: list[str] = []
        warmups: list[str] = []
        with collect_dispatch(req_type, req_id) as metrics:
            try:
                outcome, background = self._respond_neutral(
                    msg,
                    started=started,
                    env_override=env_override,
                    abandon=abandon,
                    ephemeral_session=ephemeral_session,
                    session_env=session_env,
                    abandoned=abandoned,
                    warmups=warmups,
                    discovery_stdout=discovery_stdout,
                )
                return encode_v1_outcome(outcome), background
            finally:
                finished = time.perf_counter()
                elapsed_ms = (finished - started) * 1000
                logger.bind(
                    event=req_type,
                    root=root,
                    client_pid=int(ctx.get("client_pid") or 0),
                    queue_ms=round((started - arrival) * 1000, 1),
                    elapsed_ms=round(elapsed_ms, 1),
                    abandoned=abandoned,
                    warmups=warmups,
                    **(metrics.summary((finished - arrival) * 1000) if metrics is not None else {}),
                ).info("dispatch_v1")

    def _respond_neutral(
        self,
        msg: Mapping[str, Any],
        *,
        started: float | None,
        env_override: dict[str, str] | None,
        abandon: threading.Event | None,
        ephemeral_session: bool,
        session_env: Mapping[str, str] | None,
        abandoned: list[str],
        warmups: list[str],
        discovery_stdout: list[str] | None,
        agent_transcript_path: str | None = None,
        ephemeral_cwd: bool = False,
        omitted_fields: frozenset[str] = frozenset(),
    ) -> tuple[NeutralOutcome | NeutralError, Background | None]:
        req_type = str(msg["type"])
        req_id = str(msg["id"])
        ctx = cast(Mapping[str, Any], msg["context"])
        event = resolve_v1_event(msg)
        raw = v1_request_to_dsl_raw(
            msg,
            ephemeral_session=ephemeral_session,
            ephemeral_cwd=ephemeral_cwd,
            agent_transcript_path=agent_transcript_path,
            omitted_fields=omitted_fields,
        )
        harness = str(ctx["harness"])
        provider = HARNESS_TO_PROVIDER[harness]
        if env_override is not None:
            env = env_override
        else:
            ctx_env = dict(cast(Mapping[str, str], ctx.get("env") or {}))
            env = dict(os.environ) | ctx_env
            if "CAPT_HOOK_PROVIDER" not in ctx_env or provider != "claude":
                env["CAPT_HOOK_PROVIDER"] = provider
        cwd = str(ctx["cwd"])
        root = str(ctx.get("root") or cwd)
        session_id = None if ephemeral_session else str(ctx["session_id"])
        raw_deadline = ctx.get("deadline_unix_ms")
        client_pid = int(ctx.get("client_pid") or 0)
        client_ppid = int(ctx.get("client_ppid") or 0)
        walk_start_pid = client_pid if harness == "pi" and client_pid > 0 else client_ppid
        scoped = _ScopedRequest(
            env=env,
            cwd=cwd,
            client=_Client(walk_start_pid),
            deadline_unix_ms=resolve_deadline_unix_ms(
                req_type, raw_deadline if isinstance(raw_deadline, int) else None
            ),
            abandon=abandon if abandon is not None else threading.Event(),
        )
        mandatory = bool(ctx.get("mandatory", False))
        ask_capable = bool(msg.get("ask_capable", False))
        with request_scope(scoped, session_id) as buffers:
            note_session(session_id)
            try:
                outcome, background = self._dispatch_neutral(
                    req_type=req_type,
                    req_id=req_id,
                    root=root,
                    provider=provider,
                    native_event=str(ctx.get("native_event") or req_type),
                    event=event,
                    raw=raw,
                    session_id=session_id,
                    mandatory=mandatory,
                    ask_capable=ask_capable,
                    session_env=session_env,
                    buffers=buffers,
                    discovery_stdout=discovery_stdout,
                )
            except SystemExit as exc:
                if discovery_stdout is not None and (extra := buffers.stdout.getvalue()):
                    discovery_stdout.append(extra)
                code = _exit_code(exc.code)
                return NeutralError(
                    code="internal_error",
                    message=f"hook exited with status {code}",
                    req_id=req_id,
                    stderr=buffers.stderr.getvalue(),
                    exit_code=code,
                ), None
            except EvidenceIncomplete as exc:
                if discovery_stdout is not None and (extra := buffers.stdout.getvalue()):
                    discovery_stdout.append(extra)
                elapsed_ms = (time.perf_counter() - started) * 1000 if started is not None else None
                if fails_open(exc):
                    warning = (
                        tally_fail_open(event, session_id, [f"{ALL_HOOKS}: {exc.status}: {exc.reason}"])
                        if session_id
                        else None
                    )
                    return NeutralOutcome(
                        req_type=req_type,
                        req_id=req_id,
                        event=event,
                        result=None,
                        had_verdict=False,
                        fail_open_warning=warning,
                        ask_capable=ask_capable,
                        session_env=session_env,
                        stderr=buffers.stderr.getvalue(),
                        elapsed_ms=elapsed_ms,
                    ), None
                logger.opt(exception=True).error("dispatch_v1 failed")
                buffers.stderr.write(traceback.format_exc())
                return NeutralError(
                    code="internal_error",
                    message=f"{type(exc).__name__}: {exc}",
                    req_id=req_id,
                    stderr=buffers.stderr.getvalue(),
                ), None
            except Exception as exc:
                if discovery_stdout is not None and (extra := buffers.stdout.getvalue()):
                    discovery_stdout.append(extra)
                logger.opt(exception=True).error("dispatch_v1 failed")
                buffers.stderr.write(traceback.format_exc())
                return NeutralError(
                    code="internal_error",
                    message=f"{type(exc).__name__}: {exc}",
                    req_id=req_id,
                    stderr=buffers.stderr.getvalue(),
                ), None
            finally:
                abandoned.extend(reqenv.abandoned())
                warmups.extend(reqenv.warmups())
            if discovery_stdout is not None and (extra := buffers.stdout.getvalue()):
                discovery_stdout.append(extra)
            elapsed_ms = (time.perf_counter() - started) * 1000 if started is not None else None
            return replace(outcome, stderr=buffers.stderr.getvalue(), elapsed_ms=elapsed_ms), background

    def _dispatch_neutral(
        self,
        *,
        req_type: str,
        req_id: str,
        root: str,
        provider: reqenv.Provider,
        native_event: str,
        event: Event,
        raw: dict[str, Any],
        session_id: str | None,
        mandatory: bool,
        ask_capable: bool,
        session_env: Mapping[str, str] | None,
        buffers: RequestBuffers,
        discovery_stdout: list[str] | None,
    ) -> tuple[NeutralOutcome, Background]:
        from captain_hook.harness.registry import NormalizedEvent, use_dispatch

        session_dir = ensure_session(_session(session_id)) if session_id else None
        stale_after = PROMPT_REBUILD_WAIT_SECONDS if event is Event.UserPromptSubmit else None
        if event is Event.SessionStart and session_id:
            proc.SESSION_PLUGIN_DIRS.discard(session_id)

        scope = "pi" if provider == "pi" else "claude"
        normalized = NormalizedEvent(provider=provider, event=event, raw=raw, source_event=native_event)
        unfinished_cause = ""
        with use_dispatch(normalized):
            def get_snapshot() -> Any:
                packs = plugins.session_packs()
                dirs = () if packs is not None else proc.agent_plugin_dirs()
                plugin_dirs = tuple(path for path in dirs if (path / manager.PLUGIN_PACK_DIRNAME).is_dir())
                return self._registry(root, provider, packs, plugin_dirs).get(stale_after=stale_after)

            snapshot = measured_call("registry", "", get_snapshot)
            if (foreground := CURRENT_CLIENT.get()) is not None:
                foreground.bind_tool_registry(snapshot.tools)
            if (background_client := BACKGROUND_SNAPSHOT_CLIENT.get()) is not None:
                background_client.bind_tool_registry(snapshot.tools)
            if discovery_stdout is not None and snapshot.discovery_stdout:
                discovery_stdout.append(snapshot.discovery_stdout)
            buffers.stderr.write(snapshot.discovery_stderr)
            with app.use_state(snapshot.state):
                self._guarded_events[(root, scope)] = guarded_events(snapshot.state)
                required = mandatory_completions(event)
                try:
                    verdict, background = dispatch_event_verdict(
                        Path(root),
                        event,
                        raw,
                        session_dir=session_dir,
                        transcript_loader=self._transcript_loader,
                    )
                except (Exception, SystemExit) as exc:
                    unfinished = unfinished_mandatory(required)
                    settled = reqenv.mandatory_phase().verdict
                    if not unfinished and settled is None:
                        raise
                    logger.bind(hooks=[hook.name for hook in unfinished]).opt(exception=True).error(
                        "dispatch failed; keeping the mandatory verdict and skipping unfinished hooks"
                    )
                    buffers.stderr.write(traceback.format_exc())
                    result = settled
                    notices: tuple[str, ...] = ()
                    unfinished_cause = f"{type(exc).__name__}: {exc}"
                    had_verdict = True
                    background = _nothing
                else:
                    result = verdict.result
                    notices = verdict.notices
                    had_verdict = result is not None or bool(notices)
                    if unfinished := unfinished_mandatory(required):
                        unfinished_cause = "left unrun"
                        had_verdict = True
                context = contextvars.copy_context()
                guard = _guard_completion(event) if mandatory and not unfinished else ""
        warning = (
            tally_fail_open(event, session_id, gaps)
            if session_id and (gaps := reqenv.evidence_gaps())
            else None
        )
        outcome = NeutralOutcome(
            req_type=req_type,
            req_id=req_id,
            event=event,
            result=result,
            notices=notices,
            had_verdict=had_verdict,
            unfinished=tuple(unfinished),
            unfinished_cause=unfinished_cause,
            fail_open_warning=warning,
            ask_capable=ask_capable,
            session_env=session_env,
            guard=guard,
        )
        return outcome, lambda: context.run(_run_detached, background, session_id)

    def dispatch(self, request: EventRequest) -> tuple[EventResponse, Background | None]:
        started = time.perf_counter()
        abandoned: list[str] = []
        warmups: list[str] = []
        with collect_dispatch(request.event, request.id) as metrics:
            try:
                response, background = self._respond(request, abandoned, warmups)
                return replace(response, warmup=bool(warmups)), background
            finally:
                finished = time.perf_counter()
                elapsed_ms = (finished - started) * 1000
                logger.bind(
                    event=request.event,
                    root=request.root,
                    client_pid=request.client_pid,
                    queue_ms=round((started - request.received) * 1000, 1),
                    elapsed_ms=round(elapsed_ms, 1),
                    abandoned=abandoned,
                    warmups=warmups,
                    **(metrics.summary((finished - request.received) * 1000) if metrics is not None else {}),
                ).info("dispatch")

    def _respond(
        self, request: EventRequest, abandoned: list[str], warmups: list[str]
    ) -> tuple[EventResponse, Background | None]:
        from captain_hook.harness.registry import (
            adapter_for,
            detect_provider,
            normalize_event,
            resolve_event_name,
            use_dispatch,
        )
        from captain_hook.protocol.v1 import V1_SUPPORTED_EVENTS

        try:
            event = resolve_event_name(request.event)
        except KeyError:
            return EventResponse(
                stderr=f"Invalid event type: {request.event!r}. Valid event names are: {EVENT_NAMES}\n",
                exit=1,
            ), None
        if not request.payload_raw.strip():
            return EventResponse(), None
        try:
            raw = cast(object, json.loads(request.payload_raw))
            parse_error = None
        except (json.JSONDecodeError, ValueError) as exc:
            raw = None
            parse_error = exc
        raw_dict = cast(dict[str, Any], raw) if isinstance(raw, dict) else None
        initial_session_id = (
            (raw_dict.get("session_id") or raw_dict.get("conversation_id")) if raw_dict is not None else None
        ) or request.env.get("CURSOR_CONVERSATION_ID")
        initial_session_id = initial_session_id if isinstance(initial_session_id, str) and initial_session_id else None

        if (
            self._dispatcher is dispatch_event
            and parse_error is None
            and raw_dict is not None
            and event in V1_SUPPORTED_EVENTS
        ):
            env_ctx = reqenv.RequestOverrides(
                env=request.env,
                cwd=request.cwd,
                client_ppid=request.client_ppid,
                session_id=initial_session_id or "",
            )
            with reqenv.use_request(env_ctx):
                provider = detect_provider(request.event, raw_dict)
                adapter = adapter_for(provider)
                call = adapter.to_v1_request(
                    request.event,
                    raw_dict,
                    request_id=str(request.id),
                    cwd=request.cwd,
                    root=request.root,
                    mandatory=request.mandatory,
                    client_pid=request.client_pid,
                    client_ppid=request.client_ppid,
                    deadline_unix_ms=request.deadline_unix_ms,
                    env=request.env,
                )
            captured_stdout: list[str] = []
            outcome, background = self._respond_neutral(
                call.request,
                started=None,
                env_override=request.env,
                abandon=request.abandon,
                ephemeral_session=call.ephemeral_session,
                session_env=call.session_env,
                abandoned=abandoned,
                warmups=warmups,
                discovery_stdout=captured_stdout,
                agent_transcript_path=call.agent_transcript_path,
                ephemeral_cwd=call.ephemeral_cwd,
                omitted_fields=call.omitted_fields,
            )
            if isinstance(outcome, NeutralError):
                stdout = "".join(captured_stdout)
                if outcome.exit_code is not None:
                    resp = EventResponse(status="ok", stdout=stdout, stderr=outcome.stderr, exit=outcome.exit_code)
                    return resp, None
                return EventResponse(status="error", stdout=stdout, stderr=outcome.stderr, exit=1), None
            v1_event = resolve_v1_event(call.request)
            canonical_raw = v1_request_to_dsl_raw(call)
            normalized = call.as_normalized(canonical_raw)
            reply_ctx = reqenv.RequestOverrides(
                env=request.env,
                cwd=request.cwd,
                client_ppid=request.client_ppid,
                session_id=call.session_id or "",
            )
            with reqenv.use_request(reply_ctx), use_dispatch(normalized):
                if provider == "claude":
                    envelope = format_claude_outcome(outcome, adapter, normalized)
                else:
                    envelope = adapter.from_v1_response(encode_v1_outcome(outcome), call)
                    envelope = attributed(v1_event, canonical_raw, envelope)
            stdout = "".join(captured_stdout) + (envelope_text(envelope) + "\n" if envelope else "")
            resp = EventResponse(status="ok", stdout=stdout, stderr=outcome.stderr, exit=0, guard=outcome.guard)
            return resp, background

        scoped = _ScopedRequest(
            env=request.env,
            cwd=request.cwd,
            client=_Client(request.client_ppid),
            deadline_unix_ms=request.deadline_unix_ms,
            abandon=request.abandon,
        )
        with request_scope(scoped, initial_session_id) as buffers:
            if parse_error is not None:
                note_session(initial_session_id)
                buffers.stderr.write(f"Malformed stdin: {parse_error}\n")
                return self._response(buffers), None
            normalized = normalize_event(request.event, raw_dict) if raw_dict is not None else None
            session_id = normalized.session_id if normalized is not None else initial_session_id
            dispatch_raw = normalized.raw if normalized is not None else raw
            dispatch_event_kind = normalized.event if normalized is not None else event
            note_session(session_id)
            try:
                if normalized is not None:
                    with use_dispatch(normalized):
                        if session_id != initial_session_id and (bound := reqenv.current()) is not None:
                            with reqenv.use_request(replace(bound, session_id=session_id or "")):
                                background, guard = self._dispatch(
                                    request,
                                    dispatch_event_kind,
                                    dispatch_raw,
                                    session_id,
                                    buffers,
                                )
                        else:
                            background, guard = self._dispatch(
                                request,
                                dispatch_event_kind,
                                dispatch_raw,
                                session_id,
                                buffers,
                            )
                else:
                    background, guard = self._dispatch(request, dispatch_event_kind, dispatch_raw, session_id, buffers)
            except SystemExit as exc:
                return self._response(buffers, exit_code=_exit_code(exc.code)), None
            except EvidenceIncomplete as exc:
                if fails_open(exc):
                    warning = (
                        tally_fail_open(dispatch_event_kind, session_id, [f"{ALL_HOOKS}: {exc.status}: {exc.reason}"])
                        if session_id
                        else None
                    )
                    envelope = attributed(
                        dispatch_event_kind,
                        dispatch_raw if isinstance(dispatch_raw, dict) else {},
                        fail_open_envelope(dispatch_event_kind, warning) if warning else None,
                    )
                    return EventResponse(stdout=envelope_text(envelope) + "\n" if envelope else ""), None
                logger.opt(exception=True).error("dispatch failed")
                buffers.stderr.write(traceback.format_exc())
                return self._response(buffers, status="error", exit_code=1), None
            except Exception:
                logger.opt(exception=True).error("dispatch failed")
                buffers.stderr.write(traceback.format_exc())
                return self._response(buffers, status="error", exit_code=1), None
            finally:
                abandoned.extend(reqenv.abandoned())
                warmups.extend(reqenv.warmups())
            return self._response(buffers, guard=guard), background

    def close(self, timeout: float = decision_writer.DRAIN_SECONDS) -> None:
        if self._writer is None:
            return
        decision_writer.uninstall(self._writer, timeout)
        self._writer = None

    def _dispatch(
        self,
        request: EventRequest,
        event: Event,
        raw: Any,
        session_id: str | None,
        buffers: RequestBuffers,
    ) -> tuple[Background, GuardCompletion]:
        from captain_hook.harness.registry import current_provider

        session_dir = ensure_session(_session(session_id)) if session_id else None
        stale_after = PROMPT_REBUILD_WAIT_SECONDS if event is Event.UserPromptSubmit else None
        if event is Event.SessionStart and session_id:
            proc.SESSION_PLUGIN_DIRS.discard(session_id)
        provider = current_provider() or "claude"
        scope = "pi" if provider == "pi" else "claude"

        def get_snapshot() -> Any:
            packs = plugins.session_packs()
            dirs = () if packs is not None else proc.agent_plugin_dirs()
            plugin_dirs = tuple(path for path in dirs if (path / manager.PLUGIN_PACK_DIRNAME).is_dir())
            return self._registry(request.root, provider, packs, plugin_dirs).get(stale_after=stale_after)

        snapshot = measured_call("registry", "", get_snapshot)
        if (foreground := CURRENT_CLIENT.get()) is not None:
            foreground.bind_tool_registry(snapshot.tools)
        if (background_client := BACKGROUND_SNAPSHOT_CLIENT.get()) is not None:
            background_client.bind_tool_registry(snapshot.tools)
        buffers.stdout.write(snapshot.discovery_stdout)
        buffers.stderr.write(snapshot.discovery_stderr)
        with app.use_state(snapshot.state):
            self._guarded_events[(request.root, scope)] = guarded_events(snapshot.state)
            required = mandatory_completions(event)
            try:
                output, background = self._dispatcher(
                    Path(request.root),
                    event,
                    raw,
                    session_dir=session_dir,
                    transcript_loader=self._transcript_loader,
                )
            except (Exception, SystemExit) as exc:
                unfinished = unfinished_mandatory(required)
                settled = reqenv.mandatory_phase().verdict
                if not unfinished and settled is None:
                    raise
                logger.bind(hooks=[hook.name for hook in unfinished]).opt(exception=True).error(
                    "dispatch failed; keeping the mandatory verdict and skipping unfinished hooks"
                )
                buffers.stderr.write(traceback.format_exc())
                verdict = format_output(event, settled) if settled is not None else None
                cause = f"{type(exc).__name__}: {exc}"
                output = mandatory_skip(event, verdict, unfinished, cause) if unfinished else verdict
                background = _nothing
            else:
                if unfinished := unfinished_mandatory(required):
                    output = mandatory_skip(event, output, unfinished, "left unrun")
            context = contextvars.copy_context()
            guard = _guard_completion(event) if request.mandatory and not unfinished else ""
        if session_id and (gaps := reqenv.evidence_gaps()) and (warning := tally_fail_open(event, session_id, gaps)):
            output = with_warning(event, output, warning)
        output = attributed(event, raw, output)
        if output:
            buffers.stdout.write(envelope_text(output) + "\n")
        return lambda: context.run(_run_detached, background, session_id), guard

    def _registry(
        self, root: str, provider: str, packs: tuple[str, ...] | None, plugin_dirs: tuple[Path, ...]
    ) -> RegistryLike:
        key = (root, provider, packs, plugin_dirs)
        with self._registries_guard:
            if (registry := self._registries.get(key)) is None:
                from captain_hook.cli import CliState

                registry = self._registry_factory(CliState(root=Path(root), packs=packs, plugin_dirs=plugin_dirs))
                self._registries[key] = registry
            return registry

    @staticmethod
    def _response(
        buffers: RequestBuffers,
        *,
        status: Literal["ok", "error"] = "ok",
        exit_code: int = 0,
        guard: GuardCompletion = "",
    ) -> EventResponse:
        return EventResponse(
            status=status,
            stdout=buffers.stdout.getvalue(),
            stderr=buffers.stderr.getvalue(),
            exit=exit_code,
            guard=guard,
        )


def _guard_completion(event: Event) -> GuardCompletion:
    state = app.current_state()
    guard_packs = manager.GUARD_PACKS | {
        hook.pack_name for hook in state.hooks if hook.spec.mandatory and hook.pack_name
    }
    if any(error.pack in guard_packs for error in state.load_errors):
        return ""
    guards = app.get_mandatory_hooks(event)
    if event in (Event.PreToolUse | Event.PermissionRequest) and not any(
        hook.pack_name in manager.GUARD_PACKS for hook in guards
    ):
        return ""
    completed = Counter(reqenv.mandatory_completed())
    required = mandatory_completions(event)
    return GUARD_COMPLETED if all(completed[key] == 1 for key in required) else ""


def unfinished_mandatory(required: Mapping[str, RegisteredHook]) -> list[RegisteredHook]:
    completed = Counter(reqenv.mandatory_completed())
    unfinished = [hook for key, hook in required.items() if completed[key] != 1]
    return unfinished or (list(required.values()) if reqenv.mandatory_phase().failed else [])


def mandatory_skip(event: Event, output: Envelope | None, unfinished: Sequence[RegisteredHook], cause: str) -> Envelope:
    names = [hook.name for hook in unfinished]
    message = (
        f"capt-hook: the mandatory hook {', '.join(names)} did not complete ({cause}) and did not check this call. "
        "Run `capt-hook logs` to see why."
    )
    if denies(output):
        return with_warning(event, output, message)
    for hook in unfinished:
        if (closed := closed_verdict(hook, "unfinished", cause)) is not None:
            return with_warning(event, format_output(event, closed), message)
    return fail_open_envelope(event, message)


def mandatory_skip_v1(
    req_type: str,
    req_id: str,
    resp: dict[str, Any] | None,
    unfinished: Sequence[RegisteredHook],
    cause: str,
) -> dict[str, Any]:
    names = [hook.name for hook in unfinished]
    message = (
        f"capt-hook: the mandatory hook {', '.join(names)} did not complete ({cause}) and did not check this call. "
        "Run `capt-hook logs` to see why."
    )
    if resp is not None and v1_response_denies(resp):
        return v1_with_warning(resp, message)
    for hook in unfinished:
        if (closed := closed_verdict(hook, "unfinished", cause)) is not None:
            return v1_with_warning(format_v1_response(req_type, req_id, closed), message)
    return v1_fail_open_response(req_type, req_id, message)


def guarded_events(state: app.State) -> frozenset[str]:
    return frozenset(event.name for hook in state.hooks if hook.spec.mandatory for event in hook.spec.events)


def _nothing() -> None:
    return None


def _run_detached(background: Background, session_id: str | None) -> None:
    token = CURRENT_CLIENT.set(BACKGROUND_SNAPSHOT_CLIENT.get())
    replied = len(reqenv.evidence_gaps())
    late: list[str] = []
    try:
        with capture_output():
            try:
                background()
            except EvidenceIncomplete as exc:
                if not fails_open(exc):
                    logger.bind(status=exc.status, reason=exc.reason).error("post-reply evidence incomplete")
                    raise
                late.append(f"{ALL_HOOKS}: {exc.status}: {exc.reason}")
            except Exception:
                logger.exception("post-reply dispatch failed")
    finally:
        CURRENT_CLIENT.reset(token)
    late = reqenv.evidence_gaps()[replied:] + late
    if session_id and late:
        tally_fail_open(None, session_id, late)


def _session(session_id: str):
    from cc_transcript.ids import SessionId

    return SessionId(session_id)


def _exit_code(code: object) -> int:
    return code if type(code) is int else 0 if code is None else 1
