from __future__ import annotations

import json
from pathlib import Path
from typing import Any, get_args

import pytest
from cc_transcript.models import AttachmentEvent, UserEvent
from cc_transcript.parser import parse_event

from captain_hook import prompt_origin
from captain_hook.tickets.context import machine_written
from captain_hook.turn import PromptOrigin
from captain_hook.util import reqenv

FIXTURES_PATH = Path(__file__).parent / "fixtures" / "prompt_origin.json"
CASES: list[dict[str, Any]] = json.loads(FIXTURES_PATH.read_text())
ORIGIN_ENV_VARS = (
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_JOB_DIR",
    "CLAUDE_LONG_RUNNING_LANE",
)


@pytest.fixture(autouse=True)
def clean_origin_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ORIGIN_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def test_fixtures_cover_every_origin_kind() -> None:
    assert {case["expected"] for case in CASES} == set(get_args(PromptOrigin))


@pytest.mark.parametrize(
    "case",
    [pytest.param(case, id=case["id"]) for case in CASES],
)
def test_prompt_origin(monkeypatch: pytest.MonkeyPatch, case: dict[str, Any]) -> None:
    for key, value in case.get("env", {}).items():
        monkeypatch.setenv(key, value)
    if "payload" in case:
        source: str | UserEvent | AttachmentEvent = case["payload"]["prompt"]
    else:
        event = parse_event(case["event"])
        assert isinstance(event, UserEvent | AttachmentEvent)
        source = event
    actual = prompt_origin(source, first=case.get("first", False), has_root=case.get("has_root", False))
    assert actual == case["expected"]


@pytest.mark.parametrize(
    ("text", "markers", "env", "expected"),
    [
        pytest.param("Ship the release.", (), {}, False, id="typed"),
        pytest.param(
            'Why did <channel source="plugin:cc-inbox:channel"> arrive?',
            (),
            {},
            False,
            id="typed-quoting-channel",
        ),
        pytest.param(
            '<channel source="plugin:cc-slack:channel" subject_id="subj-1" type="slack.message">\n'
            '{"type":"slack.message","operator":true,"from_claude":false,"text":"Go ahead."}\n'
            "</channel>",
            (),
            {},
            True,
            id="slack-dm",
        ),
        pytest.param(
            '<channel source="plugin:cc-slack:channel" subject_id="subj-2" type="slack.message">\n'
            '{"type":"slack.message","operator":true,"from_claude":false,'
            '"thread_owner":{"session_id":"sess-old","ended":true},"text":"Go ahead."}\n'
            "</channel>",
            (),
            {},
            True,
            id="slack-dm-ended-thread-owner",
        ),
        pytest.param(
            '<channel source="plugin:cc-slack:channel" subject_id="subj-3" type="slack.message">\n'
            '{"type":"slack.message","operator":true,"from_claude":false,'
            '"thread_owner":{"session_id":"sess-live","ended":false},"text":"Go ahead."}\n'
            "</channel>",
            (),
            {},
            True,
            id="slack-dm-live-thread-owner",
        ),
        pytest.param(
            '<channel source="plugin:cc-slack:channel" type="slack.action">\n'
            '{"type":"slack.action","action_id":"approve"}\n'
            "</channel>",
            (),
            {},
            True,
            id="slack-tap",
        ),
        pytest.param(
            '<channel source="plugin:cc-inbox:channel" kind="note">\nPlaceholder.\n</channel>',
            (),
            {},
            True,
            id="inbox-channel",
        ),
        pytest.param(
            "<task-notification>\n<task-id>task-1</task-id>\n</task-notification>",
            (),
            {},
            True,
            id="task-notification",
        ),
        pytest.param(
            '<agent-message from="worker-1">\nPlaceholder.\n</agent-message>',
            (),
            {},
            True,
            id="agent-message",
        ),
        pytest.param(
            '<cross-session-message from="uds:/tmp/example.sock" from-name="worker-b" from-mode="bypass">\n'
            "Placeholder.\n"
            "</cross-session-message>",
            (),
            {},
            True,
            id="cross-session-message",
        ),
        pytest.param(
            '<teammate-message teammate_id="worker-2">\nPlaceholder.\n</teammate-message>',
            (),
            {},
            True,
            id="teammate-message",
        ),
        pytest.param(
            "<system-reminder>Placeholder reminder.</system-reminder>",
            (),
            {},
            True,
            id="system-reminder",
        ),
        pytest.param(
            "<local-command-stdout>ok</local-command-stdout>",
            (),
            {},
            True,
            id="local-command",
        ),
        pytest.param(
            "<command-name>/help</command-name>",
            (),
            {},
            True,
            id="command-name",
        ),
        pytest.param(
            "<command-message>help</command-message>",
            (),
            {},
            True,
            id="command-message",
        ),
        pytest.param(
            "<user-prompt-submit-hook>Injected context.</user-prompt-submit-hook>",
            (),
            {},
            True,
            id="user-prompt-submit-hook",
        ),
        pytest.param(
            "Caveat: The messages below were generated by the user while running local commands.",
            (),
            {},
            True,
            id="caveat-banner",
        ),
        pytest.param(
            "Stop hook feedback:\nFix the remaining check.",
            (),
            {},
            True,
            id="stop-hook-feedback",
        ),
        pytest.param(
            "Run the nightly job.",
            (),
            {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"},
            False,
            id="sdk-brief",
        ),
        pytest.param(
            "Opened from shortcut marker.",
            ("shortcut marker",),
            {},
            True,
            id="custom-marker",
        ),
    ],
)
def test_machine_written(
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    markers: tuple[str, ...],
    env: dict[str, str],
    expected: bool,
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert machine_written(text, markers) is expected


def test_machine_written_headless_judges_envelope_only() -> None:
    overrides = reqenv.RequestOverrides(
        env={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"},
        cwd="/work",
        client_ppid=17,
        session_id="sess",
    )
    with reqenv.use_request(overrides):
        assert reqenv.is_headless()
        assert machine_written("Ship the release.") is False
        cross_session = (
            '<cross-session-message from="uds:/tmp/example.sock" from-name="worker-b" from-mode="bypass">\n'
            "Placeholder.\n"
            "</cross-session-message>"
        )
        assert machine_written(cross_session) is True
