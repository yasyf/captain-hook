from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from loguru import logger

from captain_hook import decisions, heartbeat
from captain_hook.app import reset
from captain_hook.context import READY_BACKENDS, UNSUPPORTED_MODELS
from captain_hook.daemon.registry import PLUGIN_WALKS
from captain_hook.durable import DurableStore
from captain_hook.orca import READINGS
from captain_hook.review.repo import resolve_repo_key
from captain_hook.session import SessionStore
from captain_hook.util.gitprobe import PROBES
from captain_hook.util.http import github_token
from captain_hook.util.model_cache import model_sha256, model_version
from captain_hook.util.proc import (
    AGENT_ANCHORS,
    ANCHORS,
    SESSION_PLUGIN_DIRS,
    _cold_claude_ancestor,
    _cold_claude_plugin_dirs,
    cold_agent_ancestor,
    cold_agent_plugin_dirs,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from captain_hook.review.settings import ReviewSettings
    from captain_hook.review.store import ReviewStore


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    count_text = os.environ.get("CAPTAIN_CI_TEST_SHARD_COUNT")
    index_text = os.environ.get("CAPTAIN_CI_TEST_SHARD_INDEX")
    if count_text is None and index_text is None:
        return
    if count_text is None or index_text is None:
        raise pytest.UsageError("both Captain CI test shard settings are required")
    try:
        count = int(count_text)
        index = int(index_text)
    except ValueError as exc:
        raise pytest.UsageError("Captain CI test shard settings must be integers") from exc
    if count < 1 or not 0 <= index < count:
        raise pytest.UsageError("Captain CI test shard index must be within the shard count")

    selected = []
    deselected = []
    for item in items:
        digest = hashlib.sha256(item.nodeid.encode()).digest()
        shard = 0 if item.get_closest_marker("go_toolchain") else int.from_bytes(digest[:8], "big") % count
        (selected if shard == index else deselected).append(item)
    items[:] = selected
    if deselected:
        config.hook.pytest_deselected(items=deselected)


@pytest.fixture(autouse=True)
def evidence_window_spans_fixture_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOOKS_REVIEW_EVIDENCE_WINDOW_DAYS", "36500")


@pytest.fixture(autouse=True)
def deny_installed_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPT_HOOK_TEST_NO_LIVE", "1")
    start = subprocess.Popen
    installed = (Path.home() / "Applications" / "Captain Hook.app", Path.home() / ".local/share/captain-hook/host")

    def checked_start(args: Any, *positional: Any, **keywords: Any) -> Any:
        command = args[0] if isinstance(args, list | tuple) else args
        if isinstance(command, str | bytes | Path) and Path(os.fsdecode(command)).is_absolute():
            if any(Path(os.fsdecode(command)).is_relative_to(root) for root in installed):
                raise AssertionError("tests must not start an installed Captain Hook helper")
        return start(args, *positional, **keywords)

    monkeypatch.setattr(subprocess, "Popen", checked_start)


@pytest.fixture(autouse=True)
def clean_state(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    # Isolate the on-disk state dir per test: SessionStore and fire-counts (max_fires)
    # root under resolve_state_dir(), which defaults to the real ~/.local/state/captain-hook.
    # Without this, run_cli subprocesses sharing a stdin session_id share one session
    # dir, so fire-state leaks across tests under random ordering.
    # TestStateRoot monkeypatches CAPTAIN_HOOK_STATE_DIR over this autouse value;
    # composition is safe because the test-local monkeypatch tears down first. The
    # decision ledger defaults to the real ~/.cc-transcript/decisions.db, so it gets
    # its own per-test override (inherited by run_cli subprocesses).
    monkeypatch.setenv("CAPTAIN_HOOK_STATE_DIR", str(tmp_path_factory.mktemp("hook-state")))
    monkeypatch.setenv("CAPT_HOOK_DECISIONS_DB", str(tmp_path_factory.mktemp("decisions") / "decisions.db"))
    # Isolate status.json so write_status never touches real ~/.capt-hook.
    monkeypatch.setenv("CAPT_HOOK_HELPER_DIR", str(tmp_path_factory.mktemp("helper")))
    # The SessionEnd reviewer skips headless entrypoints (sdk-*); scrub it so tests don't
    # inherit the ambient CLAUDE_CODE_ENTRYPOINT of a pytest run launched inside claude.
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ATTENDED", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_PLUGIN_CACHE_DIR", raising=False)
    monkeypatch.delenv("CAPT_HOOK_PROVIDER", raising=False)
    monkeypatch.delenv("AI_AGENT", raising=False)
    for key in [k for k in os.environ if k.startswith(("CURSOR_", "PI_", "CODEX_"))]:
        monkeypatch.delenv(key, raising=False)
    config_dir = tmp_path_factory.mktemp("claude-config")
    (config_dir / "plugins").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    pi_config_dir = tmp_path_factory.mktemp("pi-config")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_config_dir))
    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def clear_global_caches():
    caches = (
        github_token,
        model_version,
        model_sha256,
        resolve_repo_key,
        _cold_claude_ancestor,
        _cold_claude_plugin_dirs,
        cold_agent_ancestor,
        cold_agent_plugin_dirs,
        PLUGIN_WALKS,
        PROBES,
    )
    for cached in caches:
        cached.cache_clear()
    ANCHORS.clear()
    AGENT_ANCHORS.clear()
    SESSION_PLUGIN_DIRS.clear()
    READINGS.clear()
    UNSUPPORTED_MODELS.clear()
    READY_BACKENDS.clear()
    decisions.reset_cached_log()
    heartbeat.reset_cached_log()
    from captain_hook.harness.cursor.cloud import clear_socket_cache

    clear_socket_cache()
    yield
    for cached in caches:
        cached.cache_clear()
    ANCHORS.clear()
    AGENT_ANCHORS.clear()
    SESSION_PLUGIN_DIRS.clear()
    READINGS.clear()
    UNSUPPORTED_MODELS.clear()
    READY_BACKENDS.clear()
    decisions.reset_cached_log()
    heartbeat.reset_cached_log()
    clear_socket_cache()


@pytest.fixture(autouse=True)
def stub_helper_notify(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    """Stub the desktop-notify seam so the suite never fires a real banner or launches the app.

    ``transition`` and the spawn recorder both dispatch through ``desktop.client.notify``; without
    this, a store move on a dev Mac would launch ``Captain Hook.app``. The desktop-client tests
    exercise the real client, so they opt out and drive the socket in-process instead.
    """
    from captain_hook.desktop import client

    if request.module.__name__.endswith("test_desktop_client"):
        return
    monkeypatch.setattr(client, "notify", lambda **_: client.NotifyOutcome(client.Lane.dropped, False, "stubbed"))


@pytest.fixture(autouse=True)
def deny_live_decisions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any decision call a test did not stub, so a dev Mac's Keychain key never reaches Jev from the suite."""
    import spawnllm

    def live(*_: Any, **__: Any) -> None:
        raise AssertionError("tests must not call a live decision provider; stub decide_sync or decide_verdict")

    async def live_async(*_: Any, **__: Any) -> None:
        live()

    monkeypatch.setattr(spawnllm, "decide_sync", live)
    monkeypatch.setattr(spawnllm, "decide", live_async)


@pytest.fixture(autouse=True)
def stub_ready_backend(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Answer ``call_llm``'s backend selection without a real auth probe; ``test_context`` drives the real one."""
    from unittest.mock import MagicMock

    if request.module.__name__.endswith("test_context"):
        return
    ready = MagicMock(provider="claude", resolve_model=lambda model: model)
    monkeypatch.setattr("captain_hook.context.ready_backend", lambda *_: ready)


@pytest.fixture(autouse=True)
def isolate_tracked_models():
    session_tracked, durable_tracked = SessionStore.TRACKED[:], DurableStore.TRACKED[:]
    yield
    SessionStore.TRACKED[:] = session_tracked
    DurableStore.TRACKED[:] = durable_tracked


@dataclass
class LogRecord:
    levelno: int
    message: str
    exc_info: Any


class LogCapture:
    """Collects loguru records for assertions, mirroring the bits of pytest ``caplog`` we use."""

    def __init__(self) -> None:
        self.records: list[LogRecord] = []
        self._lines: list[str] = []

    def sink(self, message: Any) -> None:
        record = message.record
        extra = record["extra"]
        rendered = record["message"]
        if extra:
            rendered += " " + " ".join(f"{k}={v!r}" for k, v in extra.items())
        self.records.append(LogRecord(record["level"].no, rendered, record["exception"]))
        self._lines.append(str(message))

    @property
    def text(self) -> str:
        return "".join(self._lines)


@pytest.fixture
def logcap():
    """Capture captain-hook's loguru output (with truncation patcher active) into a ``LogCapture``."""
    from captain_hook.log import make_format, truncate_bound_values

    cap = LogCapture()
    logger.remove()
    logger.configure(patcher=truncate_bound_values)
    sink_id = logger.add(cap.sink, level="DEBUG", format=make_format("{level} {name}: {message}"))
    yield cap
    logger.remove(sink_id)


@pytest.fixture
def isolate_modules():
    from captain_hook import EXPORTS

    snapshot_modules = set(sys.modules.keys())
    snapshot_path = sys.path[:]
    yield
    # Evict only modules the test both loaded and owns: captain_hook.* (so the next discover_pack
    # re-registers cleanly) and anything imported from a sys.path entry the test added (tmp hooks
    # dirs). Evicting a lazily-imported third-party tree (spacy/thinc/pydantic submodules) strands
    # that package's internal import caches on orphans, and the next `import spacy` dies with
    # KeyError: 'pydantic.root_model'. A hooks dir carries no __init__.py, so the `hooks` package
    # itself is a namespace package with no __file__; left behind, its __path__ pins the deleted
    # tmp dir and the next test's `import hooks.conf` fails. Match on __path__ for those.
    added_paths = [Path(entry) for entry in sys.path if entry not in snapshot_path]
    removed = {
        key: mod
        for key in set(sys.modules.keys()) - snapshot_modules
        if (mod := sys.modules[key])
        and (
            key.partition(".")[0] == "captain_hook"
            or any(
                Path(origin).is_relative_to(parent)
                for origin in ([mod.__file__] if getattr(mod, "__file__", None) else getattr(mod, "__path__", ()))
                for parent in added_paths
            )
        )
    }
    for key in removed:
        del sys.modules[key]
    sys.path[:] = snapshot_path
    # Removing a submodule leaves its parent package's attribute (and captain_hook's PEP 562
    # __getattr__ cache) pinned to the orphaned object; a later `from pkg import sub` then returns
    # the orphan while a fresh `import pkg.sub` re-imports, splitting module identity mid-test.
    for key, mod in removed.items():
        parent, _, child = key.rpartition(".")
        if parent and (pmod := sys.modules.get(parent)) is not None and pmod.__dict__.get(child) is mod:
            del pmod.__dict__[child]
    if (root := sys.modules.get("captain_hook")) is not None:
        for name, target in EXPORTS.items():
            if target in removed:
                root.__dict__.pop(name, None)


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[ReviewStore]:
    from captain_hook.review.store import ReviewStore

    async with await ReviewStore.open(tmp_path / "review.db") as opened:
        yield opened


@pytest.fixture
def settings(tmp_path: Path) -> ReviewSettings:
    from captain_hook.review.settings import ReviewSettings

    return ReviewSettings(db_path=tmp_path / "review.db")


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:yasyf/scratch.git"], check=True)
    return repo


@pytest.fixture
def work_dir(tmp_path: Path) -> Path:
    (d := tmp_path / "src").mkdir()
    return d


@pytest.fixture
def session_dir(tmp_path: Path) -> Path:
    (d := tmp_path / "session").mkdir()
    return d
