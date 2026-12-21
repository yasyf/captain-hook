from __future__ import annotations

import importlib
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from spawnllm import Decision

from captain_hook.app import _state
from captain_hook.builtin_packs.general.hooks.questions import (
    BLOCKING,
    NARRATE_MESSAGE,
    NARRATE_QUESTIONS,
    asked_this_turn,
    narrate_then_wait,
)
from captain_hook.conditions import matches_conditions
from captain_hook.dispatch import execute_hook
from captain_hook.events import StopEvent
from captain_hook.testing.fixtures import T
from captain_hook.testing.helpers import fixture_session
from captain_hook.testing.snapshots import FixtureOwner
from captain_hook.types import Action, RegisteredHook
from tests.helpers import build_ctx, make_event, raw_text, raw_tool_msg

QUESTIONS = "captain_hook.builtin_packs.general.hooks.questions"
CLOSING = raw_text("assistant", "Still yours to decide: the pool PRs.")
BOARD = raw_tool_msg("Bash", {"command": "cc-present start --session s --doc d"})
BOARD_COMMAND_CASES = [
    pytest.param("cc-present push --session s --doc d", ["a cc-present board push"], id="push"),
    pytest.param(
        "/Users/me/.claude/plugins/cache/cc-present/bin/cc-present push --session s --doc d",
        ["a cc-present board push"],
        id="path-prefixed-push",
    ),
    pytest.param(
        "cc-present update-block --session s --block b --doc d",
        ["a cc-present board block update"],
        id="update-block",
    ),
    pytest.param("cd x && cc-present push --session s --doc d", ["a cc-present board push"], id="compound-push"),
    pytest.param("env FOO=1 cc-present push --session s --doc d", ["a cc-present board push"], id="env-wrapped-push"),
    pytest.param(
        "sh -c 'cc-present update-block --session s --block b'",
        ["a cc-present board block update"],
        id="nested-sh-update-block",
    ),
    pytest.param(
        "cc-present push --session s --doc d && cc-present update-block --session s --block b",
        ["a cc-present board push", "a cc-present board block update"],
        id="compound-push-and-update-block",
    ),
    pytest.param("cc-present outcomes --session s", [], id="outcomes-not-counted"),
    pytest.param("cc-present start --session s --doc d", [], id="start-not-counted"),
    pytest.param('echo "cc-present push"', [], id="echo-not-counted"),
    pytest.param("grep cc-present push.log", [], id="grep-not-counted"),
    pytest.param("cc-present --help push", [], id="help-not-counted"),
    pytest.param("cc-present", [], id="bare-binary-not-counted"),
]


@pytest.fixture
def snapshot_owner() -> Iterator[FixtureOwner]:
    owner = FixtureOwner()
    try:
        yield owner
    finally:
        owner.close()


def write_lines(path: Path, lines: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return path


def registered_narrate_gate() -> RegisteredHook:
    if (module := sys.modules.get(QUESTIONS)) is not None:
        importlib.reload(module)
    else:
        importlib.import_module(QUESTIONS)
    return next(registered for registered in _state.hooks if registered.name.endswith("narrate_then_wait"))


def narrate_gate_runs(
    tmp_path: Path,
    owner: FixtureOwner,
    root: list[dict[str, Any]],
    sidechain: list[dict[str, Any]],
    raw: dict[str, Any] | None = None,
) -> bool:
    gate = registered_narrate_gate()
    if sidechain:
        (subagents := tmp_path / "session" / "subagents").mkdir(parents=True)
        write_lines(subagents / "agent-a1.jsonl", sidechain)
    session = write_lines(tmp_path / "session.jsonl", root)
    evt = make_event(StopEvent, raw, ctx=build_ctx(transcript=owner.load(session)))
    evt.__dict__["disallowed_tools"] = frozenset()
    return matches_conditions(gate.spec, evt)


def test_a_board_only_a_subagent_started_leaves_the_gate_on(tmp_path: Path, snapshot_owner: FixtureOwner) -> None:
    assert narrate_gate_runs(tmp_path, snapshot_owner, [CLOSING], [BOARD]) is True


def test_a_board_the_session_started_stands_the_gate_down(tmp_path: Path, snapshot_owner: FixtureOwner) -> None:
    assert narrate_gate_runs(tmp_path, snapshot_owner, [BOARD, CLOSING], []) is False


def test_the_stop_that_continues_a_block_passes(tmp_path: Path, snapshot_owner: FixtureOwner) -> None:
    assert narrate_gate_runs(tmp_path, snapshot_owner, [CLOSING], [], {"stop_hook_active": True}) is False


@pytest.mark.parametrize(("command", "expected"), BOARD_COMMAND_CASES)
def test_asked_this_turn_counts_cc_present_board_pushes_structurally(command: str, expected: list[str]) -> None:
    events = fixture_session([T.assistant(T.tool("Bash", command=command))]).current_turn.events
    assert asked_this_turn(events) == expected


def test_asked_this_turn_combines_ask_tools_and_board_pushes() -> None:
    events = fixture_session(
        [
            T.assistant(T.tool("AskUserQuestion", questions=[{"question": "Ship now?"}])),
            T.assistant(T.tool("ExitPlanMode")),
            T.assistant(T.tool("Execute", command="cc-present push --session s --doc d")),
            T.assistant(T.tool("Read", file_path="cc-present push")),
        ]
    ).current_turn.events
    assert asked_this_turn(events) == [
        "Ship now?",
        "a plan submitted for approval with ExitPlanMode",
        "a cc-present board push",
    ]


@pytest.mark.parametrize(("command", "expected"), BOARD_COMMAND_CASES)
def test_narrate_then_wait_passes_board_pushes_to_decide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, expected: list[str]
) -> None:
    session = fixture_session(
        [
            T.user("status?"),
            T.assistant(T.tool("Bash", command=command)),
            T.assistant("Still yours to decide: the pool PRs."),
        ]
    )
    ctx = build_ctx(transcript=session, session_dir=tmp_path)
    decide = MagicMock(return_value=Decision(BLOCKING, "jev-1.13.0", 0, 0.0))
    monkeypatch.setattr(ctx, "decide", decide)
    result = narrate_then_wait(make_event(StopEvent, {}, ctx=ctx))
    assert result is not None
    assert result.action is Action.warn
    assert result.message == NARRATE_MESSAGE
    assert result.message == (
        "Your closing message leaves something waiting on the user in prose. "
        "Put it on the board with `cc-present`, ask it with `AskUserQuestion` only when nothing else is in flight, "
        "or state what it waits on and who is producing it."
    )
    state, questions = decide.call_args.args
    assert questions.keys() == NARRATE_QUESTIONS.keys()
    assert state["asked_with_tool_this_turn"] == expected


def test_narrate_then_wait_ignores_board_pushes_from_earlier_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = fixture_session(
        [
            T.user("first turn"),
            T.assistant(T.tool("Bash", command="cc-present push --session s --doc d")),
            T.assistant("Put it on the board."),
            T.user("second turn"),
            T.assistant("Still yours to decide: the pool PRs."),
        ]
    )
    ctx = build_ctx(transcript=session, session_dir=tmp_path)
    decide = MagicMock(return_value=Decision(BLOCKING, "jev-1.13.0", 0, 0.0))
    monkeypatch.setattr(ctx, "decide", decide)
    narrate_then_wait(make_event(StopEvent, {}, ctx=ctx))
    state, _ = decide.call_args.args
    assert state["asked_with_tool_this_turn"] == []


def test_narrate_then_wait_warns_on_every_turn_that_narrates_a_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = registered_narrate_gate()
    first_turn = [T.user("status?"), T.assistant("Still yours to decide: the pool PRs.")]
    later_turn = [
        *first_turn,
        T.user("and now?"),
        T.assistant("Holding for your pick: rebase onto dev or cherry-pick the fix?"),
    ]
    for lines in (first_turn, later_turn):
        ctx = build_ctx(transcript=fixture_session(lines), session_dir=tmp_path)
        monkeypatch.setattr(ctx, "decide", MagicMock(return_value=Decision(BLOCKING, "jev-1.13.0", 0, 0.0)))
        result = execute_hook(gate, make_event(StopEvent, {}, ctx=ctx), tmp_path)
        assert result is not None
        assert result.action is Action.warn
