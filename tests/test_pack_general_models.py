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
    from types import ModuleType

    import pytest

MODELS_MODULE = "captain_hook.builtin_packs.general.hooks.models"
RECON_MODEL_NOTE_MAX_BYTES = 128
REVIEW_ROUTING_MESSAGE_MAX_BYTES = 256


def load_models() -> ModuleType:
    if (module := sys.modules.get(MODELS_MODULE)) is not None:
        return importlib.reload(module)
    return importlib.import_module(MODELS_MODULE)


def spawn_event(tool_input: dict[str, Any], *, session_dir: Path, agent_id: str | None = None) -> PreToolUseEvent:
    raw: dict[str, Any] = {"tool_name": "Agent", "tool_input": tool_input}
    if agent_id is not None:
        raw["agent_id"] = agent_id
    return PreToolUseEvent(_raw=raw, ctx=build_ctx(session_dir=session_dir))


def test_pin_recon_model_dedupes_notice_and_keeps_model_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = load_models()
    session_a = tmp_path / "session-a"
    session_b = tmp_path / "session-b"

    first = dispatch(
        Event.PreToolUse,
        spawn_event({"subagent_type": "Explore", "prompt": "find models.py"}, session_dir=session_a),
        session_dir=session_a,
    )
    assert isinstance(first, dict)
    first_out = first["hookSpecificOutput"]
    assert first_out["updatedInput"]["model"] == "sonnet"
    assert first_out["additionalContext"] == models.RECON_MODEL_NOTE
    assert 0 < len(first_out["additionalContext"].encode("utf-8")) <= RECON_MODEL_NOTE_MAX_BYTES

    for tool_input, agent_id in (
        ({"subagent_type": "Explore", "prompt": "find dispatch.py"}, None),
        ({"subagent_type": "claude-code-guide", "prompt": "explain hooks"}, "tm1"),
    ):
        repeat = dispatch(
            Event.PreToolUse,
            spawn_event(tool_input, session_dir=session_a, agent_id=agent_id),
            session_dir=session_a,
        )
        assert isinstance(repeat, dict)
        repeat_out = repeat["hookSpecificOutput"]
        assert repeat_out["updatedInput"]["model"] == "sonnet"
        assert "additionalContext" not in repeat_out

    other_session = dispatch(
        Event.PreToolUse,
        spawn_event({"subagent_type": "Explore", "prompt": "find models.py"}, session_dir=session_b),
        session_dir=session_b,
    )
    assert isinstance(other_session, dict)
    other_out = other_session["hookSpecificOutput"]
    assert other_out["updatedInput"]["model"] == "sonnet"
    assert other_out["additionalContext"] == models.RECON_MODEL_NOTE

    changed_note = "Recon subagents run on sonnet. Pinned `model='sonnet'` (updated)."
    monkeypatch.setattr(models, "RECON_MODEL_NOTE", changed_note)

    changed = dispatch(
        Event.PreToolUse,
        spawn_event({"subagent_type": "Explore", "prompt": "find state.py"}, session_dir=session_a),
        session_dir=session_a,
    )
    assert isinstance(changed, dict)
    changed_out = changed["hookSpecificOutput"]
    assert changed_out["updatedInput"]["model"] == "sonnet"
    assert changed_out["additionalContext"] == changed_note
    assert len(changed_out["additionalContext"].encode("utf-8")) <= RECON_MODEL_NOTE_MAX_BYTES

    changed_repeat = dispatch(
        Event.PreToolUse,
        spawn_event({"subagent_type": "Explore", "prompt": "find session.py"}, session_dir=session_a),
        session_dir=session_a,
    )
    assert isinstance(changed_repeat, dict)
    changed_repeat_out = changed_repeat["hookSpecificOutput"]
    assert changed_repeat_out["updatedInput"]["model"] == "sonnet"
    assert "additionalContext" not in changed_repeat_out


def test_review_routing_spawn_dedupes_codex_route_notice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    models = load_models()
    session_a = tmp_path / "session-a"
    session_b = tmp_path / "session-b"
    should_fire = False
    review_calls = 0

    def fake_decide_verdict(
        self: HookContext, instructions: str, state: str, response_model: type[Any], **kwargs: Any
    ) -> NudgeVerdict:
        nonlocal review_calls
        if "runs code/diff review" not in instructions:
            return NudgeVerdict(fire=False, reasoning="non-review hook")
        review_calls += 1
        return NudgeVerdict(fire=should_fire, reasoning="route to codex")

    monkeypatch.setattr(HookContext, "decide_verdict", fake_decide_verdict)
    prompt = {"prompt": "Review the diff for correctness and concurrency issues"}

    skipped = dispatch(
        Event.PreToolUse,
        spawn_event(prompt, session_dir=session_a),
        session_dir=session_a,
    )
    assert skipped is None
    assert review_calls == 1

    should_fire = True
    first = dispatch(
        Event.PreToolUse,
        spawn_event(prompt, session_dir=session_a),
        session_dir=session_a,
    )
    assert isinstance(first, dict)
    first_notice = first["hookSpecificOutput"]["additionalContext"]
    assert first_notice == models.REVIEW_ROUTING_MESSAGE
    assert 0 < len(first_notice.encode("utf-8")) <= REVIEW_ROUTING_MESSAGE_MAX_BYTES
    assert review_calls == 2

    for agent_id in (None, "tm1"):
        repeat = dispatch(
            Event.PreToolUse,
            spawn_event(prompt, session_dir=session_a, agent_id=agent_id),
            session_dir=session_a,
        )
        assert repeat is None
    assert review_calls == 4

    other_session = dispatch(
        Event.PreToolUse,
        spawn_event(prompt, session_dir=session_b),
        session_dir=session_b,
    )
    assert isinstance(other_session, dict)
    assert other_session["hookSpecificOutput"]["additionalContext"] == models.REVIEW_ROUTING_MESSAGE
    assert review_calls == 5

    changed_notice = "Code review and bug diagnosis route to gpt-6.1-sol via `codex:codex-wrapper`."
    monkeypatch.setattr(models, "REVIEW_ROUTING_MESSAGE", changed_notice)

    changed = dispatch(
        Event.PreToolUse,
        spawn_event(prompt, session_dir=session_a),
        session_dir=session_a,
    )
    assert isinstance(changed, dict)
    assert changed["hookSpecificOutput"]["additionalContext"] == changed_notice
    assert len(changed["hookSpecificOutput"]["additionalContext"].encode("utf-8")) <= REVIEW_ROUTING_MESSAGE_MAX_BYTES
    assert review_calls == 6

    changed_repeat = dispatch(
        Event.PreToolUse,
        spawn_event(prompt, session_dir=session_a),
        session_dir=session_a,
    )
    assert changed_repeat is None
    assert review_calls == 7
