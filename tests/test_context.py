from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from cc_transcript.ids import SessionId
from pydantic import BaseModel

from captain_hook import T
from captain_hook.context import HookContext
from captain_hook.session import (
    STALE_AGE_SECONDS,
    SessionStore,
    cleanup_stale,
    ensure_session,
    state_root,
)
from captain_hook.turn import Turn
from tests.helpers import tool_payload


class MyModel(BaseModel):
    name: str
    value: int


SESSION_ID = "11111111-2222-3333-4444-555555555555"


def age_dir(path: Path, *, seconds: int) -> None:
    stale = time.time() - seconds
    os.utime(path, (stale, stale))


class TestSessionManagement:
    def test_ensure_session_creates_directory_keyed_by_session_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CAPTAIN_HOOK_STATE_DIR", str(tmp_path))

        sd = ensure_session(SessionId(SESSION_ID))
        assert sd.is_dir()
        assert sd.name == SESSION_ID
        assert sd.parent.name == "sessions"
        assert list(sd.iterdir()) == []

    @pytest.fixture
    def discovery_client(self):
        from captain_hook.snapshots.client import CURRENT_CLIENT
        from tests.snapshot_discovery_helpers import DiscoveryClient

        client = DiscoveryClient()
        token = CURRENT_CLIENT.set(client)
        try:
            yield client
        finally:
            CURRENT_CLIENT.reset(token)

    def test_cleanup_stale_removes_old_dir_without_transcript(self, tmp_path, monkeypatch, discovery_client):
        monkeypatch.setenv("CAPTAIN_HOOK_STATE_DIR", str(tmp_path))
        sd = ensure_session(SessionId(SESSION_ID))
        age_dir(sd, seconds=STALE_AGE_SECONDS + 60)
        cleanup_stale()
        assert not sd.exists()

    def test_cleanup_stale_preserves_recent_dir(self, tmp_path, monkeypatch, discovery_client):
        monkeypatch.setenv("CAPTAIN_HOOK_STATE_DIR", str(tmp_path))
        sd = ensure_session(SessionId(SESSION_ID))
        cleanup_stale()
        assert sd.is_dir()
        assert discovery_client.requests == []

    def test_cleanup_stale_preserves_old_dir_with_living_transcript(self, tmp_path, monkeypatch, discovery_client):
        from cc_transcript.codex import sessions_root
        from cc_transcript.discovery import CLAUDE_PROJECTS_DIR

        monkeypatch.setenv("CAPTAIN_HOOK_STATE_DIR", str(tmp_path))
        sd = ensure_session(SessionId(SESSION_ID))
        age_dir(sd, seconds=STALE_AGE_SECONDS + 60)
        discovery_client.results[SESSION_ID] = tmp_path / "sleeping.jsonl"
        cleanup_stale()
        assert sd.is_dir()
        assert discovery_client.requests[0]["roots"] == [str(CLAUDE_PROJECTS_DIR), str(sessions_root())]
        assert discovery_client.released == []

    def test_cleanup_stale_searches_a_living_transcript_once_per_window(self, tmp_path, monkeypatch, discovery_client):
        monkeypatch.setenv("CAPTAIN_HOOK_STATE_DIR", str(tmp_path))
        sd = ensure_session(SessionId(SESSION_ID))
        age_dir(sd, seconds=STALE_AGE_SECONDS + 60)
        discovery_client.results[SESSION_ID] = tmp_path / "sleeping.jsonl"
        cleanup_stale()
        cleanup_stale()
        assert sd.is_dir()
        assert [request["session_ids"] for request in discovery_client.requests] == [[SESSION_ID]]

    def test_cleanup_stale_excludes_current_session(self, tmp_path, monkeypatch, discovery_client):
        monkeypatch.setenv("CAPTAIN_HOOK_STATE_DIR", str(tmp_path))
        current = ensure_session(SessionId(SESSION_ID))
        other = ensure_session(SessionId("99999999-8888-7777-6666-555555555555"))
        age_dir(current, seconds=STALE_AGE_SECONDS + 60)
        age_dir(other, seconds=STALE_AGE_SECONDS + 60)
        cleanup_stale(exclude=SessionId(SESSION_ID))
        assert current.is_dir()
        assert not other.exists()
        assert discovery_client.requests[0]["session_ids"] == [other.name]

    def test_cleanup_stale_keeps_refreshed_directory(self, tmp_path, monkeypatch, discovery_client):
        monkeypatch.setenv("CAPTAIN_HOOK_STATE_DIR", str(tmp_path))
        sd = ensure_session(SessionId(SESSION_ID))
        age_dir(sd, seconds=STALE_AGE_SECONDS + 60)
        discovery_client.after_page = lambda: os.utime(sd, None)
        cleanup_stale()
        assert sd.is_dir()

    def test_cleanup_stale_does_not_delete_before_all_batches_complete(self, tmp_path, monkeypatch, discovery_client):
        from captain_hook.snapshots.client import EvidenceIncomplete

        monkeypatch.setenv("CAPTAIN_HOOK_STATE_DIR", str(tmp_path))
        dirs = [ensure_session(SessionId(f"session-{i}")) for i in range(257)]
        for sd in dirs:
            age_dir(sd, seconds=STALE_AGE_SECONDS + 60)
        discovery_client.after_page = lambda: discovery_client.results.update({sd.name: "incomplete" for sd in dirs})
        with pytest.raises(EvidenceIncomplete):
            cleanup_stale()
        assert all(sd.is_dir() for sd in dirs)
        assert [len(request["session_ids"]) for request in discovery_client.requests] == [257]

    def test_cleanup_stale_has_production_call_site(self) -> None:
        import re

        import captain_hook

        pkg = Path(captain_hook.__file__).parent
        call = re.compile(r"(?<!def )\bcleanup_stale\s*\(")
        sites = [
            f"{p.relative_to(pkg)}:{i}"
            for p in pkg.rglob("*.py")
            for i, line in enumerate(p.read_text().splitlines(), 1)
            if call.search(line)
        ]
        assert sites, "cleanup_stale must be called from production code, not only tests"

    def test_dispatch_event_reaps_stale_on_session_start_after_the_reply(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, discovery_client
    ) -> None:
        from captain_hook.cli import dispatch_event
        from captain_hook.types import Event

        monkeypatch.setenv("CAPTAIN_HOOK_STATE_DIR", str(tmp_path))
        monkeypatch.setattr("captain_hook.cli.dispatch_update", lambda: None)

        current = ensure_session(SessionId(SESSION_ID))
        foreign = ensure_session(SessionId("99999999-8888-7777-6666-555555555555"))
        age_dir(current, seconds=STALE_AGE_SECONDS + 60)
        age_dir(foreign, seconds=STALE_AGE_SECONDS + 60)

        _, background = dispatch_event(
            tmp_path,
            Event.SessionStart,
            {"session_id": SESSION_ID, "source": "startup"},
            session_dir=current,
        )
        assert foreign.is_dir()
        background()
        assert current.is_dir()
        assert not foreign.exists()

    def test_dispatch_event_skips_reaping_on_non_session_start(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from captain_hook.cli import dispatch_event
        from captain_hook.types import Event

        monkeypatch.setenv("CAPTAIN_HOOK_STATE_DIR", str(tmp_path))

        foreign = ensure_session(SessionId("99999999-8888-7777-6666-555555555555"))
        age_dir(foreign, seconds=STALE_AGE_SECONDS + 60)

        _, background = dispatch_event(
            tmp_path,
            Event.PreToolUse,
            tool_payload("Bash", session_id=SESSION_ID, command="echo hi"),
            session_dir=None,
        )
        background()
        assert foreign.is_dir()

    def test_atomic_write_produces_valid_json(self, tmp_path: Path) -> None:
        store = SessionStore(tmp_path)
        slot = store[MyModel]
        slot.set(MyModel(name="test", value=42))

        content = slot.path.read_text()
        parsed = json.loads(content)
        assert parsed["name"] == "test"
        assert parsed["value"] == 42

    def test_session_slot_creates_parent_dirs(self, tmp_path: Path) -> None:
        nested = tmp_path / "deep" / "nested" / "dir"
        store = SessionStore(nested)
        slot = store[MyModel]
        slot.set(MyModel(name="test", value=1))
        assert slot.get() == MyModel(name="test", value=1)


class TestContextCaching:
    def test_turn_cached(self) -> None:
        transcript = MagicMock()
        turn_mock = MagicMock()
        transcript.current_turn = turn_mock
        ctx = HookContext(session=SessionStore(None), transcript=transcript, settings=None)
        assert ctx.turn is ctx.turn
        assert isinstance(ctx.turn, Turn)
        assert ctx.turn.turns is turn_mock.turns
        assert ctx.turn.path is turn_mock.path

    def test_prior_cached(self) -> None:
        transcript = MagicMock()
        prior_mock = MagicMock()
        transcript.prior.return_value = prior_mock
        ctx = HookContext(session=SessionStore(None), transcript=transcript, settings=None)
        assert ctx.prior is prior_mock
        assert ctx.prior is ctx.prior


class TestTurnMatches:
    def test_regex_against_opening_prompt(self) -> None:
        from tests.helpers import make_transcript

        transcript = make_transcript(T.user("Re-enter plan mode, don't do any more work."))
        ctx = HookContext(session=SessionStore(None), transcript=transcript, settings=None)
        assert ctx.turn.matches(r"plan mode") is True
        assert ctx.turn.matches(r"\bdeploy\b") is False


class TestNlpEscapeHatch:
    def test_regex(self) -> None:
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        assert ctx.nlp("Stop ALL work", r"\bstop\b") is True
        assert ctx.nlp("keep going", r"\bstop\b") is False


class TestCallCli:
    def test_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        result = ctx.call_cli(["echo", "hello"])
        assert "hello" in result

    def test_raises_on_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        with pytest.raises(subprocess.CalledProcessError) as exc_info:
            ctx.call_cli(["false"])
        assert exc_info.value.returncode != 0

    def test_failure_attaches_stderr_as_note(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        with pytest.raises(subprocess.CalledProcessError) as exc_info:
            ctx.call_cli(["sh", "-c", "echo Invalid API key >&2; exit 1"])
        assert "Invalid API key" in exc_info.value.stderr
        assert any("Invalid API key" in note for note in getattr(exc_info.value, "__notes__", []))

    def test_failure_attaches_stdout_as_note(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        with pytest.raises(subprocess.CalledProcessError) as exc_info:
            ctx.call_cli(["sh", "-c", "echo partial-output; exit 2"])
        assert any("partial-output" in note for note in getattr(exc_info.value, "__notes__", []))

    def test_throw_false_returns_none_on_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        assert ctx.call_cli(["false"], throw=False) is None

    @pytest.mark.parametrize(
        ("side_effect", "argv"),
        [
            pytest.param(
                FileNotFoundError(2, "No such file or directory", "nope"),
                ["nope"],
                id="returns_none_on_missing_executable",
            ),
            pytest.param(
                subprocess.TimeoutExpired(cmd=["sleep"], timeout=1),
                ["sleep", "5"],
                id="returns_none_on_timeout",
            ),
        ],
    )
    def test_throw_false_returns_none(
        self, side_effect: Exception, argv: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        with patch("spawnllm.proc.run_cli", side_effect=side_effect):
            assert ctx.call_cli(argv, throw=False) is None

    def test_throw_false_returns_output_on_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        result = ctx.call_cli(["echo", "hello"], throw=False)
        assert result is not None
        assert "hello" in result

    @pytest.mark.parametrize(
        ("side_effect", "exc_type", "argv"),
        [
            pytest.param(
                subprocess.TimeoutExpired(cmd=["sleep"], timeout=1),
                subprocess.TimeoutExpired,
                ["sleep", "5"],
                id="raises_on_timeout",
            ),
            pytest.param(
                FileNotFoundError(2, "No such file or directory", "nope"),
                FileNotFoundError,
                ["nope"],
                id="raises_on_missing_executable",
            ),
        ],
    )
    def test_throw_true_raises(
        self,
        side_effect: Exception,
        exc_type: type[Exception],
        argv: list[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        with patch("spawnllm.proc.run_cli", side_effect=side_effect):
            with pytest.raises(exc_type):
                ctx.call_cli(argv)

    def test_uses_project_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
        monkeypatch.delenv("FACTORY_PROJECT_DIR", raising=False)
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        result = ctx.call_cli(["pwd"])
        assert result.strip() == str(tmp_path)

    def test_uses_factory_project_dir_fallback(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
        monkeypatch.setenv("FACTORY_PROJECT_DIR", str(tmp_path))
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        result = ctx.call_cli(["pwd"])
        assert result.strip() == str(tmp_path)


MODEL_REJECTION = (
    'codex exited 1: ERROR: {"type":"error","status":400,"error":{"type":"invalid_request_error",'
    '"message":"The \'gpt-5.4-mini\' model is not supported when using Codex with a ChatGPT account."}}'
)
CODEX = MagicMock(provider="codex", resolve_model=lambda model: {"small": "gpt-5.4-mini:low"}.get(model, model))
CLAUDE = MagicMock(provider="claude", resolve_model=lambda model: {"small": "claude-haiku-4-5"}.get(model, model))


class TestCallLlm:
    @pytest.fixture(autouse=True)
    def ready_backend(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("spawnllm.select_backend", lambda **_: CLAUDE)

    def test_rejected_model_fails_fast_while_the_same_backend_serves_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from spawnllm import BackendCallError

        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        monkeypatch.setattr("captain_hook.context.READY_BACKEND_TTL_SECONDS", 0.0)
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        selected = [CODEX]

        with (
            patch("spawnllm.select_backend", side_effect=lambda **_: selected[0]),
            patch("spawnllm.call_sync", side_effect=BackendCallError(MODEL_REJECTION)) as rejected,
        ):
            for _ in range(3):
                with pytest.raises(BackendCallError, match="not supported"):
                    ctx.call_llm("test prompt", model="small")
            assert rejected.call_count == 1

        with (
            patch("spawnllm.select_backend", side_effect=lambda **_: selected[0]),
            patch("spawnllm.call_sync", return_value="ok") as served,
        ):
            assert ctx.call_llm("test prompt", model="large") == "ok"
            selected[0] = CLAUDE
            assert ctx.call_llm("test prompt", model="small") == "ok"
        assert served.call_count == 2

    def test_a_rejection_quoted_in_the_prompt_echo_is_not_remembered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from spawnllm import BackendCallError

        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        echoed = BackendCallError(
            f"codex exited 1: <task>\n{MODEL_REJECTION.partition(': ')[2]}\n</task>\nstream disconnected"
        )

        with (
            patch("spawnllm.select_backend", return_value=CODEX),
            patch("spawnllm.call_sync", side_effect=echoed),
            pytest.raises(BackendCallError),
        ):
            ctx.call_llm("test prompt")
        with patch("spawnllm.call_sync", return_value="ok"):
            assert ctx.call_llm("test prompt") == "ok"

    def test_transient_failure_is_not_remembered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from spawnllm import BackendCallError

        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)

        with (
            patch("spawnllm.select_backend", return_value=CODEX),
            patch("spawnllm.call_sync", side_effect=BackendCallError('codex exited 1: {"status":503}')),
            pytest.raises(BackendCallError),
        ):
            ctx.call_llm("test prompt")
        with patch("spawnllm.call_sync", return_value="ok"):
            assert ctx.call_llm("test prompt") == "ok"

    def test_backend_selection_is_probed_once_per_ttl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        clock = [1000.0]
        monkeypatch.setattr("captain_hook.context.time.monotonic", lambda: clock[0])

        with (
            patch("spawnllm.select_backend", return_value=CLAUDE) as select,
            patch("spawnllm.call_sync", return_value="ok") as served,
        ):
            for _ in range(3):
                assert ctx.call_llm("test prompt") == "ok"
            assert select.call_count == 1
            clock[0] += 301.0
            assert ctx.call_llm("test prompt") == "ok"
            assert select.call_count == 2
        assert all(call.kwargs["backend"] is CLAUDE for call in served.call_args_list)

    def test_an_unavailable_backend_is_probed_again_next_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from spawnllm import BackendUnavailable

        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)

        with (
            patch("spawnllm.select_backend", side_effect=[BackendUnavailable("none"), CLAUDE]) as select,
            patch("spawnllm.call_sync", return_value="ok"),
        ):
            with pytest.raises(BackendUnavailable):
                ctx.call_llm("test prompt")
            assert ctx.call_llm("test prompt") == "ok"
        assert select.call_count == 2

    def test_dispatch_forwards_specialty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)

        with patch("spawnllm.call_sync", return_value="mocked response") as mock_call:
            result = ctx.call_llm("test prompt", specialty="review")
        assert result == "mocked response"
        assert mock_call.call_args.kwargs["specialty"] == "review"
        assert mock_call.call_args.kwargs["cwd"] == "/tmp"

    def test_default_judge_is_luna_at_low_effort(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from spawnllm import LlmBackends

        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)

        with patch("spawnllm.call_sync", return_value="ok") as mock_call:
            ctx.call_llm("test prompt")
        specialty, model = mock_call.call_args.kwargs["specialty"], mock_call.call_args.kwargs["model"]
        assert (specialty, model) == ("review", "small")
        assert LlmBackends.for_specialty(specialty).resolve_model(model) == "gpt-6-luna:low"

    @pytest.mark.parametrize(
        ("deadline_unix_ms", "expected"),
        [
            pytest.param(0, 180, id="unbounded"),
            pytest.param(1_012_500, 12, id="clamped-to-deadline"),
            pytest.param(1_900_000, 180, id="deadline-beyond-timeout"),
        ],
    )
    def test_timeout_is_clamped_to_the_request_deadline(
        self, monkeypatch: pytest.MonkeyPatch, deadline_unix_ms: int, expected: int
    ) -> None:
        from types import SimpleNamespace

        from captain_hook.util import reqenv

        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        monkeypatch.setattr(reqenv, "time", SimpleNamespace(time=lambda: 1_000.0))
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        overrides = reqenv.RequestOverrides(
            env={}, cwd="/tmp", client_ppid=1, session_id="s", deadline_unix_ms=deadline_unix_ms
        )

        with reqenv.use_request(overrides), patch("spawnllm.call_sync", return_value="ok") as mock_call:
            ctx.call_llm("test prompt")
        assert mock_call.call_args.kwargs["timeout"] == expected

    def test_evidence_false_skips_the_preparation_release(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        prepared: list[str] = []
        monkeypatch.setattr(HookContext, "release_preparation", lambda self, prompt: prepared.append(prompt))
        with patch("spawnllm.select_backend", return_value=CLAUDE), patch("spawnllm.call_sync", return_value="ok"):
            assert ctx.call_llm("test prompt", evidence=False) == "ok"
            assert ctx.call_llm("test prompt") == "ok"
        assert prepared == ["test prompt"]
        assert ctx.prepared_evidence is None

    def test_a_deadline_passed_after_backend_selection_makes_no_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        from captain_hook import context
        from captain_hook.util import reqenv

        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        clock = [1_000.0]
        monkeypatch.setattr(reqenv, "time", SimpleNamespace(time=lambda: clock[0]))

        def slow_selection(specialty: object, model: object) -> MagicMock:
            clock[0] += 5.0
            return CLAUDE

        monkeypatch.setattr(context, "ready_backend", slow_selection)
        overrides = reqenv.RequestOverrides(
            env={}, cwd="/tmp", client_ppid=1, session_id="s", deadline_unix_ms=1_001_000
        )
        with (
            reqenv.use_request(overrides),
            patch("spawnllm.call_sync") as served,
            patch("spawnllm.run_sync") as ran,
            pytest.raises(TimeoutError, match="deadline passed before the model call"),
        ):
            ctx.call_llm("test prompt", attempts=1)
        assert served.call_count == 0
        assert ran.call_count == 0

    def test_an_abandoned_hook_never_starts_a_call(self, monkeypatch: pytest.MonkeyPatch) -> None:

        from captain_hook.util import reqenv

        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        flag = reqenv.Cutoff()
        flag.set()

        with reqenv.abandonable(flag), patch("spawnllm.call_sync") as llm, patch("spawnllm.proc.run_cli") as cli:
            with pytest.raises(reqenv.Abandoned):
                ctx.call_llm("test prompt")
            with pytest.raises(reqenv.Abandoned):
                ctx.call_cli(["git", "status"])
        llm.assert_not_called()
        cli.assert_not_called()

    def test_forwards_an_explicit_backend(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)

        with patch("spawnllm.call_sync", return_value="ok") as mock_call:
            ctx.call_llm("test prompt", backend=CODEX)
        assert mock_call.call_args.kwargs["backend"] is CODEX

    def test_general_forwards_specialty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)

        with patch("spawnllm.call_sync", return_value="mocked response") as mock_call:
            result = ctx.call_llm("test prompt", specialty="general")
        assert result == "mocked response"
        assert mock_call.call_args.kwargs["specialty"] == "general"

    def test_with_transcript(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from captain_hook.testing.helpers import fixture_session

        transcript = fixture_session([T.user("transcript content here")])
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=transcript, settings=None)

        with patch("spawnllm.call_sync", return_value="mocked") as mock_call:
            ctx.call_llm("analyze this", transcript=True)
        prompt = mock_call.call_args.args[0]
        assert "transcript content here" in prompt
        assert "<task>" in prompt
        assert "<transcript>" in prompt  # transcript is wrapped (this fixture has no path → bare tag)

    def test_transcript_block_does_not_advertise_live_path(self) -> None:
        from pathlib import Path

        from captain_hook.testing.helpers import fixture_session

        with_path = HookContext(
            session=SessionStore(None),
            transcript=fixture_session([T.user("hi")], path=Path("/p/sess.jsonl")),
            settings=None,
        )
        block = with_path.transcript_block()
        assert block.startswith("<transcript>\n")
        assert "/p/sess.jsonl" not in block
        assert block.endswith("</transcript>")

        no_path = HookContext(
            session=SessionStore(None),
            transcript=fixture_session([T.user("hi")]),
            settings=None,
        )
        assert no_path.transcript_block().startswith("<transcript>\n")

    def test_transcript_block_window_counts_messages_not_harness_noise(self) -> None:
        from captain_hook.testing.helpers import fixture_session

        hook_noise = [{"type": "attachment", "attachment": {"type": "hook_success", "content": "ok"}}] * 40
        queued = {
            "type": "attachment",
            "attachment": {
                "type": "queued_command",
                "prompt": "once you have the draft, send it",
                "commandMode": "prompt",
                "origin": {"kind": "human"},
            },
        }
        ctx = HookContext(
            session=SessionStore(None),
            transcript=fixture_session([T.user("post an ack in the thread"), *hook_noise, queued, *hook_noise]),
            settings=None,
        )
        assert ctx.transcript_block(window=2) == (
            "<transcript>\nuser: post an ack in the thread\nuser: once you have the draft, send it\n</transcript>"
        )

    def test_transcript_block_renders_tool_results_only_when_asked(self) -> None:
        from captain_hook.testing.helpers import fixture_session

        ctx = HookContext(
            session=SessionStore(None),
            transcript=fixture_session(
                [
                    T.user("post it"),
                    T.assistant(T.tool("Bash", id="b1", command="ls")),
                    T.user(T.result("a.py", of="b1")),
                    T.assistant(T.tool("Bash", id="b2", command="false")),
                    T.user(T.result("exit 1", of="b2", is_error=True)),
                ]
            ),
            settings=None,
        )
        assert ctx.transcript_block() == "<transcript>\nuser: post it\nls\nfalse\n</transcript>"
        assert ctx.transcript_block(tool_results=True) == (
            "<transcript>\nuser: post it\nls\nresult: Bash\n> a.py\nfalse\nfailed: Bash\n> exit 1\n</transcript>"
        )

    def test_transcript_block_renders_under_the_given_budget(self) -> None:
        from cc_transcript.render import Budget

        from captain_hook.testing.helpers import fixture_session

        ctx = HookContext(
            session=SessionStore(None),
            transcript=fixture_session([T.user("post it"), T.assistant(T.tool("Bash", id="b1", command="x" * 2_000))]),
            settings=None,
        )
        assert ctx.transcript_block() == f"<transcript>\nuser: post it\n{'x' * 1_500}…(+500ch)\n</transcript>"
        assert ctx.transcript_block(budget=Budget(tool_chars=2_000)) == (
            f"<transcript>\nuser: post it\n{'x' * 2_000}\n</transcript>"
        )

    def test_root_transcript_block_renders_the_lane_root_and_is_empty_outside_a_lane(self) -> None:
        from captain_hook.testing.helpers import fixture_session

        lane = fixture_session([T.user("<agent-message>post the fix</agent-message>")])
        root = fixture_session([T.user("first"), T.user("send it to the thread"), T.user("reply there without asking")])
        ctx = HookContext(session=SessionStore(None), transcript=lane, settings=None, root_transcript=root)
        assert ctx.root_transcript_block(window=2) == (
            "<root_transcript>\nuser: send it to the thread\n\nuser: reply there without asking\n</root_transcript>"
        )
        assert HookContext(session=SessionStore(None), transcript=lane, settings=None).root_transcript_block() == ""

    def test_root_excerpt_keeps_only_matching_events_from_the_root(self) -> None:
        from captain_hook.context import render_window
        from captain_hook.prompt import Prompt
        from captain_hook.testing.helpers import fixture_file, fixture_session
        from captain_hook.transcripts import root_excerpt

        chatter = [T.user(f"status {i}") for i in range(400)]
        root = fixture_file(
            [
                T.user("before"),
                T.user('Yes, post "this" exact text'),
                T.user("after"),
                *chatter,
                T.user("ship it — now"),
            ]
        )
        ctx = HookContext(
            session=SessionStore(None),
            transcript=fixture_session([T.user("lane brief")]),
            settings=None,
            root_path=root,
        )
        assert ctx.root_excerpt_block(['Yes, post "this" exact text']) == (
            '<root_excerpt>\nuser: before\n\nuser: Yes, post "this" exact text\n\n'
            "user: after\n\nuser: status 0\n</root_excerpt>"
        )
        assert ctx.root_excerpt_block(["never said"]) == ""
        assert "user: ship it — now" in ctx.root_excerpt_block(["ship it — now"])
        capped = root_excerpt(root, ["status"], around=0, limit=3)
        assert render_window(capped, window=None, tool_results=False, budget=None) == (
            "user: status 0\n\nuser: status 1\n\nuser: status 2\n\nuser: status 397\n\nuser: status 398\n\nuser: status 399"
        )
        asked = ctx.assemble_prompt(
            Prompt().system("judge"),
            (),
            {},
            transcript=5,
            tool_results=False,
            diff_text=None,
            root_excerpt=['Yes, post "this" exact text'],
        )
        assert asked.startswith("<root_excerpt>\nuser: before") and "status 7" not in asked
        outside = HookContext(session=SessionStore(None), transcript=ctx.transcript, settings=None)
        assert outside.root_excerpt(["x"]) is None

    def test_root_excerpt_scans_an_unchanged_transcript_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import captain_hook.transcripts as transcripts
        from captain_hook.testing.helpers import fixture_file, fixture_line

        root = fixture_file([T.user("ship it"), T.user("status 1")])
        scans: list[Path] = []
        scan = transcripts.scan_excerpt
        monkeypatch.setattr(transcripts, "ROOT_EXCERPTS", transcripts.StampedCache(8))
        monkeypatch.setattr(transcripts, "scan_excerpt", lambda source, *a, **k: scans.append(source) or scan(source, *a, **k))
        first = transcripts.root_excerpt(root, ["ship it"])
        assert len(first.events) == 2
        assert transcripts.root_excerpt(root, ["ship it"]) is first
        assert len(scans) == 1
        transcripts.root_excerpt(root, ["status"])
        assert len(scans) == 2
        with Path(root).open("a") as transcript:
            transcript.write("\n" + json.dumps(fixture_line(2, T.user("ship it again"))))
        assert len(transcripts.root_excerpt(root, ["ship it"]).events) == 3
        assert len(scans) == 3

    def test_root_excerpt_reads_only_the_roots_trailing_window(self) -> None:
        from captain_hook.context import render_window
        from captain_hook.testing.helpers import fixture_file
        from captain_hook.transcripts import root_excerpt

        root = fixture_file(
            [T.user("approve the old draft"), *(T.user(f"status {i}") for i in range(50)), T.user("approve the new")]
        )
        last = len(root.read_bytes().splitlines(keepends=True)[-1])
        for tail_bytes in (last, last + 10):
            excerpt = root_excerpt(root, ["approve"], around=0, tail_bytes=tail_bytes)
            assert render_window(excerpt, window=None, tool_results=False, budget=None) == "user: approve the new"

    def test_root_excerpt_keeps_an_answer_that_later_agent_echoes_outnumber(self) -> None:
        from captain_hook.testing.helpers import fixture_file
        from captain_hook.transcripts import root_excerpt

        label = "Yes: reply in any #alerts-api / #alerts-runs alert thread (Recommended)"
        question = "Standing grant for incident threads?"
        questions = [
            {"question": question, "header": "Alert grant", "multiSelect": False, "options": [{"label": label}]}
        ]
        ask = T.tool("AskUserQuestion", questions=questions)
        root = fixture_file(
            [
                T.user("go"),
                T.assistant(ask),
                T.user(
                    T.result(f'The user answered: "{question}"="{label}".', of=ask),
                    toolUseResult={"questions": questions, "answers": {question: label}, "annotations": {}},
                ),
                *(T.assistant(f"Owner granted: {label} ({i})") for i in range(40)),
            ]
        )
        uses = [use for turn in root_excerpt(root, [label]).recent_messages(60).turns for use in turn.tool_uses]
        answered = [use for use in uses if use.call.name == "AskUserQuestion" and use.result is not None]
        assert answered[0].result.tool_use_result["answers"] == {question: label}

    def test_assemble_prompt_leads_with_the_root_window_only_when_asked(self) -> None:
        from captain_hook.prompt import Prompt
        from captain_hook.testing.helpers import fixture_session

        ctx = HookContext(
            session=SessionStore(None),
            transcript=fixture_session([T.user("lane brief")]),
            settings=None,
            root_transcript=fixture_session([T.user("the owner said yes")]),
        )
        asked = ctx.assemble_prompt(
            Prompt().system("judge"), (), {}, transcript=5, tool_results=False, diff_text=None, root_transcript=5
        )
        assert asked.startswith("<root_transcript>\nuser: the owner said yes\n</root_transcript>\n\n<transcript>\n")
        assert "user: lane brief" in asked
        plain = ctx.assemble_prompt(Prompt().system("judge"), (), {}, transcript=5, tool_results=False, diff_text=None)
        assert "the owner said yes" not in plain
        root_only = ctx.assemble_prompt(
            Prompt().system("judge"), (), {}, transcript=False, tool_results=False, diff_text=None, root_transcript=5
        )
        assert root_only.startswith("<root_transcript>") and "<transcript>" not in root_only

    def test_call_llm_renders_the_transcript_under_the_given_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from cc_transcript.render import Budget

        from captain_hook.testing.helpers import fixture_session

        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(
            session=SessionStore(None),
            transcript=fixture_session([T.user("post it"), T.assistant(T.tool("Bash", id="b1", command="x" * 2_000))]),
            settings=None,
        )
        with patch("spawnllm.call_sync", return_value="mocked") as mock_call:
            ctx.call_llm("test", transcript=True, budget=Budget(tool_chars=2_000))
        assert "x" * 2_000 in mock_call.call_args.args[0]

    def test_with_agent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)

        with patch("spawnllm.call_sync", return_value="mocked") as mock_call:
            ctx.call_llm("test", agent=True, specialty="general")
        assert mock_call.call_args.kwargs["agent"] is True

    def test_with_response_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Verdict(BaseModel):
            should_block: bool
            reason: str

        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        verdict = Verdict(should_block=True, reason="bad")

        with patch("spawnllm.extract_sync", return_value=verdict) as mock_extract:
            result = ctx.call_llm("test", response_model=Verdict, specialty="review")
        assert result is verdict
        assert mock_extract.call_args.args[1] is Verdict

    def test_diff_attaches_diff_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from captain_hook.prompt import Prompt

        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        monkeypatch.setattr(ctx, "diff", lambda *a, **k: "DIFF BODY HERE")

        with patch("spawnllm.call_sync", return_value="ok") as mock_call:
            ctx.call_llm(Prompt().system("review the change"), diff=True)
        prompt = mock_call.call_args.args[0]
        assert "<diff>\nDIFF BODY HERE\n</diff>" in prompt
        assert "review the change" in prompt

    def test_diff_attaches_diff_block_str_template(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        monkeypatch.setattr(ctx, "diff", lambda *a, **k: "DIFF BODY HERE")

        with patch("spawnllm.call_sync", return_value="ok") as mock_call:
            ctx.call_llm("review {item}", item="the change", diff=True)
        prompt = mock_call.call_args.args[0]
        assert prompt.startswith("<diff>\nDIFF BODY HERE\n</diff>")
        assert "review the change" in prompt

    def test_diff_false_attaches_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from captain_hook.prompt import Prompt

        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        spy = MagicMock(return_value="d")
        monkeypatch.setattr(ctx, "diff", spy)
        with patch("spawnllm.call_sync", return_value="ok") as mock_call:
            ctx.call_llm(Prompt().system("no diff here"))
        assert "<diff>" not in mock_call.call_args.args[0]
        spy.assert_not_called()

    def test_diff_string_source_passthrough(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from captain_hook.prompt import Prompt

        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        spy = MagicMock(return_value="d")
        monkeypatch.setattr(ctx, "diff", spy)
        with patch("spawnllm.call_sync", return_value="ok"):
            ctx.call_llm(Prompt().system("x"), diff="staged")
        spy.assert_called_once_with("staged")

    def test_transcript_default_is_bounded_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from captain_hook.testing.helpers import fixture_session

        events = [(T.user(f"evt-{i:02d}") if i % 2 == 0 else T.assistant(f"evt-{i:02d}")) for i in range(30)]
        ctx = HookContext(session=SessionStore(None), transcript=fixture_session(events), settings=None)
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        with patch("spawnllm.call_sync", return_value="ok") as mock_call:
            ctx.call_llm("analyze", transcript=True)
        prompt = mock_call.call_args.args[0]
        assert "evt-29" in prompt
        assert "evt-00" not in prompt

    def test_transcript_full_includes_oldest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from captain_hook.testing.helpers import fixture_session

        events = [(T.user(f"evt-{i:02d}") if i % 2 == 0 else T.assistant(f"evt-{i:02d}")) for i in range(30)]
        ctx = HookContext(session=SessionStore(None), transcript=fixture_session(events), settings=None)
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/tmp")
        with patch("spawnllm.call_sync", return_value="ok") as mock_call:
            ctx.call_llm("analyze", transcript="full")
        prompt = mock_call.call_args.args[0]
        assert "evt-00" in prompt
        assert "evt-29" in prompt


class TestContextState:
    def test_getitem_works(self, tmp_path: Path) -> None:
        store = SessionStore(tmp_path)
        ctx = HookContext(session=store, transcript=MagicMock(), settings=None)
        ctx.state[MyModel].set(MyModel(name="via_state", value=123))
        result = ctx.state[MyModel].get()
        assert result == MyModel(name="via_state", value=123)


class TestStateRoot:
    def test_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAPTAIN_HOOK_STATE_DIR", "/custom/state")
        assert state_root() == Path("/custom/state")

    def test_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CAPTAIN_HOOK_STATE_DIR", raising=False)
        monkeypatch.delenv("XDG_STATE_HOME", raising=False)
        result = state_root()
        assert result == Path.home() / ".local" / "state" / "captain-hook"

    def test_xdg_state_home_moves_the_default(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv("CAPTAIN_HOOK_STATE_DIR", raising=False)
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        assert state_root() == tmp_path / "captain-hook"

    def test_the_old_default_moves_over_once(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv("CAPTAIN_HOOK_STATE_DIR", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
        legacy = tmp_path / ".claude" / "state"
        (legacy / "hooks" / "sessions").mkdir(parents=True)
        (legacy / "hooks" / "tickets.db").write_text("tickets")
        (legacy / "unrelated.json").write_text("{}")

        root = state_root()

        assert (root / "hooks" / "tickets.db").read_text() == "tickets"
        assert not (legacy / "hooks").exists()
        assert (legacy / "unrelated.json").exists()

    def test_a_symlink_already_pointing_at_the_new_default_stays(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("CAPTAIN_HOOK_STATE_DIR", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
        moved = tmp_path / "xdg" / "captain-hook" / "hooks"
        moved.mkdir(parents=True)
        (moved / "tickets.db").write_text("tickets")
        (tmp_path / ".claude" / "state").mkdir(parents=True)
        (tmp_path / ".claude" / "state" / "hooks").symlink_to(moved)

        root = state_root()

        assert not (root / "hooks").is_symlink()
        assert (root / "hooks" / "tickets.db").read_text() == "tickets"
        assert (tmp_path / ".claude" / "state" / "hooks").is_symlink()


def git_in(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def git_in_out(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


def make_repo(path: Path, *, branch: str = "test-branch") -> None:
    git_in(path, "init", "--initial-branch", branch)
    git_in(path, "config", "user.email", "test@example.com")
    git_in(path, "config", "user.name", "Test")
    (path / "README.md").write_text("hi\n")
    git_in(path, "add", "README.md")
    git_in(path, "commit", "-m", "init")


def make_ctx_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HookContext:
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    monkeypatch.delenv("FACTORY_PROJECT_DIR", raising=False)
    return HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)


class TestChangedPaths:
    def test_returns_paths_with_net_diff(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        make_repo(tmp_path)
        (tmp_path / "README.md").write_text("changed\n")
        ctx = make_ctx_in(tmp_path, monkeypatch)
        assert ctx.changed_paths == frozenset({(tmp_path / "README.md").resolve()})

    def test_empty_when_clean(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        make_repo(tmp_path)
        ctx = make_ctx_in(tmp_path, monkeypatch)
        assert ctx.changed_paths == frozenset()

    def test_none_outside_repo(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ctx = make_ctx_in(tmp_path, monkeypatch)
        assert ctx.changed_paths is None

    def test_cached_no_reshell_on_second_access(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        make_repo(tmp_path)
        (tmp_path / "README.md").write_text("changed\n")
        ctx = make_ctx_in(tmp_path, monkeypatch)
        with patch("captain_hook.context.subprocess.run", wraps=subprocess.run) as spy:
            assert ctx.changed_paths is not None
            count_after_first = spy.call_count
            assert ctx.changed_paths is not None
            assert spy.call_count == count_after_first


class TestDiff:
    def test_prefers_ccx_when_available(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ctx = make_ctx_in(tmp_path, monkeypatch)
        ccx_out = "# Diff: uncommitted\n@@ -1 +1 @@\n-body\n+body2\n"
        with patch("spawnllm.proc.run_cli", return_value=ccx_out) as mock:
            assert ctx.diff() == ccx_out
        assert mock.call_args.args[0] == ["ccx", "vcs", "diff", "uncommitted", "--budget", "4000"]

    def test_passes_scope_and_budget_to_ccx(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ctx = make_ctx_in(tmp_path, monkeypatch)
        with patch("spawnllm.proc.run_cli", return_value="diff --git a/f b/f\nccx out") as mock:
            ctx.diff("HEAD~1", scope="src/", budget=800)
        assert mock.call_args.args[0] == ["ccx", "vcs", "diff", "HEAD~1", "--budget", "800", "--scope", "src/"]

    def test_falls_back_to_git_when_ccx_absent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from spawnllm.proc import run_cli as real_run_cli

        make_repo(tmp_path)
        (tmp_path / "README.md").write_text("changed by diff test\n")
        ctx = make_ctx_in(tmp_path, monkeypatch)

        def fake(args: list[str], **kwargs: Any) -> str | None:
            if args[0] == "ccx":
                raise FileNotFoundError(2, "No such file or directory", "ccx")
            return real_run_cli(args, **kwargs)

        with patch("spawnllm.proc.run_cli", side_effect=fake):
            out = ctx.diff()
        assert out is not None
        assert "changed by diff test" in out
        assert "README.md" in out

    def test_falls_back_to_git_when_ccx_errors(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from spawnllm.proc import run_cli as real_run_cli

        make_repo(tmp_path)
        (tmp_path / "README.md").write_text("error fallback diff\n")
        ctx = make_ctx_in(tmp_path, monkeypatch)

        def fake(args: list[str], **kwargs: Any) -> str | None:
            if args[0] == "ccx":
                raise subprocess.CalledProcessError(1, args)
            return real_run_cli(args, **kwargs)

        with patch("spawnllm.proc.run_cli", side_effect=fake):
            out = ctx.diff()
        assert out is not None
        assert "error fallback diff" in out

    @pytest.mark.parametrize(
        ("source", "scope", "expected"),
        [
            pytest.param("uncommitted", None, ["git", "diff"], id="uncommitted"),
            pytest.param("staged", None, ["git", "diff", "--staged"], id="staged"),
            pytest.param("HEAD~1", None, ["git", "diff", "HEAD~1"], id="ref"),
            pytest.param("uncommitted", "pkg/", ["git", "diff", "--", "pkg/"], id="scoped"),
        ],
    )
    def test_git_fallback_argv(
        self,
        source: str,
        scope: str | None,
        expected: list[str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        captured: list[list[str]] = []

        def fake(args: list[str], **kwargs: Any) -> str:
            if args[0] == "ccx":
                raise FileNotFoundError(2, "No such file or directory", "ccx")
            captured.append(args)
            return ""

        ctx = make_ctx_in(tmp_path, monkeypatch)
        with patch("spawnllm.proc.run_cli", side_effect=fake):
            ctx.diff(source, scope=scope)
        assert captured == [expected]

    def test_commit_hunkless_ccx_falls_back_to_git_show(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[list[str]] = []

        def fake(args: list[str], **kwargs: Any) -> str:
            if args[0] == "ccx":
                return "# Diff: HEAD~1..HEAD — 1 file\n\n## f.txt (0 symbols)"  # hunkless symbol-outline
            captured.append(args)
            return "diff --git a/f b/f\n@@ -0,0 +1 @@\n+x\n"

        ctx = make_ctx_in(tmp_path, monkeypatch)
        with patch("spawnllm.proc.run_cli", side_effect=fake):
            out = ctx.diff(commit="HEAD")
        assert captured == [["git", "show", "--stat", "-p", "HEAD"]]
        assert out == "diff --git a/f b/f\n@@ -0,0 +1 @@\n+x\n"

    def test_commit_prefers_ccx_when_it_has_hunks(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ctx = make_ctx_in(tmp_path, monkeypatch)
        with patch("spawnllm.proc.run_cli", return_value="diff --git a/f b/f\n@@ -1 +1 @@\n-a\n+b\n") as mock:
            out = ctx.diff(commit="abc123", budget=800)
        assert out == "diff --git a/f b/f\n@@ -1 +1 @@\n-a\n+b\n"
        assert mock.call_args.args[0] == ["ccx", "vcs", "diff", "abc123~1..abc123", "--budget", "800"]

    def test_commit_ccx_threads_scope(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ctx = make_ctx_in(tmp_path, monkeypatch)
        with patch("spawnllm.proc.run_cli", return_value="diff --git a/f b/f\n@@ -1 +1 @@\n-a\n+b\n") as mock:
            ctx.diff(commit="abc", scope="pkg/", budget=800)
        assert mock.call_args.args[0] == ["ccx", "vcs", "diff", "abc~1..abc", "--budget", "800", "--scope", "pkg/"]

    def test_commit_hunkless_ccx_threads_scope_into_git_show(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[list[str]] = []

        def fake(args: list[str], **kwargs: Any) -> str:
            if args[0] == "ccx":
                return "# Diff: abc~1..abc — 1 file\n\n## f.txt (0 symbols)"  # hunkless symbol-outline
            captured.append(args)
            return "diff --git a/f b/f\n@@ -0,0 +1 @@\n+x\n"

        ctx = make_ctx_in(tmp_path, monkeypatch)
        with patch("spawnllm.proc.run_cli", side_effect=fake):
            ctx.diff(commit="abc", scope="pkg/")
        assert captured == [["git", "show", "--stat", "-p", "abc", "--", "pkg/"]]

    def test_git_fallback_is_truncated_with_marker(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        budget = 100
        oversized = "+x\n" * (budget * 4)  # comfortably exceeds budget * 4 chars

        def fake(args: list[str], **kwargs: Any) -> str:
            if args[0] == "ccx":
                raise FileNotFoundError(2, "No such file or directory", "ccx")
            return oversized

        ctx = make_ctx_in(tmp_path, monkeypatch)
        with patch("spawnllm.proc.run_cli", side_effect=fake):
            out = ctx.diff(budget=budget)
        assert out is not None
        marker = f"... [diff truncated to ~{budget} tokens] ..."
        assert out.endswith(marker)
        body = out[: -len(marker)].rstrip("\n")
        assert len(body) <= budget * 4

    def test_git_fallback_exact_limit_not_truncated(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        budget = 100
        exact = "x" * (budget * 4)  # len(out) == budget * 4, the boundary

        def fake(args: list[str], **kwargs: Any) -> str:
            if args[0] == "ccx":
                raise FileNotFoundError(2, "No such file or directory", "ccx")
            return exact

        ctx = make_ctx_in(tmp_path, monkeypatch)
        with patch("spawnllm.proc.run_cli", side_effect=fake):
            out = ctx.diff(budget=budget)
        assert out == exact
        assert "truncated" not in out

    def test_git_fallback_one_over_limit_truncated(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        budget = 100
        over = "x" * (budget * 4 + 1)  # len(out) == budget * 4 + 1, one past the boundary

        def fake(args: list[str], **kwargs: Any) -> str:
            if args[0] == "ccx":
                raise FileNotFoundError(2, "No such file or directory", "ccx")
            return over

        ctx = make_ctx_in(tmp_path, monkeypatch)
        with patch("spawnllm.proc.run_cli", side_effect=fake):
            out = ctx.diff(budget=budget)
        assert out is not None
        assert out.endswith(f"\n... [diff truncated to ~{budget} tokens] ...")

    def test_root_commit_returns_git_show_not_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from spawnllm.proc import run_cli as real_run_cli

        make_repo(tmp_path)  # single root commit; HEAD~1 does not exist
        ctx = make_ctx_in(tmp_path, monkeypatch)
        root = git_in_out(tmp_path, "rev-parse", "HEAD")

        def fake(args: list[str], **kwargs: Any) -> str | None:
            if args[0] == "ccx":
                raise FileNotFoundError(2, "No such file or directory", "ccx")
            return real_run_cli(args, **kwargs)

        with patch("spawnllm.proc.run_cli", side_effect=fake):
            out = ctx.diff(commit=root)
        assert out is not None
        assert "README.md" in out
        assert "init" in out  # commit message from `git show`

    def test_changed_only_uses_zero_context_and_drops_unchanged_lines(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from captain_hook.context import changed_diff_lines

        captured: list[list[str]] = []
        raw = (
            "diff --git a/src/app.py b/src/app.py\n"
            "index 1111111..2222222 100644\n"
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1,5 +1,5 @@\n"
            " unchanged_before\n"
            "-old_line\n"
            "+new_line\n"
            " unchanged_after\n"
        )

        def fake(args: list[str], **kwargs: Any) -> str:
            captured.append(args)
            return raw

        ctx = make_ctx_in(tmp_path, monkeypatch)
        with patch("spawnllm.proc.run_cli", side_effect=fake):
            out = ctx.diff(changed_only=True)

        assert captured == [["git", "diff", "-U0", "--no-color", "--no-ext-diff"]]
        assert out == changed_diff_lines(raw)
        assert out is not None
        assert "-old_line" in out and "+new_line" in out
        assert "unchanged_before" not in out and "unchanged_after" not in out
        assert "index 1111111" not in out


class TestRepoRoot:
    def test_uses_configured_project_root(self, tmp_path: Path) -> None:
        ctx = HookContext(
            session=SessionStore(None),
            transcript=MagicMock(),
            settings=None,
            project_root=tmp_path,
        )
        assert ctx.repo_root == tmp_path.resolve()

    def test_from_repo(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        make_repo(tmp_path)
        ctx = make_ctx_in(tmp_path, monkeypatch)
        assert ctx.repo_root == tmp_path.resolve()

    def test_from_subdir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        make_repo(tmp_path)
        (subdir := tmp_path / "sub").mkdir()
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(subdir))
        monkeypatch.delenv("FACTORY_PROJECT_DIR", raising=False)
        ctx = HookContext(session=SessionStore(None), transcript=MagicMock(), settings=None)
        assert ctx.repo_root == tmp_path.resolve()

    def test_none_outside_repo(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ctx = make_ctx_in(tmp_path, monkeypatch)
        assert ctx.repo_root is None


class TestCurrentBranch:
    def test_returns_branch_name(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        make_repo(tmp_path, branch="test-branch")
        ctx = make_ctx_in(tmp_path, monkeypatch)
        assert ctx.current_branch == "test-branch"

    def test_none_on_detached_head(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        make_repo(tmp_path)
        git_in(tmp_path, "checkout", "--detach")
        ctx = make_ctx_in(tmp_path, monkeypatch)
        assert ctx.current_branch is None

    def test_none_outside_repo(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ctx = make_ctx_in(tmp_path, monkeypatch)
        assert ctx.current_branch is None
