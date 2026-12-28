from __future__ import annotations

import importlib
import os
import sys
from datetime import datetime
from typing import TYPE_CHECKING
from unittest import mock

import pytest

from captain_hook.dispatch import dispatch
from captain_hook.testing.helpers import input_to_event
from captain_hook.testing.types import Input
from captain_hook.types import Event
from captain_hook.util import proc, reqenv

if TYPE_CHECKING:
    from pathlib import Path

GISTS_MODULE = "captain_hook.builtin_packs.general.hooks.gists"
PI_ENTRY = "/usr/local/lib/node_modules/@earendil-works/pi-coding-agent/dist/cli.js"
PI_PID = 500
GIST_COMMANDS = (
    "gh gist create rows.txt",
    "gh api gists --input body.json",
    "curl -X POST https://api.github.com/gists -d @body.json",
)


@pytest.fixture
def gists(isolate_modules: None) -> None:
    if (module := sys.modules.get(GISTS_MODULE)) is not None:
        importlib.reload(module)
    else:
        importlib.import_module(GISTS_MODULE)


def pi_session(command: str, tmp_path: Path, *flags: str) -> dict[str, object] | None:
    argv = ("node", PI_ENTRY, *flags)
    pi = proc.ProcessRow(
        pid=PI_PID, ppid=1, pgid=PI_PID, uid=501, started=datetime(2026, 12, 28), command=" ".join(argv), argv=argv
    )
    env = {"CAPTAIN_HOOK_STATE_DIR": os.environ["CAPTAIN_HOOK_STATE_DIR"], "CAPT_HOOK_PROVIDER": "pi"}
    with (
        mock.patch.object(proc, "process_rows", side_effect=lambda pids: {p: pi for p in pids if p == PI_PID}),
        reqenv.use_request(
            reqenv.RequestOverrides(env=env, cwd=str(tmp_path), client_ppid=PI_PID, session_id=f"pi-{len(flags)}")
        ),
    ):
        return dispatch(
            Event.PreToolUse, input_to_event(Event.PreToolUse, Input(command=command)), session_dir=tmp_path
        )


@pytest.mark.parametrize("command", GIST_COMMANDS)
@pytest.mark.parametrize(
    "flags",
    [
        pytest.param(("--mode", "rpc"), id="rpc"),
        pytest.param(("--mode", "json"), id="json"),
        pytest.param(("-p", "summarize"), id="print"),
    ],
)
def test_a_pi_worker_is_refused_a_gist(gists: None, tmp_path: Path, command: str, flags: tuple[str, ...]) -> None:
    envelope = pi_session(command, tmp_path, *flags)
    assert envelope is not None
    assert envelope["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "never publish gists" in envelope["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("command", GIST_COMMANDS)
@pytest.mark.parametrize(
    "flags",
    [pytest.param((), id="tui"), pytest.param(("--mode", "text"), id="text-mode")],
)
def test_an_interactive_pi_user_may_publish_a_gist(
    gists: None, tmp_path: Path, command: str, flags: tuple[str, ...]
) -> None:
    assert pi_session(command, tmp_path, *flags) is None
