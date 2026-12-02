from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from captain_hook.util import http
from tests.helpers import (
    raw_assistant,
    raw_text,
    raw_text_block,
    raw_tool_msg,
    raw_tool_use,
    run_cli,
)

BLOCK_STDIN = json.dumps({"tool_name": "Bash", "tool_input": {"command": "echo hi"}})


@pytest.fixture
def hooks_dir(tmp_path: Path) -> Path:
    d = tmp_path / "hooks"
    d.mkdir()
    (d / "__init__.py").write_text("")
    return d


def write_hook(hooks_dir: Path, src: str, name: str = "my_hook.py") -> Path:
    path = hooks_dir / name
    path.write_text(textwrap.dedent(src))
    return path


def stdin_json(**raw: Any) -> str:
    return json.dumps(raw)


class TestRunSubcommand:
    def test_cli_001_run_entry_point(self, hooks_dir: Path) -> None:
        stdin = stdin_json(tool_name="Bash", tool_input={"command": "echo hi"})
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data=stdin)
        assert result.returncode == 0

    def test_cli_002_run_replies_with_sync_hooks_and_runs_async_hooks_after(
        self, hooks_dir: Path, tmp_path: Path
    ) -> None:
        marker = tmp_path / "async-ran"
        (hooks_dir / "conf.py").write_text("")
        write_hook(
            hooks_dir,
            f"""\
            from pathlib import Path

            from captain_hook.app import hook, on
            from captain_hook.types import Event

            hook(Event.PostToolUse, message="sync hook")

            @on(Event.PostToolUse, async_=True)
            def background(evt):
                Path({str(marker)!r}).write_text("ran")
        """,
        )

        stdin = stdin_json(tool_name="Bash", tool_input={"command": "echo hi"})
        result = run_cli("run", "PostToolUse", hooks_dir=str(hooks_dir), stdin_data=stdin)
        assert result.returncode == 0
        assert "sync hook" in json.dumps(json.loads(result.stdout))
        assert marker.read_text() == "ran"

    def test_cli_011_invalid_event_type(self, hooks_dir: Path) -> None:
        result = run_cli("run", "InvalidEvent", hooks_dir=str(hooks_dir), stdin_data="{}")
        assert result.returncode != 0

    def test_run_refuses_the_host_event_before_any_handler(
        self, hooks_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from click.testing import CliRunner

        from captain_hook import cli as cli_module

        monkeypatch.setattr(cli_module, "dispatch_event", lambda *args, **kwargs: pytest.fail("a handler ran"))
        result = CliRunner().invoke(
            cli_module.cli, ["--hooks", str(hooks_dir), "run", "ResourcePressure"], input='{"session_id": "s1"}'
        )
        assert result.exit_code == 1
        assert "ResourcePressure is a host event" in result.output


class TestHooksSubcommand:
    def test_repo_local_hooks_print_exact_sorted_rows(self, tmp_path: Path, hooks_dir: Path) -> None:
        write_hook(
            hooks_dir,
            '''\
            from captain_hook.app import on
            from captain_hook.types import Event

            @on(Event.Stop)
            def alpha_hook(evt):
                """Alpha handler summary.

                More detail is omitted.
                """
            ''',
            name="alpha.py",
        )
        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook
            from captain_hook.types import Event

            hook(Event.PreToolUse, message="Beta message\\nsecond line")
            """,
            name="beta.py",
        )
        write_hook(
            hooks_dir,
            '''\
            from captain_hook.app import on
            from captain_hook.testing import Allow, Input
            from captain_hook.types import Event

            @on(Event.Stop | Event.SubagentStop, tests={Input(): Allow()})
            def zeta_hook(evt):
                """Zeta handler summary."""
                raise RuntimeError("inline tests must not run")
            ''',
            name="zeta.py",
        )

        result = run_cli("hooks", hooks_dir=str(hooks_dir), root_dir=str(tmp_path))

        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        # Unconditional builtins load too; scope the exact-rows check to the repo's own local hooks.
        local = [line for line in lines if line.startswith("local\t")]
        assert local == [
            "local\t-\talpha.py\talpha_hook\tStop\tAlpha handler summary.",
            "local\t-\tbeta.py\tbeta:hook_039be508\tPreToolUse\tBeta message",
            "local\t-\tzeta.py\tzeta_hook\tStop|SubagentStop\tZeta handler summary.",
        ]
        assert all(len(line.split("\t")) == 6 for line in lines)
        assert lines == sorted(lines, key=lambda line: (line.split("\t")[0], line.split("\t")[2:4]))

    def test_message_tabs_sanitized_to_single_column(self, tmp_path: Path, hooks_dir: Path) -> None:
        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook
            from captain_hook.types import Event

            hook(Event.PreToolUse, message="Gamma\\tmessage\\nsecond line")
            """,
            name="gamma.py",
        )

        result = run_cli("hooks", hooks_dir=str(hooks_dir), root_dir=str(tmp_path))

        assert result.returncode == 0, result.stderr
        row = next(line.split("\t") for line in result.stdout.splitlines() if line.split("\t")[2] == "gamma.py")
        assert len(row) == 6
        assert row[5] == "Gamma message"

    def test_builtin_pack_prints_captain_hook_home_repo(self, tmp_path: Path, hooks_dir: Path) -> None:
        # The fixes builtin is unconditional, so it loads and its rows show captain-hook as the home repo.
        result = run_cli("hooks", hooks_dir=str(hooks_dir), root_dir=str(tmp_path))

        assert result.returncode == 0, result.stderr
        rows = [line.split("\t") for line in result.stdout.splitlines()]
        builtin_rows = [row for row in rows if row[0] == "fixes"]
        assert builtin_rows
        assert {row[1] for row in builtin_rows} == {"github.com/yasyf/captain-hook"}
        assert all(len(row) == 6 for row in rows)


class TestVersion:
    def test_version_names_capt_hook_and_cc_transcript(self) -> None:
        from importlib.metadata import version

        result = run_cli("--version")
        assert result.returncode == 0
        assert result.stdout == f"capt-hook {version('capt-hook')} (cc-transcript {version('cc-transcript')})\n"


class TestErrorHandling:
    def test_cli_005_unknown_subcommand(self) -> None:
        result = run_cli("nonexistent")
        assert result.returncode != 0

    def test_empty_stdin_no_output(self, hooks_dir: Path) -> None:
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data="")
        assert result.returncode == 0
        assert result.stdout.strip() == ""

    def test_malformed_json_no_crash(self, hooks_dir: Path) -> None:
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data="not json")
        assert result.returncode == 0
        assert result.stdout.strip() == ""
        assert "Malformed" in result.stderr or "malformed" in result.stderr.lower() or "error" in result.stderr.lower()


class TestCLIWithContext:
    def test_cli_run_creates_hook_context(self, hooks_dir: Path) -> None:
        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook, on
            from captain_hook.types import Event, Action, HookResult


            @on(Event.PreToolUse)
            def check_ctx(evt):
                if evt.ctx is None:
                    return HookResult(action=Action.block, message="ctx is None!")
                return HookResult(action=Action.warn, message="ctx exists")
        """,
        )

        stdin = stdin_json(tool_name="Bash", tool_input={"command": "echo hi"})
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data=stdin)
        assert result.returncode == 0
        if result.stdout.strip():
            output = json.loads(result.stdout)
            raw = json.dumps(output)
            assert "ctx exists" in raw
            assert "ctx is None" not in raw

    @pytest.mark.parametrize(
        ("accessor", "ok_message"),
        [
            pytest.param("evt.ctx.s", "session store ok", id="hook_accesses_session_store"),
            pytest.param("evt.ctx.state", "state accessor ok", id="hook_accesses_state"),
        ],
    )
    def test_cli_hook_accesses_session_store_type(self, hooks_dir: Path, accessor: str, ok_message: str) -> None:
        write_hook(
            hooks_dir,
            f"""\
            from captain_hook.app import hook, on
            from captain_hook.types import Event, Action, HookResult


            @on(Event.PreToolUse)
            def check_store(evt):
                try:
                    store = {accessor}
                    from captain_hook.session import SessionStore
                    if not isinstance(store, SessionStore):
                        return HookResult(action=Action.block, message="not a SessionStore")
                    return HookResult(action=Action.warn, message="{ok_message}")
                except Exception as e:
                    return HookResult(action=Action.block, message=f"error: {{e}}")
        """,
        )

        stdin = stdin_json(tool_name="Bash", tool_input={"command": "echo hi"})
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data=stdin)
        assert result.returncode == 0
        if result.stdout.strip():
            output = json.loads(result.stdout)
            raw = json.dumps(output)
            assert ok_message in raw


class TestTranscriptWiring:
    @staticmethod
    def _make_transcript_jsonl(path: Path) -> None:
        messages = [
            raw_text("user", "fix the bug"),
            raw_assistant(
                raw_text_block("I'll look at the code."),
                raw_tool_use("Read", {"file_path": "src/main.py"}, "tu1"),
            ),
            raw_tool_msg("Bash", {"command": "uv run pytest"}, "tu2"),
            raw_tool_msg(
                "Edit",
                {"file_path": "src/main.py", "old_string": "old", "new_string": "new"},
                "tu3",
            ),
        ]
        path.write_text("\n".join(json.dumps(m) for m in messages) + "\n")

    def test_cli_extracts_transcript_path_from_stdin(self, tmp_path: Path, hooks_dir: Path) -> None:
        transcript = tmp_path / "transcript.jsonl"
        self._make_transcript_jsonl(transcript)

        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook, on
            from captain_hook.types import Event, Action, HookResult


            @on(Event.PreToolUse)
            def check_transcript(evt):
                t = evt.ctx.t
                if t is None:
                    return HookResult(action=Action.block, message="transcript is None")
                if len(t) == 0:
                    return HookResult(action=Action.block, message="transcript is empty")
                return HookResult(action=Action.warn, message=f"transcript has {len(t)} messages")
        """,
        )

        stdin = stdin_json(
            tool_name="Bash",
            tool_input={"command": "echo hi"},
            transcript_path=str(transcript),
        )
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data=stdin)
        assert result.returncode == 0
        assert result.stdout.strip()
        output = json.loads(result.stdout)
        raw = json.dumps(output)
        assert "transcript has 4 messages" in raw, f"unexpected output: {raw}"

    def test_cli_handler_transcript_load_failure_is_loud(self, tmp_path: Path, hooks_dir: Path) -> None:
        # An unreadable transcript first touched inside a handler must exit nonzero, not be
        # swallowed by dispatch's handler-error boundary into a silent empty stdout + exit 0.
        transcript = tmp_path / "transcript.jsonl"
        self._make_transcript_jsonl(transcript)
        transcript.chmod(0)

        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import on
            from captain_hook.types import Event, Action, HookResult


            @on(Event.PreToolUse)
            def read_transcript(evt):
                return HookResult(action=Action.warn, message=f"{len(evt.ctx.t)} messages")
        """,
        )

        stdin = stdin_json(
            tool_name="Bash",
            tool_input={"command": "echo hi"},
            transcript_path=str(transcript),
        )
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data=stdin)
        assert result.returncode != 0, f"expected a loud failure; got stdout={result.stdout!r}"

    def test_cli_ctx_turn_accessible(self, tmp_path: Path, hooks_dir: Path) -> None:
        transcript = tmp_path / "transcript.jsonl"
        self._make_transcript_jsonl(transcript)

        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook, on
            from captain_hook.types import Event, Action, HookResult


            @on(Event.PreToolUse)
            def check_turn(evt):
                try:
                    turn = evt.ctx.turn
                    return HookResult(
                        action=Action.warn,
                        message=f"turn events={len(turn)} prompt={turn.user_text}",
                    )
                except Exception as e:
                    return HookResult(action=Action.block, message=f"turn error: {e}")
        """,
        )

        stdin = stdin_json(
            tool_name="Bash",
            tool_input={"command": "echo hi"},
            transcript_path=str(transcript),
        )
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data=stdin)
        assert result.returncode == 0
        assert result.stdout.strip()
        output = json.loads(result.stdout)
        raw = json.dumps(output)
        assert "turn events=4" in raw, f"unexpected output: {raw}"
        assert "prompt=fix the bug" in raw, f"unexpected output: {raw}"
        assert "turn error" not in raw, f"turn access failed: {raw}"

    def test_cli_agent_transcript_path_preferred(self, tmp_path: Path, hooks_dir: Path) -> None:
        parent_transcript = tmp_path / "parent.jsonl"
        parent_transcript.write_text(json.dumps(raw_text("user", "parent")) + "\n")

        agent_transcript = tmp_path / "agent.jsonl"
        self._make_transcript_jsonl(agent_transcript)

        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook, on
            from captain_hook.types import Event, Action, HookResult


            @on(Event.PreToolUse)
            def check_agent_transcript(evt):
                t = evt.ctx.t
                return HookResult(
                    action=Action.warn,
                    message=f"transcript has {len(t)} messages",
                )
        """,
        )

        stdin = stdin_json(
            tool_name="Bash",
            tool_input={"command": "echo hi"},
            transcript_path=str(parent_transcript),
            agent_transcript_path=str(agent_transcript),
        )
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data=stdin)
        assert result.returncode == 0
        assert result.stdout.strip()
        output = json.loads(result.stdout)
        raw = json.dumps(output)
        assert "transcript has 4 messages" in raw, f"expected agent transcript (4 msgs), got: {raw}"

    def test_cli_lane_transcript_derived_from_agent_id(self, tmp_path: Path, hooks_dir: Path) -> None:
        parent_transcript = tmp_path / "parent.jsonl"
        parent_transcript.write_text(json.dumps(raw_text("user", "parent")) + "\n")

        lane_transcript = tmp_path / "parent" / "subagents" / "agent-tm1.jsonl"
        lane_transcript.parent.mkdir(parents=True)
        self._make_transcript_jsonl(lane_transcript)

        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook, on
            from captain_hook.types import Event, Action, HookResult


            @on(Event.PreToolUse)
            def check_lane_transcript(evt):
                t = evt.ctx.t
                return HookResult(
                    action=Action.warn,
                    message=f"transcript has {len(t)} messages",
                )
        """,
        )

        stdin = stdin_json(
            tool_name="Bash",
            tool_input={"command": "echo hi"},
            transcript_path=str(parent_transcript),
            agent_id="tm1",
        )
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data=stdin)
        assert result.returncode == 0
        raw = json.dumps(json.loads(result.stdout))
        assert "transcript has 4 messages" in raw, f"expected the lane transcript (4 msgs), got: {raw}"

    def test_cli_lane_reads_its_root_transcript(self, tmp_path: Path, hooks_dir: Path) -> None:
        parent_transcript = tmp_path / "parent.jsonl"
        parent_transcript.write_text(json.dumps(raw_text("user", "the owner approved it")) + "\n")

        lane_transcript = tmp_path / "parent" / "subagents" / "agent-tm1.jsonl"
        lane_transcript.parent.mkdir(parents=True)
        self._make_transcript_jsonl(lane_transcript)

        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import on
            from captain_hook.types import Event, Action, HookResult


            @on(Event.PreToolUse)
            def check_root_transcript(evt):
                return HookResult(action=Action.warn, message=evt.ctx.root_transcript_block(window=5) or "no root")
        """,
        )

        lane = stdin_json(
            tool_name="Bash", tool_input={"command": "echo hi"}, transcript_path=str(parent_transcript), agent_id="tm1"
        )
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data=lane)
        assert result.returncode == 0
        assert "user: the owner approved it" in json.dumps(json.loads(result.stdout))

        root = stdin_json(tool_name="Bash", tool_input={"command": "echo hi"}, transcript_path=str(parent_transcript))
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data=root)
        assert result.returncode == 0
        assert "no root" in json.dumps(json.loads(result.stdout))

    def test_cli_agent_transcript_path_beats_lane_derivation(self, tmp_path: Path, hooks_dir: Path) -> None:
        parent_transcript = tmp_path / "parent.jsonl"
        parent_transcript.write_text(json.dumps(raw_text("user", "parent")) + "\n")

        lane_transcript = tmp_path / "parent" / "subagents" / "agent-tm1.jsonl"
        lane_transcript.parent.mkdir(parents=True)
        lane_transcript.write_text(json.dumps(raw_text("user", "derived lane")) + "\n")

        agent_transcript = tmp_path / "agent.jsonl"
        self._make_transcript_jsonl(agent_transcript)

        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook, on
            from captain_hook.types import Event, Action, HookResult


            @on(Event.PreToolUse)
            def check_lane_transcript(evt):
                t = evt.ctx.t
                return HookResult(
                    action=Action.warn,
                    message=f"transcript has {len(t)} messages",
                )
        """,
        )

        stdin = stdin_json(
            tool_name="Bash",
            tool_input={"command": "echo hi"},
            transcript_path=str(parent_transcript),
            agent_transcript_path=str(agent_transcript),
            agent_id="tm1",
        )
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data=stdin)
        assert result.returncode == 0
        raw = json.dumps(json.loads(result.stdout))
        assert "transcript has 4 messages" in raw, f"expected the agent transcript (4 msgs), got: {raw}"

    def test_cli_subagent_start_reads_parent_transcript(self, tmp_path: Path, hooks_dir: Path) -> None:
        parent_transcript = tmp_path / "parent.jsonl"
        self._make_transcript_jsonl(parent_transcript)

        lane_transcript = tmp_path / "parent" / "subagents" / "agent-tm1.jsonl"
        lane_transcript.parent.mkdir(parents=True)
        lane_transcript.write_text(json.dumps(raw_text("user", "derived lane")) + "\n")

        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook, on
            from captain_hook.types import Event, Action, HookResult


            @on(Event.SubagentStart)
            def check_parent_transcript(evt):
                t = evt.ctx.t
                return HookResult(
                    action=Action.warn,
                    message=f"transcript has {len(t)} messages",
                )
        """,
        )

        stdin = stdin_json(
            transcript_path=str(parent_transcript),
            agent_id="tm1",
            agent_type="worker",
        )
        result = run_cli("run", "SubagentStart", hooks_dir=str(hooks_dir), stdin_data=stdin)
        assert result.returncode == 0
        raw = json.dumps(json.loads(result.stdout))
        assert "transcript has 4 messages" in raw, f"expected the parent transcript (4 msgs), got: {raw}"

    def test_cli_session_scoped_to_session_id(self, tmp_path: Path, hooks_dir: Path) -> None:
        transcript = tmp_path / "transcript.jsonl"
        self._make_transcript_jsonl(transcript)

        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook, on
            from captain_hook.types import Event

            hook(Event.PreToolUse, message="once only", max_fires=1)
        """,
        )

        stdin = stdin_json(
            session_id="scoped-sess-a",
            tool_name="Bash",
            tool_input={"command": "echo hi"},
            transcript_path=str(transcript),
        )
        root_dir = tmp_path / "project"
        root_dir.mkdir()

        result1 = run_cli(
            "run",
            "PreToolUse",
            hooks_dir=str(hooks_dir),
            root_dir=str(root_dir),
            stdin_data=stdin,
        )
        assert result1.returncode == 0
        assert "once only" in result1.stdout

        result2 = run_cli(
            "run",
            "PreToolUse",
            hooks_dir=str(hooks_dir),
            root_dir=str(root_dir),
            stdin_data=stdin,
        )
        assert result2.returncode == 0
        assert result2.stdout.strip() == ""

        stdin_other = stdin_json(
            session_id="scoped-sess-b",
            tool_name="Bash",
            tool_input={"command": "echo hi"},
            transcript_path=str(transcript),
        )
        result3 = run_cli(
            "run",
            "PreToolUse",
            hooks_dir=str(hooks_dir),
            root_dir=str(root_dir),
            stdin_data=stdin_other,
        )
        assert result3.returncode == 0
        assert "once only" in result3.stdout, "different session id should have fresh session"

    def test_cli_no_transcript_path_still_works(self, hooks_dir: Path) -> None:
        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook, on
            from captain_hook.types import Event, Action, HookResult


            @on(Event.PreToolUse)
            def check_ctx(evt):
                if evt.ctx is None:
                    return HookResult(action=Action.block, message="ctx is None")
                if evt.ctx.t is None:
                    return HookResult(action=Action.warn, message="transcript is None ok")
                return HookResult(action=Action.warn, message="transcript exists")
        """,
        )

        stdin = stdin_json(tool_name="Bash", tool_input={"command": "echo hi"})
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data=stdin)
        assert result.returncode == 0
        if result.stdout.strip():
            raw = json.dumps(json.loads(result.stdout))
            assert "ctx is None" not in raw


class TestFlags:
    def test_cli_006_hooks_flag(self, tmp_path: Path) -> None:
        hooks_dir = tmp_path / "custom_hooks"
        hooks_dir.mkdir()
        (hooks_dir / "__init__.py").write_text("")
        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook, on
            from captain_hook.types import Event

            hook(Event.PreToolUse, message="custom hook activated", block=True)
        """,
        )

        stdin = stdin_json(tool_name="Bash", tool_input={"command": "echo hi"})
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), stdin_data=stdin)
        assert result.returncode == 0
        if result.stdout.strip():
            data = json.loads(result.stdout)
            assert "custom hook activated" in json.dumps(data)

    def test_cli_007_root_flag(self, tmp_path: Path, hooks_dir: Path) -> None:
        root_dir = tmp_path / "project_root"
        root_dir.mkdir()
        gitignore = root_dir / ".gitignore"
        gitignore.write_text("node_modules\n")

        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook, on
            from captain_hook.types import Event

            hook(Event.PreToolUse, message="should be gitignored", block=True)
        """,
        )

        stdin = stdin_json(
            tool_name="Edit",
            tool_input={
                "file_path": "node_modules/pkg/index.js",
                "old_string": "a",
                "new_string": "b",
            },
        )
        result = run_cli("run", "PreToolUse", hooks_dir=str(hooks_dir), root_dir=str(root_dir), stdin_data=stdin)
        assert result.returncode == 0
        assert result.stdout.strip() == ""


class TestLogsSubcommand:
    @pytest.fixture
    def logs_module(self) -> Iterator[ModuleType]:
        if before := os.environ.get("CAPT_LOG_TAIL_BASELINE"):
            spec = importlib.util.spec_from_file_location("cli_logs_before", before)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
        else:
            from captain_hook import cli as module
        try:
            yield module
        finally:
            if before:
                sys.modules.pop(module.__name__)

    @staticmethod
    def seed_logs(log_dir: Path) -> None:
        (log_dir / "old.log").write_text("OLD-A\nOLD-B")
        (log_dir / "new.log").write_text("NEW-1\nNEW-2\nNEW-3")
        os.utime(log_dir / "old.log", (1000, 1000))
        os.utime(log_dir / "new.log", (2000, 2000))

    @pytest.mark.parametrize(
        ("kwargs", "expected_out"),
        [
            pytest.param({}, "NEW-1\nNEW-2\nNEW-3\n", id="no_arg_prints_newest"),
            pytest.param({"tail": 2}, "NEW-2\nNEW-3\n", id="tail_limits_to_last_n_lines"),
            pytest.param({"tail": True}, "NEW-3\n", id="true_selects_last_line"),
            pytest.param({"tail": 0}, "NEW-1\nNEW-2\nNEW-3\n", id="zero_prints_whole_log"),
            pytest.param({"tail": -1}, "NEW-2\nNEW-3\n", id="negative_omits_first_lines"),
            pytest.param({"tail": -3}, "\n", id="negative_can_omit_all_lines"),
            pytest.param({"tail": -(1 << 100)}, "\n", id="negative_unbounded_integer"),
            pytest.param({"session": "old"}, "OLD-A\nOLD-B\n", id="session_id_selects_that_file"),
        ],
    )
    def test_seeded_logs_print(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        kwargs: dict[str, Any],
        expected_out: str,
    ) -> None:
        from captain_hook.cli import show_logs

        monkeypatch.setenv("CAPTAIN_HOOK_LOG_DIR", str(tmp_path))
        self.seed_logs(tmp_path)
        show_logs(**kwargs)
        assert capsys.readouterr().out == expected_out

    def test_session_transcript_path_resolves_via_stem(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from captain_hook.cli import show_logs

        monkeypatch.setenv("CAPTAIN_HOOK_LOG_DIR", str(tmp_path))
        (tmp_path / "t.log").write_text("BY-STEM")
        show_logs(session="/tmp/t.jsonl")
        assert capsys.readouterr().out == "BY-STEM\n"

    @pytest.mark.parametrize(
        ("content", "tail", "expected"),
        [
            pytest.param("", 1, "\n", id="empty"),
            pytest.param("only", 20, "only\n", id="oversized_tail_unterminated"),
            pytest.param("first\r\nlast\r\n", 1, "last\n", id="CRLF"),
            pytest.param("first\n\n", 1, "\n", id="trailing_empty_line"),
            pytest.param("α\rβ\vγ\fδ\x1cε\x1dζ\x1eη\x85θ\u2028ι\u2029κ", 3, "θ\nι\nκ\n", id="logical_separators"),
            pytest.param(
                "head\none\u2028two\nthree\u2029four\n", 3, "two\nthree\nfour\n", id="mixed_physical_and_logical"
            ),
            pytest.param("head\n雪\n🦀", 2, "雪\n🦀\n", id="multibyte_unterminated"),
            pytest.param("α\u2028β\nγ", 1 << 100, "α\nβ\nγ\n", id="unbounded_integer_with_Unicode"),
        ],
    )
    def test_positive_tail_preserves_logical_lines(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        content: str,
        tail: int,
        expected: str,
    ) -> None:
        from captain_hook.cli import show_logs

        monkeypatch.setenv("CAPTAIN_HOOK_LOG_DIR", str(tmp_path))
        (tmp_path / "private.log").write_text(content)
        show_logs(session="private", tail=tail)
        assert capsys.readouterr().out == expected

    def test_positive_tail_passes_filename_as_one_argument(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from captain_hook.cli import show_logs

        monkeypatch.chdir(tmp_path)
        log_dir = Path("-logs with spaces")
        log_dir.mkdir()
        monkeypatch.setenv("CAPTAIN_HOOK_LOG_DIR", str(log_dir))
        session = "-n $(touch touched)"
        (log_dir / f"{session}.log").write_text("first\nkept\n")
        show_logs(session=session, tail=1)
        assert capsys.readouterr().out == "kept\n"
        assert not (tmp_path / "touched").exists()

    @pytest.mark.skipif(sys.platform != "linux", reason="Linux process and waited-child IO counters")
    def test_positive_tail_reads_only_log_suffix(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        logs_module: ModuleType,
    ) -> None:
        monkeypatch.setenv("CAPTAIN_HOOK_LOG_DIR", str(tmp_path))
        log_file = tmp_path / "private.log"
        with log_file.open("w") as stream:
            for _ in range(256):
                stream.write("x" * 32767 + "\n")
            stream.write("kept-one\nkept-two\n")

        def read_characters() -> int:
            return int(
                next(
                    line.split()[1]
                    for line in Path("/proc/self/io").read_text().splitlines()
                    if line.startswith("rchar:")
                )
            )

        before = read_characters()
        logs_module.show_logs(session="private", tail=2)
        read_volume = read_characters() - before
        assert capsys.readouterr().out == "kept-one\nkept-two\n"
        print(json.dumps({"log_bytes": log_file.stat().st_size, "rchar_with_waited_children": read_volume, "tail": 2}))
        assert read_volume < 1024 * 1024, "positive log tail read the full prefix"

    @pytest.mark.parametrize(
        ("log_dir_name", "kwargs", "needle_is_dir"),
        [
            pytest.param("nope", {}, True, id="missing_dir_prints_to_stderr"),
            pytest.param(None, {}, True, id="empty_dir_prints_to_stderr"),
            pytest.param(None, {"session": "absent"}, False, id="missing_file_prints_to_stderr"),
        ],
    )
    def test_logs_print_to_stderr(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        log_dir_name: str | None,
        kwargs: dict[str, Any],
        needle_is_dir: bool,
    ) -> None:
        from captain_hook.cli import show_logs

        log_dir = tmp_path / log_dir_name if log_dir_name else tmp_path
        monkeypatch.setenv("CAPTAIN_HOOK_LOG_DIR", str(log_dir))
        show_logs(**kwargs)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert (str(log_dir) if needle_is_dir else kwargs["session"]) in captured.err


class TestDefaultResolution:
    @staticmethod
    def scaffold_project(root: Path) -> None:
        hooks_dir = root / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "__init__.py").write_text("")
        write_hook(
            hooks_dir,
            """\
            from captain_hook.app import hook
            from captain_hook.types import Event

            hook(Event.PreToolUse, message="default hooks dir resolved", block=True)
        """,
        )

    def test_cli_014_default_hooks_dir_from_claude_project_dir(self, tmp_path: Path) -> None:
        self.scaffold_project(tmp_path)
        result = run_cli(
            "run",
            "PreToolUse",
            stdin_data=BLOCK_STDIN,
            env={"CLAUDE_PROJECT_DIR": str(tmp_path)},
        )
        assert result.returncode == 0
        assert "default hooks dir resolved" in result.stdout

    def test_cli_015_default_hooks_dir_falls_back_to_cwd(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.scaffold_project(tmp_path)
        monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
        result = run_cli(
            "run",
            "PreToolUse",
            stdin_data=BLOCK_STDIN,
            cwd=str(tmp_path),
        )
        assert result.returncode == 0
        assert "default hooks dir resolved" in result.stdout

    def test_cli_016_explicit_hooks_flag_overrides_default(self, tmp_path: Path) -> None:
        self.scaffold_project(tmp_path)
        empty_hooks = tmp_path / "empty"
        empty_hooks.mkdir()
        (empty_hooks / "__init__.py").write_text("")
        result = run_cli(
            "run",
            "PreToolUse",
            hooks_dir=str(empty_hooks),
            stdin_data=BLOCK_STDIN,
            env={"CLAUDE_PROJECT_DIR": str(tmp_path)},
        )
        assert result.returncode == 0
        assert "default hooks dir resolved" not in result.stdout


class TestProjectRootOnPath:
    @staticmethod
    def scaffold_project(root: Path) -> None:
        (root / "repo_guardrails.py").write_text("FORBIDDEN = 'curl-pipe-sh'\n")
        hooks_dir = root / ".claude" / "hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "__init__.py").write_text("")
        write_hook(
            hooks_dir,
            """\
            from repo_guardrails import FORBIDDEN

            from captain_hook.app import hook
            from captain_hook.types import Event

            hook(Event.PreToolUse, message=f"blocked {FORBIDDEN}", block=True)
        """,
        )

    def test_cli_017_hook_imports_a_sibling_module_at_the_project_root(self, tmp_path: Path) -> None:
        self.scaffold_project(tmp_path)
        result = run_cli(
            "run",
            "PreToolUse",
            stdin_data=BLOCK_STDIN,
            env={"CLAUDE_PROJECT_DIR": str(tmp_path)},
        )
        assert result.returncode == 0
        assert "skipped unloadable hook module" not in result.stderr
        assert "blocked curl-pipe-sh" in result.stdout


class TestNlpProvisioning:
    @pytest.fixture(autouse=True)
    def _purge_hooks_modules(self) -> Iterator[None]:
        # init_project discovers a real .claude/hooks package in-process; purge it so a stale
        # sys.modules["hooks"] does not shadow the hooks package of a later test.
        import sys

        repo_root = Path(__file__).resolve().parent.parent

        def purge() -> None:
            for key in [k for k in sys.modules if k == "hooks" or k.startswith("hooks.")]:
                del sys.modules[key]
            sys.path[:] = [p for p in sys.path if Path(p).resolve() == repo_root or not (Path(p) / "hooks").is_dir()]

        purge()
        yield
        purge()

    @staticmethod
    def pin_resolved_packs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, resources: tuple[str, ...]) -> list[Any]:
        from captain_hook.cli import CliState
        from captain_hook.packs import manager

        pack_dir = tmp_path / "fake-pack"
        pack_dir.mkdir(exist_ok=True)
        resolved = [
            manager.ResolvedPack(
                entry=manager.BuiltinPack(name="fake"),
                path=pack_dir,
                descriptor=manager.PackDescriptor(resources=resources),
            )
        ]
        monkeypatch.setattr(CliState, "discover", lambda self, **_kw: resolved)
        return resolved

    @pytest.fixture
    def provision_mock(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        from unittest.mock import MagicMock

        mock = MagicMock()
        monkeypatch.setattr("captain_hook.util.model_cache.provision_resources", mock)
        return mock

    def test_init_provisions_resources(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provision_mock: Any
    ) -> None:
        from captain_hook.cli import init_project

        self.pin_resolved_packs(tmp_path, monkeypatch, resources=("spacy:en_core_web_sm",))
        init_project(tmp_path, review=False)
        provision_mock.assert_called_once_with(["spacy:en_core_web_sm"])

    def test_provision_skips_without_resources(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provision_mock: Any
    ) -> None:
        from captain_hook.cli import provision_pack_resources

        provision_pack_resources(self.pin_resolved_packs(tmp_path, monkeypatch, resources=()))
        provision_mock.assert_not_called()

    @pytest.mark.parametrize(
        "make_exc",
        [
            pytest.param(lambda: http.GitHubFetchError("offline"), id="github_fetch_error"),
            pytest.param(lambda: subprocess.CalledProcessError(1, ["python"]), id="import_child_error"),
            pytest.param(
                lambda: httpx.HTTPStatusError(
                    "500", request=httpx.Request("GET", "https://x"), response=httpx.Response(500)
                ),
                id="httpx_status_error",
            ),
        ],
    )
    def test_provision_defers_on_provisioning_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        provision_mock: Any,
        capsys: pytest.CaptureFixture[str],
        make_exc: Any,
    ) -> None:
        from captain_hook.cli import provision_pack_resources

        provision_mock.side_effect = make_exc()
        provision_pack_resources(self.pin_resolved_packs(tmp_path, monkeypatch, resources=("spacy:en_core_web_sm",)))
        assert "deferred" in capsys.readouterr().out


class TestTestSubcommand:
    def test_hooks_flag_scopes_to_that_directory_only(self, tmp_path: Path) -> None:
        # --hooks DIR narrows the run to that dir; the project's own .claude/hooks and declared packs are excluded.
        project = tmp_path / "project"
        (root_hooks := project / ".claude" / "hooks").mkdir(parents=True)
        (root_hooks / "__init__.py").write_text("")
        write_hook(
            root_hooks,
            """\
            from captain_hook.app import hook
            from captain_hook.types import Event
            from captain_hook.testing.types import Allow, Input

            hook(Event.PreToolUse, message="SHOULDNOTRUN", block=True, tests={Input(command="echo hi"): Allow()})
            """,
            name="bad.py",
        )

        (scoped := tmp_path / "scoped").mkdir()
        (scoped / "__init__.py").write_text("")
        write_hook(
            scoped,
            """\
            from captain_hook.app import hook
            from captain_hook.types import Event
            from captain_hook.testing.types import Block, Input

            hook(Event.PreToolUse, message="ok", block=True, tests={Input(command="echo hi"): Block()})
            """,
            name="good.py",
        )

        result = run_cli("test", hooks_dir=str(scoped), root_dir=str(project))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "1 tests: 1 passed" in result.stdout
        assert "FAIL" not in result.stdout
        assert "SHOULDNOTRUN" not in result.stdout

    def test_bare_run_tests_local_hooks_but_never_resolves_plugin_packs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolate_modules: None
    ) -> None:
        from click.testing import CliRunner

        from captain_hook.cli import cli
        from captain_hook.packs import plugins

        project = tmp_path / "project"
        (local_hooks := project / ".claude" / "hooks").mkdir(parents=True)
        (local_hooks / "__init__.py").write_text("")
        write_hook(
            local_hooks,
            """\
            from captain_hook.app import hook
            from captain_hook.types import Event
            from captain_hook.testing.types import Block, Input

            hook(Event.PreToolUse, message="local", block=True, tests={Input(command="echo hi"): Block()})
            """,
            name="good.py",
        )
        plugin_calls: list[object] = []
        monkeypatch.setattr(plugins, "resolve_plugin_packs", lambda *a, **k: (plugin_calls.append(1), [])[1])

        home_before = os.environ["HOME"]
        result = CliRunner().invoke(cli, ["--root", str(project), "test"])

        assert result.exit_code == 0, result.output
        assert "1 tests: 1 passed" in result.output
        assert plugin_calls == [], "`test` resolved plugin packs; it must not"
        assert os.environ["HOME"] == home_before

    def test_inline_tests_run_under_a_scratch_home(self, tmp_path: Path) -> None:
        # Hermeticity probe: warns iff a fake-HOME marker is invisible from Path.home().
        (marker_dir := tmp_path / "fake_home" / ".getawayish").mkdir(parents=True)
        (marker_dir / "prefs.json").write_text("{}")
        fake_home = tmp_path / "fake_home"

        (probe_hooks := tmp_path / "probe_hooks").mkdir()
        (probe_hooks / "__init__.py").write_text("")
        write_hook(
            probe_hooks,
            """\
            from pathlib import Path

            from captain_hook.app import on
            from captain_hook.types import Event
            from captain_hook.testing.types import Input, Warn

            @on(Event.PreToolUse, tests={Input(command="echo hi"): Warn()})
            def onboard(evt):
                if not (Path.home() / ".getawayish" / "prefs.json").exists():
                    return evt.warn("onboarding incomplete")
                return None
            """,
            name="probe.py",
        )

        result = run_cli("test", hooks_dir=str(probe_hooks), root_dir=str(tmp_path), env={"HOME": str(fake_home)})
        assert result.returncode == 0, result.stdout + result.stderr
        assert "1 tests: 1 passed" in result.stdout


def test_discover_lets_a_hook_import_a_module_at_the_project_root(tmp_path: Path, isolate_modules: None) -> None:
    from captain_hook.app import _state
    from captain_hook.cli import CliState
    from tests.helpers import dispatch_test, write_hook

    (root := tmp_path / "proj").mkdir()
    (root / "sibling_policy.py").write_text("BANNED = 'echo sibling-policy-probe'\n")
    (hooks := root / ".claude" / "hooks").mkdir(parents=True)
    write_hook(
        hooks,
        """\
        from sibling_policy import BANNED

        from captain_hook.app import on
        from captain_hook.types import Event

        @on(Event.PreToolUse)
        def refuse_banned(evt):
            return evt.block("banned by the project root's policy") if evt.command.raw == BANNED else None
        """,
        name="guard.py",
    )

    CliState(root=root, hooks=str(hooks)).discover()

    assert [f"{err.source}: {err.exc}" for err in _state.load_errors] == []
    result = dispatch_test("PreToolUse", tool="Bash", command="echo sibling-policy-probe")
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert result["hookSpecificOutput"]["permissionDecisionReason"] == "banned by the project root's policy"
