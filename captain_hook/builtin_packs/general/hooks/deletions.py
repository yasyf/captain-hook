from __future__ import annotations

import glob
import os
import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING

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
    from collections.abc import Iterable

    from captain_hook.cmd import Call
    from captain_hook.events import PreToolUseEvent

SCRATCH_GLOB_LIMIT = 2000
ASK_USER = "ask the user to run the `rm` themselves"
UNRECOVERABLE_PREFIX = "`rm` cannot be undone outside a git/jj repository"
THROWAWAY_TIP = "put new throwaway files under `/tmp`, where `rm` is allowed."
RECOVERABLE_NOTE = (
    "Rewrote `rm` to `trash` because the target is outside any git/jj repository. Restore it from the Trash in Finder."
)


def lookup_binary(name: str) -> str | None:
    try:
        return fs.resolve_binary(name)
    except OSError:
        return None


def trash_binary() -> str | None:
    return lookup_binary("trash") if sys.platform == "darwin" else None


def advice_operand(target: Target, base_cwd: Path | None) -> str | None:
    value, raw = target.value, target.raw
    whole_quoted = len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\""
    if not value or target.has_glob or target.is_fs_root or target.is_home or ("{" in value and not whole_quoted):
        return None
    if value.startswith("~"):
        path = p if raw.startswith("~") and (p := os.path.expanduser(value)).startswith("/") else None
    elif value.startswith("/") or target.cwd == base_cwd:
        path = value if value.startswith(("/", "./")) else f"./{value}"
    else:
        path = str(target.path) if target.path else None
    return "'" + path.replace("'", "'\"'\"'") + "'" if path else None


def unrecoverable_reason(call: Call, base_cwd: Path | None, *, trash: str | None) -> str:
    tool = shlex.quote(trash) if trash else f"{shlex.quote(gio)} trash" if (gio := lookup_binary("gio")) else None
    if tool is None:
        return (
            f"{UNRECOVERABLE_PREFIX}, and no trash utility is available on this host. "
            f"Leave it in place or {ASK_USER}; {THROWAWAY_TIP}"
        )
    ops = None if "\\\n" in call.source.raw else [op for t in call.targets if (op := advice_operand(t, base_cwd))]
    if ops and len(ops) == len(call.targets):
        detail = f"Run `{tool} {' '.join(ops)}` instead"
    else:
        detail = f"Run `{tool} '<path>'` with a quoted absolute or `./`-prefixed path instead"
    return f"{UNRECOVERABLE_PREFIX}. {detail}, and {THROWAWAY_TIP}"


def first_verdict(results: Iterable[str | bool]) -> str | bool:
    recoverable = False
    for result in results:
        if isinstance(result, str):
            return result
        recoverable = recoverable or result
    return recoverable


def check_resolved(target: Target, *, rewritable: bool) -> str | bool:
    if (path := target.path) is None or target.is_scratch:
        return False
    token = target.value or target.raw
    if target.is_repo_root:
        return (
            f"'{token}' is a git/jj repository root, and deleting it destroys the repo and its history. "
            f"Delete a path inside it, or {ASK_USER}."
        )
    if target.in_repo:
        return False
    if not rewritable:
        return True
    ask = ASK_USER.capitalize()
    if target.is_fs_root:
        return f"'{token}' is the filesystem root, and deleting it destroys the system. {ask}."
    if target.is_home:
        return f"'{token}' is a home directory, and deleting it destroys every file the user owns. {ask}."
    if (scan := Path(os.path.normpath(path))).is_dir(follow_symlinks=False) and contains_repo(scan):
        return (
            f"'{token}' contains git/jj repositories, and deleting it destroys them with their history. "
            "Delete a narrower path instead."
        )
    return True


def check_target(target: Target, cwd: Path | None, *, rewritable: bool) -> str | bool:
    if not target.verified and glob.has_magic(target.raw):
        return (
            f"The glob '{target.raw}' is built at run time, so no expansion can be checked before deleting. "
            "Expand it to explicit paths first."
        )
    target = target if target.verified else Target(unescape_shell(target.raw), target.raw, cwd)
    if not target.has_glob:
        return check_resolved(target, rewritable=rewritable)
    expansion, token = target.expand(), target.value or target.raw
    if expansion.exhausted:
        return (
            f"The glob '{token}' is too broad to verify before deleting. "
            "Narrow the pattern or run `rm -r <dir>` on a specific directory."
        )
    if len(expansion) > GLOB_LIMIT:
        prefix = resolve_target(str(glob_prefix(Path(token))), target.cwd)
        if prefix is None or not is_scratch_path(prefix.resolve() / "_"):
            return (
                f"The glob '{token}' matches more than {GLOB_LIMIT} files. "
                f"Run `ls {token}`, then narrow the pattern or run `rm -r <dir>` on a named directory."
            )
        expansion = target.expand(limit=SCRATCH_GLOB_LIMIT)
        if expansion.exhausted or len(expansion) > SCRATCH_GLOB_LIMIT:
            return (
                f"The glob '{token}' matches more than {SCRATCH_GLOB_LIMIT} files, too many to check before "
                "deleting. Run `rm -r <dir>` on a named scratch directory instead."
            )
    return first_verdict(check_resolved(Target(m, m, cwd), rewritable=rewritable) for m in expansion)


RECOVERABLE_RM: Block | Rewrite = Rewrite(pattern="trash") if trash_binary() else Block(pattern="repository")
ROOT_RM: Block = Block(pattern="filesystem root") if trash_binary() else Block(pattern="repository")


@on(
    Event.PreToolUse,
    only_if=[Tool("Bash"), CommandMatches(CommandSchema("rm"))],
    mandatory=True,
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
        Input(command='X="/tmp/a /Users/dev /tmp/b"; rm -rf $X"$X"', cwd="/"): Block(pattern="repository"),
        Input(command='read IFS <<<:; X="/tmp/x:/Users/dev"; rm -rf $X', cwd="/"): Block(pattern="repository"),
        Input(command='IFS=:; X="/tmp/x:/Users/dev"; rm -rf $X', cwd="/"): Block(pattern="repository"),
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
        Input(command="cd /Users/dev/.claude/scratch/pb && rm -f l*.md && ls | wc -l"): Allow(),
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
    result: HookResult | None = None
    for call in evt.cmd.calls("rm"):
        if not call.targets.complete:
            return evt.block(
                "A command substitution supplies the `rm` targets, so no git/jj repository check can verify them. "
                "Expand it to explicit paths first."
            )
        rewritable = trash is not None and call.spliceable and not call.nested and "\\\n" not in call.source.raw
        verdict = first_verdict(check_target(target, call.cwd, rewritable=rewritable) for target in call.targets)
        if isinstance(verdict, str):
            return evt.block(verdict)
        if not verdict:
            continue
        if (
            rewritable
            and trash is not None
            and all(
                emit_token(t.value if t.value is not None else t.raw, plain_words=t.raw == t.value) is not None
                for t in call.targets
            )
            and (rewritten := call.sub("rm", shlex.quote(trash), args=call.targets, note=RECOVERABLE_NOTE)) is not None
        ):
            result = rewritten
            continue
        return evt.block(unrecoverable_reason(call, evt.cwd, trash=trash))
    return result
