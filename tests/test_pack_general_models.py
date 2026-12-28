from __future__ import annotations

import importlib
import sys
from typing import TYPE_CHECKING, Any

from captain_hook.context import HookContext
from captain_hook.dispatch import dispatch
from captain_hook.events import PreToolUseEvent
from captain_hook.primitives.llm import NudgeVerdict
from captain_hook.types import Event
from tests.helpers import build_ctx

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

MODELS_MODULE = "captain_hook.builtin_packs.general.hooks.models"
REVIEW_ROUTING_MESSAGE_MAX_BYTES = 256


def load_models() -> None:
    if (module := sys.modules.get(MODELS_MODULE)) is not None:
        importlib.reload(module)
    else:
        importlib.import_module(MODELS_MODULE)


def spawn_event(tool_input: dict[str, Any], *, session_dir: Path, agent_id: str | None = None) -> PreToolUseEvent:
    raw: dict[str, Any] = {"tool_name": "Agent", "tool_input": tool_input}
    if agent_id is not None:
        raw["agent_id"] = agent_id
    return PreToolUseEvent(_raw=raw, ctx=build_ctx(session_dir=session_dir))


def test_recon_spawns_rewrite_without_notice(tmp_path: Path) -> None:
    load_models()
    session_dir = tmp_path / "session"

    for tool_input in (
        {"subagent_type": "Explore", "prompt": "find models.py"},
        {"subagent_type": "claude-code-guide", "prompt": "explain hooks"},
    ):
        result = dispatch(Event.PreToolUse, spawn_event(tool_input, session_dir=session_dir), session_dir=session_dir)
        assert isinstance(result, dict)
        out = result["hookSpecificOutput"]
        assert out["updatedInput"]["model"] == "sonnet"
        assert "additionalContext" not in out


def test_review_routing_spawn_warns_once_per_agent_with_one_judge_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_models()
    session_dir = tmp_path / "session"
    review_calls = 0

    def fake_decide_verdict(
        self: HookContext, instructions: str, state: str, response_model: type[Any], **kwargs: Any
    ) -> NudgeVerdict:
        nonlocal review_calls
        if "runs code/diff review" not in instructions:
            return NudgeVerdict(fire=False, reasoning="non-review hook")
        review_calls += 1
        return NudgeVerdict(fire=True, reasoning="route to codex")

    monkeypatch.setattr(HookContext, "decide_verdict", fake_decide_verdict)
    prompt = {"prompt": "Review the diff for correctness and concurrency issues"}

    first = dispatch(Event.PreToolUse, spawn_event(prompt, session_dir=session_dir), session_dir=session_dir)
    assert isinstance(first, dict)
    notice = first["hookSpecificOutput"]["additionalContext"]
    assert "codex:codex-wrapper" in notice
    assert 0 < len(notice.encode("utf-8")) <= REVIEW_ROUTING_MESSAGE_MAX_BYTES

    repeat = dispatch(Event.PreToolUse, spawn_event(prompt, session_dir=session_dir), session_dir=session_dir)
    assert repeat is None
    assert review_calls == 1

    teammate = dispatch(
        Event.PreToolUse,
        spawn_event(prompt, session_dir=session_dir, agent_id="tm1"),
        session_dir=session_dir,
    )
    assert isinstance(teammate, dict)
    assert teammate["hookSpecificOutput"]["additionalContext"] == notice
    assert review_calls == 2
