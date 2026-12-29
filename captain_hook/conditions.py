"""Condition evaluation: checks ``TCondition`` instances against the current event."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from itertools import chain, groupby
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from cc_transcript.tools import TaskCall, WorkflowCall, expand_tool_names, tool_name_matches

from captain_hook.snapshots.client import RemoteSession, canonical_json, list_predicate, tool_predicate
from captain_hook.types import (
    Agent,
    And,
    Command,
    Content,
    CustomCommandLineCondition,
    CustomCondition,
    CwdHasFiles,
    FilePath,
    FromSubagent,
    InPlanMode,
    Not,
    Or,
    Pattern,
    RanCommand,
    ReadFile,
    Regex,
    Runs,
    SkipPermissions,
    SourceEdits,
    TCondition,
    TestFile,
    Tool,
    ToolInput,
    TouchedFile,
    UsedSkill,
    UsedTool,
    Waiting,
    WorkflowScript,
)
from captain_hook.util import reqenv
from captain_hook.util.scratch import is_scratch_path

if TYPE_CHECKING:
    from cc_transcript.command import CommandLine
    from cc_transcript.query import PredicateInputs, Session

    from captain_hook.events import BaseHookEvent
    from captain_hook.signals.nlp import Clause
    from captain_hook.tickets.conditions import Matcher
    from captain_hook.types import HookSpec

# Prose and config file extensions that shouldn't, on their own, demand a code-review pass.
NON_SOURCE_SUFFIXES = (
    ".md",
    ".mdx",
    ".rst",
    ".txt",
    ".json",
    ".toml",
    ".yaml",
    ".yml",
    ".ini",
    ".cfg",
    ".lock",
)
NON_SOURCE_DIRS = ("docs", ".claude", ".github")
TRANSCRIPT_SELECTORS = canonical_json(())
TURN_SELECTORS = canonical_json(({"kind": "current_turn"},))


def waiting_tool_names(evt: BaseHookEvent) -> frozenset[str]:
    from captain_hook.settings import DEFAULT_WAITING_TOOLS

    return frozenset(settings.waiting_tools if (settings := evt.ctx.settings) else DEFAULT_WAITING_TOOLS)


def is_waiting(evt: BaseHookEvent) -> bool:
    from captain_hook import cli

    if evt.has_background_work:
        return True
    if not (transcript := evt.ctx.t) or transcript.path is None:
        return False
    with cli._registry_lock:
        generation = str(cli.tools_generation)
        human_facing = expand_tool_names("AskUserQuestion|ExitPlanMode")
    return transcript.activity_probe(
        waiting_tools=waiting_tool_names(evt),
        tool_registry_generation=generation,
        human_facing_tools=human_facing,
    )


def workflow_script_source(evt: BaseHookEvent) -> str | None:
    """The pending ``Workflow`` call's script source, or ``None``.

    Returns the inline ``script`` when present, else reads the file at
    ``scriptPath``. A non-Workflow event, a missing/unreadable path, or a file
    over ~1 MiB yields ``None``; never raises.
    """
    if not (call := evt.as_input(WorkflowCall)):
        return None
    if call.script is not None:
        return call.script
    if not call.script_path:
        return None
    try:
        path = Path(call.script_path)
        if not path.is_file() or path.stat().st_size > 1_000_000:
            return None
        return path.read_text(errors="ignore")
    except OSError:
        return None


_WF_OPT_VALUE = r"""(?:'([^'\n]*)'|"([^"\n]*)"|`([^`\n]*)`|([$\w][\w.$]*))"""


def workflow_opt_matches(source: str, key: str) -> list[re.Match[str]]:
    return list(re.finditer(rf"\b{re.escape(key)}[ \t]*:[ \t]*{_WF_OPT_VALUE}", source))


def workflow_opt_values(source: str, key: str) -> list[str]:
    """Best-effort raw-source scan for values pinned to `key` in agent() opts. Never raises.

    Values are single-line: the whitespace around the colon is horizontal only, so a valueless
    ``key:`` at end of line does not swallow the next line's token.
    """
    return [next(g for g in m.groups() if g is not None) for m in workflow_opt_matches(source, key)]


def matches_workflow_script(cond: WorkflowScript, evt: BaseHookEvent) -> bool:
    if (source := workflow_script_source(evt)) is None:
        return False
    if cond.pattern is not None and not re.search(cond.pattern, source, re.MULTILINE):
        return False
    return all(
        any(re.search(pattern, value) for value in workflow_opt_values(source, key)) for key, pattern in cond.opts
    )


def coerce_tool_input(value: object) -> str | None:
    """Coerce a scalar raw tool-input value to matchable text; None for non-scalars."""
    match value:
        case str():
            return value
        case bool():
            return "true" if value else "false"
        case int() | float():
            return str(value)
        case _:
            return None


def has_read_glob(t: Session, *globs: str, subagents: bool = True) -> bool:
    if isinstance(t, RemoteSession):
        return t.query(list_predicate("has_read_glob", globs, subagents=subagents))
    inputs = t.deep_inputs() if subagents else (t.predicate_inputs,)
    return any(f.matches(*globs) for window in inputs for f in window.files("Read"))


def skill_name_matches(skill: str, names: tuple[str, ...]) -> bool:
    return skill in names or skill.split(":", 1)[-1] in names


def has_used_skill(t: Session, names: tuple[str, ...], *, subagents: bool = True) -> bool:
    if isinstance(t, RemoteSession):
        return t.query(list_predicate("has_skill_suffix", names, subagents=subagents))
    inputs = t.deep_inputs() if subagents else (t.predicate_inputs,)
    return any(skill_name_matches(skill, names) for window in inputs for skill in window.skills)


def is_project_path(path: str | Path, root: Path | None) -> bool:
    """Whether ``path`` lies inside the repository ``root``.

    A relative path is always in-project; a ``None`` root (no repository detected) treats every
    path as in-project. An absolute path is in-project only when it resolves under ``root``.

    Args:
        path: A filesystem path as a ``str`` or ``Path`` — transcript ``FileRef`` paths are plain
            strings, hence the union.
        root: The repository root to test against, or ``None`` when unknown.
    """
    if not (p := Path(path)).is_absolute():
        return True
    if root is None:
        return True
    return p.resolve().is_relative_to(root.resolve())


def is_project_file(evt: BaseHookEvent) -> bool:
    return bool((file := evt.file) and is_project_path(file.path, evt.ctx.repo_root))


class UserSaid(CustomCondition):
    """Matches when a user prompt matches one of ``patterns``.

    Patterns are OR-ed: any single one matching fires the condition, so
    ``UserSaid(a, b)`` is a disjunction, not a pair of requirements. Patterns that
    must both hold belong in separate conditions under an ``And``.

    A string pattern is a case-insensitive regex, so plain keywords keep their
    substring behavior; a :class:`~captain_hook.Clause` runs the dependency-clause
    scan against each prompt. The default scans only what the user said in the
    current turn — the idiom for reacting to a directive the user just gave;
    ``scope="session"`` widens the scan to every prompt in the session. Inside a
    ticket rule it reads the user's words across the session tree, and a
    :class:`~captain_hook.tickets.Matcher` pattern reads the action too.

    Example:
        >>> UserSaid(Clause(noun=Phrase("work"), verb=Phrase("stop", "halt")))
        >>> UserSaid("just commit", Clause(noun=Phrase("test"), verb=Phrase("skip")), scope="session")
    """

    def __init__(self, *patterns: str | Clause | Matcher, scope: Literal["session", "turn"] = "turn") -> None:
        self.patterns = patterns
        self.scope = scope

    def check(self, evt: BaseHookEvent) -> bool:
        from captain_hook.signals.nlp import scan_text
        from captain_hook.snapshots.client import RemoteSession

        if self.scope == "turn":
            return evt.ctx.turn.matches(*self.patterns)
        t = evt.ctx.t
        prompts = (
            t.prompts(selection="first", count=len(t))
            if isinstance(t, RemoteSession)
            else [turn.prompt for turn in t.turns if turn.prompt]
        )
        return any(scan_text(prompt, self.patterns) for prompt in prompts)


class AllEditsUnder(CustomCondition):
    """Matches when every edit this session is under one of the given path prefixes."""

    def __init__(self, *prefixes: str) -> None:
        self.prefixes = prefixes

    def check(self, evt: BaseHookEvent) -> bool:
        return bool(files := evt.ctx.t.edited_files) and all(f.under(*self.prefixes) for f in files)


class FromTeammate(CustomCondition):
    """Matches when the current turn's in-flight subagent spawn is a named teammate.

    A teammate spawn carries a ``name`` in its Agent/Task input, which cc-transcript surfaces as
    ``TaskCall.agent_name``; a plain subagent leaves it unset. Scoped to the current turn so a
    teammate still running from an earlier turn never re-fires against a later unnamed spawn.

    Example:
        >>> nudge("Return tight digests", only_if=[FromTeammate()], events=Event.SubagentStart)
    """

    def check(self, evt: BaseHookEvent) -> bool:
        if isinstance(evt.ctx.t, RemoteSession):
            return evt.ctx.t.current_turn.query({"kind": "pending_named_task"})
        return any(
            isinstance(use.call, TaskCall) and bool(use.call.agent_name)
            for use in evt.ctx.t.current_turn.tool_calls.named("Task")
            if use.result is None
        )


class FreshSession(CustomCondition):
    """Matches a ``SessionStart`` from a fresh ``startup`` or ``clear``, not a ``resume`` or ``compact``.

    Example:
        >>> nudge("Preload your tools", only_if=[FreshSession()], events=Event.SessionStart)
    """

    def check(self, evt: BaseHookEvent) -> bool:
        from captain_hook.events import SessionStartEvent

        return isinstance(evt, SessionStartEvent) and evt.source in ("startup", "clear")


class Headless(CustomCondition):
    """Matches a headless run: a ``claude -p`` / SDK run (``CLAUDE_CODE_ENTRYPOINT`` in the ``sdk-*`` family) or a pi session in any mode but ``tui``.

    Example:
        >>> llm_gate("Check docs freshness", skip_if=[Headless()], events=Event.Stop)
    """

    def check(self, evt: BaseHookEvent) -> bool:
        return reqenv.is_headless()


class Harness(CustomCondition):
    """Matches when the active hook provider belongs to one of *names*.

    Supported provider names are ``"claude"``, ``"codex"``, ``"cursor"``, ``"cursor_cloud"``, and ``"pi"``.
    Passing ``"cursor"`` matches every Cursor surface (both ``"cursor"`` and ``"cursor_cloud"``);
    passing ``"cursor_cloud"`` matches Cloud Agents specifically.

    Example:
        >>> nudge("Use AskQuestion", only_if=[Harness("cursor")], events=Event.SessionStart)
        >>> nudge("Preload tools", skip_if=[Harness("codex", "cursor")], events=Event.SessionStart)
    """

    def __init__(self, *names: str) -> None:
        if not names:
            raise ValueError("Harness requires at least one provider name")
        invalid = [name for name in names if name not in reqenv.PROVIDERS]
        if invalid:
            raise ValueError(f"unsupported harness name(s): {', '.join(repr(name) for name in invalid)}")
        self.names = tuple(names)

    def check(self, evt: BaseHookEvent) -> bool:
        from captain_hook.harness.registry import current_provider

        active = current_provider()
        if active is None:
            return False
        return any(name == active or (name == "cursor" and active.startswith("cursor_")) for name in self.names)


class RewritingExistingPlan(CustomCondition):
    """Matches a ``Write`` to a plan file (``.md`` under ``plans/`` or ``specs/``) already written this
    session, with no new plan cycle (``EnterPlanMode``) since the last ``Write`` to it, and no archived
    copy of its current content.

    Reads from ``evt.ctx.prior`` (the window before the current turn's last exchange) so the pending
    ``Write`` being evaluated is never itself counted as the prior edit. A sibling ``<stem>.*.md``
    whose bytes equal the plan on disk (e.g. ``p.2026-09-24-1530-pre-compact.md`` beside ``p.md``)
    preserves everything the rewrite replaces, so the ``Write`` does not match.

    Example:
        >>> hook(Event.PreToolUse, only_if=[Tool("Write"), RewritingExistingPlan()],
        ...      message="Edit the plan instead of rewriting it", block=True)
    """

    def check(self, evt: BaseHookEvent) -> bool:
        fp = evt.file
        if not fp or fp.suffix != ".md" or not fp.under("plans/", "specs/"):
            return False
        if not evt.ctx.prior.has_edit_to(str(fp)):
            return False
        if evt.ctx.prior.after(tool="Write", file=str(fp)).has_tool("EnterPlanMode"):
            return False
        if not fp.exists():
            return True
        current = fp.path.read_bytes()
        return not any(sibling.read_bytes() == current for sibling in fp.parent.glob(f"{fp.stem}.*.md"))


class Commits(CustomCommandLineCondition):
    """Matches a command line whose primary command explicitly names a path ending in ``suffix``.

    Pairs with a ``git commit`` filter to gate a language's test run only when the commit stages a
    file of that language — ``Commits(".py")``, ``Commits(".go")``.

    Example:
        >>> gate("Run pytest first", only_if=[Runs("git", "commit"), Commits(".py")])
    """

    def __init__(self, suffix: str) -> None:
        self.suffix = suffix

    def check_command_line(self, evt: BaseHookEvent, cl: CommandLine) -> bool:
        return (cmd := cl.primary) is not None and self.suffix in str(cmd)


class ScratchPath(CustomCondition):
    """Matches a file-tool target resolving into a system temp root or a scratch-named directory.

    Resolves a relative path against ``evt.cwd`` (a relative path with no cwd never matches), then
    fully resolves it — following a final-component symlink — before the scratch-path heuristic. The
    full resolve is a security boundary: this gates the skip-permissions auto-approver, so a symlink
    that sits in a scratch directory but points at a real file must not be treated as scratch.

    Example:
        >>> approve("scratch writes", only_if=[Tool("Write"), ScratchPath(), SkipPermissions()])
    """

    def check(self, evt: BaseHookEvent) -> bool:
        if (file := evt.file) is None:
            return False
        if not (path := Path(file.path)).is_absolute():
            if evt.cwd is None:
                return False
            path = evt.cwd / path
        return is_scratch_path(path.resolve())


class EditedSource(CustomCondition):
    """Matches when the session edited a non-test, in-repo source file (docs and config excluded).

    ``exclude_suffixes`` tailors which extensions count as non-source (prose/config); it defaults to
    :data:`NON_SOURCE_SUFFIXES`.

    Example:
        >>> llm_gate("Review the diff before stopping", only_if=[EditedSource()], events=Event.Stop)
    """

    def __init__(self, *, exclude_suffixes: Sequence[str] = NON_SOURCE_SUFFIXES) -> None:
        self.exclude_suffixes = tuple(exclude_suffixes)

    def check(self, evt: BaseHookEvent) -> bool:
        root = evt.ctx.repo_root
        transcript = evt.ctx.t
        if isinstance(transcript, RemoteSession):
            return any(
                transcript.has_source_edit(
                    root,
                    exclude_suffixes=self.exclude_suffixes,
                    exclude_prefixes=NON_SOURCE_DIRS,
                    subagents=subagents,
                )
                for subagents in (False, True)
            )

        def has_source_edit(window: PredicateInputs) -> bool:
            return any(
                not f.is_test
                and f.suffix not in self.exclude_suffixes
                and not f.under(*NON_SOURCE_DIRS)
                and is_project_path(f.path, root)
                for f in window.files("Edit|Write")
            )

        return has_source_edit(transcript.predicate_inputs) or any(map(has_source_edit, transcript.deep_inputs()))


class Redirects(CustomCommandLineCondition):
    """Matches when any command in the line carries a shell redirect (input or output).

    Detects file redirects on the parsed commands — ``>``, ``>>``, ``2>``, ``<``, and fd
    duplications such as ``2>&1``. A bare pipe (``echo x | cat``) moves data between commands but
    is not a redirect, so it never matches.

    Example:
        >>> hook(Event.PreToolUse, only_if=[Tool("Bash"), Redirects()], message="no redirects", block=True)
    """

    def check_command_line(self, evt: BaseHookEvent, cl: CommandLine) -> bool:
        return any(cmd.redirects for cmd in cl.commands)


def check_condition(c: TCondition, evt: BaseHookEvent) -> bool:
    match c:
        case Tool(names):
            return bool(evt.tool_name) and tool_name_matches(evt.tool_name, "|".join(names))
        case FilePath(patterns, project_only):
            return bool(evt.file and (not project_only or is_project_file(evt)) and evt.file.matches(*patterns))
        case Command(pattern):
            return bool(
                (cmd := evt.cmd).raw and any(re.search(pattern, s) for s in (cmd.raw, *map(str, cmd.line.commands)))
            )
        case Content(pattern, project_only):
            return bool(
                (not project_only or is_project_file(evt))
                and evt.content
                and re.search(pattern, evt.content, re.MULTILINE)
            )
        case ToolInput(fields):
            return bool(evt.tool_name) and all(
                (value := coerce_tool_input(evt.input.raw.get(field))) is not None
                and re.search(pattern, value, re.MULTILINE)
                for field, pattern in fields
            )
        case WorkflowScript() as workflow_script:
            return matches_workflow_script(workflow_script, evt)
        case Pattern(pattern, lang, project_only):
            from captain_hook.ast_grep import lang_for_path
            from captain_hook.ast_grep import matches as ast_grep_matches

            if not (evt.content and (not project_only or is_project_file(evt))):
                return False
            resolved = lang or (lang_for_path(evt.file.path) if evt.file else None)
            return bool(resolved and ast_grep_matches(evt.content, resolved, pattern))
        case Agent(names):
            return bool(evt.agent_type) and evt.agent_type in names
        case TestFile(project_only):
            return bool(evt.file and (not project_only or is_project_file(evt)) and evt.file.is_test)
        case SourceEdits(lang, include_tests, paths, project_only):
            return bool(
                evt.tool_name
                and tool_name_matches(evt.tool_name, "Edit|Write")
                and (f := evt.file)
                and (not project_only or is_project_file(evt))
                and f.matches(*SourceEdits(lang=lang).globs)
                and (include_tests or not f.is_test)
                and (not paths or f.matches(*paths))
            )
        case UsedSkill(names, subagents, scope):
            return has_used_skill(evt.ctx.turn if scope == "turn" else evt.ctx.transcript, names, subagents=subagents)
        case UsedTool(names, subagents, scope):
            return (evt.ctx.turn if scope == "turn" else evt.ctx.transcript).has_tool(
                "|".join(names), subagents=subagents
            )
        case ReadFile(patterns, subagents):
            return has_read_glob(evt.ctx.transcript, *patterns, subagents=subagents)
        case TouchedFile(patterns, subagents):
            return evt.ctx.transcript.has_edit_to(*patterns, subagents=subagents)
        case RanCommand() as ran if regex := ran.regex:
            window = evt.ctx.turn if ran.scope == "turn" else evt.ctx.transcript
            if isinstance(window, RemoteSession):
                return window.query(
                    {
                        "kind": "has_command_regex",
                        "pattern": regex.pattern,
                        "subagents": ran.subagents,
                    }
                )
            from cc_transcript.query import any_inputs

            return any_inputs(window, lambda inputs: matches_ran_regex(inputs, regex), subagents=ran.subagents)
        case RanCommand() as ran:
            return (evt.ctx.turn if ran.scope == "turn" else evt.ctx.transcript).has_command(
                *ran.tokens, subagents=ran.subagents
            )
        case Runs(argv):
            return bool(
                argv
                and (cmd := evt.cmd).raw
                and (
                    any(c.argv and (Path(c.argv[0]).name, *c.argv[1 : len(argv)]) == argv for c in cmd.line.commands)
                    or any(
                        call.verb_argv[: len(argv)] == argv
                        for call in cmd.calls()
                        if call.args and call.args[0].startswith("-")
                    )
                )
            )
        case CwdHasFiles(names):
            return bool(names) and evt.cwd is not None and all((evt.cwd / name).is_file() for name in names)
        case InPlanMode():
            return evt.permission_mode == "plan" or (
                (t := evt.ctx.transcript).tool_calls.named("EnterPlanMode").count()
                > t.tool_calls.named("ExitPlanMode").count()
            )
        case Waiting():
            return is_waiting(evt)
        case FromSubagent():
            return evt.is_subagent
        case SkipPermissions():
            return evt.skip_permissions
        case And(conditions):
            return all(check_condition(sub, evt) for sub in conditions)
        case Not(condition):
            return not check_condition(condition, evt)
        case Or(conditions):
            return any_condition(conditions, evt)
        case CustomCondition():
            return c.check(evt)
    return False


def matches_ran_regex(inputs: PredicateInputs, regex: Regex) -> bool:
    """Whether any command in one window of transcript inputs has an argv join matching ``regex``.

    Shares the walk and the ``PredicateInputs.answer`` memo the literal argv path already uses,
    so a regex entry costs the same transcript traversal as the token entries beside it. The
    raw line is deliberately not searched: a heredoc body is not a command that ran.
    """
    return inputs.answer(
        ("command_regex", regex.pattern),
        lambda: any(re.search(regex.pattern, str(cmd)) for line in inputs.command_lines for cmd in line),
    )


def inputs_ran(inputs: PredicateInputs, argv: tuple[str, ...] | tuple[Regex]) -> bool:
    """Whether one window of transcript inputs ran ``argv``, literal tokens or a single regex."""
    match argv:
        case (Regex() as regex,):
            return matches_ran_regex(inputs, regex)
        case _:
            return inputs.has_command(argv)


def ran_any_command(
    t: Session | RemoteSession, argvs: Sequence[tuple[str, ...] | tuple[Regex]], *, subagents: bool
) -> bool:
    from cc_transcript.query import any_inputs

    def matches(inputs: PredicateInputs) -> bool:
        return any(inputs_ran(inputs, argv) for argv in argvs)

    if isinstance(t, RemoteSession):
        if subagents:
            return t.any_deep_input(matches)
        return any(map(matches, t.query({"kind": "predicate_inputs", "order": "forward"})))
    return any_inputs(t, matches, subagents=subagents)


def ran_any_in_run(run: Sequence[RanCommand], evt: BaseHookEvent) -> bool:
    return any(
        ran_any_command(
            evt.ctx.turn if scope == "turn" else evt.ctx.transcript,
            [c.argv for c in run if (c.subagents, c.scope) == (subagents, scope)],
            subagents=subagents,
        )
        for subagents, scope in dict.fromkeys((c.subagents, c.scope) for c in run)
    )


def any_condition(conditions: Sequence[TCondition], evt: BaseHookEvent) -> bool:
    for _, group in groupby(conditions, key=lambda c: isinstance(c, RanCommand)):
        run = list(group)
        commands = [c for c in run if isinstance(c, RanCommand)]
        if ran_any_in_run(commands, evt) if commands else any(check_condition(c, evt) for c in run):
            return True
    return False


def matches_conditions(spec: HookSpec, evt: BaseHookEvent) -> bool:
    if any(not check_condition(c, evt) for c in spec.only_if):
        return False
    return not any_condition(spec.skip_if, evt)


def scope_selectors(scope: Literal["session", "turn"]) -> str:
    return TURN_SELECTORS if scope == "turn" else TRANSCRIPT_SELECTORS


def deep_predicates(c: TCondition) -> Iterator[tuple[str, dict[str, object]]]:
    match c:
        case UsedSkill(names, True, scope):
            yield scope_selectors(scope), list_predicate("has_skill_suffix", names, subagents=True)
        case UsedTool(names, True, scope):
            yield scope_selectors(scope), tool_predicate("has_tool", "|".join(names), subagents=True)
        case RanCommand(subagents=True) as ran if ran.regex is None:
            yield scope_selectors(ran.scope), list_predicate("has_command", ran.tokens, subagents=True)
        case And(conditions):
            yield from chain.from_iterable(map(deep_predicates, conditions))
        case Not(condition):
            yield from deep_predicates(condition)
        case Or(conditions):
            yield from alternative_predicates(conditions)


def alternative_predicates(conditions: Sequence[TCondition]) -> Iterator[tuple[str, dict[str, object]]]:
    return chain.from_iterable(deep_predicates(c) for c in conditions if not isinstance(c, RanCommand))


def planned_predicates(spec: HookSpec) -> Iterator[tuple[str, str]]:
    if spec.transcript_events:
        return iter(())
    return (
        (selectors, canonical_json(query))
        for selectors, query in chain(
            chain.from_iterable(map(deep_predicates, spec.only_if)), alternative_predicates(spec.skip_if)
        )
    )
