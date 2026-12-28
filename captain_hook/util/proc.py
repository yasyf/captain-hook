from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cache
from pathlib import Path, PurePath
from typing import TYPE_CHECKING

from captain_hook.snapshots.client import EvidenceIncomplete
from captain_hook.util import reqenv

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

MAX_WALK = 20
PROBE_TIMEOUT = 5
ANCHOR_CACHE_SIZE = 64
PLUGIN_DIR_CACHE_SIZE = 256
PROC_ROOT = Path("/proc")
PS_ROW_COLUMNS = "pid=,ppid=,pgid=,uid=,lstart=,command="
PS_TABLE_ARGV = ("ps", "-A", "-ww", "-o", PS_ROW_COLUMNS)
PS_ENV_ARGV = ("ps", "e" if sys.platform == "linux" else "-E", "-ww", "-o", "lstart=,command=", "-p")
PS_TABLE_ENV = {"LC_ALL": "C", "TZ": "UTC"}
LSTART = r"(\w{3} \w{3}\s+\d{1,2} \d\d:\d\d:\d\d \d{4})"
PS_TABLE_ROW = re.compile(rf"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(-?\d+)\s+{LSTART}\s+(.*)$")
PS_ENVIRONMENT_ROW = re.compile(rf"^\s*{LSTART}\s+(.*)$")
PS_ROW_ARGV = ("ps", "-ww", "-o", PS_ROW_COLUMNS, "-p")
LSOF_CWD_ARGV = ("lsof", "-a", "-d", "cwd", "-Fn", "-p")
PROC_PIDTBSDINFO = 3
SZOMB = 5
CTL_KERN = 1
KERN_PROCARGS2 = 49
PROCARGS_BUFFER = 1 << 20
PROCESS_CLASSES = {
    "claude": "an agent session",
    "codex": "an agent session",
    "pi": "an agent session",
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


class BsdInfo(ctypes.Structure):
    _fields_ = (
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    )


@dataclass(frozen=True, slots=True)
class ProcessRow:
    pid: int
    ppid: int
    pgid: int
    uid: int
    started: datetime
    command: str
    argv: tuple[str, ...] | None = field(default=None, compare=False)

    @property
    def tokens(self) -> tuple[str, ...]:
        return self.argv if self.argv is not None else tuple(self.command.split())

    @property
    def argv0(self) -> str:
        return PurePath(tokens[0]).name if (tokens := self.tokens) else ""


@dataclass(frozen=True, slots=True)
class ProcessTable:
    rows: Mapping[int, ProcessRow]

    def ancestors(self, pid: int) -> tuple[ProcessRow, ...]:
        chain: list[ProcessRow] = []
        seen = {pid}
        current = self.rows.get(pid)
        while current is not None:
            if (parent := self.rows.get(current.ppid)) is None or parent.pid in seen:
                break
            seen.add(parent.pid)
            chain.append(parent)
            current = parent
        return tuple(chain)

    def nearest(self, pid: int, predicate: Callable[[ProcessRow], bool]) -> ProcessRow | None:
        if (row := self.rows.get(pid)) is None:
            return None
        return next((candidate for candidate in (row, *self.ancestors(pid)) if predicate(candidate)), None)

    def descendants(self, pid: int) -> tuple[ProcessRow, ...]:
        children: dict[int, list[ProcessRow]] = {}
        for row in self.rows.values():
            children.setdefault(row.ppid, []).append(row)
        found: list[ProcessRow] = []
        seen = {pid}
        pending = [pid]
        while pending:
            for child in children.get(pending.pop(), ()):
                if child.pid not in seen:
                    seen.add(child.pid)
                    found.append(child)
                    pending.append(child.pid)
        return tuple(found)


@dataclass(frozen=True, slots=True)
class Unreadable:
    reason: str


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
            if process_class(row) is not None
            for pid in (row.pid, *(ancestor.pid for ancestor in table.ancestors(row.pid)))
        )
        return cls(table, table.nearest(start, is_agent), protected)


class BoundedCache[K, V]:
    def __init__(self, capacity: int) -> None:
        self._entries: OrderedDict[K, V] = OrderedDict()
        self._lock = threading.Lock()
        self._capacity = capacity

    def get(self, key: K) -> V | None:
        with self._lock:
            if (value := self._entries.get(key)) is not None:
                self._entries.move_to_end(key)
            return value

    def put(self, key: K, value: V) -> None:
        with self._lock:
            self._entries[key] = value
            self._entries.move_to_end(key)
            while len(self._entries) > self._capacity:
                self._entries.popitem(last=False)

    def discard(self, key: K) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


ANCHORS: BoundedCache[int, tuple[ProcessRow, ...]] = BoundedCache(ANCHOR_CACHE_SIZE)
AGENT_ANCHORS: BoundedCache[int, tuple[ProcessRow, ...]] = BoundedCache(ANCHOR_CACHE_SIZE)
SESSION_PLUGIN_DIRS: BoundedCache[str, tuple[Path, ...]] = BoundedCache(PLUGIN_DIR_CACHE_SIZE)
PI_REMOTE_PREFIXES = ("npm:", "git:", "http://", "https://", "ssh://", "git@")


def ps_rows(argv: tuple[str, ...], *, timeout: float) -> dict[int, ProcessRow] | None:
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            env=os.environ | PS_TABLE_ENV,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    rows: dict[int, ProcessRow] = {}
    for line in filter(str.strip, done.stdout.splitlines()):
        if (match := PS_TABLE_ROW.match(line)) is None:
            return None
        pid, ppid, pgid, uid, started, command = match.groups()
        rows[int(pid)] = ProcessRow(
            int(pid),
            int(ppid),
            int(pgid),
            int(uid),
            started_at(started),
            command,
        )
    return rows


def process_table(*, timeout: float = 2.0) -> ProcessTable | None:
    return None if (rows := ps_rows(PS_TABLE_ARGV, timeout=timeout)) is None else ProcessTable(rows)


def parse_proc_cmdline(raw: bytes) -> tuple[str, ...] | None:
    if not raw.rstrip(b"\0"):
        return None
    return tuple(os.fsdecode(arg) for arg in raw.removesuffix(b"\0").split(b"\0"))


def linux_argv(pid: int) -> tuple[str, ...] | None:
    try:
        raw = (PROC_ROOT / str(pid) / "cmdline").read_bytes()
    except OSError:
        return None
    return parse_proc_cmdline(raw)


def process_rows(pids: Sequence[int]) -> dict[int, ProcessRow] | None:
    if sys.platform == "darwin":
        return kernel_rows(pids)
    if (rows := ps_process_rows(pids)) is None:
        return None
    if sys.platform == "linux":
        return {pid: replace(row, argv=linux_argv(pid)) for pid, row in rows.items()}
    return rows


def ps_process_rows(pids: Sequence[int]) -> dict[int, ProcessRow] | None:
    return ps_rows(
        ("ps", "-ww", "-o", PS_ROW_COLUMNS, "-p", ",".join(map(str, pids))),
        timeout=reqenv.clamp_timeout(PROBE_TIMEOUT),
    )


def kernel_rows(pids: Sequence[int]) -> dict[int, ProcessRow]:
    return {pid: row for pid in pids if (row := kernel_row(pid)) is not None}


@cache
def libsystem() -> ctypes.CDLL:
    return ctypes.CDLL(None, use_errno=True)


def kernel_row(pid: int) -> ProcessRow | None:
    info = BsdInfo()
    read = libsystem().proc_pidinfo(pid, PROC_PIDTBSDINFO, ctypes.c_uint64(0), ctypes.byref(info), ctypes.sizeof(info))
    if read != ctypes.sizeof(info) or info.pbi_status == SZOMB:
        return None
    raw = raw_kernel_argv(pid)
    return ProcessRow(
        pid,
        info.pbi_ppid,
        info.pbi_pgid,
        info.pbi_uid,
        datetime.fromtimestamp(info.pbi_start_tvsec, UTC).replace(tzinfo=None),
        " ".join(arg.decode("latin-1").translate(PS_VIS) for arg in raw)
        if raw
        else f"({info.pbi_comm.decode(errors='replace')})",
        argv=tuple(os.fsdecode(arg) for arg in raw) if raw else None,
    )


def ps_vis(byte: int) -> str:
    """*byte* as macOS ps prints it in a command: strvis(3) with VIS_TAB | VIS_NL | VIS_NOSLASH under LC_ALL=C.

    Tab, newline and 0xa0 become backslash octal; any other control byte is ^X and a high byte is M-x or M^X.
    """
    if byte in (0x09, 0x0A, 0xA0):
        return f"\\{byte:03o}"
    low = byte & 0x7F
    return ("M" if byte & 0x80 else "") + (f"^{chr(low ^ 0x40)}" if low < 0x20 or low == 0x7F else f"-{chr(low)}")


PS_VIS = {byte: ps_vis(byte) for byte in (*range(0x20), *range(0x7F, 0x100))}


def parse_procargs2(raw: bytes) -> list[bytes] | None:
    if len(raw) < 4:
        return None
    argc = int.from_bytes(raw[:4], sys.byteorder)
    if argc <= 0:
        return None
    _, sep, tail = raw[4:].partition(b"\0")
    if not sep or not (trimmed := tail.lstrip(b"\0")):
        return None
    parts = trimmed.split(b"\0", argc)
    return parts[:argc] if len(parts) > argc else None


def raw_kernel_argv(pid: int) -> list[bytes] | None:
    mib = (ctypes.c_int * 3)(CTL_KERN, KERN_PROCARGS2, pid)
    size = ctypes.c_size_t(PROCARGS_BUFFER)
    buffer = ctypes.create_string_buffer(size.value)
    if libsystem().sysctl(mib, 3, buffer, ctypes.byref(size), None, ctypes.c_size_t(0)) or size.value < 4:
        return None
    return parse_procargs2(buffer.raw[: size.value])


def kernel_argv(pid: int) -> list[str] | None:
    return [arg.decode("latin-1").translate(PS_VIS) for arg in args] if (args := raw_kernel_argv(pid)) else None


def started_at(lstart: str) -> datetime:
    return datetime.strptime(" ".join(lstart.split()), "%a %b %d %H:%M:%S %Y")


def environment(row: ProcessRow, *, timeout: float = 2.0) -> str | None:
    """The environment ``ps`` prints after *row*'s command, or ``None`` once *row*'s pid runs another process.

    The start time and command must both match *row*, so a pid recycled since the table was read never lends
    *row* another process's environment.
    """
    try:
        done = subprocess.run(
            (*PS_ENV_ARGV, str(row.pid)),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            env=os.environ | PS_TABLE_ENV,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 or (match := PS_ENVIRONMENT_ROW.match(done.stdout.rstrip("\n"))) is None:
        return None
    started, shown = match.groups()
    if started_at(started) != row.started or not shown.startswith(row.command):
        return None
    return shown.removeprefix(row.command)


def run_ps(argv: tuple[str, ...], *, timeout: float) -> str | None:
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            env=os.environ | PS_TABLE_ENV,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def parse_row(line: str) -> ProcessRow | None:
    if (match := PS_TABLE_ROW.match(line)) is None:
        return None
    pid, ppid, pgid, uid, started, command = match.groups()
    return ProcessRow(
        int(pid),
        int(ppid),
        int(pgid),
        int(uid),
        started_at(started),
        command,
    )


def usage_row(pid: int, *, timeout: float = 2.0) -> ProcessRow | None:
    if (out := run_ps((*PS_ROW_ARGV, str(pid)), timeout=timeout)) is None:
        return None
    match list(filter(str.strip, out.splitlines())):
        case [line]:
            return parse_row(line)
        case _:
            return None


def process_cwd(pid: int, *, timeout: float = 2.0) -> str | None:
    if sys.platform == "linux":
        try:
            return os.readlink(PROC_ROOT / str(pid) / "cwd")
        except OSError:
            return None
    try:
        done = subprocess.run(
            (*LSOF_CWD_ARGV, str(pid)),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=reqenv.clamp_timeout(timeout),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return next((line[1:] for line in done.stdout.splitlines() if line.startswith("n")), None)


def children(table: ProcessTable, pid: int) -> tuple[ProcessRow, ...]:
    return tuple(entry for entry in table.rows.values() if entry.ppid == pid and entry.pid != pid)


def process_class(row: ProcessRow) -> str | None:
    if is_claude(row.tokens):
        return PROCESS_CLASSES["claude"]
    if is_pi(row.tokens):
        return PROCESS_CLASSES["pi"]
    if (label := PROCESS_CLASSES.get(row.argv0)) is not None:
        return label
    return next((label for marker, label in COMMAND_MARKERS.items() if marker in row.command), None)


def is_agent(row: ProcessRow) -> bool:
    return is_claude(row.tokens) or is_pi(row.tokens) or row.argv0 in {"claude", "codex", "pi"}


def process_start_time(pid: int) -> str | None:
    """The kernel start-time of ``pid`` (``ps -o lstart``), stable across reads for one process.

    Recorded in the daemon meta at startup and re-derived by the ops surface so a recycled pid — a
    crashed daemon's pid reassigned to an unrelated live process — is detected as stale, never
    signalled. Returns ``None`` when the pid is gone or ``ps`` is unavailable.
    """
    try:
        out = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return out.strip() or None


def probe(pids: Sequence[int]) -> dict[int, ProcessRow] | None:
    reqenv.checkpoint()
    rows = None if reqenv.deadline_within(0) else process_rows(pids)
    if rows is None and reqenv.deadline_within(0):
        raise EvidenceIncomplete("deadline", "process ancestry walk reached the caller deadline")
    return rows


def next_hop(pid: int) -> ProcessRow | None:
    return None if (rows := probe((pid,))) is None else rows.get(pid)


def is_claude_cli_js(token: str) -> bool:
    return (path := PurePath(token)).name == "cli.js" and any("claude" in part for part in path.parts[:-1])


def is_claude(tokens: Sequence[str]) -> bool:
    match tokens:
        case [_, *args] if "--bg-pty-host" in args:
            return False
        case [exe, *_] if PurePath(exe).parent.parts[-2:] == ("claude", "versions"):
            return True
        case [exe, *args] if PurePath(exe).name == "claude":
            return args[:1] != ["bg-pty-host"]
        case [exe, *args] if PurePath(exe).name in {"node", "bun", "deno"}:
            return any(is_claude_cli_js(arg) for arg in args)
        case _:
            return False


def is_pi_entry(token: str) -> bool:
    path = PurePath(token)
    if path.name == "pi" and ("/" in token or "\\" in token):
        return True
    return path.name in {"cli.js", "rpc-entry.js"} and any("pi-coding-agent" in part for part in path.parts[:-1])


def is_pi(tokens: Sequence[str]) -> bool:
    match tokens:
        case [exe, *_] if PurePath(exe).name == "pi":
            return True
        case [exe, *args] if PurePath(exe).name in {"node", "bun", "deno"}:
            for arg in args:
                if arg == "--":
                    break
                if is_pi_entry(arg):
                    return True
            return False
        case _:
            return False


def walk_chain_matching(start_pid: int, predicate: Callable[[ProcessRow], bool]) -> tuple[ProcessRow, ...] | None:
    if (row := next_hop(start_pid)) is None:
        return None
    chain = [row]
    while not predicate(row):
        if row.ppid <= 1 or len(chain) == MAX_WALK or (row := next_hop(row.ppid)) is None:
            return None
        chain.append(row)
    return tuple(chain)


def walk_chain(start_pid: int) -> tuple[ProcessRow, ...] | None:
    return walk_chain_matching(start_pid, lambda row: is_claude(row.tokens))


def walk_agent_chain(start_pid: int) -> tuple[ProcessRow, ...] | None:
    return walk_chain_matching(start_pid, lambda row: is_claude(row.tokens) or is_pi(row.tokens))


def chain_is_live(chain: tuple[ProcessRow, ...]) -> bool:
    rows = probe([row.pid for row in chain])
    return rows is not None and all(
        (cur := rows.get(row.pid)) is not None and cur == row and cur.argv == row.argv for row in chain
    )


def anchored_claude_ancestor(client_ppid: int) -> ProcessRow | None:
    if (chain := ANCHORS.get(client_ppid)) is not None:
        if chain_is_live(chain):
            return chain[-1]
        ANCHORS.discard(client_ppid)
    if (chain := walk_chain(client_ppid)) is not None:
        ANCHORS.put(client_ppid, chain)
        return chain[-1]
    return None


def anchored_agent_ancestor(start_pid: int) -> ProcessRow | None:
    if (chain := AGENT_ANCHORS.get(start_pid)) is not None:
        if chain_is_live(chain):
            return chain[-1]
        AGENT_ANCHORS.discard(start_pid)
    if (chain := walk_agent_chain(start_pid)) is not None:
        AGENT_ANCHORS.put(start_pid, chain)
        return chain[-1]
    return None


@cache
def _cold_claude_ancestor() -> ProcessRow | None:
    return chain[-1] if (chain := walk_chain(os.getpid())) is not None else None


@cache
def cold_agent_ancestor() -> ProcessRow | None:
    return chain[-1] if (chain := walk_agent_chain(os.getpid())) is not None else None


def claude_ancestor() -> ProcessRow | None:
    if (ov := reqenv.current()) is None:
        return _cold_claude_ancestor()
    with ov.memo.lock:
        if ov.memo.claude_ancestor is None:
            found = anchored_claude_ancestor(ov.client_ppid)
            ov.memo.claude_ancestor = (found,) if found is not None else ()
        return ov.memo.claude_ancestor[0] if ov.memo.claude_ancestor else None


def agent_ancestor() -> ProcessRow | None:
    if (ov := reqenv.current()) is None:
        return cold_agent_ancestor()
    with ov.memo.lock:
        if ov.memo.agent_ancestor is None:
            found = anchored_agent_ancestor(ov.client_ppid)
            ov.memo.agent_ancestor = (found,) if found is not None else ()
            if ov.memo.claude_ancestor is None:
                if found is None:
                    ov.memo.claude_ancestor = ()
                elif is_claude(found.tokens):
                    ov.memo.claude_ancestor = (found,)
        return ov.memo.agent_ancestor[0] if ov.memo.agent_ancestor else None


def claude_argv() -> tuple[str, ...]:
    """The argument vector of the nearest ``claude`` ancestor, ``()`` when none is found.

    Cold, the walk starts at this process and is process-cached. Under a bound request (the
    resident daemon) it resolves once per request from the client's parent and every event copy
    and registration of that request shares the result; across requests the walk is reused
    while one probe shows every hop from the client's parent to that ``claude`` unchanged, so
    a resumed session relaunched with different flags is seen on its next request. A walk the
    caller's deadline cuts short raises :class:`EvidenceIncomplete` (``deadline``) rather than
    answering, so a hook reading it fails open or withholds completion as it would for
    transcript evidence.
    """
    return ancestor.tokens if (ancestor := claude_ancestor()) is not None else ()


def plugin_dirs(argv: Sequence[str]) -> tuple[str, ...]:
    dirs: list[str] = []
    tokens = iter(argv[1:])
    for token in tokens:
        if token == "--":
            break
        if token == "--plugin-dir":
            if (value := next(tokens, None)) is None or value == "--":
                break
            if value:
                dirs.append(value)
        elif token.startswith("--plugin-dir=") and (value := token.removeprefix("--plugin-dir=")):
            dirs.append(value)
    return tuple(dirs)


def pi_extension_dirs(argv: Sequence[str]) -> tuple[str, ...]:
    dirs: list[str] = []
    tokens = iter(argv[1:])
    for token in tokens:
        if token == "--":
            break
        if token in {"-e", "--extension"}:
            if (value := next(tokens, None)) is None or value == "--":
                break
            if value and not value.startswith(PI_REMOTE_PREFIXES):
                dirs.append(os.path.expanduser(value))
        elif token.startswith("--extension=") and (value := token.removeprefix("--extension=")):
            if not value.startswith(PI_REMOTE_PREFIXES):
                dirs.append(os.path.expanduser(value))
        elif token.startswith("-e=") and (value := token.removeprefix("-e=")):
            if not value.startswith(PI_REMOTE_PREFIXES):
                dirs.append(os.path.expanduser(value))
    return tuple(dirs)


def resolve_dir_paths(ancestor: ProcessRow, raw: tuple[str, ...]) -> tuple[Path, ...]:
    if not raw:
        return ()
    paths = [Path(os.path.expanduser(entry)) for entry in raw]
    if all(path.is_absolute() for path in paths):
        return tuple(dict.fromkeys(path.resolve() for path in paths))
    if (cwd_str := process_cwd(ancestor.pid)) is None:
        return tuple(dict.fromkeys(path.resolve() for path in paths if path.is_absolute()))
    cwd = Path(cwd_str)
    return tuple(dict.fromkeys((path if path.is_absolute() else cwd / path).resolve() for path in paths))


def resolve_plugin_dirs(ancestor: ProcessRow | None) -> tuple[Path, ...]:
    return () if ancestor is None else resolve_dir_paths(ancestor, plugin_dirs(ancestor.tokens))


def resolve_agent_plugin_dirs(ancestor: ProcessRow | None) -> tuple[Path, ...]:
    if ancestor is None:
        return ()
    if is_pi(ancestor.tokens):
        return resolve_dir_paths(ancestor, pi_extension_dirs(ancestor.tokens))
    if reqenv.provider() == "pi":
        return ()
    return resolve_dir_paths(ancestor, plugin_dirs(ancestor.tokens))


@cache
def _cold_claude_plugin_dirs() -> tuple[Path, ...]:
    return resolve_plugin_dirs(_cold_claude_ancestor())


@cache
def cold_agent_plugin_dirs() -> tuple[Path, ...]:
    return resolve_agent_plugin_dirs(cold_agent_ancestor())


def claude_plugin_dirs() -> tuple[Path, ...]:
    """Resolved ``--plugin-dir`` paths passed to the nearest ``claude`` ancestor, ``()`` when absent."""
    if (ov := reqenv.current()) is None:
        return _cold_claude_plugin_dirs()
    session_id = ov.session_id if ov.session_id not in {"", "unknown"} else ""
    if session_id and (cached := SESSION_PLUGIN_DIRS.get(session_id)) is not None:
        return cached
    dirs = resolve_plugin_dirs(claude_ancestor())
    if session_id:
        SESSION_PLUGIN_DIRS.put(session_id, dirs)
    return dirs


def agent_plugin_dirs() -> tuple[Path, ...]:
    """Resolved inline pack directories passed to the nearest ``claude`` or ``pi`` ancestor, ``()`` when absent."""
    if (ov := reqenv.current()) is None:
        return cold_agent_plugin_dirs()
    session_id = ov.session_id if ov.session_id not in {"", "unknown"} else ""
    if session_id and (cached := SESSION_PLUGIN_DIRS.get(session_id)) is not None:
        return cached
    dirs = resolve_agent_plugin_dirs(agent_ancestor())
    if session_id:
        SESSION_PLUGIN_DIRS.put(session_id, dirs)
    return dirs


def disallowed_tools(argv: Sequence[str]) -> frozenset[str]:
    names: list[str] = []
    taking = False
    for token in argv:
        if token == "--":
            break
        flag, eq, inline = token.partition("=")
        if flag in {"--disallowedTools", "--disallowed-tools"}:
            names.extend(inline.split(","))
            taking = not eq
        elif token.startswith("-"):
            taking = False
        elif taking:
            names.extend(token.split(","))
    return frozenset(filter(None, names))


def claude_skip_permissions() -> bool:
    """Whether the nearest ``claude`` ancestor launched with a skip-permissions flag."""
    return not {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"}.isdisjoint(claude_argv())


def claude_disallowed_tools() -> frozenset[str]:
    """The tool names the nearest ``claude`` ancestor launched with under ``--disallowedTools``."""
    return disallowed_tools(claude_argv())
