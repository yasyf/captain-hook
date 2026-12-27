from __future__ import annotations

import atexit
import functools
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, overload
from unittest import mock

from cc_transcript.parser import parse_event
from cc_transcript.query import Session
from pydantic import BaseModel

from captain_hook.conditions import matches_conditions
from captain_hook.context import HookContext
from captain_hook.dispatch import execute_hook, surfacing_handler_errors
from captain_hook.events import (
    BaseHookEvent,
    ResourcePressureEvent,
    SessionEndEvent,
    SessionStartEvent,
    StopEvent,
    SubagentStartEvent,
    SubagentStopEvent,
    ToolHookEvent,
    UserPromptSubmitEvent,
)
from captain_hook.hook_lint import result_violations
from captain_hook.prompt import Prompt
from captain_hook.results import format_output
from captain_hook.session import SessionStore
from captain_hook.snapshots.client import RemoteSession
from captain_hook.testing.session_cache import SessionCache
from captain_hook.testing.snapshots import fixture_transcript
from captain_hook.testing.types import Allow, Ask, Block, FileFixture, Input, Rewrite, TranscriptFixture, Warn
from captain_hook.transcripts import lift_session, load_transcript
from captain_hook.types import Action, Event, HookResult, Tool
from captain_hook.util import reqenv

if TYPE_CHECKING:
    from spawnllm import Decision

    from captain_hook.harness.registry import V1FrontendCall
    from captain_hook.protocol.v1 import HarnessName
    from captain_hook.tickets import Ticket

STUB_FIELD_VALUES: dict[str, Any] = {
    "block": True,
    "confident": True,
    "fire": True,
    "action": "block",
    "reasoning": "inline test stub",
    "reason": "inline test stub",
    "safe": False,
    "allow": False,
}

FIXTURE_FILE_COUNTER = count()


@dataclass
class StubbedContext(HookContext):
    """HookContext for inline tests: ``call_llm`` and ``decide_verdict`` fabricate a deterministic verdict
    from ``STUB_FIELD_VALUES`` merged with the per-test ``Input.llm`` overrides, whichever backend judges."""

    llm: dict[str, Any] = field(default_factory=dict)
    decisions: dict[str, Any] = field(default_factory=dict)

    @overload
    def call_llm[M: BaseModel](
        self, template: str | Prompt, *args: Any, response_model: type[M], **kwargs: Any
    ) -> M: ...
    @overload
    def call_llm(self, template: str | Prompt, *args: Any, response_model: None = None, **kwargs: Any) -> str: ...
    def call_llm(
        self, template: str | Prompt, *args: Any, response_model: type[BaseModel] | None = None, **kwargs: Any
    ) -> str | BaseModel:
        if isinstance(error := self.llm.get("error"), BaseException):
            raise error
        if response_model is None:
            return "stubbed"
        return self.stub_verdict(response_model)

    def decide_verdict[M: BaseModel](self, instructions: str, state: str, response_model: type[M], **kwargs: Any) -> M:
        if isinstance(error := self.llm.get("error"), BaseException):
            raise error
        return self.stub_verdict(response_model)

    def stub_verdict[M: BaseModel](self, response_model: type[M]) -> M:
        values = STUB_FIELD_VALUES | self.llm
        return response_model(
            **{
                name: values.get(name, None if info.default is None else "")
                for name, info in response_model.model_fields.items()
                if name in values or info.default is None
            }
        )

    def decide(self, state: Any, questions: Mapping[str, Any], **kwargs: Any) -> Decision:
        from spawnllm import Decision

        if isinstance(error := self.decisions.get("error"), BaseException):
            raise error
        return Decision({id: self.decisions[id] for id in questions}, "stubbed", 0, 0.0)

    def diff(self, source: str = "uncommitted", **kwargs: Any) -> str:
        return "diff --git a/inline-test b/inline-test\n@@ -1 +1 @@\n-before\n+after"

    @classmethod
    def wrapping(
        cls, ctx: HookContext, llm: dict[str, Any] | None = None, decisions: dict[str, Any] | None = None
    ) -> StubbedContext:
        return cls(
            session=ctx.session,
            transcript=ctx.transcript,
            settings=ctx.settings,
            project_root=ctx.project_root,
            root_transcript=ctx.root_transcript,
            root_path=ctx.root_path,
            llm=llm or {},
            decisions=decisions or {},
        )


@functools.cache
def fixture_file_dir() -> Path:
    root = Path(tempfile.mkdtemp(prefix="capt-hook-fixture-"))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    return root


def home_fixture_dir() -> Path:
    root = Path(tempfile.mkdtemp(prefix="capt-hook-home-"))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    return root


def seeded_session_dir(seen: dict[str, list[str]] | None, state: list[BaseModel] | None) -> Path:
    from captain_hook.state import SeenKeys

    session_dir = fixture_file_dir() / f"session-{next(FIXTURE_FILE_COUNTER)}"
    session_dir.mkdir()
    store = SessionStore(session_dir)
    if seen is not None:
        store[SeenKeys].set(SeenKeys(seen={scope: list(keys) for scope, keys in seen.items()}))
    for model in state or ():
        store[type(model)].set(model)
    return session_dir


@contextmanager
def stubbed_commands(commands: dict[str, str | tuple[int, str]] | None) -> Iterator[None]:
    from spawnllm import proc

    from captain_hook import orca_socket

    if not commands:
        yield
        return
    prefixes = sorted(((tuple(key.split()), stdout) for key, stdout in commands.items()), key=lambda p: -len(p[0]))
    real_run = subprocess.run
    real_cli = proc.run_cli

    def run(
        args: str | Sequence[str | os.PathLike[str]], *pargs: Any, **kwargs: Any
    ) -> subprocess.CompletedProcess[Any]:
        argv = tuple(str(args).split()) if isinstance(args, str) else tuple(str(arg) for arg in args)
        text_mode = any(kwargs.get(key) for key in ("text", "universal_newlines", "encoding", "errors"))
        for prefix, outcome in prefixes:
            if argv[: len(prefix)] == prefix:
                returncode, stdout, stderr = (
                    (0, outcome, "") if isinstance(outcome, str) else (outcome[0], "", outcome[1])
                )
                return subprocess.CompletedProcess(
                    args,
                    returncode,
                    stdout=stdout if text_mode else stdout.encode(),
                    stderr=stderr if text_mode else stderr.encode(),
                )
        return real_run(args, *pargs, **kwargs)

    def run_cli(args: list[str], **kwargs: Any) -> str:
        argv = tuple(args)
        if any(argv[: len(prefix)] == prefix for prefix, _ in prefixes):
            kwargs["checkpoint"] = None
        return real_cli(args, **kwargs)

    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(subprocess, "run", run))
        stack.enter_context(mock.patch.object(proc, "run_cli", run_cli))
        stack.enter_context(mock.patch.object(orca_socket, "call", side_effect=orca_socket.OrcaUnavailable))
        board_probe = ("cc-present", "outcomes", "--all", "--session")
        if any(
            board_probe[: len(prefix)] == prefix or prefix[: len(board_probe)] == board_probe for prefix, _ in prefixes
        ):
            stack.enter_context(mock.patch("captain_hook.tickets.context.has_board", return_value=True))
        yield


def materialize_file(fixture: FileFixture) -> str:
    base = home_fixture_dir() if fixture.home else fixture_file_dir()
    path = base / (fixture.name or f"fixture-{next(FIXTURE_FILE_COUNTER)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(fixture.content.encode() if fixture.content is not None else b"x" * (fixture.size or 0))
    return str(path)


def fixture_line(index: int, message: dict[str, Any]) -> dict[str, Any]:
    line = {"sessionId": "fixture", "timestamp": "2026-01-01T00:00:00Z"} | {"uuid": f"fixture-{index}"} | dict(message)
    match line:
        case {"type": "assistant", "message": dict() as inner} if "model" not in inner:
            return line | {"message": {"model": "<fixture>"} | inner}
        case _:
            return line


def fixture_session(messages: list[dict[str, Any]], *, path: Path | None = None) -> Session:
    """Build a ``Session`` from raw transcript-line dicts, synthesizing missing envelope fields."""
    return lift_session(
        [
            event
            for index, message in enumerate(messages)
            if (event := parse_event(fixture_line(index, message))) is not None
        ],
        path=path,
    )


def fixture_file(messages: list[dict[str, Any]]) -> Path:
    """Write raw transcript-line dicts to a temporary transcript file, synthesizing missing envelope fields."""
    path = fixture_file_dir() / f"fixture-{next(FIXTURE_FILE_COUNTER)}.jsonl"
    path.write_bytes(
        b"\n".join(json.dumps(fixture_line(index, message)).encode() for index, message in enumerate(messages))
    )
    return path


def disk_fixture_session(messages: list[dict[str, Any]]) -> RemoteSession:
    """Write a temporary transcript and read it through an isolated native evidence owner."""
    return fixture_transcript(fixture_file(messages))


def build_context(
    transcript: Session | RemoteSession | None = None,
    transcript_path: str | Path | None = None,
    session_dir: Path | None = None,
    project_root: Path | None = None,
) -> HookContext:
    return HookContext(
        session=SessionStore(session_dir),
        transcript=(
            transcript
            if transcript is not None
            else fixture_transcript(transcript_path)
            if transcript_path is not None
            else load_transcript(None)
        ),
        settings=None,
        project_root=project_root,
    )


def omit_none(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def make_tool_input(
    tool: str,
    command: str | None,
    file: str | None,
    content: str | None,
    old: str | None,
    offset: int | None = None,
    limit: int | None = None,
    agent_type: str | None = None,
    model: str | None = None,
    prompt: str | None = None,
    script: str | None = None,
    tool_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if tool_input is not None:
        return tool_input
    match tool:
        case "Bash" | "Execute":
            return omit_none({"command": command, "timeout": None, "description": None})
        case "Edit":
            return {"file_path": file or "", "old_string": old or "", "new_string": content or ""}
        case "MultiEdit":
            return {"file_path": file or "", "edits": [{"old_string": old or "", "new_string": content or ""}]}
        case "Write" | "Create":
            return {"file_path": file or "", "content": content or ""}
        case "Read":
            return omit_none({"file_path": file or "", "limit": limit, "offset": offset})
        case "Agent" | "Task":
            return omit_none({"prompt": prompt or content or "", "subagent_type": agent_type, "model": model})
        case "Workflow":
            return omit_none({"script": script})
        case _:
            return omit_none({"command": command, "file_path": file, "new_string": content, "old_string": old})


def infer_tool(inp: Input) -> str:
    """Infer the tool for a tool event from which ``Input`` fields are populated.

    Used only when neither ``Input.tool`` nor a ``Tool`` condition pins it — so a field the
    author set (``content``, ``script``, …) is never silently dropped onto a default ``Bash``
    input. Falls back to ``Bash`` when no tool-shaping field is set (nothing to drop).
    """
    if inp.script is not None:
        return "Workflow"
    if inp.old is not None:
        return "Edit"
    if inp.content is not None:
        return "Write"
    if inp.prompt is not None or inp.model is not None or inp.agent_type is not None:
        return "Task"
    if inp.offset is not None or inp.limit is not None:
        return "Read"
    if inp.command is not None:
        return "Bash"
    return "Read" if inp.file is not None else "Bash"


def mock_tool_event(
    tool: str = "Bash",
    *,
    event: Event = Event.PreToolUse,
    command: str | None = None,
    file: str | None = None,
    content: str | None = None,
    old: str | None = None,
    offset: int | None = None,
    limit: int | None = None,
    agent_type: str | None = None,
    agent_id: str | None = None,
    model: str | None = None,
    prompt: str | None = None,
    script: str | None = None,
    output: str | None = None,
    error: str | None = None,
    tool_input: dict[str, Any] | None = None,
    permission_mode: str | None = None,
    cwd: str | None = None,
    transcript: Session | RemoteSession | None = None,
    transcript_path: str | Path | None = None,
    session_dir: Path | None = None,
    project_root: Path | None = None,
) -> ToolHookEvent:
    return cast(
        ToolHookEvent,
        event.event_class(
            _raw={
                "tool_name": tool,
                "tool_input": make_tool_input(
                    tool, command, file, content, old, offset, limit, agent_type, model, prompt, script, tool_input
                ),
            }
            | ({"agent_type": agent_type} if agent_type else {})
            | ({"agent_id": agent_id} if agent_id else {})
            | ({"permission_mode": permission_mode} if permission_mode else {})
            | ({"cwd": cwd} if cwd else {})
            | ({"tool_response": output} if output is not None else {})
            | ({"error": error} if error is not None else {}),
            ctx=build_context(transcript, transcript_path, session_dir, project_root),
        ),
    )


def mock_stop_event(
    *,
    stop_hook_active: bool = False,
    permission_mode: str | None = None,
    cwd: str | None = None,
    background_tasks: list[dict[str, Any]] | None = None,
    session_crons: list[dict[str, Any]] | None = None,
    transcript: Session | RemoteSession | None = None,
    transcript_path: str | Path | None = None,
    session_dir: Path | None = None,
) -> StopEvent:
    return StopEvent(
        _raw={"stop_hook_active": stop_hook_active}
        | ({"permission_mode": permission_mode} if permission_mode else {})
        | ({"cwd": cwd} if cwd else {})
        | ({"background_tasks": background_tasks} if background_tasks else {})
        | ({"session_crons": session_crons} if session_crons is not None else {}),
        ctx=build_context(transcript, transcript_path, session_dir),
    )


def mock_session_end_event(
    reason: str = "other",
    *,
    permission_mode: str | None = None,
    cwd: str | None = None,
    transcript: Session | RemoteSession | None = None,
    transcript_path: str | Path | None = None,
    session_dir: Path | None = None,
) -> SessionEndEvent:
    return SessionEndEvent(
        _raw={"reason": reason}
        | ({"permission_mode": permission_mode} if permission_mode else {})
        | ({"cwd": cwd} if cwd else {}),
        ctx=build_context(transcript, transcript_path, session_dir),
    )


def mock_resource_pressure_event(
    payload: dict[str, Any],
    *,
    permission_mode: str | None = None,
    cwd: str | None = None,
    transcript: Session | RemoteSession | None = None,
    transcript_path: str | Path | None = None,
    session_dir: Path | None = None,
) -> ResourcePressureEvent:
    return ResourcePressureEvent(
        _raw=dict(payload)
        | ({"permission_mode": permission_mode} if permission_mode else {})
        | ({"cwd": cwd} if cwd else {}),
        ctx=build_context(transcript, transcript_path, session_dir),
    )


def mock_session_start_event(
    source: str = "startup",
    *,
    agent_id: str | None = None,
    permission_mode: str | None = None,
    cwd: str | None = None,
    transcript: Session | RemoteSession | None = None,
    transcript_path: str | Path | None = None,
    session_dir: Path | None = None,
) -> SessionStartEvent:
    return SessionStartEvent(
        _raw={"source": source}
        | ({"agent_id": agent_id} if agent_id else {})
        | ({"permission_mode": permission_mode} if permission_mode else {})
        | ({"cwd": cwd} if cwd else {}),
        ctx=build_context(transcript, transcript_path, session_dir),
    )


def mock_subagent_stop_event(
    agent_type: str = "",
    *,
    agent_id: str = "",
    stop_hook_active: bool = False,
    agent_transcript_path: str = "",
    permission_mode: str | None = None,
    cwd: str | None = None,
    background_tasks: list[dict[str, Any]] | None = None,
    session_crons: list[dict[str, Any]] | None = None,
    transcript: Session | RemoteSession | None = None,
    transcript_path: str | Path | None = None,
    session_dir: Path | None = None,
) -> SubagentStopEvent:
    return SubagentStopEvent(
        _raw={
            "stop_hook_active": stop_hook_active,
            "agent_type": agent_type,
            "agent_id": agent_id,
            "agent_transcript_path": agent_transcript_path,
        }
        | ({"permission_mode": permission_mode} if permission_mode else {})
        | ({"cwd": cwd} if cwd else {})
        | ({"background_tasks": background_tasks} if background_tasks else {})
        | ({"session_crons": session_crons} if session_crons is not None else {}),
        ctx=build_context(transcript, transcript_path, session_dir),
    )


def mock_subagent_start_event(
    agent_type: str = "",
    *,
    agent_id: str = "",
    permission_mode: str | None = None,
    cwd: str | None = None,
    transcript: Session | RemoteSession | None = None,
    transcript_path: str | Path | None = None,
    session_dir: Path | None = None,
) -> SubagentStartEvent:
    return SubagentStartEvent(
        _raw={"agent_type": agent_type, "agent_id": agent_id}
        | ({"permission_mode": permission_mode} if permission_mode else {})
        | ({"cwd": cwd} if cwd else {}),
        ctx=build_context(transcript, transcript_path, session_dir),
    )


def mock_user_prompt_event(
    prompt: str = "",
    *,
    permission_mode: str | None = None,
    cwd: str | None = None,
    transcript: Session | RemoteSession | None = None,
    transcript_path: str | Path | None = None,
    session_dir: Path | None = None,
) -> UserPromptSubmitEvent:
    return UserPromptSubmitEvent(
        _raw={"prompt": prompt}
        | ({"permission_mode": permission_mode} if permission_mode else {})
        | ({"cwd": cwd} if cwd else {}),
        ctx=build_context(transcript, transcript_path, session_dir),
    )


def mock_event(
    event: str | Event = "PreToolUse",
    *,
    tool: str | None = None,
    command: str | None = None,
    file: str | None = None,
    content: str | None = None,
    old: str | None = None,
    prompt: str | None = None,
    transcript: Session | RemoteSession | None = None,
    transcript_path: str | Path | None = None,
    stop_hook_active: bool = False,
    session_dir: Path | None = None,
    **extra: Any,
) -> BaseHookEvent:
    ev = Event[event] if isinstance(event, str) else event
    ctx_kw: dict[str, Any] = {"transcript": transcript, "transcript_path": transcript_path, "session_dir": session_dir}
    match ev:
        case Event.Stop:
            return mock_stop_event(stop_hook_active=stop_hook_active, **ctx_kw)
        case Event.SessionStart:
            return mock_session_start_event(source=extra.pop("source", "startup"), **ctx_kw)
        case Event.SessionEnd:
            return mock_session_end_event(reason=extra.pop("reason", "other"), **ctx_kw)
        case Event.ResourcePressure:
            return mock_resource_pressure_event(extra.pop("payload"), **ctx_kw)
        case Event.SubagentStop:
            return mock_subagent_stop_event(
                agent_type=extra.pop("agent_type", ""),
                agent_id=extra.pop("agent_id", ""),
                stop_hook_active=stop_hook_active,
                agent_transcript_path=extra.pop("agent_transcript_path", ""),
                **ctx_kw,
            )
        case Event.SubagentStart:
            return mock_subagent_start_event(
                agent_type=extra.pop("agent_type", ""),
                agent_id=extra.pop("agent_id", ""),
                **ctx_kw,
            )
        case Event.UserPromptSubmit:
            return mock_user_prompt_event(prompt=prompt or "", **ctx_kw)
        case _:
            return mock_tool_event(
                tool=tool or "Bash",
                event=ev,
                command=command,
                file=file,
                content=content,
                old=old,
                agent_type=extra.pop("agent_type", None),
                **ctx_kw,
            )


def input_to_event(
    event: str | Event,
    inp: Input,
    spec_tool: str | None = None,
) -> BaseHookEvent:
    match inp.transcript:
        case TranscriptFixture() as tf:
            transcript, transcript_path = fixture_session(tf.messages), None
        case Path() as p:
            transcript, transcript_path = None, p
        case _:
            transcript, transcript_path = None, None

    ev = Event[event] if isinstance(event, str) else event
    ctx_kw: dict[str, Any] = {
        "transcript": transcript,
        "transcript_path": transcript_path,
        "permission_mode": inp.permission_mode,
        "cwd": inp.cwd,
        "session_dir": seeded_session_dir(inp.seen, inp.state)
        if inp.seen is not None or inp.state is not None
        else None,
    }
    file = materialize_file(inp.file) if isinstance(inp.file, FileFixture) else inp.file
    match ev:
        case Event.SubagentStop:
            evt = mock_subagent_stop_event(
                agent_type=inp.agent_type or "",
                agent_id=inp.agent_id or "",
                background_tasks=inp.background_tasks,
                session_crons=inp.session_crons,
                **ctx_kw,
            )
        case Event.SubagentStart:
            evt = mock_subagent_start_event(agent_type=inp.agent_type or "", agent_id=inp.agent_id or "", **ctx_kw)
        case Event.UserPromptSubmit:
            evt = mock_user_prompt_event(prompt=inp.prompt or "", **ctx_kw)
        case Event.Stop:
            evt = mock_stop_event(
                background_tasks=inp.background_tasks,
                session_crons=inp.session_crons,
                **ctx_kw,
            )
        case Event.SessionStart:
            evt = mock_session_start_event(source=inp.source or "startup", agent_id=inp.agent_id, **ctx_kw)
        case Event.SessionEnd:
            evt = mock_session_end_event(reason=inp.reason or "other", **ctx_kw)
        case Event.ResourcePressure:
            evt = mock_resource_pressure_event(inp.tool_input or {}, **ctx_kw)
        case _:
            # {file} is an opt-in substitution: only fires when a FileFixture materialized a real
            # path AND the command spells the literal token, so no other brace in a command is touched.
            command = (
                inp.command.replace("{file}", file)
                if isinstance(inp.file, FileFixture) and inp.command and "{file}" in inp.command
                else inp.command
            )
            evt = mock_tool_event(
                tool=inp.tool or spec_tool or infer_tool(inp),
                event=ev,
                command=command,
                file=file,
                content=inp.content,
                old=inp.old,
                offset=inp.offset,
                limit=inp.limit,
                agent_type=inp.agent_type,
                agent_id=inp.agent_id,
                model=inp.model,
                prompt=inp.prompt,
                script=inp.script,
                output=inp.output,
                error=inp.error,
                tool_input=inp.tool_input,
                **ctx_kw,
            )
    match inp.file, file:
        case FileFixture(home=True, name=str(name)), str(path):
            evt.__dict__["_home_dir"] = str(Path(path).parents[len(Path(name).parts) - 1])
        case _:
            pass
    evt._raw |= (
        ({"transcript_path": str(transcript_path)} if transcript_path else {})
        | {"session_id": inp.session_id or "fixture"}
        | ({"agent_id": inp.agent_id} if inp.agent_id else {})
        | ({"agent_type": inp.agent_type} if inp.agent_type else {})
        | ({"tool_use_id": inp.tool_use_id} if inp.tool_use_id else {})
    )

    if inp.tasks is not None:
        from captain_hook.tasks import Task, Tasks

        evt.__dict__["tasks"] = Tasks(tuple(Task.from_raw(t) for t in inp.tasks))
        evt.__dict__["task"] = evt.__dict__["tasks"].get

    if inp.skip_permissions is not None:
        # Pre-populate the `skip_permissions` cached_property so the test never hits the
        # real process-tree walk. `is not None`, not truthiness: False must inject too,
        # or a no-consent test silently inverts inside a bypass-launched dev session.
        evt.__dict__["skip_permissions"] = inp.skip_permissions

    evt.__dict__["disallowed_tools"] = frozenset(inp.disallowed_tools or ())

    match inp.root_transcript:
        case TranscriptFixture() as tf:
            evt.ctx.root_transcript = fixture_session(tf.messages)
            evt.ctx.root_path = fixture_file(tf.messages)
        case Path() as p:
            evt.ctx.root_transcript = fixture_transcript(p)
            evt.ctx.root_path = p

    evt.ctx = StubbedContext.wrapping(evt.ctx, inp.llm, inp.decide)

    return evt


def replay_session(entry: Any, jsonl: Path) -> Iterator[HookResult | None]:
    transcript = fixture_transcript(jsonl)
    transcript_path = str(jsonl)
    try:
        for ev_type in entry.spec.events:
            for raw in transcript_event_payloads(ev_type, transcript, transcript_path):
                branch = transcript.retain()
                ctx = StubbedContext(session=SessionStore(None), transcript=branch, settings=None)
                try:
                    yield execute_hook(entry, ev_type.event_class(_raw=raw, ctx=ctx))
                finally:
                    branch.release()
    finally:
        transcript.release()


def transcript_event_payloads(
    ev_type: Event,
    transcript: Session | RemoteSession,
    transcript_path: str,
) -> Iterator[dict[str, Any]]:
    base = {"transcript_path": transcript_path}
    match ev_type:
        case Event.PreToolUse | Event.PermissionRequest:
            yield from (
                base | {"tool_name": use.call.name, "tool_input": dict(use.call.raw)} for use in transcript.tool_calls
            )
        case Event.PostToolUse:
            yield from (
                base
                | {"tool_name": use.call.name, "tool_input": dict(use.call.raw)}
                | ({"tool_response": use.result.content} if use.result and not use.result.is_error else {})
                for use in transcript.tool_calls
            )
        case Event.PostToolUseFailure:
            yield from (
                base | {"tool_name": use.call.name, "tool_input": dict(use.call.raw), "error": use.result.content}
                for use in transcript.tool_calls.failed()
                if use.result
            )
        case Event.UserPromptSubmit:
            yield from (base | {"prompt": turn.prompt} for turn in transcript.turns if turn.prompt)
        case Event.SessionStart:
            yield base | {"source": "startup"}
        case Event.SessionEnd:
            yield base | {"reason": "other"}
        case Event.Stop | Event.SubagentStop | Event.SubagentStart | Event.Notification | Event.PreCompact:
            yield base
        case Event.ResourcePressure:
            return


def system_message_matches(result: HookResult | None, pattern: str | None) -> bool:
    return pattern is None or bool(result and result.system_message and re.search(pattern, result.system_message))


def matches_expected(result: HookResult | None, expected: Block | Warn | Allow | Rewrite | Ask) -> bool:
    match expected:
        case Ask():
            return result is None
        case Allow(explicit=False, system_message=None):
            return result is None or result.action == "allow"
        case Allow(system_message=sm):
            return result is not None and result.action == "allow" and system_message_matches(result, sm)
        case Block(pattern=pat, system_message=sm):
            return (
                result is not None
                and result.action == "block"
                and (not pat or bool(result.message and re.search(pat, result.message)))
                and system_message_matches(result, sm)
            )
        case Warn(pattern=pat, system_message=sm):
            return (
                result is not None
                and result.action == "warn"
                and (not pat or bool(result.message and re.search(pat, result.message)))
                and system_message_matches(result, sm)
            )
        case Rewrite(pattern=pat, fields=fields):
            if result is None or result.action != "rewrite":
                return False
            ui = result.updated_input or {}
            return (not pat or pat in str(ui.get("command", ""))) and all(
                val in str(ui.get(key, "")) for key, val in fields
            )


def assert_result(
    result: HookResult | None,
    expected: Block | Warn | Allow | Rewrite | Ask,
    hook_name: str = "",
) -> None:
    prefix = f"[{hook_name}] " if hook_name else ""
    match expected:
        case Ask():
            assert result is None, f"{prefix}Expected Ask (no result), got {result}"
        case Allow(explicit=False, system_message=None):
            assert result is None or result.action == "allow", f"{prefix}Expected Allow, got {result}"
        case Allow(system_message=sm):
            assert result is not None and result.action == "allow", f"{prefix}Expected explicit Allow, got {result}"
            assert system_message_matches(result, sm), (
                f"{prefix}system_message {result.system_message!r} doesn't match '{sm}'"
            )
        case Block(pattern=pat, system_message=sm):
            assert result is not None and result.action == "block", f"{prefix}Expected Block, got {result}"
            if pat:
                assert result.message and re.search(pat, result.message), (
                    f"{prefix}Block message {result.message!r} doesn't match '{pat}'"
                )
            assert system_message_matches(result, sm), (
                f"{prefix}system_message {result.system_message!r} doesn't match '{sm}'"
            )
        case Warn(pattern=pat, system_message=sm):
            assert result is not None and result.action == "warn", f"{prefix}Expected Warn, got {result}"
            if pat:
                assert result.message and re.search(pat, result.message), (
                    f"{prefix}Warn message {result.message!r} doesn't match '{pat}'"
                )
            assert system_message_matches(result, sm), (
                f"{prefix}system_message {result.system_message!r} doesn't match '{sm}'"
            )
        case Rewrite(pattern=pat, fields=fields):
            assert result is not None and result.action == "rewrite", f"{prefix}Expected Rewrite, got {result}"
            ui = result.updated_input or {}
            if pat:
                command = str(ui.get("command", ""))
                assert pat in command, f"{prefix}Rewrite command {command!r} doesn't contain '{pat}'"
            for key, val in fields:
                actual = str(ui.get(key, ""))
                assert val in actual, f"{prefix}Rewrite {key}={actual!r} doesn't contain '{val}'"


@contextmanager
def isolated_state_root() -> Iterator[Path]:
    """Point the whole capt-hook state root at a throwaway dir so inline tests never touch real state."""
    root = Path(tempfile.mkdtemp(prefix="capt-hook-state-"))
    saved = os.environ.get("CAPTAIN_HOOK_STATE_DIR")
    os.environ["CAPTAIN_HOOK_STATE_DIR"] = str(root)
    try:
        yield root
    finally:
        if saved is None:
            del os.environ["CAPTAIN_HOOK_STATE_DIR"]
        else:
            os.environ["CAPTAIN_HOOK_STATE_DIR"] = saved
        shutil.rmtree(root, ignore_errors=True)


@contextmanager
def pinned_caches() -> Iterator[None]:
    """Pin toolchain caches (``XDG_CACHE_HOME``, ``WN_DATA_DIR``) to their real locations so a scratch
    ``$HOME`` never hides provisioned NLP resources."""
    from captain_hook.util.paths import resolve_cache_home

    pins = {
        "XDG_CACHE_HOME": str(resolve_cache_home()),
        "WN_DATA_DIR": os.environ.get("WN_DATA_DIR") or str(Path.home() / ".wn_data"),
    }
    saved = {key: os.environ.get(key) for key in pins}
    os.environ.update(pins)
    try:
        yield
    finally:
        for key, prior in saved.items():
            if prior is None:
                del os.environ[key]
            else:
                os.environ[key] = prior


@contextmanager
def home_env(home: str) -> Iterator[None]:
    """Swap ``$HOME`` to ``home`` for the duration, restoring the prior value even on failure."""
    saved = os.environ.get("HOME")
    os.environ["HOME"] = home
    try:
        yield
    finally:
        if saved is None:
            del os.environ["HOME"]
        else:
            os.environ["HOME"] = saved


@contextmanager
def hermetic_request(
    env: dict[str, str] | None = None, cwd: str | None = None, session_id: str | None = None
) -> Iterator[None]:
    pinned = {key: os.environ[key] for key in ("CAPTAIN_HOOK_STATE_DIR", "XDG_CACHE_HOME")}
    overrides = reqenv.RequestOverrides(
        env=pinned | (env or {}),
        cwd=cwd or os.getcwd(),
        client_ppid=os.getpid(),
        session_id=session_id or "fixture",
    )
    with reqenv.use_request(overrides):
        yield


def fresh_tickets(seeds: list[Ticket] | None) -> None:
    """Empty the ticket store, then mint *seeds*, so each inline test sees only the tickets it declares."""
    from captain_hook.tickets import store

    for suffix in ("", "-wal", "-shm"):
        Path(f"{store.tickets_path()}{suffix}").unlink(missing_ok=True)
    for ticket in seeds or ():
        store.mint(ticket)


def approves(event: Event, result: HookResult | None) -> bool:
    """Whether *result* renders as a ``PreToolUse`` approval, which lets the call skip the permission mode."""
    if result is None or event is not Event.PreToolUse:
        return False
    return result.action is Action.allow or (result.action is Action.rewrite and result.approve)


def validate_cursor_envelope(event: Event, result: HookResult, envelope: Any, hook_name: str) -> None:
    if envelope is None:
        return
    assert isinstance(envelope, dict), (
        f"[{hook_name}] Cursor envelope must be a JSON object, got {type(envelope).__name__}"
    )
    assert "hookSpecificOutput" not in envelope, f"[{hook_name}] Cursor envelope leaked Claude hookSpecificOutput"
    json.dumps(envelope)
    if event is Event.PreToolUse:
        assert envelope.get("permission") in ("allow", "deny", "ask"), (
            f"[{hook_name}] Cursor PreToolUse envelope missing valid permission: {envelope!r}"
        )
    elif event is Event.UserPromptSubmit and result.action is Action.block:
        assert envelope.get("continue") is False, (
            f"[{hook_name}] Cursor beforeSubmitPrompt block must set continue=False"
        )
    elif event in (Event.Stop | Event.SubagentStop) and result.action is Action.block and result.message:
        assert "followup_message" in envelope, f"[{hook_name}] Cursor stop block must emit followup_message"


def validate_v1_response_envelope(
    event: Event, result: HookResult, response: Mapping[str, Any], hook_name: str
) -> None:
    assert response.get("v") == 1, f"[{hook_name}] Protocol v1 response missing v=1: {response!r}"
    assert "hookSpecificOutput" not in response, f"[{hook_name}] Protocol v1 response leaked Claude hookSpecificOutput"
    json.dumps(response)
    if event is Event.PreToolUse and result.action is Action.block:
        expected_action = "ask" if result.confirm else "block"
        assert response.get("action") == expected_action, (
            f"[{hook_name}] Protocol v1 tool.before block must set action={expected_action!r}: {response!r}"
        )
    elif event is Event.PreToolUse and result.action is Action.rewrite:
        assert response.get("action") == "rewrite" and isinstance(response.get("updated_input"), dict), (
            f"[{hook_name}] Protocol v1 tool.before rewrite must emit action='rewrite' and updated_input: {response!r}"
        )
    elif event in (Event.Stop | Event.SubagentStop) and result.action is Action.block and result.message:
        assert response.get("action") == "continue", (
            f"[{hook_name}] Protocol v1 stop block must set action='continue': {response!r}"
        )
    elif event is Event.PreCompact and result.action is Action.block:
        assert response.get("action") == "cancel", (
            f"[{hook_name}] Protocol v1 compact.before block must set action='cancel': {response!r}"
        )


def dsl_event_to_v1_request(
    event: Event, raw: Mapping[str, Any], *, harness: HarnessName = "pi"
) -> V1FrontendCall:
    from captain_hook.harness.registry import V1FrontendCall
    from captain_hook.protocol.v1 import HARNESS_TO_PROVIDER, PROTOCOL_VERSION

    raw_sid = raw.get("session_id")
    ephemeral_session = not (isinstance(raw_sid, str) and bool(raw_sid))
    session_id = "fixture" if ephemeral_session else cast(str, raw_sid)
    raw_cwd = raw.get("cwd")
    ephemeral_cwd = not (isinstance(raw_cwd, str) and bool(raw_cwd))
    effective_cwd = str(reqenv.cwd()) if ephemeral_cwd else cast(str, raw_cwd)
    context: dict[str, Any] = {
        "harness": harness,
        "session_id": session_id,
        "cwd": effective_cwd,
        "root": effective_cwd,
        "timestamp_ms": int(time.time() * 1000),
    }
    if isinstance(tp := raw.get("transcript_path"), str) and tp:
        context["transcript_path"] = tp
    if isinstance(pm := raw.get("permission_mode"), str) and pm:
        context["permission_mode"] = pm
    if isinstance(aid := raw.get("agent_id"), str) and aid:
        context["agent_id"] = aid
    if isinstance(at := raw.get("agent_type"), str) and at:
        context["agent_type"] = at
    if (ov := reqenv.current()) is not None and ov.env:
        context["env"] = dict(ov.env)
    agent_transcript_path = (
        atp if isinstance(atp := raw.get("agent_transcript_path"), str) and atp else None
    )

    omitted: set[str] = set()
    req: dict[str, Any] = {"v": PROTOCOL_VERSION, "id": f"{harness}-{next(FIXTURE_FILE_COUNTER)}", "context": context}
    match event:
        case Event.SessionStart:
            req["type"] = "session.start"
            if isinstance(raw_source := raw.get("source"), str) and raw_source:
                req["source"] = raw_source
            else:
                req["source"] = "startup"
                omitted.add("source")
            if (prev := raw.get("previous_session_file")) is not None:
                req["previous_session_file"] = prev
        case Event.SessionEnd:
            req["type"] = "session.end"
            if isinstance(raw_reason := raw.get("reason"), str) and raw_reason:
                req["reason"] = raw_reason
            else:
                req["reason"] = "other"
                omitted.add("reason")
            if (target := raw.get("target_session_file")) is not None:
                req["target_session_file"] = target
        case Event.UserPromptSubmit:
            req["type"] = "prompt.submit"
            if isinstance(raw_prompt := raw.get("prompt"), str):
                req["prompt"] = raw_prompt
            else:
                req["prompt"] = ""
                omitted.add("prompt")
            for field_name in ("source", "images", "streaming_behavior", "is_meta", "origin_server"):
                if (val := raw.get(field_name)) is not None:
                    req[field_name] = val
        case Event.PreToolUse:
            req["type"] = "tool.before"
            req["tool_name"] = str(raw.get("tool_name") or "")
            req["tool_input"] = dict(raw["tool_input"]) if isinstance(raw.get("tool_input"), Mapping) else {}
            if isinstance(tid := raw.get("tool_use_id"), str) and tid:
                req["tool_call_id"] = tid
            if "parent_tool_call_id" in raw:
                req["parent_tool_call_id"] = raw["parent_tool_call_id"]
            if isinstance(native := raw.get("native_tool_name"), str) and native:
                req["native_tool_name"] = native
            req["ask_capable"] = True
            req["rewrite_capable"] = True
        case Event.PostToolUse | Event.PostToolUseFailure:
            req["type"] = "tool.after"
            req["tool_name"] = str(raw.get("tool_name") or "")
            req["tool_input"] = dict(raw["tool_input"]) if isinstance(raw.get("tool_input"), Mapping) else {}
            if isinstance(tid := raw.get("tool_use_id"), str) and tid:
                req["tool_call_id"] = tid
            if "parent_tool_call_id" in raw:
                req["parent_tool_call_id"] = raw["parent_tool_call_id"]
            if isinstance(native := raw.get("native_tool_name"), str) and native:
                req["native_tool_name"] = native
            if event is Event.PostToolUseFailure:
                req["is_error"] = True
                if isinstance(raw_error := raw.get("error"), str):
                    req["error"] = raw_error
                else:
                    req["error"] = ""
                    omitted.add("error")
                req["is_interrupt"] = bool(raw.get("is_interrupt", False))
            else:
                req["is_error"] = False
                if raw.get("tool_response_redacted"):
                    req["tool_response_redacted"] = True
                elif "tool_response" in raw:
                    req["tool_response"] = raw["tool_response"]
        case Event.Stop:
            req["type"] = "turn.stop"
            req["stop_hook_active"] = bool(raw.get("stop_hook_active", False))
            for field_name in ("outcome", "last_assistant_message", "turn_id", "background_tasks", "session_crons"):
                if (val := raw.get(field_name)) is not None:
                    req[field_name] = val
        case Event.PreCompact:
            req["type"] = "compact.before"
            if isinstance(raw_trigger := raw.get("trigger"), str) and raw_trigger:
                req["trigger"] = raw_trigger
            else:
                req["trigger"] = "auto"
                omitted.add("trigger")
            for field_name in ("custom_instructions", "will_retry", "tokens_before", "first_kept_entry_id"):
                if (val := raw.get(field_name)) is not None:
                    req[field_name] = val
        case Event.PermissionRequest:
            req["type"] = "permission.request"
            req["tool_name"] = str(raw.get("tool_name") or "")
            req["tool_input"] = dict(raw["tool_input"]) if isinstance(raw.get("tool_input"), Mapping) else {}
            if isinstance(tid := raw.get("tool_use_id"), str) and tid:
                req["tool_call_id"] = tid
            if isinstance(suggestions := raw.get("permission_suggestions"), list):
                req["permission_suggestions"] = suggestions
            if isinstance(prompt_msg := raw.get("prompt_message"), str):
                req["prompt_message"] = prompt_msg
        case Event.SubagentStart:
            req["type"] = "subagent.start"
            raw_tool_input = raw.get("tool_input")
            stype = raw.get("agent_type") or (
                raw_tool_input.get("subagent_type") if isinstance(raw_tool_input, Mapping) else ""
            )
            req["subagent_type"] = str(stype or "")
            if isinstance(aid := raw.get("agent_id"), str) and aid:
                req["subagent_id"] = aid
            for field_name in ("prompt", "model"):
                if (val := raw.get(field_name)) is not None:
                    req[field_name] = val
        case Event.SubagentStop:
            req["type"] = "subagent.stop"
            req["stop_hook_active"] = bool(raw.get("stop_hook_active", False))
            if isinstance(aid := raw.get("agent_id"), str) and aid:
                req["subagent_id"] = aid
            raw_tool_input = raw.get("tool_input")
            stype = raw.get("agent_type") or (
                raw_tool_input.get("subagent_type") if isinstance(raw_tool_input, Mapping) else ""
            )
            if isinstance(stype, str) and stype:
                req["subagent_type"] = stype
            if agent_transcript_path:
                req["subagent_transcript_path"] = agent_transcript_path
            for field_name in ("outcome", "last_assistant_message", "background_tasks", "session_crons"):
                if (val := raw.get(field_name)) is not None:
                    req[field_name] = val
        case Event.Notification:
            req["type"] = "notification"
            if isinstance(raw_message := raw.get("message"), str):
                req["message"] = raw_message
            else:
                req["message"] = ""
                omitted.add("message")
            for field_name in ("notification_type", "title"):
                if (val := raw.get(field_name)) is not None:
                    req[field_name] = val
        case _:
            raise ValueError(f"event {event.name!r} has no Protocol v1 representation")
    return V1FrontendCall(
        provider=HARNESS_TO_PROVIDER[harness],
        event=event,
        source_event=cast(str, req["type"]),
        request=req,
        ephemeral_session=ephemeral_session,
        ephemeral_cwd=ephemeral_cwd,
        ask_capable=True,
        agent_transcript_path=agent_transcript_path,
        omitted_fields=frozenset(omitted),
    )


def _clone_event_with_raw(evt: Any, event_kind: Event, raw: dict[str, Any]) -> Any:
    rebuilt = event_kind.event_class(_raw=raw, ctx=evt.ctx)
    for attr in ("_home_dir", "tasks", "task", "skip_permissions", "disallowed_tools"):
        if attr in evt.__dict__:
            rebuilt.__dict__[attr] = evt.__dict__[attr]
    return rebuilt


def run_inline_tests(*, provider: reqenv.Provider = "claude") -> list[tuple[str, str, bool, str]]:
    from captain_hook.app import _state, is_planning_agent_skip
    from captain_hook.harness.cursor.common import to_cursor_wire
    from captain_hook.harness.registry import adapter_for, use_dispatch
    from captain_hook.protocol.v1 import (
        V1_SUPPORTED_EVENTS,
        format_v1_response,
        resolve_v1_event,
        v1_request_to_dsl_raw,
    )

    results: list[tuple[str, str, bool, str]] = []

    with isolated_state_root() as state_root, pinned_caches(), surfacing_handler_errors():
        (scratch_home := state_root / "home").mkdir()
        for entry in _state.hooks:
            if not entry.spec.tests:
                continue
            for key, expected in entry.spec.tests.items():
                test_name = f"{entry.name}:{key!r}"
                try:
                    if isinstance(key, Input):
                        spec_tools = [p for c in entry.spec.only_if if isinstance(c, Tool) for p in c.names]
                        fresh_tickets(key.tickets)
                        effective_env = {"CAPT_HOOK_PROVIDER": provider} | (key.env or {})
                        with hermetic_request(effective_env, key.cwd, key.session_id):
                            evt = input_to_event(
                                next(iter(entry.spec.events)),
                                key,
                                (inferred if (inferred := infer_tool(key)) in spec_tools else spec_tools[0])
                                if spec_tools
                                else None,
                            )
                            active_provider = reqenv.provider() or provider
                            v1_call = None
                            normalized = None
                            adapter = None if active_provider == "pi" else adapter_for(active_provider)
                            if evt.event in V1_SUPPORTED_EVENTS:
                                if active_provider == "pi":
                                    v1_call = dsl_event_to_v1_request(evt.event, evt._raw, harness="pi")
                                else:
                                    assert adapter is not None
                                    if active_provider in ("cursor", "cursor_cloud"):
                                        wire_event, wire_raw = to_cursor_wire(evt.event, evt._raw)
                                    else:
                                        wire_event, wire_raw = evt.event.name, dict(evt._raw)
                                    v1_call = adapter.to_v1_request(wire_event, wire_raw)
                                v1_event = resolve_v1_event(v1_call.request)
                                canonical_raw = v1_request_to_dsl_raw(v1_call)
                                normalized = v1_call.as_normalized(canonical_raw)
                                evt = _clone_event_with_raw(evt, v1_event, canonical_raw)
                            with (
                                home_env(evt.__dict__.get("_home_dir") or str(scratch_home)),
                                stubbed_commands(key.commands),
                            ):
                                if normalized is not None and v1_call is not None:
                                    with use_dispatch(normalized):
                                        hook_result = (
                                            execute_hook(entry, evt)
                                            if matches_conditions(entry.spec, evt)
                                            and not is_planning_agent_skip(entry.spec, evt)
                                            else None
                                        )
                                        if hook_result is not None:
                                            v1_resp = format_v1_response(
                                                v1_call.request["type"],
                                                v1_call.request["id"],
                                                hook_result,
                                                ask_capable=v1_call.ask_capable,
                                                session_env=v1_call.session_env,
                                            )
                                            if active_provider == "pi":
                                                validate_v1_response_envelope(
                                                    evt.event, hook_result, v1_resp, entry.name
                                                )
                                            else:
                                                assert adapter is not None
                                                native_env = adapter.from_v1_response(v1_resp, v1_call)
                                                if active_provider in ("cursor", "cursor_cloud"):
                                                    validate_cursor_envelope(
                                                        evt.event, hook_result, native_env, entry.name
                                                    )
                                else:
                                    hook_result = (
                                        execute_hook(entry, evt)
                                        if matches_conditions(entry.spec, evt)
                                        and not is_planning_agent_skip(entry.spec, evt)
                                        else None
                                    )
                            assert_result(hook_result, expected, entry.name)
                            assert not approves(evt.event, hook_result) or (
                                isinstance(expected, Allow) and expected.explicit
                            ), (
                                f"[{entry.name}] answers permissionDecision allow on a call its test does not mark "
                                "Allow(explicit=True); a rewrite or a warn leaves the call to the permission mode"
                            )
                            assert hook_result is None or not (copy := result_violations(hook_result)), (
                                f"[{entry.name}] message misses the copy bar: {'; '.join(copy)}"
                            )
                    elif jsonl := SessionCache.for_root().load(key):
                        with hermetic_request(), home_env(str(scratch_home)):
                            replays = list(replay_session(entry, jsonl))
                        if not any(matches_expected(r, expected) for r in replays):
                            assert_result(replays[-1] if replays else None, expected, entry.name)
                    else:
                        results.append((test_name, "skip", True, f"no fixture or local Claude session for {key}"))
                        continue
                    results.append((test_name, "pass", True, ""))
                except AssertionError as e:
                    results.append((test_name, "fail", False, str(e)))
                except Exception as e:
                    results.append((test_name, "error", False, f"{type(e).__name__}: {e}"))

    return results
