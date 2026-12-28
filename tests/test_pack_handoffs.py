from __future__ import annotations

import json
from pathlib import Path

import pytest
from loguru import logger

from captain_hook import T
from captain_hook.builtin_packs.steering.hooks import handoffs
from captain_hook.testing.helpers import fixture_line, mock_tool_event
from captain_hook.testing.snapshots import fixture_transcript

TYPED = {"promptSource": "typed", "entrypoint": "cli"}
BILLING = "the billing service has to log in json, all of it"
GOAL = 'A session-scoped Stop hook is now active with condition: "move every repo to json logs"'


def notices(n: int) -> list[dict[str, object]]:
    return [
        T.user(f"<task-notification><summary>build {n} passed</summary></task-notification>", promptSource="system"),
        T.user(f'<teammate-message teammate_id="lead">move repo {n} to json logs</teammate-message>', isMeta=True),
        T.user(GOAL, isMeta=True),
        T.user("Goal set: move every repo to json logs", promptSource="system"),
    ]


def traffic(size: int) -> list[dict[str, object]]:
    chunk = "x" * 64_000
    return [row for _ in range(size // len(chunk) + 1) for row in T.tool_turn("Bash", command="make", result=chunk)]


def hand_off(tmp_path: Path, rows: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch) -> tuple[object, str]:
    path = tmp_path / "session.jsonl"
    path.write_text("".join(json.dumps(fixture_line(i, row)) + "\n" for i, row in enumerate(rows)))
    evt = mock_tool_event(
        "SendMessage",
        tool_input={"to": "logs", "message": "Billing first, then the recipe-site repo."},
        transcript=fixture_transcript(path),
    )
    prompts: list[str] = []

    def judged(prompt: object, **_: object) -> handoffs.OrderReading:
        prompts.append(str(prompt).split("</examples>")[1])
        past = {"name": "the recipe site", "words": "then the recipe-site repo", "relation": "stretched"}
        return handoffs.OrderReading.model_validate({"now": "billing", "later": "", "things": [past]})

    monkeypatch.setattr(evt.ctx, "call_llm", judged)
    return handoffs.order_past_the_users_words(evt), "".join(prompts)


def test_words_behind_more_than_a_tail_of_agent_traffic_are_judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [T.assistant("Which services?"), T.user(BILLING, **TYPED), *traffic(5 * 1024 * 1024)]
    result, prompt = hand_off(tmp_path, [*rows, *(row for n in range(20) for row in notices(n))], monkeypatch)
    assert result is not None
    assert "then the recipe-site repo" in result.message
    assert f"ends: Which services?]\n{BILLING}" in prompt
    assert not [text for text in ("task-notification", "teammate-message", "Goal set", "Stop hook") if text in prompt]


def test_the_last_twelve_typed_messages_are_read_oldest_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [row for n in range(15) for row in (T.user(f"typed message {n:02}", **TYPED), *notices(n))]
    _, prompt = hand_off(tmp_path, rows, monkeypatch)
    assert [n for n in range(15) if f"typed message {n:02}" in prompt] == list(range(3, 15))
    assert prompt.index("typed message 03") < prompt.index("typed message 14")


@pytest.mark.parametrize(
    ("rows", "warned"),
    [
        ([T.user("<pasted_content>a log</pasted_content>", **TYPED)], 1),
        (notices(1), 0),
    ],
    ids=["typed-but-unread", "nobody-typed"],
)
def test_a_session_whose_typed_messages_all_go_unread_logs_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, object]], warned: int
) -> None:
    lines: list[str] = []
    sink = logger.add(lines.append, level="WARNING", filter=lambda record: "goes unjudged" in record["message"])
    try:
        assert hand_off(tmp_path, rows, monkeypatch) == (None, "")
    finally:
        logger.remove(sink)
    assert len(lines) == warned
