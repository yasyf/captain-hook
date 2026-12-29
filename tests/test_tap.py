from __future__ import annotations

import subprocess
from typing import Any

import pytest

from captain_hook import Event, Input
from captain_hook.primitives.tap import CARD_COMMAND_ENV, queue_card
from captain_hook.testing.helpers import input_to_event
from captain_hook.util import reqenv


@pytest.mark.parametrize(
    ("request_env", "session_id", "expected_var", "absent_var"),
    [
        pytest.param(
            {"CAPT_HOOK_PROVIDER": "claude"}, "session-1", "CLAUDE_CODE_SESSION_ID", "PI_SESSION_ID", id="claude"
        ),
        pytest.param({"CAPT_HOOK_PROVIDER": "pi"}, "pi-sess-1", "PI_SESSION_ID", "CLAUDE_CODE_SESSION_ID", id="pi"),
    ],
)
def test_the_card_poster_runs_as_the_calling_session_and_receives_the_exact_command(
    monkeypatch: pytest.MonkeyPatch,
    request_env: dict[str, str],
    session_id: str,
    expected_var: str,
    absent_var: str,
) -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs["env"]))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    evt = input_to_event(Event.PreToolUse, Input(command="cc-sudo run -- true", session_id=session_id, seen={}))
    overrides = reqenv.RequestOverrides(
        env=request_env | {CARD_COMMAND_ENV: "post-card --kind ask"},
        cwd="/w",
        client_ppid=1,
        session_id=session_id,
    )

    with reqenv.use_request(overrides):
        assert queue_card(evt, "/usr/bin/true")
        assert queue_card(evt, "/usr/bin/true")

    assert len(calls) == 1
    argv, env = calls[0]
    assert argv[:3] == ["post-card", "--kind", "ask"]
    assert argv[3].endswith(": /usr/bin/true")
    assert env[expected_var] == session_id
    assert absent_var not in env
