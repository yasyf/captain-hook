from __future__ import annotations

import importlib
import os
import sys
from typing import TYPE_CHECKING
from unittest import mock

import pytest

from captain_hook.dispatch import dispatch
from captain_hook.testing.helpers import input_to_event
from captain_hook.testing.types import Input
from captain_hook.types import Event
from captain_hook.util import reqenv

if TYPE_CHECKING:
    from pathlib import Path

GUARD_MODULES = (
    "captain_hook.builtin_packs.general.hooks.gists",
    "captain_hook.builtin_packs.general.hooks.commands",
)
CCU_RUN = {"HOOKS_CCU_RUN": "run-1"}
PI = {"CAPT_HOOK_PROVIDER": "pi"}
CLAUDE_WORKER = {"CAPT_HOOK_PROVIDER": "claude", "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}
WORKERS = [pytest.param(PI | CCU_RUN, id="pi-worker"), pytest.param(CLAUDE_WORKER | CCU_RUN, id="claude-worker")]
GIST_COMMANDS = (
    "gh gist create rows.txt",
    "gh api gists --input body.json",
    "curl -X POST https://api.github.com/gists -d @body.json",
)


@pytest.fixture
def guards(isolate_modules: None) -> None:
    for name in GUARD_MODULES:
        if (module := sys.modules.get(name)) is not None:
            importlib.reload(module)
        else:
            importlib.import_module(name)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (repo := tmp_path / "home" / "Code" / "repo").mkdir(parents=True)
    (repo / ".git").mkdir()
    (tmp_path / "outside" / "build").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path


def run(command: str, cwd: Path, env: dict[str, str]) -> dict[str, object] | None:
    overrides = reqenv.RequestOverrides(
        env={"CAPTAIN_HOOK_STATE_DIR": os.environ["CAPTAIN_HOOK_STATE_DIR"]} | env,
        cwd=str(cwd),
        client_ppid=None,
        session_id="s",
    )
    with reqenv.use_request(overrides):
        return dispatch(Event.PreToolUse, input_to_event(Event.PreToolUse, Input(command=command)), session_dir=cwd)


def refusal(envelope: dict[str, object] | None) -> str:
    assert envelope is not None
    assert envelope["hookSpecificOutput"]["permissionDecision"] == "deny"
    return envelope["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("command", GIST_COMMANDS)
@pytest.mark.parametrize("env", WORKERS)
def test_a_ccu_worker_is_refused_a_gist(guards: None, tmp_path: Path, command: str, env: dict[str, str]) -> None:
    assert "never publish gists" in refusal(run(command, tmp_path, env))


@pytest.mark.parametrize("command", GIST_COMMANDS)
def test_an_interactive_pi_user_may_publish_a_gist(guards: None, tmp_path: Path, command: str) -> None:
    assert run(command, tmp_path, PI) is None


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("find ~/Code -name '*.log' -delete", id="code-dir"),
        pytest.param("find ~/Code -name '*.log' -exec rm -f {} +", id="code-dir-exec"),
        pytest.param("find outside/build -name '*.o' -delete", id="narrow-outside"),
        pytest.param("find . -name '*.o' -delete", id="dot-outside"),
    ],
)
@pytest.mark.parametrize("env", WORKERS)
def test_a_ccu_worker_is_refused_a_find_deletion_outside_every_repo(
    guards: None, home: Path, command: str, env: dict[str, str]
) -> None:
    with mock.patch("captain_hook.cmd.is_scratch_path", return_value=False):
        assert "outside every git/jj repo" in refusal(run(command, home, env))


@pytest.mark.parametrize(
    ("command", "env"),
    [
        pytest.param("find ~/Code/repo -name '*.pyc' -delete", PI | CCU_RUN, id="pi-worker-in-repo"),
        pytest.param("find ~/Code/repo -name '*.pyc' -delete", CLAUDE_WORKER | CCU_RUN, id="claude-worker-in-repo"),
        pytest.param("find ~/Code -name '*.log' -delete", PI, id="interactive-pi"),
        pytest.param("find ~/Code -name '*.log' -delete", {"CAPT_HOOK_PROVIDER": "claude"}, id="interactive-claude"),
        pytest.param("find ~/Code -name '*.log' -delete", CLAUDE_WORKER, id="headless-outside-ccu"),
    ],
)
def test_find_deletion_inside_a_repo_or_outside_a_worker_passes(
    guards: None, home: Path, command: str, env: dict[str, str]
) -> None:
    with mock.patch("captain_hook.cmd.is_scratch_path", return_value=False):
        assert run(command, home, env) is None


def test_a_ccu_worker_may_clean_scratch_with_find(guards: None, tmp_path: Path) -> None:
    assert run("find /tmp/build -name '*.o' -delete", tmp_path, PI | CCU_RUN) is None
