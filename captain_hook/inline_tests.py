from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

if TYPE_CHECKING:
    from captain_hook.tickets import Ticket

FIELD_TYPES: dict[str, tuple[type, ...]] = {
    "command": (str,),
    "content": (str,),
    "old": (str,),
    "tool": (str,),
    "prompt": (str,),
    "script": (str,),
    "agent_type": (str,),
    "agent_id": (str,),
    "tool_use_id": (str,),
    "model": (str,),
    "output": (str,),
    "error": (str,),
    "reason": (str,),
    "source": (str,),
    "permission_mode": (str,),
    "cwd": (str,),
    "session_id": (str,),
    "offset": (int,),
    "limit": (int,),
    "skip_permissions": (bool,),
    "disallowed_tools": (tuple,),
    "tool_input": (dict,),
    "llm": (dict,),
    "decide": (dict,),
    "tasks": (list,),
    "background_tasks": (list,),
    "session_crons": (list,),
    "seen": (dict,),
    "state": (list,),
    "commands": (dict,),
    "env": (dict,),
}


class TranscriptFixture:
    """A lightweight transcript stub for use in inline tests.

    Wraps a list of raw transcript-line dicts that get lifted into a query
    ``Session`` when the test runs; missing envelope fields are synthesized.
    """

    __slots__ = ("messages",)

    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self.messages = messages

    def __repr__(self) -> str:
        return f"TranscriptFixture({self.messages!r})"


@dataclass(frozen=True, kw_only=True)
class FileFixture:
    """Inline-test file descriptor: materialized to a real temp file so size/stat-based guards run for real.

    ``home=True`` materializes the file under a per-test temporary "home" directory instead of
    the shared fixture directory, and ``run_inline_tests`` swaps ``$HOME`` to that directory for
    the duration of that one test's hook execution — restored afterward even on failure — so an
    ``os.path.expanduser``-based hook resolves deterministically. Requires ``name``, which may
    nest directories (``lanes/app/tools/run.sh``); the home is the directory above them.
    """

    size: int | None = None
    content: str | None = None
    name: str | None = None
    home: bool = False

    def __post_init__(self) -> None:
        if self.home and self.name is None:
            raise ValueError("FileFixture(home=True) requires name")


@dataclass(frozen=True, kw_only=True)
class Block:
    """Inline test expectation: the hook should block. Optional regex ``pattern`` matches the block message.

    Optional regex ``system_message`` matches the result's ``system_message``.
    """

    pattern: str | None = None
    system_message: str | None = None


@dataclass(frozen=True, kw_only=True)
class Warn:
    """Inline test expectation: the hook should warn. Optional regex ``pattern`` matches the warning message.

    Optional regex ``system_message`` matches the result's ``system_message``.
    """

    pattern: str | None = None
    system_message: str | None = None


@dataclass(frozen=True, kw_only=True)
class Allow:
    """Inline test expectation: the hook should allow (return None or action ``"allow"``).

    ``explicit=True`` requires an actual allow result — ``None`` no longer matches, so
    e.g. a ``PermissionRequest`` hook must have answered the dialog itself. A regex
    ``system_message`` requires an allow result whose ``system_message`` it matches.
    """

    explicit: bool = False
    system_message: str | None = None


@dataclass(frozen=True, kw_only=True)
class Ask:
    """Inline test expectation: the hook returned no result (``None``).

    For ``PermissionRequest`` hooks this means the permission dialog shows; a ``warn``
    result fails ``Ask()``.
    """


@dataclass(frozen=True, init=False)
class Rewrite:
    """Inline test expectation: the hook should rewrite the tool input.

    ``pattern`` is a substring matched against the rewritten command
    (``updated_input["command"]``) — substring, not regex, so an absolute path
    prefix in the rewritten command does not break the match. Additional keyword
    arguments substring-match against the named ``updated_input`` field, so an
    Agent auto-upgrade can assert ``Rewrite(model="sonnet")``; all given fields
    (and ``pattern``) must match.
    """

    pattern: str | None
    fields: tuple[tuple[str, str], ...]

    def __init__(self, pattern: str | None = None, **fields: str) -> None:
        object.__setattr__(self, "pattern", pattern)
        object.__setattr__(self, "fields", tuple(sorted(fields.items())))


@dataclass(frozen=True, kw_only=True, eq=False)
class Input:
    """Inline test input descriptor modeling an event payload.

    Set the fields the target event reads; all default to ``None``.

    Args:
        command: Bash command for ``PreToolUse``/``PostToolUse``.
        file: The tool's file path. A ``FileFixture`` materializes a real temp
            file so size/stat-based guards run; a ``str`` stays a virtual path.
        content: New file content for ``Edit``/``Write``.
        old: Pre-edit content for ``Edit`` and ``diff_lint``.
        tool: Tool name when no condition pins it.
        tool_input: Verbatim raw tool-input mapping — an escape hatch that wins
            over the input synthesized from the other fields.
        prompt: An Agent/Task call's prompt, or ``UserPromptSubmit`` text.
        script: A ``Workflow`` tool's script source (synthesizes a Workflow call).
        agent_type: The payload's ``agent_type`` on every event (an Agent/Task call's
            ``subagent_type`` too).
        agent_id: Subagent/teammate id, set in the payload on every event — a non-empty
            value makes ``evt.is_subagent`` true; each id also gets its own ``max_fires``
            budget.
        tool_use_id: The tool call's id, surfaced as ``evt.tool_use_id``; name the ``id`` of a
            :meth:`~captain_hook.testing.fixtures.T.tool` block to make the event concern that call.
        model: Model for an Agent/Task call's ``model`` input field.
        output: The tool result surfaced to ``PostToolUse`` as ``evt.tool_response``.
        error: The failure text surfaced to ``PostToolUseFailure`` as ``evt.error``.
        reason: ``SessionEnd`` reason.
        source: ``SessionStart`` source (``startup``/``resume``/``clear``/``compact``).
        permission_mode: Permission mode, e.g. ``"plan"`` for plan-mode gating.
        cwd: The session working directory surfaced as ``evt.cwd``, for hooks
            that resolve relative tool paths.
        session_id: The payload's ``session_id``, surfaced as ``evt.session_id``.
        skip_permissions: Pre-seeds ``evt.skip_permissions`` (normally the
            process-tree walk for ``--dangerously-skip-permissions``); ``None``
            leaves the real walk in place.
        disallowed_tools: Pre-seeds ``evt.disallowed_tools`` (normally the process-tree walk
            for ``--disallowedTools``); ``None`` seeds an empty set, so a test never inherits
            the runner's own launch flags.
        offset: ``Read`` call offset.
        limit: ``Read`` call limit.
        transcript: Session history for transcript conditions — a path, a
            ``TranscriptFixture``, or a raw list of transcript-line dicts. A path
            also lands in the payload as ``evt.transcript_path``, on every event.
        root_transcript: The root session a lane's event reads as ``evt.ctx.root_transcript``,
            in any form ``transcript`` takes; pair it with ``agent_id``.
        tasks: The native task list read via ``evt.tasks``.
        background_tasks: Background-task mappings for the ``Stop``/``SubagentStop``
            payload, surfaced as ``evt.background_tasks`` — the shape that makes a
            session :class:`~captain_hook.types.Waiting`.
        session_crons: Scheduled-prompt mappings for the ``Stop``/``SubagentStop``
            payload, surfaced as ``evt.session_crons`` (each carrying ``id``,
            ``schedule``, ``recurring``, and ``prompt``).
        llm: Per-test LLM stub overrides merged over the default stub verdict
            (``fire``/``block``/``action``/``reasoning``), e.g. ``llm={"fire": False}``
            to exercise an LLM hook's judge-declines path, whether Jev or the LLM judges; an
            ``error`` key holding an exception raises it from the model call, e.g.
            ``llm={"error": TimeoutError()}``.
        decide: The answers ``evt.decide`` returns, keyed by question id
            (``decide={"rollback": BinaryAnswer(p_yes=0.97, confidence=0.94)}``); an ``error`` key
            holding an exception raises it from the call, e.g. ``decide={"error": TimeoutError()}``.
            A question with no stubbed answer raises ``KeyError``, so no test reaches the network.
        seen: Keys already observed this session, per ``once``/``unseen`` scope
            (``seen={"scope": ["key"]}``; the unscoped call site is ``""``). Backed by a
            real temporary session directory, so ``evt.ctx.s.once`` dedups exactly as it
            does in production and "the repeat is silent" is one ``Input``.
        commands: Subprocess stubs keyed by argv prefix (``commands={"gh pr view": "DRAFT"}``);
            a ``subprocess.run`` whose argv starts with a key returns that text as stdout with
            exit 0, the way ``llm`` stubs the model call, so a hook that shells out to ``gh``
            or ``git`` can reach its fire path. A ``(returncode, stderr)`` pair makes the command
            fail with that exit code and stderr and no stdout. Unmatched argv runs for real.
        env: The request environment, exactly: every key :func:`captain_hook.util.reqenv.getenv`
            forwards per request (``CLAUDE_*``, ``ORCA_*``, ``CAPT_HOOK_*``, ...) resolves from this
            mapping alone, never the runner's own environment, as it does for a real request's env.
            ``reqenv.env_map()`` hands the same mapping to subprocesses. Defaults to empty.
        tickets: Tickets to mint into an otherwise empty ticket store before the test runs.
        state: Session state models to seed (``state=[ReviewState(intent="x")]``), each written to a
            real temporary session directory under its own class, so ``ReviewState.load(evt)`` and
            ``evt.ctx.s`` read it exactly as in production. Shares the directory ``seen`` seeds.
    """

    command: str | None = None
    file: str | FileFixture | None = None
    content: str | None = None
    old: str | None = None
    tool: str | None = None
    tool_input: dict[str, Any] | None = None
    prompt: str | None = None
    script: str | None = None
    agent_type: str | None = None
    agent_id: str | None = None
    tool_use_id: str | None = None
    model: str | None = None
    output: str | None = None
    error: str | None = None
    reason: str | None = None
    source: str | None = None
    permission_mode: str | None = None
    cwd: str | None = None
    session_id: str | None = None
    skip_permissions: bool | None = None
    disallowed_tools: tuple[str, ...] | None = None
    offset: int | None = None
    limit: int | None = None
    transcript: Path | TranscriptFixture | list[dict[str, Any]] | None = None
    root_transcript: Path | TranscriptFixture | list[dict[str, Any]] | None = None
    tasks: list[dict[str, Any]] | None = None
    background_tasks: list[dict[str, Any]] | None = None
    session_crons: list[dict[str, Any]] | None = None
    llm: dict[str, Any] | None = None
    decide: dict[str, Any] | None = None
    seen: dict[str, list[str]] | None = None
    commands: dict[str, str | tuple[int, str]] | None = None
    state: list[BaseModel] | None = None
    env: dict[str, str] | None = None
    tickets: list[Ticket] | None = None

    def __post_init__(self) -> None:
        for name in ("transcript", "root_transcript"):
            match getattr(self, name):
                case list() as messages:
                    object.__setattr__(self, name, TranscriptFixture(messages))
                case str() as path:
                    object.__setattr__(self, name, Path(path))
        checks = FIELD_TYPES | {
            "file": (str, FileFixture),
            "transcript": (Path, TranscriptFixture),
            "root_transcript": (Path, TranscriptFixture),
        }
        for name, types in checks.items():
            if (value := getattr(self, name)) is not None and not isinstance(value, types):
                raise TypeError(
                    f"Input field {name!r} must be {' or '.join(t.__name__ for t in types)} or None, "
                    f"got {type(value).__name__}"
                )
        for name in ("tasks", "background_tasks", "session_crons"):
            for item in getattr(self, name) or ():
                if not isinstance(item, dict):
                    raise TypeError(f"Input field {name!r} must contain dict elements, got {type(item).__name__}")
        for name in ("tool_input", "llm", "seen", "commands", "env"):
            for key in getattr(self, name) or ():
                if not isinstance(key, str):
                    raise TypeError(f"Input field {name!r} must have str keys, got {type(key).__name__}")
        for model in self.state or ():
            if not isinstance(model, BaseModel):
                raise TypeError(f"Input field 'state' must contain pydantic models, got {type(model).__name__}")
        for scope, keys in (self.seen or {}).items():
            if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
                raise TypeError(f"Input field 'seen' scope {scope!r} must map to a list of str keys")
        for argv, stdout in (self.commands or {}).items():
            failed = (
                isinstance(stdout, tuple)
                and len(stdout) == 2
                and isinstance(stdout[0], int)
                and isinstance(stdout[1], str)
            )
            if not argv.split() or not (isinstance(stdout, str) or failed):
                raise TypeError(
                    f"Input field 'commands' entry {argv!r} must map a non-empty argv prefix to str stdout"
                    " or a (returncode, stderr) pair"
                )

    def __repr__(self) -> str:
        set_fields = ", ".join(
            f"{name}={value!r}" for name in self.__dataclass_fields__ if (value := getattr(self, name)) is not None
        )
        return f"Input({set_fields})"


type InlineTests = dict[str | Input, Block | Warn | Allow | Rewrite | Ask]
"""Inline test specification mapping inputs to expected outcomes.

A mapping whose keys are ``Input`` descriptors (or legacy ``str`` session
keys) and whose values are the expected hook result — ``Block``, ``Warn``,
``Allow``, ``Rewrite``, or ``Ask``.

Keys:
    Input: Structured test-input descriptor specifying tool, command, file,
        content, and/or transcript context.
    str: Legacy session-key format — replayed from a recorded session
        during ``run_inline_tests`` when a fixture exists, else skipped.

Values:
    Block: The hook must block, optionally matching a regex ``pattern``.
    Warn: The hook must warn, optionally matching a regex ``pattern``.
    Allow: The hook must allow (return ``None`` or action ``"allow"``;
        ``Allow(explicit=True)`` rejects ``None``).
    Rewrite: The hook must rewrite the command, optionally matching a
        substring ``pattern`` against ``updated_input["command"]``.
    Ask: The hook must return no result (``None``) — for
        ``PermissionRequest``, the dialog shows.

Example::

    tests: InlineTests = {
        Input(command="rm -rf /"): Block(pattern="dangerous"),
        Input(command="ls"): Allow(),
    }
"""
