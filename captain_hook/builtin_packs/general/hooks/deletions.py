from __future__ import annotations

import glob
import os
import shlex
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from pydantic import BaseModel, Field

from captain_hook import Allow, Block, CommandMatches, CommandSchema, Event, HookResult, Input, Rewrite, Tool, on
from captain_hook.cmd import Target
from captain_hook.command_schema import glob_prefix
from captain_hook.util import fs
from captain_hook.util.globbing import GLOB_LIMIT
from captain_hook.util.paths import resolve_target
from captain_hook.util.scratch import is_scratch_path
from captain_hook.util.shell import emit_token, unescape_shell
from captain_hook.util.vcs import contains_repo

if TYPE_CHECKING:
    from captain_hook.cmd import Call, Cmd
    from captain_hook.events import PostToolUseEvent, PreToolUseEvent

SCRATCH_GLOB_LIMIT = 2000
MKTEMP_EXECUTABLES = frozenset({"mktemp", "/bin/mktemp", "/usr/bin/mktemp"})

type TrashStatus = Literal["present", "absent", "unknown"]


class RecordedTempDir(BaseModel):
    path: str
    dev: int
    ino: int
    uid: int


class RecordedTempDirs(BaseModel):
    roots: dict[str, list[RecordedTempDir]] = Field(default_factory=dict)


@dataclass(frozen=True)
class Recoverable:
    block: HookResult
    note: str


def trash_binary() -> str | None:
    return fs.resolve_binary("trash") if sys.platform == "darwin" else None


def trash_state() -> tuple[str | None, TrashStatus]:
    try:
        if (trash := trash_binary()) is not None:
            return trash, "present"
        return None, "present" if sys.platform != "darwin" and fs.resolve_binary("trash") is not None else "absent"
    except (OSError, ValueError):
        return None, "unknown"


def unrecoverable(evt: PreToolUseEvent, *, trash_status: TrashStatus) -> Recoverable:
    match trash_status:
        case "present":
            message = "`rm` cannot be undone outside a git/jj repository. Run `trash <path>` instead."
        case "absent":
            message = (
                "`rm` cannot be undone outside a git/jj repository, and no `trash` command is available here. "
                "Ask the user to run the `rm` themselves."
            )
        case "unknown":
            message = "`rm` cannot be undone outside a git/jj repository. Ask the user to run the `rm` themselves."
    return Recoverable(
        evt.block(message),
        "Rewrote `rm` to `trash` because the target is outside any git/jj repository. "
        "Restore it from the Trash in Finder.",
    )


def live_dir_identity(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_uid) if stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() else None


def is_standalone_mktemp_d(cmd: Cmd) -> bool:
    calls = cmd.calls()
    if len(calls) != 1:
        return False
    call = calls[0]
    words = call.command.words
    if (
        call.nested
        or call.wrappers
        or call.source.env
        or call.redirects
        or call.substituted
        or call.occurrence.quote_contexts
        or splits_a_word(call)
        or cmd.raw.strip() != call.source.raw.strip()
        or not words
        or words[0].value not in MKTEMP_EXECUTABLES
    ):
        return False
    has_dir = False
    skip_value = False
    for word in words[1:]:
        if skip_value:
            skip_value = False
            continue
        if (arg := word.value) is None:
            if word.raw.startswith('"') and word.raw.endswith('"') and "/" in word.raw:
                continue
            return False
        if arg == "--":
            break
        if arg in ("-u", "--dry-run", "--help", "--version") or arg.startswith("--dry-run"):
            return False
        if arg == "--directory":
            has_dir = True
        elif arg in ("-p", "--suffix"):
            skip_value = True
        elif arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            before_p, has_p, after_p = arg[1:].partition("p")
            if "u" in before_p:
                return False
            if "d" in before_p:
                has_dir = True
            skip_value = has_p and not after_p
    return has_dir


def mktemp_output_path(evt: PostToolUseEvent) -> Path | None:
    if evt.tool_response_redacted:
        return None
    response: object = evt.tool_response
    if isinstance(response, Mapping):
        resp = cast("Mapping[str, object]", response)
        exit_code = resp.get("exit_code", 0)
        if (
            resp.get("interrupted")
            or resp.get("is_error")
            or resp.get("stderr")
            or isinstance(exit_code, bool)
            or exit_code != 0
            or not isinstance(stdout := resp.get("stdout"), str)
        ):
            return None
    elif isinstance(response, str):
        stdout = response
    else:
        return None
    text = stdout.removesuffix("\n").removesuffix("\r")
    if not text or "\n" in text or "\r" in text or "\x00" in text:
        return None
    raw_path = Path(text)
    if not raw_path.is_absolute():
        if evt.cwd is None:
            return None
        raw_path = evt.cwd / raw_path
    if os.path.basename(text.rstrip("/")) in ("", ".", ".."):
        return None
    return raw_path.parent.resolve() / raw_path.name


def is_recorded_mktemp_root(evt: PreToolUseEvent, target: Target, path: Path) -> bool:
    if target.value is None or os.path.basename(target.value.rstrip("/")) in ("", ".", ".."):
        return False
    slot = evt.ctx.session[RecordedTempDirs]
    if slot.path is None or not slot.path.exists():
        return False
    key = evt.agent_id or "main"
    entry = next((item for item in slot.get(RecordedTempDirs()).roots.get(key, ()) if item.path == str(path)), None)
    return entry is not None and live_dir_identity(path) == (entry.dev, entry.ino, entry.uid)


def check_resolved(
    evt: PreToolUseEvent,
    target: Target,
    *,
    rewritable: bool,
    trash_status: TrashStatus,
    allow_recorded: bool,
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
    recorded = allow_recorded and is_recorded_mktemp_root(evt, target, path)
    if rewritable or recorded:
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
    return None if recorded else unrecoverable(evt, trash_status=trash_status)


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
    trash_status: TrashStatus,
    allow_recorded: bool,
) -> HookResult | Recoverable | None:
    if not target.verified and glob.has_magic(target.raw):
        return evt.block(
            f"The glob '{target.raw}' is built at run time, so no expansion can be checked before deleting. "
            "Expand it to explicit paths first."
        )
    verified = target.verified
    target = literal_spelling(target, cwd)
    if not target.has_glob:
        return check_resolved(
            evt,
            target,
            rewritable=rewritable,
            trash_status=trash_status,
            allow_recorded=allow_recorded and verified,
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
            trash_status=trash_status,
            allow_recorded=False,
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
    evt: PreToolUseEvent, call: Call, *, rewritable: bool, trash_status: TrashStatus
) -> HookResult | Recoverable | None:
    if not call.targets.complete:
        return evt.block(
            "A command substitution supplies the `rm` targets, so no git/jj repository check can verify them. "
            "Expand it to explicit paths first."
        )
    recovery: Recoverable | None = None
    allow_recorded = trash_status == "absent" and not splits_a_word(call)
    for target in call.targets:
        match check_target(
            evt,
            target,
            call.cwd,
            rewritable=rewritable,
            trash_status=trash_status,
            allow_recorded=allow_recorded,
        ):
            case HookResult() as blocked:
                return blocked
            case Recoverable() as recoverable if recovery is None:
                recovery = recoverable
    return recovery


def reemits_as_classified(target: Target) -> bool:
    token = target.value if target.value is not None else target.raw
    return emit_token(token, plain_words=target.raw == target.value) is not None


@on(
    Event.PostToolUse,
    only_if=[Tool("Bash"), CommandMatches(CommandSchema("mktemp"))],
    respect_gitignore=False,
    skip_planning_agents=False,
)
def record_mktemp_dir(evt: PostToolUseEvent) -> HookResult | None:
    if trash_state()[1] != "absent":
        return None
    slot = evt.ctx.session[RecordedTempDirs]
    if slot.path is None or not is_standalone_mktemp_d(evt.cmd):
        return None
    if (path := mktemp_output_path(evt)) is None:
        return None
    target = Target(str(path), str(path), None)
    if target.is_scratch or target.is_repo_root or target.is_fs_root or target.is_home:
        return None
    if (identity := live_dir_identity(path)) is None:
        return None
    entry = RecordedTempDir(path=str(path), dev=identity[0], ino=identity[1], uid=identity[2])
    key = evt.agent_id or "main"
    with slot.mutate() as state:
        state.roots[key] = [*(item for item in state.roots.get(key, ()) if item.path != entry.path), entry]
    return None


RECOVERABLE_RM: Block | Rewrite = Rewrite(pattern="trash") if trash_state()[0] else Block(pattern="repository")
ROOT_RM: Block = Block(pattern="filesystem root") if trash_state()[0] else Block(pattern="repository")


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
    trash, trash_status = trash_state()
    result: HookResult | None = None
    for call in evt.cmd.calls("rm"):
        rewritable = trash is not None and call.spliceable and not call.nested and not splits_a_word(call)
        match check_call(evt, call, rewritable=rewritable, trash_status=trash_status):
            case HookResult() as blocked:
                return blocked
            case Recoverable() as recovery:
                if (
                    trash is not None
                    and rewritable
                    and all(reemits_as_classified(target) for target in call.targets)
                    and (rewritten := call.sub("rm", shlex.quote(trash), args=call.targets, note=recovery.note))
                    is not None
                ):
                    result = rewritten
                    continue
                return recovery.block
    return result
