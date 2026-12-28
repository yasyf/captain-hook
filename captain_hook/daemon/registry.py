from __future__ import annotations

import contextvars
import ctypes
import hashlib
import importlib
import math
import sys
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, replace
from functools import lru_cache
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import TYPE_CHECKING

from filelock import FileLock
from loguru import logger
from pydantic import BaseModel, ConfigDict

from captain_hook import app
from captain_hook.daemon.tree import DirectoryTreeCache
from captain_hook.durable import project_key
from captain_hook.packs import manager, plugins
from captain_hook.util import reqenv
from captain_hook.util.caching import LRUDict, StampedCache, once
from captain_hook.util.fs import DirectoryStamp, atomic_write
from captain_hook.util.paths import resolve_state_dir

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from captain_hook.cli import CliState, ToolReg

BUILD_RETRIES = 3
MARKER_TTL = 30.0
PLUGIN_TTL = 30.0
PACK_FILE_DIGESTS = 8192
LOAD_ERROR_RETRY_SECONDS = 30.0
MAX_WALK_ROOTS = 32
MARKER_WAIT_SECONDS = 1.0
RENEWAL_LOCK_SECONDS = 60.0
ANY_AGE = -math.inf
LINUX_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")

StatEntry = tuple[int, int, int]
HookEntry = tuple[str, int, int, int]
PluginTree = tuple[str, str | None, tuple[tuple[str, str], ...]]
MarkerStamp = tuple[StatEntry | None, StatEntry | None]
RosterEntry = StatEntry | int | None
RosterStamp = tuple[tuple[Path, RosterEntry], ...]

PLUGIN_WALKS: StampedCache[tuple[Path, str], RosterStamp, tuple[PluginTree, ...] | str] = StampedCache(MAX_WALK_ROOTS)
HOOK_TREES = DirectoryTreeCache(MAX_WALK_ROOTS)
RENEWALS: dict[Path, Future[tuple[str, ...]]] = {}
RENEWALS_GUARD = threading.Lock()


def _stat_entry(path: Path) -> StatEntry | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _hooks_tree(hooks: str, *, fresh: bool = False) -> tuple[HookEntry, ...]:
    return HOOK_TREES.entries(root, fresh=fresh) if (root := Path(hooks)).is_dir() else ()


class LanguageGeneration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)

    stamp: MarkerStamp
    computed_at: float
    witnesses: tuple[tuple[str, str], ...]
    directories: tuple[tuple[str, DirectoryStamp], ...]

    @property
    def evidence(self) -> manager.LanguageEvidence:
        return manager.LanguageEvidence(self.witnesses, self.directories)

    @property
    def languages(self) -> tuple[str, ...]:
        return tuple(language for language, _ in self.witnesses)

    def current(self, stamp: MarkerStamp, floor: float, now: float) -> bool:
        return self.stamp == stamp and floor <= self.computed_at and now - self.computed_at < MARKER_TTL


@once
def marker_build() -> str:
    return installed_version("capt-hook")


@once
def boot_id() -> str:
    match sys.platform:
        case "darwin":
            return darwin_boot_session()
        case "linux":
            return LINUX_BOOT_ID.read_text().strip()
        case platform:
            raise RuntimeError(f"capt-hook has no boot id source on {platform}")


def darwin_boot_session() -> str:
    libc = ctypes.CDLL(None, use_errno=True)
    size = ctypes.c_size_t(64)
    session = ctypes.create_string_buffer(size.value)
    if libc.sysctlbyname(b"kern.bootsessionuuid", session, ctypes.byref(size), None, ctypes.c_size_t(0)):
        raise OSError(ctypes.get_errno(), "sysctlbyname(kern.bootsessionuuid) failed")
    return session.value.decode()


def marker_path(root: Path) -> Path:
    return resolve_state_dir() / "hooks" / "language-markers" / marker_build() / boot_id() / f"{project_key(root)}.json"


def marker_lock(path: Path) -> FileLock:
    path.parent.mkdir(parents=True, exist_ok=True)
    return FileLock(str(path.with_name(f"{path.name}.lock")))


def request_stopped() -> bool:
    return reqenv.abandon_signal().is_set() or reqenv.deadline_within(0)


def shared_generation(path: Path) -> LanguageGeneration | None:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    return LanguageGeneration.model_validate_json(text)


def _language_markers(root: Path, *, since: float) -> tuple[str, ...]:
    if manager.contains_home(root):
        return ()
    stamp = (_stat_entry(root), _stat_entry(root / ".gitignore"))
    if (hit := shared_generation(path := marker_path(root))) is not None and hit.current(
        stamp, since, time.monotonic()
    ):
        return hit.languages
    if hit is None or since != ANY_AGE:
        return _renew(root, path, stamp, since, cancel_check=request_stopped)
    try:
        return _renewal(root, path, stamp).result(timeout=MARKER_WAIT_SECONDS)
    except TimeoutError:
        return hit.languages


def _renewal(root: Path, path: Path, stamp: MarkerStamp) -> Future[tuple[str, ...]]:
    with RENEWALS_GUARD:
        if (pending := RENEWALS.get(path)) is None:
            RENEWALS[path] = pending = Future()
            threading.Thread(
                target=_settle_renewal, args=(pending, root, path, stamp), name="language-markers", daemon=True
            ).start()
    return pending


def _settle_renewal(pending: Future[tuple[str, ...]], root: Path, path: Path, stamp: MarkerStamp) -> None:
    try:
        languages = _renew(root, path, stamp, ANY_AGE, timeout=RENEWAL_LOCK_SECONDS)
    except BaseException as exc:
        logger.bind(root=str(root)).opt(exception=exc).warning("language marker renewal failed")
        with RENEWALS_GUARD:
            del RENEWALS[path]
        pending.set_exception(exc)
    else:
        with RENEWALS_GUARD:
            del RENEWALS[path]
        pending.set_result(languages)


def _renew(
    root: Path,
    path: Path,
    stamp: MarkerStamp,
    since: float,
    *,
    timeout: float = -1,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[str, ...]:
    with marker_lock(path).acquire(timeout=timeout, cancel_check=cancel_check):
        if (hit := shared_generation(path)) is not None and hit.current(stamp, since, time.monotonic()):
            return hit.languages
        computed_at = time.monotonic()
        evidence = hit.evidence if hit is not None else None
        if evidence is None or not evidence.valid(root):
            evidence = manager.language_evidence(root)
        entry = LanguageGeneration(
            stamp=stamp,
            computed_at=computed_at,
            witnesses=evidence.witnesses,
            directories=evidence.directories,
        )
        atomic_write(path, entry.model_dump_json())
    return entry.languages


@lru_cache(maxsize=PACK_FILE_DIGESTS)
def _pack_file_digest(path: Path, _stamp: HookEntry) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _plugin_tree_entries(roster: Sequence[plugins.EnabledPlugin], *, fresh: bool = False) -> tuple[PluginTree, ...]:
    trees: list[PluginTree] = []
    for plugin in roster:
        pack_root = plugins.plugin_pack_root(plugin)
        try:
            files = _hooks_tree(str(pack_root), fresh=fresh)
            digests = tuple((file[0], _pack_file_digest(pack_root / file[0], file)) for file in files)
            trees.append((plugin.id, plugin.root if files else None, digests))
        except OSError:
            continue
    return tuple(trees)


def _plugin_trees(root: Path, *, fresh: bool = False) -> tuple[PluginTree, ...] | str:
    try:
        roster = plugins.enabled_plugins(root)
    except plugins.PluginListError as exc:
        return str(exc)
    return _plugin_tree_entries(roster, fresh=fresh)


def _inline_plugin_inputs(dirs: tuple[Path, ...], *, fresh: bool) -> tuple[tuple[Path, ...], tuple[PluginTree, ...]]:
    if not dirs:
        return (), ()
    return dirs, _plugin_tree_entries(plugins.inline_plugins(dirs), fresh=fresh)


def session_pack_trees(packs: tuple[str, ...] | None, *, fresh: bool) -> tuple[tuple[str, tuple[HookEntry, ...]], ...]:
    if not packs:
        return ()
    return tuple(
        (entry, _hooks_tree(str(path / manager.PLUGIN_PACK_DIRNAME), fresh=fresh))
        for entry in packs
        if (path := Path(entry)).is_absolute()
    )


def _roster_entry(path: Path) -> RosterEntry:
    try:
        return _stat_entry(path)
    except OSError as exc:
        return exc.errno


def _roster_stamp(root: Path, scope: str | None = None) -> RosterStamp:
    resolved = plugins.plugin_scope() if scope is None else scope
    paths = (
        plugins.pi_settings_stack(root)
        if resolved == "pi"
        else (plugins.installed_plugins_path(), *plugins.settings_stack(root))
    )
    return tuple((path, _roster_entry(path)) for path in paths)


def _plugin_inputs(root: Path, scope: str, *, fresh: bool) -> tuple[PluginTree, ...] | str:
    return PLUGIN_WALKS.get(
        (root, scope), _roster_stamp(root, scope), PLUGIN_TTL, lambda: _plugin_trees(root, fresh=fresh), fresh=fresh
    )


@dataclass(frozen=True, slots=True)
class Fingerprint:
    digest: str

    @classmethod
    def compute(cls, cli_state: CliState, *, fresh: bool = False) -> Fingerprint:
        languages = (
            ()
            if plugins.plugin_scope() == "pi"
            else _language_markers(cli_state.root, since=time.monotonic() if fresh else ANY_AGE)
        )
        return cls.with_languages(cli_state, languages, fresh=fresh)

    @classmethod
    def with_languages(cls, cli_state: CliState, languages: tuple[str, ...], *, fresh: bool) -> Fingerprint:
        root = cli_state.root
        scope = plugins.plugin_scope()
        inline_dirs = () if cli_state.packs is not None else cli_state.resolved_plugin_dirs()
        hooks_tree = () if scope == "pi" and cli_state.hooks is None else _hooks_tree(cli_state.hooks_dir, fresh=fresh)
        inputs = (
            scope,
            () if scope == "pi" else languages,
            hooks_tree,
            _stat_entry(root / ".gitignore"),
            _plugin_inputs(root, scope, fresh=fresh),
            _inline_plugin_inputs(inline_dirs, fresh=fresh),
            session_pack_trees(cli_state.packs, fresh=fresh),
        )
        return cls(digest=hashlib.sha256(repr(inputs).encode()).hexdigest())


@dataclass(frozen=True, slots=True)
class RegistrySnapshot:
    fingerprint: Fingerprint
    state: app.State
    resolved: list[manager.ResolvedPack]
    tools: dict[str, ToolReg]
    discovery_stdout: str = ""
    discovery_stderr: str = ""
    cacheable: bool = True
    retry_at: float = math.inf
    pack_paths: tuple[Path, ...] = ()


class Registry:
    def __init__(self, cli_state: CliState, *, maxsize: int = 1) -> None:
        self._cli_state = cli_state
        self._cache: LRUDict[Fingerprint, RegistrySnapshot] = LRUDict(maxsize)
        self._build_lock = threading.Lock()
        self._latest: RegistrySnapshot | None = None
        self._pending: Future[RegistrySnapshot] | None = None
        self._pending_guard = threading.Lock()

    def get(self, *, stale_after: float | None = None) -> RegistrySnapshot:
        requested = time.monotonic()
        if (hit := self._hit()) is not None:
            self._latest = hit
            self._reconcile_tools(hit)
            return hit
        if stale_after is None or (latest := self._latest) is None:
            return self._rebuild(requested)
        try:
            return self._rebuilding(requested).result(timeout=stale_after)
        except TimeoutError:
            self._reconcile_tools(latest)
            return latest

    def drop_all(self) -> None:
        self._cache.cache_clear()
        self._latest = None

    def _hit(self) -> RegistrySnapshot | None:
        if not self._cache or (hit := self._cache.get(Fingerprint.compute(self._cli_state))) is None:
            return None
        return hit if time.monotonic() < hit.retry_at and all(path.is_dir() for path in hit.pack_paths) else None

    def _rebuild(self, requested: float) -> RegistrySnapshot:
        with self._build_lock:
            if (hit := self._hit()) is not None:
                reqenv.warmed("registry")
                self._latest = hit
                self._reconcile_tools(hit)
                return hit
            snapshot = self._build(requested)
            if snapshot.cacheable:
                self._cache[snapshot.fingerprint] = self._latest = snapshot
                reqenv.warmed("registry")
            return snapshot

    def _rebuilding(self, requested: float) -> Future[RegistrySnapshot]:
        with self._pending_guard:
            if (pending := self._pending) is None:
                self._pending = pending = Future()
                threading.Thread(
                    target=contextvars.copy_context().run,
                    args=(self._settle, pending, requested),
                    name="registry-rebuild",
                    daemon=True,
                ).start()
            return pending

    def _settle(self, pending: Future[RegistrySnapshot], requested: float) -> None:
        try:
            snapshot = self._rebuild(requested)
        except BaseException as exc:
            logger.bind(root=str(self._cli_state.root)).opt(exception=exc).warning("registry rebuild failed")
            with self._pending_guard:
                self._pending = None
            pending.set_exception(exc)
        else:
            with self._pending_guard:
                self._pending = None
            pending.set_result(snapshot)

    def _reconcile_tools(self, snapshot: RegistrySnapshot) -> None:
        # A cache hit skips discover(), so align cc-transcript's process-global tool registry to this
        # snapshot's specs — a no-op unless a prior request left another config's tools registered.
        from captain_hook.cli import reconcile_pack_tools

        reconcile_pack_tools(snapshot.tools)

    def _build(self, requested: float) -> RegistrySnapshot:
        for attempt in range(BUILD_RETRIES):
            languages = (
                ()
                if plugins.plugin_scope() == "pi"
                else _language_markers(self._cli_state.root, since=time.monotonic() if attempt else requested)
            )
            before = Fingerprint.with_languages(self._cli_state, languages, fresh=True)
            latest = self._discover_once(before, languages)
            if Fingerprint.with_languages(self._cli_state, languages, fresh=True) == before:
                return latest
        return replace(latest, cacheable=False)

    def _discover_once(self, fingerprint: Fingerprint, languages: tuple[str, ...]) -> RegistrySnapshot:
        from captain_hook.cli import PLUGIN_ROSTER_SOURCE, pack_tool_specs
        from captain_hook.daemon.context import capture_output

        state = app.State(registry_fingerprint=fingerprint.digest)
        importlib.invalidate_caches()
        # Capture discovery's output on BOTH streams (stderr notices, stdout import-time prints); the
        # server replays it per request so warm mirrors cold's per-invocation print.
        with capture_output() as captured, app.use_state(state):
            resolved = self._cli_state.discover(languages=languages)
        return RegistrySnapshot(
            fingerprint=fingerprint,
            state=state,
            resolved=resolved,
            tools=pack_tool_specs(resolved),
            discovery_stdout=captured.stdout.getvalue(),
            discovery_stderr=captured.stderr.getvalue(),
            cacheable=not any(e.source == PLUGIN_ROSTER_SOURCE for e in state.load_errors),
            retry_at=time.monotonic() + LOAD_ERROR_RETRY_SECONDS if state.load_errors else math.inf,
            pack_paths=tuple(pack.path for pack in resolved),
        )
