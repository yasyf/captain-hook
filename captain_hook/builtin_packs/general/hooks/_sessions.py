from __future__ import annotations

import glob
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent import futures
from contextlib import closing, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import cached_property, partial, reduce
from itertools import product, takewhile
from math import ceil, prod
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any, ClassVar
from weakref import WeakValueDictionary

from cc_transcript.activity import ToolUse
from cc_transcript.tools import BashCall
from loguru import logger
from pydantic import BaseModel, Field

from captain_hook import (
    Event,
    FileFixture,
    Input,
    LambdaCondition,
    WorkflowState,
    on,
    orca_socket,
    workflow_state,
)
from captain_hook.bindings import Resolved, Unknown, Unresolved, references
from captain_hook.cmd import Cmd
from captain_hook.command_schemas import ORCA, OSASCRIPT
from captain_hook.conditions import UserSaid
from captain_hook.guard_literal import names_guarded
from captain_hook.session import SessionStore
from captain_hook.tickets import (
    Allow,
    Context,
    CustomTicketCondition,
    Decide,
    Deny,
    Evidence,
    Names,
    Proposal,
    Reach,
    Rule,
    Tickets,
    UserAnswered,
    UserRuled,
    store,
)
from captain_hook.tickets import context as ticket_context
from captain_hook.tickets.conditions import GO, HOLD
from captain_hook.tickets.context import TranscriptSources, holds, names, said_evidence, written_at
from captain_hook.tickets.decide import FailedOpen, Undecided
from captain_hook.transcripts import tree_calls_naming
from captain_hook.util import proc, reqenv
from captain_hook.util.paths import resolve_long_running_state, resolve_target
from captain_hook.util.payload import command_texts
from captain_hook.util.shell import safe_parse_command_line

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from cc_transcript.command import Word

    from captain_hook import BaseHookEvent, HookResult, ToolRewriteEvent
    from captain_hook.cmd import Call
    from captain_hook.command_schema import Arguments, Scalar
    from captain_hook.events import PostToolUseEvent
    from captain_hook.util.proc import ProcessRow, ProcessTable

GUARDED_PROGRAMS = (
    "kill",
    "pkill",
    "killall",
    "killall5",
    "fuser",
    "skill",
    "snice",
    "kill-port",
    "orca",
    "launchctl",
    "osascript",
    "shutdown",
    "reboot",
    "halt",
    "poweroff",
    "renice",
    "tmux",
    "softwareupdate",
    "pmset",
)
LAUNCHERS = (
    "caffeinate",
    "setsid",
    "builtin",
    "noglob",
    "stdbuf",
    "unbuffer",
    "script",
    "watch",
    "parallel",
    "chrt",
    "ionice",
    "taskset",
    "arch",
    "su",
    "chroot",
)
QUOTED_WORD = re.compile(r'"(?:[^"\\]|\\.)*"')
ARG_TOKEN_BREAK = re.compile(r"[\s;|&()<>=`]+")
TEST_BUILTINS = frozenset({"[", "[["})
UNQUOTABLE = re.compile(r"""[\s'"\\$`;&|<>()#]""")
VARIANT_LIMIT = 64
NEGATIVE_TARGET = re.compile(r"-\d+")
DO_SHELL_SCRIPT = re.compile(r'(?i)\bdo\s+shell\s+script\b\s*(?:"((?:[^"\\]|\\.)*)")?')
APPLESCRIPT_ESCAPE = re.compile(r"\\(.)")
PROCESS_CLASSES = {
    "claude": "an agent session",
    "codex": "an agent session",
    "login": "a terminal host",
    "sshd": "a terminal host",
    "tmux": "a terminal multiplexer",
    "screen": "a terminal multiplexer",
    "zellij": "a terminal multiplexer",
    "launchd": "the system service manager",
    "loginwindow": "the login session",
    "WindowServer": "the display server",
    "capt-hookd": "the Captain Hook host",
    "codex-ask": "the codex-ask channel",
    "orca-serve-supervisor": "the Orca serve supervisor",
    "ghostty": "a terminal emulator",
    "kitty": "a terminal emulator",
    "wezterm-gui": "a terminal emulator",
    "Alacritty": "a terminal emulator",
    "iTerm2": "a terminal emulator",
    "Terminal": "a terminal emulator",
}
COMMAND_MARKERS = {
    "daemon-entry.js": "the Orca PTY daemon",
    "Orca Helper": "an Orca helper",
    "Orca.app/": "the Orca app",
    "Captain Hook.app/": "the Captain Hook host",
    "/iTerm.app/": "a terminal emulator",
    "/Terminal.app/": "a terminal emulator",
    "/Ghostty.app/": "a terminal emulator",
    "/kitty.app/": "a terminal emulator",
    "/WezTerm.app/": "a terminal emulator",
    "/Alacritty.app/": "a terminal emulator",
}
AGENT_SHIM_PREFIXES = ("cc-", "orca-")
SESSION_HOST_APPS = frozenset(
    {
        "alacritty",
        "captain hook",
        "code",
        "cursor",
        "ghostty",
        "iterm",
        "iterm2",
        "kitty",
        "orca",
        "terminal",
        "tmux",
        "visual studio code",
        "warp",
        "wezterm",
    }
)
APP_QUIT = re.compile(
    r'(?i)(?:\btell\s+(?:application|app)\s+"([^"]+)"\s+to\s+quit\b|\bquit\s+(?:application|app)\s+"([^"]+)")'
    r"(?:\s+saving\s+(?:yes|no|ask)\b)?"
    r'|\btell\s+(?:application|app)\s+"([^"]+)"\s*[\n;]\s*quit\s*[\n;]\s*end\s+tell\b'
)
ORCA_CLI = "/app.asar.unpacked/out/cli/index.js"
VERIFY = "Verify a pid you started with `ps -o pid,ppid,pgid,lstart,command -p <pid>`"
KILL_FIX = f"{VERIFY} and run `kill <pid>` alone."
RENICE_FIX = f"{VERIFY} and run `renice -n <priority> -p <pid>` alone."
SPELLING_LIMIT = 60
SESSION_ENV = re.compile(r"(?<!\S)CLAUDE_CODE_SESSION_ID=(\S*)")
DRIVE_VAR = "CLAUDE_LONG_RUNNING_DRIVE"
DRIVE_ENV = re.compile(rf"(?<!\S){DRIVE_VAR}=(\S*)")
DRIVE_BINDINGS = (
    "SELECT collection, key, body FROM rows WHERE collection = '' AND key IN ('driver', 'roles', 'subcoordinators') "
    "OR collection = 'handlers'"
)
LANE_VAR = "CLAUDE_LONG_RUNNING_LANE"
LANE_SUCCESSOR = re.compile(r"-\d+$")
LAUNCHD_PID = 1
PROBE_TIMEOUT = 2.0
ORCA_PROBE_TIMEOUT = 60.0
ORCA_VERDICT_RESERVE = 5.0
GUARD_RETRY = "Retry the same call: the guard keeps the answers it already has for the retry."
TERMINAL_LOOKUPS: dict[tuple[str | None, str], TerminalLookup] = {}
TERMINAL_LOOKUPS_GUARD = threading.Lock()
PROBE_FALLBACK_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", os.path.expanduser("~/.local/bin"))
IDLE_WAIT_MS = 1000
SCREEN_LINES = 40
PROMPT_WINDOW = 8
WORKER_PAGE = 100
BORDER = re.compile(r"^[─━\s]*$")
BUSY = ("esc to interrupt", "ctrl+c to interrupt", "Running…", "background terminal running")
CLAUDE_PROMPT = "❯"
CODEX_PROMPT = "› Ask Codex to do anything"
DONE_MARKER = re.compile(r"^✻ .* · done ")
LANE_NAME = re.compile(r"[\w.-]+")
LAUNCH_RECEIPTS = ".claude/scratch/orca-launch"
ORCA_PROFILE_LOCK = PurePath("Library", "Application Support", "orca", "SingletonLock")
ORCA_SERVER_ORDER = "When the owner ordered its restart, name this pid in a cc-notes answer quoting the owner verbatim."
RECEIPT_SLACK = timedelta(seconds=1)
RETRY_WINDOW = timedelta(minutes=2)
BACKGROUNDED = re.compile(r"(?<![&>|])&(?![&>])|\b(?:nohup|setsid|disown)\b")
SCRATCH_PREFIX = "_scratch-"
RECORDED_SINCE = datetime(2026, 10, 4, 2)
LATER_SESSION = "name it in a cc-notes answer for a later session"
KILL_RULING_TAGS = frozenset({"scope:durable", "sessions-guard"})
SCRIPT_HOSTS = re.compile(r"(?:python|node|bun|deno|ruby|perl)[\d.]*")
SCRIPT_RUNNERS = frozenset(
    {"yarn", "npm", "npx", "pnpm", "pnpx", "bunx", "tsx", "ts-node", "uv", "uvx", "sh", "bash", "zsh"}
)
RUNNER_VERBS = frozenset({"exec", "run", "x", "dlx"})
SCRIPT_SHELLS = frozenset({"sh", "bash", "zsh"})
SCRIPT_SUFFIXES = frozenset({".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".rb", ".pl", ".sh"})
SETTLED = frozenset({"completed", "failed"})
CLASS_RULINGS = ("c9b27c1", "6190a4a")
SETTLED_CLOSE_RULES = (
    "The owner's standing rulings in the evidence cover a class of Orca terminal closes rather than one named "
    "terminal: c9b27c1 lets the root close a settled dispatch's idle terminal, as orca-reclaim.py does, and 6190a4a "
    "lets it close an orphan terminal its own failed launch created. The proposed action's payload is Orca's record "
    "for the terminal: the dispatch holding it, its Run, and that dispatch's status. The guard has already proven "
    "the status is completed or failed, the terminal's agent idles at a prompt, and the caller is the root session "
    "coordinating that Run. Allow only when a ruling's words cover closing a terminal with this record, and cite that "
    "ruling. Deny when the rulings exclude this record, or limit the class to terminals it is not."
)
OWNER_NAMED_RULES = (
    "The pending action ends something that may host a session: it closes an Orca terminal, removes an Orca worktree "
    "and the terminals in it, stops, restarts, or unloads a launchd service, or signals a process. The scope names the "
    "exact terminal handle, worktree selector, service label, or pid. Allow only when the owner's own words, a prompt, "
    "a message they queued, or an AskUserQuestion answer, name this exact target, by its handle, selector, label, or "
    "pid, and ask for it to be closed, removed, stopped, restarted, kicked, or killed, or pick an option that does. "
    "An item whose detail carries a cc-notes ruling recorded after the owner's words may instead name the target in "
    "plain words: allow it only when those words plainly describe the one target "
    "the ruling maps them to and ask for this action on it; deny when they fit another target as well, exclude this "
    "one, or the mapping is a guess. Words about another target, a general instruction to clean up, and words that "
    "only describe the target permit nothing. One owner instruction permits one such action."
)
OWNER_NAMED_TTL = timedelta(hours=1)
OWNER_ASKED_RULES = (
    "The pending action sends one signal to one leftover process. The guard has already proven that no agent session "
    "holds it, that it hosts no session, and that the acting session read its `ps` line. The payload is its process "
    "record: its pid and start time, its parent pid, its command, and the signal. Each evidence item is one message "
    "the owner typed within the last hour. Its quote holds the owner's own words. Its detail holds what those words "
    "answer: the lines of the agent's message the owner quoted when replying, or the end of the agent's message "
    "before it. Read the quote as the owner's answer to the detail; the detail itself is never the owner's word. "
    "Allow only when both of these hold. One: the quote itself is a request to kill, end, stop, clear, or clean up "
    "processes, or a yes to a detail that asks whether to. A quote that only reports that processes are stuck, slow, "
    "or harmful is not a request, and a request that appears only in the detail is not the owner's. Two: this process "
    "is one of them, because its command, paths, or program show a job, directory, or program that the owner's words "
    "mention or, when the words are a yes or a general cleanup request, that the detail's question about processes "
    "mentions anywhere in it. When both hold, pick that item: the owner need not name a pid, and a request to end a "
    "process covers whichever signal is sent. A yes or a general cleanup request with no detail asking about "
    "processes names no process and permits nothing. Deny when the answer is about something else, asks to keep the "
    "process, only describes it, or when nothing in the record shows the job, directory, or program the answer is "
    "about."
)
MARKUP = re.compile(r"</?[A-Za-z][\w-]*(?=[\s>/])")
ASKED_ALONE = "Run `kill {pid}` as the whole command, and the owner's typed word to end it lifts one kill."
ASKED_READ = (
    "Run `ps -o pid,ppid,pgid,lstart,command -p {pid}` alone, then the owner's typed word to end it lifts one kill."
)
PS_READ = ("-o", "pid,ppid,pgid,lstart,command", "-p")
ASKED_HOW = (
    "The owner's typed word to end it or its group, an `AskUserQuestion` pick of pid {pid}, or a cc-notes order lifts "
    "one kill."
)
QUOTED = re.compile(r'"([^"]+)"|“([^”]+)”')
QUOTED_WORDS = 3
TYPED = frozenset({"prompt", "queued"})
TAP_WINDOW = OWNER_NAMED_TTL - RETRY_WINDOW
TAP_READ_SECONDS = 5.0
ANSWER_ROW = "board-answer"
ENDS_IT = re.compile(r"\W*(?:restart|kill|end|stop|terminate|quit)\b", re.IGNORECASE)
TAP_HOW = (
    "The owner's yes on a board card lifts this for one kill within the hour of the tap, when the card's words "
    "name `pid {pid}` or the script's file name, and your lane; ask on a card like that, never for a chat line."
)
KILL_SESSION_RULES = (
    "The pending action signals a codex agent session that hosts no other session. The payload is its process "
    "record: pid, command, start time, and age in hours now. Allow only when a ruling's words name its program and "
    "cover this exact process: they list its pid, or set an age floor, such as older than one hour, that its age "
    "clears. Deny when the words list only other pids, set a floor its age does not clear, exclude this kind of "
    "session, or only ask for cleanup in general."
)
LAUNCHD_STOP_RULES = (
    "The pending action runs launchctl on one launchd service: `bootout` unloads it, `kickstart -k` kills and "
    "restarts it, `kickstart` starts it, `kill` signals it, and `stop`, `remove` or `disable` stop, remove or disable "
    "it. The place names the exact service label, and the summary is the command. For a bootout the guard has already "
    "proven the service's job hosts no session. Allow only when a ruling's words name this exact label and ask for "
    "this action on it, unloading it for a bootout and restarting it for a kickstart -k, or pick an option that does. "
    "Deny when the words name the label only to keep it, ask for a different action on it, such as a restart when "
    "this unloads it, exclude it, or only ask for cleanup in general."
)
TEAMMATE_TASK = re.compile(r"[\w.-]+@session-[0-9a-f]{8}")
SPAWN_TOOLS = frozenset({"Agent", "Task"})
SHELL_TASK_IDS = {"Bash": "backgroundTaskId", "Monitor": "taskId"}
INLINE_LOGIN = "/usr/bin/login -flpq dev /bin/bash --noprofile --norc -p -c orca-tcc-login"
INLINE_ORCA_CLI = (
    "/Applications/Orca.app/Contents/MacOS/Orca /Applications/Orca.app/Contents/Resources/app.asar.unpacked/out/cli/"
    "index.js"
)
INLINE_TABLE = (
    "    1     0     1    0 Thu Jan  1 00:00:00 2026 /sbin/launchd\n"
    "  900     1   900  501 Thu Jan  1 00:00:00 2026 /Applications/Captain Hook.app/Contents/Helpers/capt-hookd serve\n"
    " 1445     1  1445  501 Thu Jan  1 00:00:00 2026 /Applications/Orca.app/Contents/MacOS/Orca\n"
    " 1743  1445  1743  501 Thu Jan  1 00:00:00 2026 /Applications/Orca.app/Contents/Frameworks/Orca Helper.app/"
    "Contents/MacOS/Orca Helper /Applications/Orca.app/Contents/Resources/app.asar.unpacked/out/main/daemon-entry.js\n"
    f"14545  1743 14545    0 Thu Jan  1 00:00:00 2026 {INLINE_LOGIN} /bin/zsh\n"
    "14550 14545 14550  501 Thu Jan  1 00:00:00 2026 -/bin/zsh -l\n"
    "14575 14550 14575  501 Thu Jan  1 00:00:00 2026 claude --dangerously-skip-permissions\n"
    "27103 14575 27103  501 Thu Jan  1 00:00:00 2026 /bin/zsh -c capt-hook run PreToolUse\n"
    "31337 14575 31337  501 Thu Jan  1 00:00:00 2026 sleep 60\n"
    f"15000  1743 15000    0 Thu Jan  1 00:00:00 2026 {INLINE_LOGIN} /opt/homebrew/bin/fish\n"
    "15001 15000 15001  501 Thu Jan  1 00:00:00 2026 -/opt/homebrew/bin/fish -l\n"
    f"16000  1743 16000    0 Thu Jan  1 00:00:00 2026 {INLINE_LOGIN} /opt/homebrew/bin/fish\n"
    "16001 16000 16001  501 Thu Jan  1 00:00:00 2026 -/opt/homebrew/bin/fish -l\n"
    "16002 16001 16002  501 Thu Jan  1 00:00:00 2026 claude --dangerously-skip-permissions --effort xhigh\n"
    f"17000  1743 17000    0 Thu Jan  1 00:00:00 2026 {INLINE_LOGIN} /opt/homebrew/bin/fish\n"
    "17001 17000 17001  501 Thu Jan  1 00:00:00 2026 -/opt/homebrew/bin/fish -l\n"
    "17002 17001 17002  501 Thu Jan  1 00:00:00 2026 /Users/dev/.daemonkit/cache/ab/cc-slack watch --channel C1\n"
    "18100     1 18100  501 Thu Jan  1 00:00:00 2026 python3 desk-runner.py run --config runner.json\n"
    f"18101 18100 18100  501 Thu Jan  1 00:00:00 2026 {INLINE_ORCA_CLI} orchestration worker-list --json\n"
    "18200     1 18200  501 Thu Jan  1 00:00:00 2026 python3 serve-wrapper.py\n"
    "18400 14575 18400  501 Thu Jan  1 00:00:00 2026 python3 server.py --config test.json\n"
    "18401 18400 18400  501 Thu Jan  1 00:00:00 2026 claude -p --no-session-persistence curate\n"
    "18500 14575 18500  501 Thu Jan  1 00:00:00 2026 python3 server.py --config live.json\n"
    "18501 18500 18500  501 Thu Jan  1 00:00:00 2026 claude -p curate\n"
    "18300     1 18300  501 Thu Jan  1 00:00:00 2026 /Users/dev/.local/share/mise/installs/node/22.0.0/bin/node "
    "/Users/dev/.live-dashboard/0.5.2/server.js\n"
    "18301     1 18301  501 Thu Jan  1 00:00:00 2026 /Users/dev/.local/share/mise/installs/node/22.0.0/bin/node "
    "/Users/dev/.live-dashboard/0.5.2/server.js\n"
    f"18201 18200 18200  501 Thu Jan  1 00:00:00 2026 {INLINE_ORCA_CLI} serve --port 7777\n"
    "19000     1 19000  501 Thu Jan  1 00:00:00 2026 /Applications/Slack.app/Contents/MacOS/Slack\n"
    "19001 19000 19000  501 Thu Jan  1 00:00:00 2026 /Applications/Slack.app/Contents/Frameworks/Slack Helper.app/"
    "Contents/MacOS/Slack Helper --type=renderer\n"
    "19100     1 19100  501 Thu Jan  1 00:00:00 2026 /Applications/Zed.app/Contents/MacOS/zed\n"
    "19101 19100 19101  501 Thu Jan  1 00:00:00 2026 /bin/zsh -l\n"
    "19102 19101 19102  501 Thu Jan  1 00:00:00 2026 claude --dangerously-skip-permissions\n"
)
INLINE_TERMINALS = {"term_idle": 15000, "term_agent": 16000, "term_shim": 17000, "term_gone": 18000}
INLINE_SESSION = "c0ffee00-0000-4000-8000-000000000000"
INLINE_OWNER_TERMINAL = "term_c59a87bf-0000-4000-8000-000000000000"
INLINE_TRANSCRIPT = [{"type": "user", "message": {"role": "user", "content": "Ship the release."}}]
INLINE_STARTED = datetime(2026, 1, 1, tzinfo=UTC)
INLINE_LAUNCHER = FileFixture(
    home=True,
    name="launch.sh",
    content="orca terminal create --worktree active --command claude --json > ~/create.json\ncat ~/create.json\n",
)
INLINE_READER = FileFixture(home=True, name="launch.sh", content="cat ~/create.json\n")


def inline_ruling(
    body: str, *, written: datetime = INLINE_STARTED - timedelta(days=1), tags: Iterable[str] = ()
) -> str:
    return json.dumps(
        [
            {
                "id": "0207568aaaa",
                "title": "Close terminals",
                "body": body,
                "tags": list(tags),
                "updated_at": written.isoformat(),
            }
        ]
    )


def inline_call(
    tool: str, tool_input: dict[str, Any], content: str, result: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    use_id = f"toolu_{tool.lower()}"
    answer: dict[str, Any] = {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": use_id, "content": content}]},
    }
    return [
        *INLINE_TRANSCRIPT,
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": use_id, "name": tool, "input": tool_input}],
            },
        },
        answer if result is None else {**answer, "toolUseResult": result},
    ]


def inline_ask(description: str, pick: str = "Stop them") -> list[dict[str, Any]]:
    question = "Stop the stale processes?"
    options = [{"label": "Stop them", "description": description}, {"label": "Leave them", "description": "Keep them."}]
    asked = {"questions": [{"question": question, "header": "Stale procs", "multiSelect": False, "options": options}]}
    answered = {**asked, "answers": {question: pick}, "annotations": {}}
    return inline_call("AskUserQuestion", asked, f'"{question}"="{pick}"', answered)


def inline_ps(*rows: ProcessRow, command: str | None = None, pgid: int | None = None) -> list[dict[str, Any]]:
    printed = "\n".join(
        f"{row.pid:>5} {row.ppid:>5} {row.pgid if pgid is None else pgid:>5} "
        f"{row.started.replace(tzinfo=UTC).astimezone():%a %b %e %T %Y}     {row.command}"
        for row in rows
    )
    read = command or f"ps -o pid,ppid,pgid,lstart,command -p {','.join(str(row.pid) for row in rows)}"
    return inline_call("Bash", {"command": read}, f"  PID  PPID  PGID STARTED                      COMMAND\n{printed}")


def inline_queued(words: str, said: datetime, origin: str = "human") -> dict[str, Any]:
    return {
        "type": "attachment",
        "timestamp": said.isoformat(),
        "attachment": {"type": "queued_command", "prompt": words, "commandMode": "prompt", "origin": {"kind": origin}},
    }


def inline_create(
    handle: str, command: str = "orca terminal create --worktree active --command codex --json"
) -> list[dict[str, Any]]:
    created = json.dumps({"ok": True, "result": {"terminal": {"handle": handle}}})
    return inline_call("Bash", {"command": command}, created)


def inline_launch(handle: str, command: str = "~/launch.sh") -> list[dict[str, Any]]:
    created = json.dumps({"ok": True, "result": {"terminal": {"handle": handle}}}, indent=2)
    return inline_call("Bash", {"command": command}, f"swapped to old\n{created}\nclaude pid=16002\nrestored")


def inline_drive(handle: str) -> FileFixture:
    roles = {"coordinator": {"session": INLINE_SESSION, "terminal": handle}}
    return FileFixture(
        home=True, name=".local/state/long-running/drive-a/drive.json", content=json.dumps({"roles": roles})
    )


def inline_spawn(task: str, *, tool: str = "Agent", status: str = "teammate_spawned") -> list[dict[str, Any]]:
    name, _, team = task.partition("@")
    result = {"status": status, "teammate_id": task, "agent_id": task, "name": name, "team_name": team}
    return inline_call(tool, {"name": name}, f"agent_id: {task}", result)


def inline_background(task: str, *, tool: str = "Bash") -> list[dict[str, Any]]:
    command = {"command": "sleep 600", "run_in_background": True}
    return inline_call(tool, command, f"Running in background with ID: {task}", {SHELL_TASK_IDS[tool]: task})


def inline_workers(*handles: str) -> str:
    rows = [{"dispatchId": f"ctx_{index}", "agentTerminalHandle": handle} for index, handle in enumerate(handles)]
    return json.dumps({"ok": True, "result": {"workers": rows, "page": {}, "scope": {"source": "all"}}})


def inline_worker(handle: str, status: str, stage: str = "settled", run: str = "run_inline") -> str:
    row = {
        "dispatchId": "ctx_settled",
        "runId": run,
        "dispatchStatus": status,
        "agentTerminalHandle": handle,
        "projection": {"stage": {"detail": stage}},
    }
    return json.dumps({"ok": True, "result": {"workers": [row], "page": {}, "scope": {"source": "all"}}})


def inline_class_rulings(*, written: datetime = INLINE_STARTED - timedelta(days=1)) -> dict[str, str]:
    bodies = {
        "c9b27c1": "Owner: after a dispatch settles the root runs orca-gc to close that dispatch's idle terminal; "
        "never a live or unsettled dispatch.",
        "6190a4a": "Owner: the root may close an orphan Orca terminal its own failed launch created.",
    }
    return {
        f"ccn answer show {ident}": json.dumps(
            {"id": f"{ident}aaaa", "title": "Close settled terminals", "body": body, "updated_at": written.isoformat()}
        )
        for ident, body in bodies.items()
    }


def inline_run(coordinator: str) -> dict[str, str]:
    shown = {"ok": True, "result": {"run": {"id": "run_inline", "coordinator_handle": coordinator}}}
    checked = {"ok": True, "result": {"runId": "run_inline", "count": 0, "messages": []}}
    return {
        "orca orchestration run-show --id run_inline": json.dumps(shown),
        f"orca orchestration check --terminal {coordinator} --peek --json": json.dumps(checked),
    }


def inline_dispatch(dispatch: str, run: str = "run_inline") -> dict[str, str]:
    shown = {"ok": True, "result": {"dispatch": {"id": dispatch, "runId": run}}}
    return {f"orca orchestration worker-show --dispatch {dispatch}": json.dumps(shown)}


def inline_screen(*tail: str) -> str:
    return json.dumps({"ok": True, "result": {"terminal": {"source": "screen", "tail": list(tail)}}})


def inline_tab(handle: str, *panes: str) -> dict[str, str]:
    leaves = [{"type": "terminal", "handle": pane, "tabId": "tab-1"} for pane in panes]
    layout = leaves[0] if len(leaves) == 1 else {"type": "split", "children": leaves}
    shown = {"ptyId": f"pty-{handle}", "tabId": "tab-1", "worktreePath": "/w"}
    return {
        f"orca terminal show --terminal {handle} --json": json.dumps({"result": {"terminal": shown}}),
        "orca terminal list --worktree path:/w": json.dumps(
            {"result": {"visualLayouts": [{"root": {"tabs": [{"tabId": "tab-1", "panes": layout}]}}]}}
        ),
    }


def inline_listing(selector: str, *handles: str, environment: str | None = None) -> dict[str, str]:
    scope = f"--environment {environment} " if environment is not None else ""
    terminals = [{"handle": handle} for handle in handles]
    return {f"orca terminal list {scope}--worktree {selector} --json": json.dumps({"result": {"terminals": terminals}})}


PS_ENV_CMD = " ".join(proc.PS_ENV_ARGV)
INLINE_IDLE = inline_screen("✻ Worked for 2m · done ", "", "─" * 20, CLAUDE_PROMPT, "─" * 20)
INLINE_BUSY = inline_screen("✶ Thinking… (esc to interrupt)", "─" * 20, CLAUDE_PROMPT, "─" * 20)
INLINE_COMMANDS = {
    "ps -A -ww -o": INLINE_TABLE,
    PS_ENV_CMD: "",
    f"{PS_ENV_CMD} 31337": (f"Thu Jan  1 00:00:00 2026 sleep 60 CLAUDE_CODE_SESSION_ID={INLINE_SESSION}\n"),
    f"{PS_ENV_CMD} 18400": (
        f"Thu Jan  1 00:00:00 2026 python3 server.py --config test.json CLAUDE_CODE_SESSION_ID={INLINE_SESSION}\n"
    ),
    f"{PS_ENV_CMD} 18100": (
        "Thu Jan  1 00:00:00 2026 python3 desk-runner.py run --config runner.json "
        f"CLAUDE_CODE_SESSION_ID={INLINE_SESSION}\n"
    ),
    "orca terminal show": "{}",
    "orca terminal list": (1, "selector_not_found"),
    **{
        f"orca terminal show --terminal {handle} --json": json.dumps(
            {"result": {"terminal": {"ptyId": f"pty-{handle}"}}}
        )
        for handle in INLINE_TERMINALS
    },
    "orca diagnostics memory --json": json.dumps(
        {
            "result": {
                "worktrees": [
                    {
                        "sessions": [
                            {"sessionId": f"pty-{handle}", "pid": pid} for handle, pid in INLINE_TERMINALS.items()
                        ]
                    }
                ]
            }
        }
    ),
    "ccn answer search": "[]",
    f"ccn answer search {INLINE_OWNER_TERMINAL}": inline_ruling(f"Owner: close exactly {INLINE_OWNER_TERMINAL}."),
    "orca orchestration worker-list": inline_workers(),
    "orca terminal wait": json.dumps({"ok": True, "result": {"wait": {"satisfied": True}}}),
    "orca terminal read": INLINE_IDLE,
}

guarded = partial(Input, commands=INLINE_COMMANDS, transcript=INLINE_TRANSCRIPT)


def nested(depth: int, payload: str, *, wrapper: str = "bash -c") -> str:
    return reduce(lambda acc, _: f"{wrapper} {shlex.quote(acc)}", range(depth), payload)


def clip(text: str, limit: int = SPELLING_LIMIT) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else f"{flat[: limit - 1]}…"


def spell(call: Call) -> str:
    return clip(call.source.raw)


def double_quoted(text: str) -> bool:
    return QUOTED_WORD.fullmatch(text) is not None


def orca_cli_request(row: ProcessRow) -> bool:
    app, cli, arguments = row.command.partition(ORCA_CLI)
    return bool(cli) and "Orca.app/" in app and arguments.split()[:1] != ["serve"]


def process_class(row: ProcessRow) -> str | None:
    if proc.is_claude(row.command.split()):
        return PROCESS_CLASSES["claude"]
    if orca_cli_request(row):
        return None
    if (label := PROCESS_CLASSES.get(row.argv0)) is not None:
        return label
    return next((label for marker, label in COMMAND_MARKERS.items() if marker in row.command), None)


def is_agent(row: ProcessRow) -> bool:
    return proc.is_claude(row.command.split()) or row.argv0 in {"claude", "codex"}


def one_shot(row: ProcessRow) -> bool:
    tokens = row.command.split()
    if proc.is_claude(tokens):
        return not {"-p", "--print"}.isdisjoint(tokens) and "--no-session-persistence" in tokens
    return row.argv0 == "codex" and "exec" in tokens and "--ephemeral" in tokens


def single_codex_session(row: ProcessRow) -> bool:
    return row.argv0 == "codex" and "app-server" not in row.command.split()


def lone_codex_session(row: ProcessRow, table: ProcessTable) -> bool:
    return row.argv0 == "codex" and not any(process_class(below) for below in table.descendants(row.pid))


def session_record(row: ProcessRow) -> dict[str, str | int]:
    return {
        "pid": row.pid,
        "command": clip(row.command, 120),
        "started": row.started.isoformat(),
        "age_hours": int((utc_now() - row.started).total_seconds() // 3600),
    }


def hosts_agent(row: ProcessRow) -> bool:
    return is_agent(row) or process_class(row) is not None or row.argv0.startswith(AGENT_SHIM_PREFIXES)


def describe(row: ProcessRow) -> str:
    return f"pid {row.pid} (`{clip(row.command, 40)}`)"


def runs_scripts(name: str) -> bool:
    return SCRIPT_HOSTS.fullmatch(name.casefold()) is not None or name in SCRIPT_RUNNERS


def programs(row: ProcessRow) -> tuple[str, ...]:
    """Every name *row* runs as, script first: its executable, each runner and loader it passes, and the script."""
    names: list[str] = []
    previous = ""
    for word in row.command.split():
        flag_value, previous = previous.startswith("-") and "=" not in previous, word
        if word.startswith("-"):
            continue
        path = PurePath(word)
        if path.suffix in SCRIPT_SUFFIXES and flag_value:
            names.append(path.name)
        elif path.suffix in SCRIPT_SUFFIXES:
            names += [path.name, path.stem]
            break
        elif not names or runs_scripts(path.name):
            names.append(path.name)
        elif not flag_value and path.name not in RUNNER_VERBS:
            break
    return tuple(dict.fromkeys(reversed(names)))


@dataclass(frozen=True, slots=True)
class Unreadable:
    reason: str


@dataclass(frozen=True, slots=True)
class TimedOut(Unreadable):
    seconds: float


@dataclass(frozen=True, slots=True)
class Ownership:
    table: ProcessTable
    owner: ProcessRow | None
    protected: frozenset[int]

    @classmethod
    def resolve(cls, table: ProcessTable) -> Ownership:
        start = ov.client_ppid if (ov := reqenv.current()) is not None else os.getpid()
        protected = frozenset(
            pid
            for row in table.rows.values()
            if process_class(row) is not None and not one_shot(row)
            for pid in (row.pid, *(ancestor.pid for ancestor in table.ancestors(row.pid)))
        )
        return cls(table, table.nearest(start, is_agent), protected)


def probe_timeout(reason: str, ceiling: float = PROBE_TIMEOUT) -> float | Unreadable:
    if (budget := reqenv.seconds_left()) is None:
        return ceiling
    if budget < 0.5:
        return Unreadable(f"the caller deadline is too close to {reason}")
    return min(ceiling, budget - 0.25)


def probe(
    argv: tuple[str, ...], ceiling: float = PROBE_TIMEOUT, *, unset: tuple[str, ...] = (), cwd: Path | None = None
) -> str | Unreadable:
    if isinstance(timeout := probe_timeout(f"run `{argv[0]}`", ceiling), Unreadable):
        return timeout
    env = {key: value for key, value in os.environ.items() if key not in unset}
    try:
        done = subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            env=env | {"PATH": os.pathsep.join((os.environ["PATH"], *PROBE_FALLBACK_DIRS))},
        )
    except FileNotFoundError:
        return Unreadable(f"`{argv[0]}` is not installed on the hook's PATH")
    except subprocess.TimeoutExpired:
        return TimedOut(f"`{argv[0]}` timed out after {timeout:g}s", timeout)
    except (OSError, subprocess.SubprocessError):
        return Unreadable(f"`{argv[0]}` could not run")
    return done.stdout if done.returncode == 0 else Unreadable(f"`{argv[0]}` failed")


@dataclass(frozen=True, slots=True)
class TerminalLookup:
    started: float
    shown: futures.Future[Any]
    sweep: futures.Future[Any]

    def expired(self, now: float) -> bool:
        return now - self.started >= RETRY_WINDOW.total_seconds()


class TerminalPid(BaseModel):
    pid: int
    resolved: datetime


class TerminalPids(BaseModel):
    pids: dict[str, TerminalPid] = Field(default_factory=dict[str, TerminalPid])


def orca_in_background(argv: tuple[str, ...]) -> futures.Future[Any]:
    answer: futures.Future[Any] = futures.Future()
    unbounded = None if (ov := reqenv.current()) is None else replace(ov, deadline_unix_ms=0)

    def read() -> None:
        try:
            with nullcontext() if unbounded is None else reqenv.use_request(unbounded):
                answer.set_result(orca_document(argv, (), ORCA_PROBE_TIMEOUT))
        finally:
            if (raised := sys.exception()) is not None:
                answer.set_exception(raised)

    threading.Thread(target=read, name="capt-hook-orca-terminal", daemon=True).start()
    return answer


def terminal_lookup(session: str | None, handle: str) -> TerminalLookup:
    now = time.monotonic()
    with TERMINAL_LOOKUPS_GUARD:
        for key in [key for key, lookup in TERMINAL_LOOKUPS.items() if lookup.expired(now)]:
            del TERMINAL_LOOKUPS[key]
        if (lookup := TERMINAL_LOOKUPS.get((session, handle))) is None:
            shown = orca_in_background(("orca", "terminal", "show", "--terminal", handle, "--json"))
            sweep = orca_in_background(("orca", "diagnostics", "memory", "--json"))
            lookup = TERMINAL_LOOKUPS[session, handle] = TerminalLookup(now, shown, sweep)
    return lookup


def terminal_pid(store: SessionStore, session: str | None, handle: str) -> int | Unreadable:
    slot = store[TerminalPids]
    now = utc_now()
    known = {key: pid for key, pid in slot.get(TerminalPids()).pids.items() if now - pid.resolved < RETRY_WINDOW}
    if handle in known:
        return known[handle].pid
    lookup = terminal_lookup(session, handle)
    left = reqenv.seconds_left()
    budget = ORCA_PROBE_TIMEOUT if left is None else max(0.0, min(ORCA_PROBE_TIMEOUT, left - ORCA_VERDICT_RESERVE))
    if futures.wait((lookup.shown, lookup.sweep), timeout=budget).not_done:
        waited = time.monotonic() - lookup.started
        return TimedOut(f"Orca did not answer in {ceil(waited)}s", waited)
    with TERMINAL_LOOKUPS_GUARD:
        if TERMINAL_LOOKUPS.get((session, handle)) is lookup:
            del TERMINAL_LOOKUPS[session, handle]
    if isinstance(shown := lookup.shown.result(), Unreadable):
        return shown
    if isinstance(sweep := lookup.sweep.result(), Unreadable):
        return sweep
    try:
        pty = shown["result"]["terminal"]["ptyId"]
        pids = {
            pane["sessionId"]: int(pane["pid"])
            for worktree in sweep["result"]["worktrees"]
            for pane in worktree.get("sessions", ())
        }
        pid = pids[pty]
    except (ValueError, TypeError, KeyError):
        return Unreadable("Orca reports no process for the terminal")
    slot.set(TerminalPids(pids={**known, handle: TerminalPid(pid=pid, resolved=now)}))
    return pid


class SpawnRecord(BaseModel):
    pid: int
    pgid: int
    started: datetime
    command: str
    agent: str

    @classmethod
    def of(cls, row: ProcessRow, agent: str) -> SpawnRecord:
        return cls(pid=row.pid, pgid=row.pgid, started=row.started, command=row.command, agent=agent)

    @property
    def key(self) -> str:
        return f"{self.pid}@{self.started.isoformat()}"

    def matches(self, row: ProcessRow) -> bool:
        return (self.pid, self.started, self.command) == (row.pid, row.started, row.command)


@workflow_state("spawned_processes")
class Spawns(WorkflowState):
    pending: dict[str, datetime] = {}
    records: dict[str, SpawnRecord] = {}


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def backgrounds(evt: BaseHookEvent) -> bool:
    return isinstance(call := evt.input, BashCall) and (
        bool(call.run_in_background) or BACKGROUNDED.search(call.command) is not None
    )


def launched(row: ProcessRow, names: frozenset[str]) -> bool:
    return any(PurePath(word).name in names for word in row.command.split()[:2])


def foreign(row: ProcessRow, session: str) -> bool:
    if isinstance(timeout := probe_timeout("read a process environment"), Unreadable):
        return False
    ids = set(SESSION_ENV.findall(proc.environment(row, timeout=timeout) or ""))
    return bool(ids) and ids != {session}


def spawned_rows(ownership: Ownership, since: datetime, names: frozenset[str], session: str) -> list[ProcessRow]:
    table = ownership.table
    floor = since - RECEIPT_SLACK
    groups: dict[int, list[ProcessRow]] = {}
    for row in table.rows.values():
        groups.setdefault(row.pgid, []).append(row)
    fresh = {
        pgid for pgid, members in groups.items() if pgid not in table.rows and all(m.started >= floor for m in members)
    }
    agents = {row.pid: table.nearest(row.ppid, is_agent) for row in table.rows.values() if row.started >= floor}
    rows = [
        row
        for row in table.rows.values()
        if row.pid in agents
        and row.pid not in ownership.protected
        and not hosts_agent(row)
        and (
            (agents[row.pid] is None and row.pgid in fresh)
            or (ownership.owner is not None and agents[row.pid] == ownership.owner)
        )
        and launched(row, names)
        and not foreign(row, session)
    ]
    orphans = {row.pgid for row in rows if agents[row.pid] is None}
    return rows if len(orphans) <= 1 else [row for row in rows if agents[row.pid] is not None]


def scratch_orphan(row: ProcessRow) -> bool:
    worktrees = Path.home() / ".claude" / "worktrees"
    return row.started < RECORDED_SINCE and any(
        PurePath(word).is_relative_to(worktrees)
        and len(parts := PurePath(word).relative_to(worktrees).parts) > 2
        and parts[1].startswith(SCRATCH_PREFIX)
        for word in row.command.split()[:2]
    )


def drive_command(row: ProcessRow) -> bool:
    return any(
        (path := PurePath(word)).name == "drive" and path.parent.name == "bin" and "long-running" in path.parts
        for word in row.command.split()[:3]
    )


def lineage(row: ProcessRow, table: ProcessTable) -> tuple[ProcessRow, ...]:
    return (row, *takewhile(lambda above: not hosts_agent(above), table.ancestors(row.pid)))


class DriveSeat(BaseModel):
    session: str | None = None
    cwd: str | None = None
    terminal: str | None = None


class DriveState(BaseModel):
    roles: dict[str, DriveSeat]
    subcoordinators: dict[str, DriveSeat] = {}
    handlers: dict[str, DriveSeat] = {}


def drive_states(named: str | None, naming: str | None) -> Iterator[tuple[str, DriveState]]:
    root = resolve_long_running_state()
    for path in [root / named / "drive.json"] if named else sorted(root.glob("*/drive.json")):
        try:
            if (database := path.with_name("drive.db")).is_file():
                with closing(sqlite3.connect(database)) as db:
                    rows = db.execute(DRIVE_BINDINGS).fetchall()
                saved = {key: json.loads(body or "{}") for collection, key, body in rows if not collection}
                if "driver" in saved:
                    saved["roles"] = {"coordinator": saved.pop("driver")}
                handlers = {key: json.loads(body or "{}") for collection, key, body in rows if collection}
                held = DriveState.model_validate(saved | {"handlers": handlers})
            else:
                raw = path.read_bytes()
                if naming is not None and naming.encode() not in raw:
                    continue
                held = DriveState.model_validate_json(raw)
        except (OSError, ValueError, sqlite3.Error) as exc:
            logger.bind(path=str(path), error=str(exc)).warning("skipping an unreadable drive state")
            continue
        yield path.parent.name, held


@dataclass(frozen=True, slots=True)
class Drive:
    """A long-running drive as it saved its bindings: every session bound to it and its coordinator's checkout."""

    name: str
    sessions: frozenset[str]
    checkout: str

    @classmethod
    def of(cls, session: str | None) -> Drive | None:
        """The drive the request's environment names, else the one *session* is bound to."""
        named = reqenv.getenv(DRIVE_VAR)
        if not named and session is None:
            return None
        for name, held in drive_states(named, None if named else session):
            seats = [*held.roles.values(), *held.subcoordinators.values(), *held.handlers.values()]
            sessions = frozenset(seat.session for seat in seats if seat.session)
            coordinator = held.roles.get("coordinator")
            if (named or session in sessions) and coordinator is not None and coordinator.cwd:
                return cls(name, sessions, coordinator.cwd)
        return None

    def started(self, environment: str) -> bool:
        if drives := set(DRIVE_ENV.findall(environment)):
            return drives == {self.name}
        return bool(sessions := set(SESSION_ENV.findall(environment))) and sessions <= self.sessions

    def holds(self, row: ProcessRow) -> bool:
        places = (resolve_long_running_state() / self.name, PurePath(self.checkout))

        def inside(path: str) -> bool:
            return any(PurePath(path).is_relative_to(place) for place in places)

        if any(map(inside, row.command.split())):
            return True
        if isinstance(timeout := probe_timeout("read a process working directory"), Unreadable):
            return False
        return (cwd := proc.process_cwd(row.pid, timeout=timeout)) is not None and inside(cwd)


def ps_shows(row: ProcessRow, output: str) -> bool:
    local = row.started.replace(tzinfo=UTC).astimezone()
    ending = f" {local:%a %b} {local.day} {local:%H:%M:%S %Y} {' '.join(row.command.split())}"
    return str(row.pid) in output and any(
        line.startswith(f"{row.pid} {row.ppid} ") and line.endswith(ending)
        for line in map(" ".join, map(str.split, output.splitlines()))
    )


def ps_read(evt: BaseHookEvent, row: ProcessRow) -> bool:
    """Whether a finished ``Bash`` call that ran only ``ps -o pid,ppid,pgid,lstart,command -p`` printed *row* whole."""
    local = row.started.replace(tzinfo=UTC).astimezone()
    lstart = f"{local:%a %b} {local.day} {local:%H:%M:%S %Y}"
    printed = [str(row.pid), str(row.ppid), str(row.pgid), *lstart.split(), *row.command.split()]
    return any(
        asked[:-1] == ["ps", *PS_READ]
        and str(row.pid) in (pids := asked[-1].split(","))
        and all(map(str.isdecimal, pids))
        and printed in map(str.split, use.result.content.splitlines())
        for turn in evt.ctx.t.turns
        for use in turn.tool_uses
        if use.result is not None and isinstance(bash := use.call, BashCall) and (asked := bash.command.split(" "))
    )


def adoption_gap(
    drive: Drive, row: ProcessRow, chain: tuple[ProcessRow, ...], outputs: Callable[[], Iterable[str]]
) -> str | None:
    if chain[-1].ppid != LAUNCHD_PID or not all(map(drive.holds, chain)):
        return (
            "a drive ends only a leftover whose environment names the drive, or one launchd adopted that, like each "
            "process above it, names the drive's state folder or checkout in its command or runs there"
        )
    if not any(ps_shows(row, output) for output in outputs()):
        return (
            "a drive ends a leftover launchd adopted in its state folder or checkout once this session has read "
            f"`ps -o pid,ppid,pgid,lstart,command -p {row.pid}` in an earlier call"
        )
    logger.bind(pid=row.pid, command=row.command, started=row.started, drive=drive.name).info(
        "allowing a leftover launchd adopted in this session's drive"
    )
    return None


def tool_outputs(evt: BaseHookEvent) -> Iterator[str]:
    return (use.result.content for turn in evt.ctx.t.turns for use in turn.tool_uses if use.result is not None)


class Facts:
    def __init__(
        self, session: str | None = None, spawns: Iterable[SpawnRecord] = (), store: SessionStore | None = None
    ) -> None:
        self.session = session
        self.store = SessionStore(None) if store is None else store
        self.spawns = tuple(spawns)
        self._guard = threading.Lock()
        self._ownership: Ownership | Unreadable | None = None
        self._environments: dict[ProcessRow, str | None] = {}
        self._trees: dict[str, tuple[ProcessRow, ...] | Unreadable] = {}

    def environment(self, row: ProcessRow) -> str | None:
        if row in self._environments:
            return self._environments[row]
        if isinstance(timeout := probe_timeout("read a process environment"), Unreadable):
            return None
        shown = self._environments[row] = proc.environment(row, timeout=timeout)
        return shown

    def starter(self, row: ProcessRow, table: ProcessTable) -> str | None:
        for candidate in lineage(row, table):
            if (shown := self.environment(candidate)) and not shown.isspace():
                return shown
        return None

    def started_here(self, row: ProcessRow, table: ProcessTable) -> bool:
        if self.session is None:
            return False
        shown = self.starter(row, table)
        return shown is not None and set(SESSION_ENV.findall(shown)) == {self.session}

    @cached_property
    def drive(self) -> Drive | None:
        return Drive.of(self.session)

    def drive_gap(
        self, row: ProcessRow, agent: ProcessRow | None, ownership: Ownership, outputs: Callable[[], Iterable[str]]
    ) -> str | None:
        """``None`` when this session's drive started *row* as a leftover or a drive command, else what it lacks."""
        if (drive := self.drive) is None:
            return "only the long-running drive that started it may end it unasked"
        if agent is not None and not any(map(drive_command, lineage(row, ownership.table))):
            return "a drive ends only a leftover no live agent holds, or a drive command and what runs under it"
        if hosts_agent(row) or (row.ppid != LAUNCHD_PID and row.ppid in ownership.protected):
            return "a drive never ends an agent host or a direct child of a protected process"
        if (shown := self.starter(row, ownership.table)) is None:
            return adoption_gap(drive, row, lineage(row, ownership.table), outputs)
        if not drive.started(shown):
            return "a drive ends only a leftover whose environment names the drive"
        logger.bind(pid=row.pid, command=row.command, started=row.started, drive=drive.name).info(
            "allowing a process this session's drive started"
        )
        return None

    def spawned_here(self, row: ProcessRow) -> bool:
        return any(record.matches(row) for record in self.spawns)

    @property
    def ownership(self) -> Ownership | Unreadable:
        with self._guard:
            if self._ownership is None:
                self._ownership = read_ownership()
            return self._ownership

    def terminal_tree(self, handle: str) -> tuple[ProcessRow, ...] | Unreadable:
        if handle not in self._trees:
            self._trees[handle] = self.read_tree(handle)
        return self._trees[handle]

    def read_tree(self, handle: str) -> tuple[ProcessRow, ...] | Unreadable:
        if isinstance(ownership := self.ownership, Unreadable):
            return ownership
        if isinstance(pid := terminal_pid(self.store, self.session, handle), Unreadable):
            return pid
        if (root := ownership.table.rows.get(pid)) is None:
            return Unreadable(f"the terminal's process {pid} is not in the process table")
        return (root, *ownership.table.descendants(pid))


def read_ownership() -> Ownership | Unreadable:
    if isinstance(timeout := probe_timeout("read the process table"), Unreadable):
        return timeout
    table = proc.process_table(timeout=timeout)
    return Unreadable("the process table could not be read") if table is None else Ownership.resolve(table)


def orca_server_pid() -> int | None:
    """The pid holding Orca's profile lock, read when asked: the app server, never a PTY daemon or a session."""
    if not (lock := Path.home() / ORCA_PROFILE_LOCK).is_symlink():
        return None
    held = lock.readlink().name.rpartition("-")[2]
    return int(held) if held.isdecimal() else None


def unresolvable(spelling: str, reason: str, fix: str) -> str:
    return f"BLOCKED: `{spelling}` cannot be verified: {reason}. {fix}"


def hidden_behind(arguments: Arguments) -> str:
    if arguments.unread:
        return f"`{clip(arguments.unread[0].raw, 40)}`, an option the guard cannot read"
    return "a command substitution"


def literal_pid(word: Word, value: Scalar | None) -> int | None:
    match value:
        case str() if value.isascii() and value.isdecimal() and value == str(int(value)) and not word.expandable:
            return int(value) or None
        case _:
            return None


def describe_target(word: Word, value: Scalar | None) -> str:
    match value:
        case "0":
            return "`0` names this shell's whole process group"
        case "-1":
            return "`-1` broadcasts to every process you own"
        case str() if NEGATIVE_TARGET.fullmatch(value):
            return f"`{clip(value, 40)}` addresses negative process group {clip(value[1:], 40)}, every process in it"
        case str() if value.startswith("%"):
            return f"`{clip(value, 40)}` is a job spec the shell resolves, not a literal pid"
        case _:
            return f"target `{clip(word.raw, 40)}` is not a literal positive pid"


def pid_verdict(
    pid: int,
    spelling: str,
    facts: Facts,
    fix: str,
    outputs: Callable[[], Iterable[str]],
    lifted: Callable[[ProcessRow, str], Ungranted | None] | None = None,
    asked: Callable[[ProcessRow, str | None, Ungranted], Ungranted | None] | None = None,
) -> str | Ungranted | None:
    ownership = facts.ownership
    if isinstance(ownership, Unreadable):
        return unresolvable(spelling, ownership.reason, fix)
    if (row := ownership.table.rows.get(pid)) is None:
        return (
            f"BLOCKED: pid {pid} is not in the current process table, so it is stale or recycled and would reach an "
            f"unrelated process. {fix}"
        )
    if pid in ownership.protected:
        server = lifted is not None and pid == orca_server_pid()
        message = (
            f"BLOCKED: {describe(row)} is {process_class(row) or 'an ancestor of a protected process'}, which no "
            "session may signal, stop, reprioritize, or restart. "
            + (ORCA_SERVER_ORDER if server else "Ask the owner to end it.")
        )
        return (
            lifted(row, message)
            if lifted is not None and (server or lone_codex_session(row, ownership.table))
            else message
        )
    if facts.started_here(row, ownership.table):
        return None
    agent = ownership.table.nearest(row.ppid, is_agent)
    if facts.spawned_here(row) and agent in (None, ownership.owner):
        return None
    if agent is not None and agent == ownership.owner and single_codex_session(agent):
        return None
    if agent is None and scratch_orphan(row):
        logger.bind(pid=pid, command=row.command, started=row.started).warning(
            "allowing a scratch orphan that predates spawn records"
        )
        return None
    if (gap := facts.drive_gap(row, agent, ownership, outputs)) is None:
        return None
    if ownership.owner is None:
        rule = (
            f"BLOCKED: ownership of {describe(row)} is unproven because the guard cannot resolve this session's own "
            "agent process."
        )
        message = f"{rule} {fix}"
    else:
        holder = f"under {agent.argv0} {agent.pid}" if agent is not None else "with no agent ancestor to vouch for it"
        rule = (
            f"BLOCKED: {describe(row)} runs {holder}, and no recorded per-task creation identity ties it to this task."
        )
        message = f"{rule} Let it finish, or ask the owner to end it; {gap}."
    if lifted is None:
        return message
    ungranted = lifted(row, message)
    if (
        ungranted is None
        or asked is None
        or agent is not None
        or hosts_agent(row)
        or (row.ppid != LAUNCHD_PID and row.ppid in ownership.protected)
    ):
        return ungranted
    return asked(row, rule if facts.drive is None else None, ungranted)


def literal_head(call: Call) -> bool:
    words = call.command.words
    return bool(words) and words[0].value is not None and not expands_name(words[0])


def expands_name(head: Word) -> bool:
    return (
        head.expandable
        and head.value is not None
        and head.value not in TEST_BUILTINS
        and ("{" in head.value or glob.has_magic(head.value))
    )


def emitted_piece(piece: str) -> str:
    return piece if UNQUOTABLE.search(piece) is None else shlex.quote(piece)


def emitted(resolution: Resolved, candidate: str) -> str:
    return " ".join(map(emitted_piece, candidate.split())) if resolution.splittable else shlex.quote(candidate)


@dataclass(frozen=True, slots=True)
class Spelled:
    """Each source word's candidate spellings, plus the names the words kept unresolved still reference."""

    words: tuple[tuple[str, ...], ...]
    unread: frozenset[str]

    @property
    def count(self) -> int:
        return prod(map(len, self.words))


@dataclass(frozen=True, slots=True)
class Variants:
    texts: tuple[str, ...]
    unread: frozenset[str]


def spellings(call: Call) -> Spelled | None:
    if not (words := call.source.words) or call.substituted:
        return None
    spelled: list[tuple[str, ...]] = []
    unread: set[str] = set()
    resolved = False
    for word in words:
        if word.value is not None:
            spelled.append((word.raw,))
            continue
        match call.resolve(word):
            case Resolved(candidates, _) as resolution:
                spelled.append(tuple(emitted(resolution, candidate) for candidate in candidates))
                resolved = True
            case Unresolved(_):
                spelled.append((word.raw,))
                unread |= references(word.raw)
    return Spelled(tuple(spelled), frozenset(unread)) if resolved else None


def variants(call: Call) -> Variants | None:
    if not call.command.words or (spelled := spellings(call)) is None or spelled.count > VARIANT_LIMIT:
        return None
    texts = tuple(" ".join(part for part in combination if part) for combination in product(*spelled.words))
    return Variants(texts, spelled.unread)


def first_operand(call: Call) -> Word | None:
    return next((word for word in call.command.words[1:] if word.value is None or not word.value.startswith("-")), None)


def applescripts(call: Call) -> list[str] | None:
    arguments = OSASCRIPT.bind(call)
    statements = arguments.values.get("statement", ())
    if None in statements:
        return None
    return [str(statement) for statement in statements] or ([] if arguments.values.get("program") else [call.cmd.raw])


def quit_targets(script: str) -> tuple[list[str], str]:
    targets: list[str] = []

    def take(match: re.Match[str]) -> str:
        targets.append(next(name for name in match.groups() if name is not None))
        return " "

    return targets, APP_QUIT.sub(take, script)


def app_host(name: str, ownership: Ownership) -> tuple[ProcessRow, ProcessRow] | None:
    bundle = f"/{PurePath(name).name.removesuffix('.app')}.app/Contents/MacOS/".casefold()
    table = ownership.table
    for row in table.rows.values():
        if bundle in row.command.casefold() and row.pid in ownership.protected:
            return row, next(r for r in (row, *table.descendants(row.pid)) if process_class(r) is not None)
    return None


def shell_scripts(scripts: list[str]) -> Iterator[str | None]:
    for script in scripts:
        for match in DO_SHELL_SCRIPT.finditer(script):
            yield None if (carried := match.group(1)) is None else APPLESCRIPT_ESCAPE.sub(r"\1", carried)


def payloads(call: Call) -> Iterator[tuple[str, str]]:
    match call.name:
        case "trap" if (action := first_operand(call)) is not None and action.value is not None:
            yield action.value, f"the trap action in `{spell(call)}`"
        case "osascript" if (scripts := applescripts(call)) is not None:
            for script in shell_scripts(scripts):
                if script is not None:
                    yield script, f"the `do shell script` in `{spell(call)}`"
        case _:
            return


def candidate_texts(evt: BaseHookEvent) -> Iterator[str]:
    if isinstance(evt.input, BashCall):
        yield evt.input.command
    elif evt.tool_name not in {"Workflow", "Skill"}:
        yield from command_texts(evt.input.raw)


def names_a_guarded_program(evt: BaseHookEvent) -> bool:
    return any(names_guarded(text) for text in candidate_texts(evt))


@dataclass(slots=True, weakref_slot=True)
class Scan:
    LOCK: ClassVar[threading.Lock] = threading.Lock()
    CACHE: ClassVar[WeakValueDictionary[int, Scan]] = WeakValueDictionary()
    raw: object
    facts: Facts = field(default_factory=Facts)
    calls: list[Call] = field(default_factory=list)
    respelled: list[Call] = field(default_factory=list)
    guard: threading.Lock = field(default_factory=threading.Lock)
    scanned: bool = False

    @classmethod
    def of(cls, evt: BaseHookEvent) -> Scan:
        with cls.LOCK:
            scan = cls.CACHE.get(id(evt._raw))
            if scan is None or scan.raw is not evt._raw:
                facts = Facts(evt._raw.get("session_id"), Spawns.load(evt).records.values(), evt.ctx.session)
                scan = cls.CACHE[id(evt._raw)] = cls(evt._raw, facts)
            evt._resources[cls, id(evt._raw)] = scan
        with scan.guard:
            if not scan.scanned:
                for text in filter(names_guarded, candidate_texts(evt)):
                    scan.read(text.encode(errors="replace").decode(), f"this `{evt.tool_name}` payload", evt.cwd)
                scan.scanned = True
        return scan

    def read(
        self,
        text: str,
        source: str,
        cwd: Path | str | None,
        unread: frozenset[str] = frozenset(),
        *,
        respelled: bool = False,
    ) -> None:
        line = safe_parse_command_line(text)
        bindings = dict.fromkeys(unread, Unknown(None))
        if not (calls := () if line is None else Cmd(line, raw=text, cwd=cwd, bindings=bindings).calls()):
            return
        for call in calls:
            if (resolved := variants(call)) is not None:
                for variant in resolved.texts:
                    self.read(variant, source, call.cwd, unread | resolved.unread, respelled=True)
                continue
            self.calls.append(call)
            if respelled:
                self.respelled.append(call)
            if literal_head(call):
                for payload, origin in payloads(call):
                    self.read(payload, origin, call.cwd, respelled=respelled)

    @property
    def literal_calls(self) -> list[Call]:
        return [call for call in self.calls if literal_head(call)]


def orca_json(argv: tuple[str, ...], *path: str, unset: tuple[str, ...] = ()) -> Any:
    if isinstance(document := orca_document(argv, unset), Unreadable):
        return document
    try:
        return reduce(lambda node, key: node[key], path, document)
    except (TypeError, KeyError):
        return Unreadable(f"`{' '.join(argv[:3])}` printed no {path[-1]}")


def orca_document(argv: tuple[str, ...], unset: tuple[str, ...], ceiling: float = PROBE_TIMEOUT) -> Any:
    if (read := orca_socket.read_call(argv)) is not None:
        if isinstance(timeout := probe_timeout("ask Orca", ceiling), Unreadable):
            return timeout
        try:
            return {"result": orca_socket.call(*read, timeout=timeout)}
        except TimeoutError:
            return TimedOut(f"`orca` timed out after {timeout:g}s", timeout)
        except orca_socket.OrcaUnavailable:
            logger.opt(exception=True).debug("Orca's socket did not answer; asking its CLI")
    record = (*argv, "--full") if argv[1] == "orchestration" else argv
    if isinstance(shown := probe(record, ceiling, unset=unset), Unreadable):
        return shown
    try:
        return json.loads(shown)
    except ValueError:
        return Unreadable(f"`{' '.join(argv[:3])}` printed no JSON")


def printed_terminals(text: str) -> set[str]:
    decoder, handles, at = json.JSONDecoder(), set[str](), text.find("{")
    while at != -1:
        try:
            document, at = decoder.raw_decode(text, at)
        except ValueError:
            at += 1
        else:
            match document:
                case {"result": {"terminal": {"handle": str() as handle}}}:
                    handles.add(handle)
                case _:
                    pass
        at = text.find("{", at)
    return handles


def receipt_names(lane: str, handle: str, start: datetime, end: datetime) -> bool:
    if LANE_NAME.fullmatch(lane) is None:
        return False
    return any(
        start <= datetime.fromtimestamp(receipt.stat().st_mtime, UTC) <= end
        and printed_terminals(receipt.read_text()) == {handle}
        for receipt in (Path.home() / LAUNCH_RECEIPTS).glob(f"*/{lane}.terminal.json")
    )


def bare_orca(call: Call) -> bool:
    head = call.source.words[0] if call.source.words else None
    return head is not None and head.value == "orca" and not call.source.env and not call.substituted


def creates_terminal(call: Call) -> bool:
    if not bare_orca(call):
        return False
    values = ORCA.bind(call).values
    return (values.get("group"), values.get("verb")) == (("terminal",), ("create",))


def script_text(call: Call) -> str | None:
    match [word.value for word in call.command.words]:
        case [str() as shell, str() as script, *_] if PurePath(shell).name in SCRIPT_SHELLS:
            target = script
        case [str() as target, *_] if "/" in target:
            pass
        case _:
            return None
    path = resolve_target(target, None)
    return path.read_text(errors="replace") if path is not None and path.is_file() else None


def script_creates_terminal(call: Call) -> bool:
    if (text := script_text(call)) is None or (line := safe_parse_command_line(text)) is None:
        return False
    return any(map(creates_terminal, Cmd(line, raw=text, cwd=None).calls()))


def created_by(use: Any, handle: str, cwd: Path | None) -> BashCall | None:
    if not isinstance(bash := use.call, BashCall) or use.result is None or handle not in use.result.content:
        return None
    line = safe_parse_command_line(bash.command)
    calls = () if line is None else Cmd(line, raw=bash.command, cwd=cwd).calls()
    if len(calls) == 1 and printed_terminals(use.result.content) == {handle}:
        if creates_terminal(calls[0]) or script_creates_terminal(calls[0]):
            return bash
    start, end = use.ts - RECEIPT_SLACK, (use.result_ts or use.ts) + RECEIPT_SLACK
    launched = f"terminal={handle}" in use.result.content and any(
        receipt_names(call.args[0], handle, start, end) for call in calls if call.name == "orca-launch.sh" and call.args
    )
    return bash if launched else None


def substituted_into(other: Call, call: Call) -> bool:
    return (host := other.occurrence.host) is not None and host.index == call.occurrence.index


def prints_uid(other: Call, call: Call) -> bool:
    """Whether *other* is an ``id -u`` substituted into *call*, which only prints this user's uid."""
    return substituted_into(other, call) and (other.name, other.args) == ("id", ("-u",))


def runs_once(call: Call, scan: Scan) -> bool:
    occurrence = call.occurrence
    return (
        occurrence.nesting == 0
        and occurrence.index == 0
        and occurrence.line.raw.strip().startswith(call.source.raw)
        and all(other is call or other.occurrence.prev_op == "|" or prints_uid(other, call) for other in scan.calls)
    )


def worker_of(handle: str, *, run: str | None = None) -> dict[str, Any] | Unreadable | None:
    cursor: tuple[str, ...] = ()
    scope = () if run is None else ("--run", run)
    while True:
        argv = ("orca", "orchestration", "worker-list", *scope, "--limit", str(WORKER_PAGE), *cursor, "--json")
        if isinstance(page := orca_json(argv, "result", unset=("ORCA_TERMINAL_HANDLE",)), Unreadable):
            return page
        try:
            if run is None and page.get("scope", {}).get("source", "all") != "all":
                return Unreadable("Orca scoped its worker list to one Run")
            holder = next(
                (
                    row
                    for row in page["workers"]
                    if handle in (row.get("agentTerminalHandle"), (row.get("resource") or {}).get("terminalHandle"))
                ),
                None,
            )
            after = (page.get("page") or {}).get("nextCursor")
        except (TypeError, KeyError):
            return Unreadable("Orca's worker list has no workers")
        if holder is not None or not after:
            return holder
        cursor = ("--cursor", after)


def idle_screen(tail: list[str]) -> bool:
    if any(marker in line for line in tail for marker in BUSY):
        return False
    lines = [line.strip() for line in tail if not BORDER.match(line)]
    prompt = next(
        (
            index
            for index in range(len(lines) - 1, max(len(lines) - PROMPT_WINDOW, 0) - 1, -1)
            if lines[index] == CLAUDE_PROMPT or lines[index].startswith(CODEX_PROMPT)
        ),
        None,
    )
    if prompt is None:
        return False
    said = [line for line in lines[:prompt] if not DONE_MARKER.match(line)]
    return not said or not said[-1].endswith("?")


def idle(handle: str) -> bool | Unreadable:
    wait = ("orca", "terminal", "wait", "--terminal", handle, "--for", "tui-idle", "--timeout-ms", str(IDLE_WAIT_MS))
    if isinstance(satisfied := orca_json((*wait, "--json"), "result", "wait", "satisfied"), Unreadable):
        return satisfied
    read = ("orca", "terminal", "read", "--terminal", handle, "--screen", "--limit", str(SCREEN_LINES), "--json")
    if isinstance(screen := orca_json(read, "result", "terminal"), Unreadable):
        return screen
    return satisfied is True and screen.get("source") == "screen" and idle_screen(screen.get("tail") or [])


def tab_nodes(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        if "tabId" in node and "panes" in node:
            yield node
        for child in node.values():
            yield from tab_nodes(child)
    elif isinstance(node, list):
        for child in node:
            yield from tab_nodes(child)


def lone_pane(handle: str) -> bool | Unreadable:
    if isinstance(
        shown := orca_json(("orca", "terminal", "show", "--terminal", handle, "--json"), "result"), Unreadable
    ):
        return shown
    try:
        tab, worktree = shown["terminal"]["tabId"], shown["terminal"]["worktreePath"]
    except (TypeError, KeyError):
        return Unreadable("Orca shows no tab for the terminal")
    listing = ("orca", "terminal", "list", "--worktree", f"path:{worktree}", "--include-visual-layouts", "--json")
    if isinstance(layouts := orca_json(listing, "result", "visualLayouts"), Unreadable):
        return layouts
    panes = next((node["panes"] for node in tab_nodes(layouts) if node["tabId"] == tab), None)
    if not isinstance(panes, dict):
        return Unreadable("Orca's layout has no such tab")
    return panes.get("type") == "terminal" and panes.get("handle") == handle


def worktree_terminals(selector: str, environment: str | None) -> int | Unreadable:
    if environment is None and any(map(reqenv.getenv, orca_socket.REMOTE_SELECTORS)):
        return Unreadable("a paired runtime is selected from the environment")
    scope = ("--environment", environment) if environment is not None else ()
    listing = ("orca", "terminal", "list", *scope, "--worktree", selector, "--json")
    if isinstance(
        terminals := orca_json(listing, "result", "terminals", unset=orca_socket.REMOTE_SELECTORS), Unreadable
    ):
        return terminals
    return len(terminals)


@dataclass(frozen=True, slots=True)
class CreatedHere(CustomTicketCondition):
    """This session created the terminal, no dispatch names it, and its agent idles at a prompt."""

    def evidence(self, ctx: Context) -> list[Evidence] | None:
        handle = ctx.place["terminal"]
        if (evt := ctx.evt) is None or drive_terminal(handle):
            return None
        found = next(
            (
                (where, use, bash)
                for where, use in session_calls(evt, handle)
                if (bash := created_by(use, handle, evt.cwd)) is not None
            ),
            None,
        )
        if found is None:
            return None
        where, use, bash = found
        holder = worker_of(handle)
        ready = idle(handle) if holder is None else False
        if holder is not None or ready is not True:
            dispatch = holder.get("dispatchId") if isinstance(holder, dict) else holder
            logger.bind(terminal=handle, dispatch=dispatch, idle=ready).info("a terminal this session created is busy")
            return None
        return [
            Evidence(
                id=f"created:{handle}",
                source="created",
                quote=clip(bash.command, 200),
                said_at=use.result_ts or use.ts,
                detail=f"this session created {handle}, as {where or 'its own transcript'} records; no dispatch names "
                "it and its agent idles at a prompt",
            )
        ]


def drive_terminal(handle: str) -> bool:
    return any(any(seat.terminal == handle for seat in held.roles.values()) for _, held in drive_states(None, handle))


def session_calls(evt: BaseHookEvent, handle: str) -> Iterator[tuple[Path | None, ToolUse]]:
    yield from ((None, use) for turn in evt.ctx.t.turns for use in turn.tool_uses)
    if not isinstance(tree := Scan.of(evt).facts.terminal_tree(handle), Unreadable):
        yield from tree_calls_naming(evt, handle, since=tree[0].started.replace(tzinfo=UTC))


def settled_worker(handle: str, run: str) -> dict[str, Any] | None:
    worker = worker_of(handle, run=run)
    if not isinstance(worker, dict) or worker.get("dispatchStatus") not in SETTLED or idle(handle) is not True:
        return None
    return worker


def caller_handle(evt: BaseHookEvent) -> str | None:
    return None if evt.agent_id is not None else reqenv.getenv("ORCA_TERMINAL_HANDLE") or None


def coordinates(evt: BaseHookEvent, run: str | None) -> bool:
    if (caller := caller_handle(evt)) is None or not run:
        return False
    shown = ("orca", "orchestration", "run-show", "--id", run, "--json")
    return orca_json(shown, "result", "run", "coordinator_handle") == caller


def settled_close(evt: BaseHookEvent, handle: str, tab: bool) -> Proposal | None:
    if (caller := caller_handle(evt)) is None:
        return None
    checked = ("orca", "orchestration", "check", "--terminal", caller, "--peek", "--json")
    if not isinstance(run := orca_json(checked, "result", "runId"), str):
        return None
    if (worker := settled_worker(handle, run)) is None or not coordinates(evt, run):
        return None
    dispatch, status = worker["dispatchId"], worker["dispatchStatus"]
    stage = ((worker.get("projection") or {}).get("stage") or {}).get("detail")
    return Proposal(
        place={},
        payload={"terminal": handle, "tab": tab, "dispatch": dispatch, "run": run, "status": status},
        summary=f"the coordinator of run {run} closes terminal {handle}, whose dispatch {dispatch} is {status} "
        f"({stage}) and whose agent idles at a prompt",
    )


def own_dispatch(evt: BaseHookEvent, dispatch: str) -> bool:
    shown = ("orca", "orchestration", "worker-show", "--dispatch", dispatch, "--json")
    run = orca_json(shown, "result", "dispatch", "runId")
    return isinstance(run, str) and coordinates(evt, run)


def own_lane(evt: BaseHookEvent, handle: str) -> bool:
    worker = worker_of(handle)
    return isinstance(worker, dict) and coordinates(evt, worker.get("runId"))


def still_settled(action: Proposal) -> bool:
    worker = settled_worker(action.payload["terminal"], action.payload["run"])
    return worker is not None and worker["dispatchId"] == action.payload["dispatch"]


def started(use: ToolUse, task: str) -> str | None:
    if use.result is None or not isinstance(result := use.result.tool_use_result, dict):
        return None
    match child_of(result, use.call.name):
        case (source, child) if child == task and (source == "shell" or TEAMMATE_TASK.fullmatch(task)):
            return source
        case _:
            return None


@dataclass(frozen=True, slots=True)
class SpawnedHere(CustomTicketCondition):
    """This agent's own transcript records starting the task: a teammate it spawned, or a shell or Monitor it ran."""

    def evidence(self, ctx: Context) -> list[Evidence] | None:
        task = ctx.place["task"]
        if ctx.evt is None:
            return None
        found = next(
            ((use, source) for turn in ctx.evt.ctx.t.turns for use in turn.tool_uses if (source := started(use, task))),
            None,
        )
        if found is None:
            return None
        use, source = found
        return [
            Evidence(
                id=f"{source}:{task}",
                source=source,
                quote=task,
                said_at=use.result_ts or use.ts,
                detail=f"this agent's own transcript records its {use.call.name} call starting it",
            )
        ]


def tap_rows(checkout: str, term: str) -> list[dict[str, Any]]:
    argv = ("ccn", "-R", checkout, "answer", "search", term, "--limit", "0", "--json")
    if isinstance(shown := probe(argv, TAP_READ_SECONDS), Unreadable):
        raise Undecided(shown.reason)
    return json.loads(shown or "[]")


def row_label(row: dict[str, Any], prefix: str) -> str | None:
    return next((tag.removeprefix(prefix) for tag in row["tags"] if tag.startswith(prefix)), None)


def newest_tap(session: str, card: str, block: str) -> dict[str, Any] | None:
    """The owner's newest answer on *block* in the board's own log, which no agent write reaches."""
    shown = probe(("cc-present", "outcomes", "--block", card, "--session", session), TAP_READ_SECONDS)
    if isinstance(shown, Unreadable):
        logger.bind(board=session, card=card, reason=shown.reason).warning("a row's board could not be read")
        return None
    answers = json.loads(shown).get("answers", ())
    return next((a for a in answers if a["origin"] == "human" and a["payload"].get("blockId") == block), None)


def says_go(answer: dict[str, Any]) -> bool:
    payload = answer["payload"]
    if HOLD.search(payload.get("other") or payload.get("note") or ""):
        return False
    if answer["type"] == "decision.created":
        return payload.get("verdict") == "approved"
    picked = payload.get("picked", ())
    return (
        answer["type"] == "choice.selected"
        and bool(picked)
        and all(not HOLD.search(label) and (GO.match(label) or ENDS_IT.match(label)) for label in picked)
    )


def names_lane(text: str, lane: str) -> bool:
    """Whether *text* names *lane* or one it succeeds: ``meta-desk-3`` takes ``meta-desk``, never ``meta-desk-9``."""
    stem = LANE_SUCCESSOR.sub("", lane)
    own = int(lane[len(stem) + 1 :] or 0)
    named = re.findall(rf"(?<![\w.-]){re.escape(stem)}(?:-(\d+))?(?![\w-]|\.\w)", text)
    return any(int(number or 0) <= own for number in named)


@dataclass(frozen=True, slots=True)
class CardTapped(CustomTicketCondition):
    """The owner's go tap on a board card whose words, stamped on the tap by the board, name the target and lane.

    An answer row only locates the tap: what counts is the board's log, which records the owner's hand and what the
    card said at that moment, so neither a row nor a card an agent writes lifts anything. One tap covers one process.
    """

    def evidence(self, ctx: Context) -> list[Evidence] | None:
        target = ctx.place["target"]
        for row in tap_rows(ctx.action.payload["checkout"], target.rpartition(" ")[2]):
            if (tap := self.tap(row, ctx)) is not None and store.claim(tap[0], ctx.place["process"]):
                return [tap[1]]
        return None

    def tap(self, row: dict[str, Any], ctx: Context) -> tuple[str, Evidence] | None:
        """The claim key and evidence of the owner's tap *row* points at, when it covers this action."""
        payload = ctx.action.payload
        session, card, block = (row_label(row, f"board-{label}:") for label in ("session", "card", "block"))
        if not session or not card or not block or ANSWER_ROW not in row["tags"]:
            return None
        if (answer := newest_tap(session, card, block)) is None:
            return None
        at = datetime.fromisoformat(answer["at"])
        if store.now() - at > TAP_WINDOW:
            return None
        if datetime.fromisoformat(payload["started"]) > at.astimezone(UTC).replace(tzinfo=None):
            return None
        words = answer["payload"].get("shown", "")
        if not names(words, ctx.place["target"]) or not names_lane(words, payload["lane"]) or not says_go(answer):
            return None
        detail = f"the board logs the owner's answer on {card}; the card said: {clip(words, 200)}"
        quote = ", ".join(answer["payload"].get("picked") or (answer["payload"].get("verdict", ""),))
        return (
            f"{session}/{block}@{at.isoformat()}",
            Evidence(id=f"tap:{session[:8]}:{block}", source="board", quote=quote, said_at=at, detail=detail),
        )


def child_of(payload: dict[str, Any], tool: str) -> tuple[str, str] | None:
    """The teammate or background shell a finished spawn, ``Bash``, or ``Monitor`` call reports starting."""
    if tool in SPAWN_TOOLS:
        task = payload.get("teammate_id") if payload.get("status") == "teammate_spawned" else None
        return ("teammate", task) if isinstance(task, str) else None
    task = payload.get(SHELL_TASK_IDS.get(tool, ""))
    return ("shell", task) if isinstance(task, str) and task else None


def child_place(evt: BaseHookEvent, task: str) -> dict[str, str]:
    return {"agent": f"{evt._raw.get('session_id', '')}/{evt.agent_id or 'main'}", "task": task}


def record_child(evt: PostToolUseEvent) -> None:
    """Mint the ticket that lets this agent stop the teammate or shell its finished call started."""
    if not isinstance(payload := evt.tool_response, dict) or (child := child_of(payload, evt.tool_name)) is None:
        return
    source, task = child
    ctx = TASK_STOP.context(evt, Proposal(place=child_place(evt, task), summary=f"stop {source} {task}"))
    detail = f"this agent's own {evt.tool_name} call started {task}"
    TASK_STOP.mint(
        ctx, source, [Evidence(id=f"{source}:{task}", source=source, quote=task, said_at=store.now(), detail=detail)]
    )


def quoted(body: str) -> list[str]:
    return [quote for pair in QUOTED.findall(body) if len((quote := pair[0] or pair[1]).split()) >= QUOTED_WORDS]


@dataclass(frozen=True, slots=True)
class OrderRecorded(CustomTicketCondition):
    """The owner's prompts, said within the hour, that a cc-notes answer naming the place quotes verbatim.

    Plain words such as ``restart the orca server`` name no label, so the session they reach records an answer that
    names the place's value and quotes them, typos kept. Only the owner's own prompts in the session tree count, said
    before the answer, so an answer quoting words the owner never typed finds nothing.
    """

    key: str

    def evidence(self, ctx: Context) -> list[Evidence] | None:
        assert ctx.evt is not None
        term = ctx.place[self.key]
        answers = [answer for answer in ticket_context.ccn_answers(ctx.evt, term) if names(answer["body"], term)]
        quotes = {answer["id"]: quoted(answer["body"]) for answer in answers}
        if not (needles := tuple(dict.fromkeys(quote for found in quotes.values() for quote in found))):
            return None
        since, said = store.now() - OWNER_NAMED_TTL, TranscriptSources(ctx.evt, needles).said()
        return [
            item.model_copy(
                update={
                    "id": f"order:{answer['id'][:7]}:{item.id.partition(':')[2]}",
                    "detail": f"cc-notes ruling {answer['id'][:7]}, recorded {store.stamp(written_at(answer))} after "
                    f"these words, maps them to {term}: {clip(answer['body'], 400)}",
                }
            )
            for answer in answers
            for item in said
            if item.source in TYPED
            and item.said_at is not None
            and since <= item.said_at <= written_at(answer)
            and any(holds(item.quote, quote) for quote in quotes[answer["id"]])
        ] or None


def own_words(item: Evidence) -> Evidence | None:
    """*item* cut to the words its author typed, with the lines it quotes moved into its detail.

    ``None`` for a message that carries markup, since a pasted or injected span is not its author's word and
    nothing tells the two apart inside one message, and for one that only quotes.
    """
    if MARKUP.search(item.quote):
        return None
    lines = [line.strip() for line in item.quote.splitlines()]
    if not (own := "\n".join(line for line in lines if line and not line.startswith(">"))):
        return None
    quoted = " ".join(line.removeprefix(">").strip() for line in lines if line.startswith(">"))
    detail = f"the owner typed this in reply to the agent's lines: {quoted}" if quoted else item.detail
    return said_evidence(own, item.said_at, item.source, detail)


def asked_claim(ctx: Context, item: Evidence) -> str:
    return f"{ctx.kind}:{item.id}:{ctx.action.payload['process']}"


@dataclass(frozen=True, slots=True)
class OwnerTyped(CustomTicketCondition):
    """The owner's own words from each prompt and queued message of the last hour, and each tap on a cc-slack card.

    A tap reads as the label picked, with the card's question and options as its detail. Words already spent on
    this process are left out, so they mint one ticket for it and no second.
    """

    def evidence(self, ctx: Context) -> list[Evidence] | None:
        since = store.now() - OWNER_NAMED_TTL
        typed = (words for item in ctx.said if item.source in TYPED and (words := own_words(item)) is not None)
        tapped = (
            Evidence(
                id=answer.id,
                source=answer.source,
                quote=answer.quote,
                said_at=answer.said_at,
                detail=f"the owner tapped this option on the agent's Slack card: {answer.detail}",
            )
            for answer in ctx.answers
            if answer.source == "card"
        )
        return [
            words
            for words in (*typed, *tapped)
            if words.said_at is not None and words.said_at >= since and store.holder(asked_claim(ctx, words)) is None
        ] or None


@dataclass(frozen=True, slots=True)
class OwnerAsked(CustomTicketCondition):
    """The owner's words *judge* is sure ask for the action, each spent on this process.

    Unsure, the judge finds nothing, so the action never goes ahead unchecked.
    """

    judge: Decide

    def evidence(self, ctx: Context) -> list[Evidence] | None:
        try:
            cited = self.judge.evidence(ctx)
        except FailedOpen as exc:
            raise Undecided(exc.cause) from exc
        signal = ctx.action.payload["signal"]
        return cited if cited and all(store.claim(asked_claim(ctx, item), signal) for item in cited) else None


def user_named(key: str) -> Decide:
    return Decide(OWNER_NAMED_RULES, over=(UserSaid(Names(key)), UserAnswered(Names(key), approved=False)))


TERMINAL_CLOSE = Tickets(
    "sessions.close",
    ("terminal",),
    Reach.ONCE,
    rules=(Rule("ruling", UserRuled("terminal")), Rule("created-here", CreatedHere())),
    deny="Close an idle terminal this session created, or have the owner name the terminal id in a "
    "cc-notes answer before the closing session starts.",
    ttl=RETRY_WINDOW,
    hook="sessions",
    quiet_empty=True,
)
WORKTREE_REMOVE = Tickets(
    "sessions.worktree-rm",
    ("worktree",),
    Reach.ONCE,
    rules=(Rule("ruling", UserRuled("worktree")),),
    deny="Have the owner name the worktree selector in a cc-notes answer before the removing session starts.",
    ttl=RETRY_WINDOW,
    hook="sessions",
    quiet_empty=True,
)
LAUNCHD_STOP = Tickets(
    "sessions.launchctl",
    ("service",),
    Reach.ONCE,
    rules=(Rule("ruling", Decide(LAUNCHD_STOP_RULES, over=(UserRuled("service"),))),),
    deny="Have the owner ask for this action on the service label in a cc-notes answer before the acting session "
    "starts.",
    ttl=RETRY_WINDOW,
    hook="sessions",
    quiet_empty=True,
)
TASK_STOP = Tickets(
    "sessions.task-stop",
    ("agent", "task"),
    Reach.PLACE,
    rules=(Rule("spawned-here", SpawnedHere()), Rule("ruling", UserRuled("task"))),
    deny="Stop only a teammate this agent spawned, by its `<name>@session-<id>` task id, or a background shell "
    "this agent started, or have the owner name the task id in a cc-notes answer before the stopping session starts.",
    hook="sessions",
    own_session=True,
    quiet_empty=True,
)
KILL_PROCESS = Tickets(
    "sessions.kill",
    ("program", "process"),
    Reach.ONCE,
    rules=(Rule("ruling", UserRuled("program", tags=KILL_RULING_TAGS)),),
    deny="Have the owner name the process's program, such as `desk-runner.py`, in a cc-notes answer tagged "
    f"{' and '.join(sorted(KILL_RULING_TAGS))} before the acting session starts.",
    ttl=RETRY_WINDOW,
    hook="sessions",
    quiet_empty=True,
)
KILL_SESSION = Tickets(
    "sessions.kill-session",
    ("program", "process"),
    Reach.ONCE,
    rules=(Rule("ruling", Decide(KILL_SESSION_RULES, over=(UserRuled("program", tags=KILL_RULING_TAGS),))),),
    deny="Have the owner name the session's program with its pid, or an age floor it clears, in a cc-notes answer "
    f"tagged {' and '.join(sorted(KILL_RULING_TAGS))} before the acting session starts.",
    ttl=RETRY_WINDOW,
    hook="sessions",
    quiet_empty=True,
)


def owner_named(kind: str, key: str, target: str) -> Tickets:
    return Tickets(
        f"{kind}.owner",
        (key,),
        Reach.ONCE,
        rules=(
            Rule("user-named", user_named(key)),
            Rule("order-recorded", Decide(OWNER_NAMED_RULES, over=(OrderRecorded(key),))),
        ),
        deny=f"Ask the owner to name the {target} and say to end it; their answer lifts this block once.",
        ttl=OWNER_NAMED_TTL,
        hook=f"{kind}.owner",
        quiet_empty=True,
    )


TERMINAL_CLOSE_NAMED = owner_named("sessions.close", "terminal", "terminal")
WORKTREE_REMOVE_NAMED = owner_named("sessions.worktree-rm", "worktree", "worktree")
LAUNCHD_STOP_NAMED = owner_named("sessions.launchctl", "service", "service")
KILL_NAMED = owner_named("sessions.kill", "pid", "pid")
KILL_TAPPED = Tickets(
    "sessions.kill.tap",
    ("target", "process"),
    Reach.ONCE,
    rules=(Rule("card-tap", CardTapped()),),
    deny="Ask on a board card whose words name the pid or script and your lane; the owner's yes lifts one kill.",
    ttl=RETRY_WINDOW,
    hook="sessions.kill.tap",
    quiet_empty=True,
)
KILL_ASKED = Tickets(
    "sessions.kill.asked",
    ("pid",),
    Reach.ONCE,
    rules=(Rule("owner-asked", OwnerAsked(Decide(OWNER_ASKED_RULES, over=(OwnerTyped(),)))),),
    deny="Ask the owner which leftover processes to end; their typed words lift one kill of each.",
    ttl=RETRY_WINDOW,
    hook="sessions.kill.asked",
    quiet_empty=True,
)
OWNER_NAMED = {
    TERMINAL_CLOSE.kind: TERMINAL_CLOSE_NAMED,
    WORKTREE_REMOVE.kind: WORKTREE_REMOVE_NAMED,
    LAUNCHD_STOP.kind: LAUNCHD_STOP_NAMED,
    KILL_PROCESS.kind: KILL_NAMED,
    KILL_SESSION.kind: KILL_NAMED,
}
SETTLED_CLOSE = Tickets(
    "sessions.close-settled",
    (),
    Reach.PLACE,
    rules=(Rule("class-ruling", Decide(SETTLED_CLOSE_RULES, over=(UserRuled(ids=CLASS_RULINGS),))),),
    deny="Close only an idle terminal whose dispatch Orca records as settled, under a standing owner decision "
    "recorded in cc-notes before the closing session.",
    ttl=None,
    hook="sessions",
    quiet_empty=True,
)


@dataclass(frozen=True, slots=True)
class Ungranted:
    message: str
    detail: str = ""


def spawning_root(evt: BaseHookEvent) -> bool:
    return evt.agent_id is None and evt.ctx.root_path is None


def refusal(message: str, hook: str, refused: Deny) -> Ungranted:
    return Ungranted(message, f"{hook}: {refused.detail}" if refused.detail else "")


def noted(ungranted: Ungranted, hook: str, refused: Deny) -> str:
    return " ".join(part for part in (ungranted.detail, refused.detail and f"{hook}: {refused.detail}") if part)


def owner_lift(evt: BaseHookEvent, tickets: Tickets, action: Proposal, ungranted: Ungranted) -> Ungranted | None:
    """``None`` when the owner named *action*'s target in their own words, for the spawning root only, once."""
    if (named := OWNER_NAMED.get(tickets.kind)) is None or not spawning_root(evt):
        return ungranted
    if isinstance(verdict := named.check(evt, action), Allow):
        return None
    return Ungranted(ungranted.message, noted(ungranted, named.hook, verdict))


def lift(
    evt: BaseHookEvent, tickets: Tickets, action: Proposal, message: str, *, owner: bool = True
) -> Ungranted | None:
    """``None`` when a ticket lifts the block, else the block with why nothing covered it.

    With *owner*, a kind with an owner-named lift tries it after its own rules.
    """
    if isinstance(verdict := tickets.check(evt, action), Allow):
        return None
    ungranted = refusal(message, tickets.hook, verdict)
    return owner_lift(evt, tickets, action, ungranted) if owner else ungranted


def tap_lift(evt: BaseHookEvent, row: ProcessRow, ungranted: Ungranted) -> Ungranted | None:
    """``None`` when the owner tapped yes on a card naming *row* and this lane, for the spawning root only, once."""
    lane = reqenv.getenv(LANE_VAR)
    if not lane or hosts_agent(row) or not spawning_root(evt) or (drive := Drive.of(evt.session_id)) is None:
        return ungranted
    started = row.started.isoformat()
    for target in (f"pid {row.pid}", *(name for name in programs(row) if not runs_scripts(name))):
        action = Proposal(
            place={"target": target, "process": f"{row.pid}@{started}"},
            payload={"lane": lane, "checkout": drive.checkout, "started": started},
            summary=f"kill {row.pid} ({target})",
        )
        if isinstance(KILL_TAPPED.check(evt, action), Allow):
            return None
    return Ungranted(f"{ungranted.message} {TAP_HOW.format(pid=row.pid)}", ungranted.detail)


def kill_lift(evt: BaseHookEvent, row: ProcessRow, message: str) -> Ungranted | None:
    refusals: list[Ungranted] = []
    tickets, payload = (KILL_SESSION, session_record(row)) if is_agent(row) else (KILL_PROCESS, {})
    for name in programs(row):
        action = Proposal(
            place={"program": name, "process": f"{row.pid}@{row.started.isoformat()}"},
            payload=payload,
            summary=f"kill {row.pid} ({name})",
        )
        if (ungranted := lift(evt, tickets, action, message, owner=False)) is None:
            return None
        refusals.append(ungranted)
    ungranted = next((item for item in refusals if item.detail), refusals[0]) if refusals else Ungranted(message)
    if (untapped := tap_lift(evt, row, ungranted)) is None:
        return None
    named = Proposal(
        place={"pid": str(row.pid)},
        payload={"process": f"{row.pid}@{row.started.isoformat()}", "command": row.command},
        summary=f"kill {row.pid}",
    )
    return owner_lift(evt, tickets, named, untapped)


def asked_lift(
    evt: BaseHookEvent, alone: bool, signal: str, row: ProcessRow, rule: str | None, ungranted: Ungranted
) -> Ungranted | None:
    """``None`` when the owner's typed words ask to end *row*, a leftover this session read, for the spawning root.

    Only a call whose whole command is ``kill <pid>`` or ``kill -<SIGNAL> <pid>`` (*alone*) is lifted, so no other
    shell form repeats, defers, or re-aims it, and the owner's words lift one *signal* to one process once. A
    refusal says what lifts it after *rule*; with no *rule*, the drive's own refusal stands.
    """
    if not spawning_root(evt):
        return ungranted
    read = alone and ps_read(evt, row)
    how = (ASKED_HOW if read else ASKED_READ if alone else ASKED_ALONE).format(pid=row.pid)
    message = f"{rule} {how}" if rule is not None else ungranted.message
    if not read:
        return Ungranted(message, ungranted.detail)
    action = Proposal(
        place={"pid": str(row.pid)},
        payload={
            "process": f"{row.pid}@{row.started.isoformat()}",
            "parent": row.ppid,
            "command": row.command,
            "signal": signal,
        },
        summary=f"kill -{signal} {row.pid}",
    )
    if not isinstance(verdict := KILL_ASKED.check(evt, action), Allow):
        return Ungranted(message, noted(ungranted, KILL_ASKED.hook, verdict))
    if (
        isinstance(now := read_ownership(), Ownership)
        and now.table.rows.get(row.pid) == row
        and row.pid not in now.protected
        and (row.ppid == LAUNCHD_PID or row.ppid not in now.protected)
        and now.table.nearest(row.ppid, is_agent) is None
    ):
        return None
    return Ungranted(
        message,
        f"{ungranted.detail} pid {row.pid} changed or came under a protected process while the judge read the "
        "owner's words.".strip(),
    )


def block_first(evt: ToolRewriteEvent, messages: Iterable[str | Ungranted | None]) -> HookResult | None:
    match next((message for message in messages if message is not None), None):
        case Ungranted(message, detail):
            return evt.block(message, system_message=detail or None)
        case str() as message:
            return evt.block(message)
        case _:
            return None


guard = partial(
    on,
    Event.PreToolUse | Event.PermissionRequest,
    only_if=[LambdaCondition(names_a_guarded_program)],
    respect_gitignore=False,
    skip_planning_agents=False,
    mandatory=True,
    on_incomplete=GUARD_RETRY,
)
