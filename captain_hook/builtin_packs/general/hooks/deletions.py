from __future__ import annotations

import fnmatch
import glob
import os
import re
import shlex
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from captain_hook import (
    Allow,
    Block,
    CommandMatches,
    CommandSchema,
    Event,
    HookResult,
    Input,
    Operand,
    Option,
    Or,
    PostToolUseEvent,
    Rewrite,
    Tool,
    WorkflowState,
    on,
    workflow_state,
)
from captain_hook.cmd import Target
from captain_hook.command_schema import glob_prefix
from captain_hook.util import fs, reqenv
from captain_hook.util.globbing import GLOB_LIMIT
from captain_hook.util.paths import resolve_target
from captain_hook.util.scratch import is_scratch_path
from captain_hook.util.shell import emit_token, unescape_shell
from captain_hook.util.vcs import contains_repo, in_vcs_repo

if TYPE_CHECKING:
    from captain_hook.cmd import Call
    from captain_hook.events import BaseHookEvent, PreToolUseEvent

SCRATCH_GLOB_LIMIT = 2000
MKTEMP_LIST_LIMIT = 10_000
MKDIR = CommandSchema(
    "mkdir",
    operands=(Operand("dirs", count="*"),),
    options=(
        Option("parents", ("-p", "--parents"), bool),
        Option("mode", ("-m", "--mode")),
        Option("verbose", ("-v", "--verbose"), bool),
        Option("context", ("-Z",), bool),
    ),
    clustered_values=True,
)
MKTEMP = CommandSchema(
    "mktemp",
    operands=(Operand("templates", count="*"),),
    options=(
        Option("directory", ("-d", "--directory"), bool),
        Option("dry_run", ("-u", "--dry-run"), bool),
        Option("quiet", ("-q", "--quiet"), bool),
        Option("tmpdir", ("-p", "--tmpdir")),
        Option("suffix", ("--suffix",)),
        Option("prefix", ("-t",), bool),
    ),
    clustered_values=True,
)


@dataclass(frozen=True)
class Recoverable:
    block: HookResult
    note: str


class DirRecord(BaseModel):
    path: str
    dev: int
    ino: int
    agent: str


class MktempProbe(BaseModel):
    parent: str
    pattern: str
    before: list[str] = Field(default_factory=list[str])


class PendingCreations(BaseModel):
    agent: str
    paths: list[str] = Field(default_factory=list[str])
    mktemps: list[MktempProbe] = Field(default_factory=list[MktempProbe])


@workflow_state("created_dirs")
class CreatedDirs(WorkflowState):
    pending: dict[str, PendingCreations] = Field(default_factory=dict[str, PendingCreations])
    records: dict[str, DirRecord] = Field(default_factory=dict[str, DirRecord])


def trash_binary() -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        return fs.resolve_binary("trash")
    except OSError:
        return None


def unrecoverable(evt: PreToolUseEvent, *, has_trash: bool) -> Recoverable:
    return Recoverable(
        evt.block(
            "`rm` cannot be undone outside a git/jj repository. "
            + (
                "Run `trash <path>` instead."
                if has_trash
                else "Leave it in place, or ask the user to run the `rm` themselves."
            )
        ),
        "Rewrote `rm` to `trash` because the target is outside any git/jj repository. "
        "Restore it from the Trash in Finder.",
    )


def lstat_path(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except OSError:
        return None


def path_absent(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def live_record(record: DirRecord) -> bool:
    st = lstat_path(Path(record.path))
    return st is not None and stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == (record.dev, record.ino)


def created_record(path: Path, agent: str) -> DirRecord | None:
    st = lstat_path(path)
    if st is None or not stat.S_ISDIR(st.st_mode):
        return None
    try:
        real = path.resolve(strict=True)
    except OSError:
        return None
    real_st = lstat_path(real)
    if real_st is None or not stat.S_ISDIR(real_st.st_mode):
        return None
    return DirRecord(path=str(real), dev=real_st.st_dev, ino=real_st.st_ino, agent=agent)


def missing_mkdir_paths(target: Target, *, parents: bool) -> list[str]:
    if not target.verified or target.has_glob or (resolved := target.path) is None:
        return []
    path = Path(os.path.normpath(resolved))
    if not path_absent(path):
        return []
    if not parents:
        if is_scratch_path(path) or in_vcs_repo(path):
            return []
        parent_st = lstat_path(path.parent)
        return [str(path)] if parent_st is not None and stat.S_ISDIR(parent_st.st_mode) else []
    missing: list[str] = []
    cur = path
    while cur != cur.parent and path_absent(cur):
        if not is_scratch_path(cur) and not in_vcs_repo(cur):
            missing.append(str(cur))
        cur = cur.parent
    existing = lstat_path(cur)
    return list(reversed(missing)) if existing is not None and stat.S_ISDIR(existing.st_mode) else []


def mkdir_candidates(call: Call) -> list[str]:
    args = MKDIR.bind(call)
    if not args.complete:
        return []
    parents = bool(args.values.get("parents"))
    return [path for target in args.paths("dirs") for path in missing_mkdir_paths(target, parents=parents)]


def mktemp_pattern(template: str, suffix: str) -> str:
    escaped = glob.escape(template)
    match: re.Match[str] | None = None
    for match in re.finditer(r"X{3,}", escaped):
        pass
    if match is None:
        return glob.escape(template + suffix)
    return (
        f"{escaped[: match.start()]}{'?' * (match.end() - match.start())}"
        f"{escaped[match.end() :]}{glob.escape(suffix)}"
    )


def mktemp_parent_and_pattern(call: Call) -> tuple[Path, str] | None:
    args = MKTEMP.bind(call)
    if not args.complete or not args.values.get("directory") or args.values.get("dry_run"):
        return None
    templates = args.paths("templates")
    if len(templates) > 1:
        return None
    suffix_vals = args.values.get("suffix", ())
    suffix = suffix_vals[-1] if suffix_vals and isinstance(suffix_vals[-1], str) else ""
    tmpdir_targets = args.paths("tmpdir")
    if tmpdir_targets:
        tmpdir_target = tmpdir_targets.targets[-1]
        if not tmpdir_target.verified or (tmpdir_path := tmpdir_target.path) is None:
            return None
    else:
        tmpdir_path = None
    use_tmpdir = bool(args.values.get("prefix")) or tmpdir_path is not None
    if templates:
        template = templates.targets[0]
        if not template.verified or template.value is None or template.has_glob:
            return None
        if "/" in template.value:
            if (resolved := template.path) is None:
                return None
            return resolved.parent, mktemp_pattern(resolved.name, suffix)
        if use_tmpdir:
            parent = tmpdir_path or resolve_target(reqenv.getenv("TMPDIR") or "/tmp", call.cwd)
            return (parent, mktemp_pattern(template.value, suffix)) if parent is not None else None
        return (call.cwd.resolve(), mktemp_pattern(template.value, suffix)) if call.cwd is not None else None
    parent = tmpdir_path or resolve_target(reqenv.getenv("TMPDIR") or "/tmp", call.cwd)
    return (parent, f"tmp.*{glob.escape(suffix)}") if parent is not None else None


def mktemp_probe(call: Call) -> MktempProbe | None:
    if (spec := mktemp_parent_and_pattern(call)) is None:
        return None
    raw_parent, pattern = spec
    try:
        parent = raw_parent.resolve(strict=True)
    except OSError:
        return None
    parent_st = lstat_path(parent)
    if (
        parent_st is None
        or not stat.S_ISDIR(parent_st.st_mode)
        or is_scratch_path(parent / "_")
        or in_vcs_repo(parent)
    ):
        return None
    try:
        before = os.listdir(parent)
    except OSError:
        return None
    if len(before) > MKTEMP_LIST_LIMIT:
        return None
    return MktempProbe(parent=str(parent), pattern=pattern, before=before)


def response_text(evt: BaseHookEvent) -> str:
    if not isinstance(evt, PostToolUseEvent):
        return ""
    raw: object = evt.tool_response
    if isinstance(raw, str):
        return raw
    if isinstance(raw, Mapping):
        stdout: object = raw.get("stdout")
        return stdout if isinstance(stdout, str) else ""
    return ""


def created_by_mktemp(probe: MktempProbe, output: str) -> list[Path]:
    parent = Path(probe.parent)
    try:
        after = set(os.listdir(parent))
    except OSError:
        return []
    before = set(probe.before)
    candidates = [
        candidate
        for name in sorted(after - before)
        if fnmatch.fnmatchcase(name, probe.pattern)
        and (st := lstat_path(candidate := parent / name)) is not None
        and stat.S_ISDIR(st.st_mode)
    ]
    if len(candidates) == 1:
        return candidates
    if len(candidates) > 1 and output:
        named = [candidate for candidate in candidates if str(candidate) in output]
        if len(named) == 1:
            return named
    return []


def is_self_created(target: Target, *, verified: bool, created: Mapping[str, DirRecord], agent: str) -> bool:
    if not verified or not created or (resolved := target.path) is None:
        return False
    normalized = Path(os.path.normpath(resolved))
    if (value := target.value) is not None and value.endswith("/"):
        st = lstat_path(normalized)
        if st is not None and stat.S_ISLNK(st.st_mode):
            return False
    for candidate in (normalized, *normalized.parents):
        if (record := created.get(str(candidate))) is not None:
            return record.agent == agent and live_record(record)
    return False


def check_resolved(
    evt: PreToolUseEvent,
    target: Target,
    *,
    rewritable: bool,
    has_trash: bool,
    verified: bool,
    created: Mapping[str, DirRecord],
    agent: str,
) -> HookResult | Recoverable | None:
    if (path := target.path) is None or target.is_scratch:
        return None
    token = target.value or target.raw
    if target.is_repo_root:
        return evt.block(
            f"'{token}' is a git/jj repository root, and deleting it destroys the repo and its history. "
            "Delete a path inside it, or ask the user to run the `rm` themselves."
        )
    if target.in_repo:
        return None
    self_created = not has_trash and is_self_created(target, verified=verified, created=created, agent=agent)
    if rewritable or self_created:
        if target.is_fs_root:
            return evt.block(
                f"'{token}' is the filesystem root, and deleting it destroys the system. "
                "Ask the user to run the `rm` themselves."
            )
        if target.is_home:
            return evt.block(
                f"'{token}' is a home directory, and deleting it destroys every file the user owns. "
                "Ask the user to run the `rm` themselves."
            )
        if (scan := Path(os.path.normpath(path))).is_dir(follow_symlinks=False) and contains_repo(scan):
            return evt.block(
                f"'{token}' contains git/jj repositories, and deleting it destroys them with their history. "
                "Delete a narrower path instead."
            )
        if self_created:
            return None
    return unrecoverable(evt, has_trash=has_trash)


def literal_spelling(target: Target, cwd: Path | None) -> Target:
    return target if target.verified else Target(unescape_shell(target.raw), target.raw, cwd)


def scratch_glob(target: Target) -> bool:
    if target.value is None or (prefix := resolve_target(str(glob_prefix(Path(target.value))), target.cwd)) is None:
        return False
    return is_scratch_path(prefix.resolve() / "_")


def check_target(
    evt: PreToolUseEvent,
    target: Target,
    cwd: Path | None,
    *,
    rewritable: bool,
    has_trash: bool,
    created: Mapping[str, DirRecord],
    agent: str,
) -> HookResult | Recoverable | None:
    verified = target.verified
    if not verified and glob.has_magic(target.raw):
        return evt.block(
            f"The glob '{target.raw}' is built at run time, so no expansion can be checked before deleting. "
            "Expand it to explicit paths first."
        )
    target = literal_spelling(target, cwd)
    if not target.has_glob:
        return check_resolved(
            evt,
            target,
            rewritable=rewritable,
            has_trash=has_trash,
            verified=verified,
            created=created,
            agent=agent,
        )
    expansion = target.expand()
    token = target.value or target.raw
    if expansion.exhausted:
        return evt.block(
            f"The glob '{token}' is too broad to verify before deleting. "
            "Narrow the pattern or run `rm -r <dir>` on a specific directory."
        )
    if len(expansion) > GLOB_LIMIT:
        if not scratch_glob(target):
            return evt.block(
                f"The glob '{token}' matches more than {GLOB_LIMIT} files. "
                f"Run `ls {token}`, then narrow the pattern or run `rm -r <dir>` on a named directory."
            )
        expansion = target.expand(limit=SCRATCH_GLOB_LIMIT)
        if expansion.exhausted or len(expansion) > SCRATCH_GLOB_LIMIT:
            return evt.block(
                f"The glob '{token}' matches more than {SCRATCH_GLOB_LIMIT} files, too many to check before "
                "deleting. Run `rm -r <dir>` on a named scratch directory instead."
            )
    recovery: Recoverable | None = None
    for match in expansion:
        result = check_resolved(
            evt,
            Target(match, match, cwd),
            rewritable=rewritable,
            has_trash=has_trash,
            verified=True,
            created=created,
            agent=agent,
        )
        match result:
            case HookResult() as blocked:
                return blocked
            case Recoverable() as recoverable if recovery is None:
                recovery = recoverable
    return recovery


def splits_a_word(call: Call) -> bool:
    return "\\\n" in call.source.raw


def check_call(
    evt: PreToolUseEvent,
    call: Call,
    *,
    rewritable: bool,
    has_trash: bool,
    created: Mapping[str, DirRecord],
    agent: str,
) -> HookResult | Recoverable | None:
    if not call.targets.complete:
        return evt.block(
            "A command substitution supplies the `rm` targets, so no git/jj repository check can verify them. "
            "Expand it to explicit paths first."
        )
    recovery: Recoverable | None = None
    for target in call.targets:
        match check_target(
            evt,
            target,
            call.cwd,
            rewritable=rewritable,
            has_trash=has_trash,
            created=created,
            agent=agent,
        ):
            case HookResult() as blocked:
                return blocked
            case Recoverable() as recoverable if recovery is None:
                recovery = recoverable
    return recovery


def reemits_as_classified(target: Target) -> bool:
    token = target.value if target.value is not None else target.raw
    return emit_token(token, plain_words=target.raw == target.value) is not None


RECOVERABLE_RM: Block | Rewrite = Rewrite(pattern="trash") if trash_binary() else Block(pattern="repository")
ROOT_RM: Block = Block(pattern="filesystem root") if trash_binary() else Block(pattern="repository")


@on(
    Event.PreToolUse,
    only_if=[Tool("Bash"), Or(CommandMatches(CommandSchema("mkdir")), CommandMatches(CommandSchema("mktemp")))],
    respect_gitignore=False,
    skip_planning_agents=False,
    tests={
        Input(command="mkdir -p /tmp/x"): Allow(),
        Input(command="mktemp -d"): Allow(),
    },
)
def note_created_dirs(evt: PreToolUseEvent) -> HookResult | None:
    if trash_binary() is not None or evt.tool_use_id is None:
        return None
    paths = list(dict.fromkeys(path for call in evt.cmd.calls("mkdir") for path in mkdir_candidates(call)))
    mktemps = [probe for call in evt.cmd.calls("mktemp") if (probe := mktemp_probe(call)) is not None]
    if not paths and not mktemps:
        return None
    with CreatedDirs.mutate(evt) as state:
        state.pending[evt.tool_use_id] = PendingCreations(
            agent=evt.agent_id or "main",
            paths=paths,
            mktemps=mktemps,
        )
    return None


@on(
    Event.PostToolUse | Event.PostToolUseFailure,
    only_if=[
        Tool("Bash"),
        Or(
            CommandMatches(CommandSchema("mkdir")),
            CommandMatches(CommandSchema("mktemp")),
            CommandMatches(CommandSchema("rm")),
        ),
    ],
    respect_gitignore=False,
    skip_planning_agents=False,
    tests={
        Input(command="mkdir -p /tmp/x"): Allow(),
        Input(command="mkdir -p /tmp/x", error="Exit code 1"): Allow(),
        Input(command="rm -rf /tmp/x"): Allow(),
    },
)
def record_created_dirs(evt: BaseHookEvent) -> HookResult | None:
    if trash_binary() is not None:
        return None
    loaded = CreatedDirs.load(evt)
    pending = loaded.pending.get(evt.tool_use_id) if evt.tool_use_id is not None else None
    has_rm = bool(evt.cmd.calls("rm"))
    if pending is None and not (has_rm and loaded.records):
        return None
    promote = evt.event is Event.PostToolUse or len(evt.cmd.calls()) > 1
    output = response_text(evt) if pending is not None and pending.mktemps else ""
    with CreatedDirs.mutate(evt) as state:
        entry = state.pending.pop(evt.tool_use_id, None) if evt.tool_use_id is not None else None
        state.records = {key: rec for key, rec in state.records.items() if live_record(rec)}
        if entry is not None and promote:
            for raw in entry.paths:
                if (rec := created_record(Path(raw), entry.agent)) is not None:
                    state.records[rec.path] = rec
            for probe in entry.mktemps:
                for created_path in created_by_mktemp(probe, output):
                    if (rec := created_record(created_path, entry.agent)) is not None:
                        state.records[rec.path] = rec
    return None


@on(
    Event.PreToolUse,
    only_if=[Tool("Bash"), CommandMatches(CommandSchema("rm"))],
    tests={
        Input(command="rm foo.txt", cwd="/"): RECOVERABLE_RM,
        Input(command="rm -rf /", cwd="/"): ROOT_RM,
        Input(command="''rm -rf /", cwd="/"): ROOT_RM,
        Input(command="bash -c 'rm -rf /'", cwd="/"): Block(pattern="repository"),
        Input(command="bash -lc 'rm -rf /'", cwd="/"): Block(pattern="repository"),
        Input(command="sh -xc 'rm -rf /'", cwd="/"): Block(pattern="repository"),
        Input(command='bash -c "rm $F"', cwd="/"): Block(pattern="repository"),
        Input(command='eval "rm $F"', cwd="/"): Block(pattern="repository"),
        Input(command="rm $FOO", cwd="/"): Block(pattern="repository"),
        Input(command="FOO=/outside/x; rm $FOO", cwd="/"): RECOVERABLE_RM,
        Input(command="FOO=/; rm -rf $FOO/x/..", cwd="/"): ROOT_RM,
        Input(command='rm -f "$(git rev-parse --git-dir)/REBASE_HEAD"', cwd="/"): Block(pattern="substitution"),
        Input(command="d=$(mktemp -d); rm -rf $d/*", cwd="/"): Block(pattern="built at run time"),
        Input(command="rm -rf $d/*", cwd="/"): Block(pattern="built at run time"),
        Input(command='X="/tmp/x /"; rm -rf $X', cwd="/"): ROOT_RM,
        Input(command='X="/tmp/x /outside"; rm -rf $X', cwd="/"): RECOVERABLE_RM,
        Input(command='X="/tmp/a /Users/yasyf /tmp/b"; rm -rf $X"$X"', cwd="/"): Block(pattern="repository"),
        Input(command='read IFS <<<:; X="/tmp/x:/Users/yasyf"; rm -rf $X', cwd="/"): Block(pattern="repository"),
        Input(command='IFS=:; X="/tmp/x:/Users/yasyf"; rm -rf $X', cwd="/"): Block(pattern="repository"),
        Input(command="rm -f /tmp/../etc/*", cwd="/"): Block(),
        Input(command="rm /outside/{a,b}", cwd="/"): Block(pattern="repository"),
        Input(command="rm foo\\\nbar", cwd="/"): Block(pattern="repository"),
        Input(command="rm $(ls)", cwd="/"): Block(pattern="repository"),
        Input(command="rm `ls`", cwd="/"): Block(pattern="repository"),
        Input(command="rm foo.txt $(ls)", cwd="/"): Block(pattern="repository"),
        Input(command="rm -- data.txt", cwd="/"): RECOVERABLE_RM,
        Input(command="sudo rm /foo.txt", cwd="/"): RECOVERABLE_RM,
        Input(command=r"\rm /foo.txt", cwd="/"): RECOVERABLE_RM,
        Input(command="'rm' /foo.txt", cwd="/"): RECOVERABLE_RM,
        Input(command="rm /tmp/x.py", cwd="/"): Allow(),
        Input(command="rm -rf /tmp/scratch/build", cwd="/"): Allow(),
        Input(command="cd ~/.claude/scratch/release-v3/b2-net && rm -v exec-*.log && ls exec-* 2>/dev/null"): Allow(),
        Input(command="cd /Users/yasyf/.claude/scratch/pb && rm -f l*.md && ls | wc -l"): Allow(),
        Input(command="rm -f /tmp/.reap-*", cwd="/w"): Allow(),
        Input(command="d=~/.claude/scratch/release-v3/b2-net; rm -f $d/tmp-plat-g2-move.log", cwd="/"): Allow(),
        Input(command="S=/tmp/precompact; rm -rf $S/sessions/1111 $S/sessions/2222", cwd="/"): Allow(),
        Input(command="rm foo.txt"): Allow(),
        Input(command="git rm foo.txt"): Allow(),
        Input(command="echo rm foo.txt"): Allow(),
        Input(command="ls"): Allow(),
        Input(command="git status"): Allow(),
    },
)
def guard_rm(evt: PreToolUseEvent) -> HookResult | None:
    trash = trash_binary()
    has_trash = trash is not None
    created: Mapping[str, DirRecord] = {} if has_trash else CreatedDirs.load(evt).records
    agent = evt.agent_id or "main"
    result: HookResult | None = None
    for call in evt.cmd.calls("rm"):
        rewritable = has_trash and call.spliceable and not call.nested and not splits_a_word(call)
        match check_call(
            evt,
            call,
            rewritable=rewritable,
            has_trash=has_trash,
            created=created,
            agent=agent,
        ):
            case HookResult() as blocked:
                return blocked
            case Recoverable() as recovery:
                if (
                    rewritable
                    and trash is not None
                    and all(reemits_as_classified(target) for target in call.targets)
                    and (rewritten := call.sub("rm", shlex.quote(trash), args=call.targets, note=recovery.note))
                    is not None
                ):
                    result = rewritten
                    continue
                return recovery.block
    return result
