"""Live dispatch through the supervised Linux host: plugin shim → capt-hookd → Python worker.

CI installs the host with ``capt-hookd package-install``, starts it under the workspace
supervisor, and names a second build of the same client in ``CAPTAIN_TEST_LINUX_HOST_MISMATCH``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import textwrap
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest

from captain_hook.daemon.logsink import daemon_log_path
from captain_hook.testing.helpers import fixture_line
from captain_hook.util.paths import resolve_log_dir
from tests.helpers import raw_text

ROOT = Path(__file__).parents[1]
HOOK = ROOT / "captain_hook/bin/hook"
MISMATCH = os.environ.get("CAPTAIN_TEST_LINUX_HOST_MISMATCH", "")
ASYNC_DELAY = 3.0

pytestmark = pytest.mark.skipif(not MISMATCH, reason="needs the supervised Linux host CI installs")

HOOKS = """
import time
from pathlib import Path

from captain_hook import Event, PostToolUseEvent, block_command, on

block_command(["rm", "-rf", "*"], reason="Recursive force-delete is forbidden")


@on(Event.PostToolUse, async_=True)
def record(event: PostToolUseEvent) -> None:
    time.sleep({delay})
    Path(event.tool_response).write_text("recorded")
"""


ACTOR_HOOKS = """
from pathlib import Path

from captain_hook import Event, PostToolUseEvent, on
from captain_hook.snapshots import client

client.GRAPH_WORK_SECONDS = 20


@on(Event.PostToolUse)
def read_evidence(event: PostToolUseEvent) -> None:
    marker = Path(event.tool_response)
    try:
        for index in range(24):
            event.ctx.t.has_skill(f"skill-{index}")
    except Exception as exc:
        marker.write_text(f"{type(exc).__name__}: {exc}")
        raise
    marker.write_text("read")
"""
ACTOR_BURST = 30
ACTOR_WORKER_HOOKS = """
import json
import os
import subprocess
from pathlib import Path

from captain_hook import Event, PostToolUseEvent, actor, on


@on(Event.PostToolUse)
def record_actor(event: PostToolUseEvent) -> None:
    child = subprocess.run(["env"], capture_output=True, text=True, check=True).stdout
    Path(event.tool_response).write_text(
        json.dumps(
            {
                "provider": actor.ACTOR.provider,
                "own_key": os.environ.get("ANTHROPIC_API_KEY"),
                "child_has_key": "ANTHROPIC_API_KEY" in child,
                "inherited": os.environ.get("ACTOR_INHERITED"),
            }
        )
    )
"""
ACTOR_CALLS = 5
GROK_PLUGIN = ROOT / "captain_hook"
GROK_HOOKS = """
from captain_hook import block_command

block_command(["touch", "PROHIBITED-MARKER"], reason="Synthetic prohibited action")
"""
REQUEST_ID = re.compile(r"dispatch \| .*'request_id': (\d+)")


def make_project(root: Path) -> Path:
    hooks = root / ".claude" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "linux_host.py").write_text(textwrap.dedent(HOOKS.format(delay=ASYNC_DELAY)))
    return root


@pytest.fixture
def project(tmp_path: Path) -> Path:
    return make_project(tmp_path / "project")


def environment(root: Path) -> dict[str, str]:
    return {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "CLAUDE_PROJECT_DIR": str(root)}


def dispatch(
    root: Path, event: str, session: str, env: dict[str, str] | None = None, **payload: Any
) -> subprocess.CompletedProcess[str]:
    transcript = root / f"{session}.jsonl"
    transcript.touch()
    body = {
        "session_id": session,
        "transcript_path": str(transcript),
        "cwd": str(root),
        "hook_event_name": event,
        **payload,
    }
    return subprocess.run(
        [HOOK, "run", event],
        input=json.dumps(body),
        env=environment(root) | (env or {}),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def bash(root: Path, session: str, command: str) -> subprocess.CompletedProcess[str]:
    return dispatch(root, "PreToolUse", session, tool_name="Bash", tool_input={"command": command})


def denied(result: subprocess.CompletedProcess[str]) -> bool:
    assert result.returncode == 0, result.stderr
    if not result.stdout.strip():
        return False
    return json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def host_status(root: Path) -> dict[str, Any]:
    result = subprocess.run(
        [HOOK, "status"], env=environment(root), capture_output=True, text=True, check=True, timeout=30
    )
    return json.loads(result.stdout)


def worker_pids(root: Path) -> set[int]:
    return {worker["pid"] for worker in host_status(root)["workers"] if worker["root"] == str(root)}


def worker_log(root: Path) -> str:
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return "".join(path.read_text() for path in resolve_log_dir().glob(f"daemon-*-{digest}-*.log"))


def reuse_log_tail(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 2048))
            return "\n".join(stream.read(2048).decode(errors="replace").splitlines()[-40:])
    except OSError as exc:
        return type(exc).__name__


def reuse_process_state(pid: int) -> dict[str, str]:
    try:
        with (Path("/proc") / str(pid) / "stat").open("rb") as stream:
            fields = stream.read(4096).decode(errors="replace").rsplit(") ", 1)[1].split()
        return {"state": fields[0], "start_ticks": fields[19], "exit_wait_status": fields[49]}
    except OSError as exc:
        return {"unavailable": type(exc).__name__}


def reuse_diagnostics(
    project: Path,
    session: str,
    calls: list[subprocess.CompletedProcess[str]],
    before: dict[str, Any],
    after: dict[str, Any],
) -> str:
    previous = [worker for worker in before["workers"] if worker["root"] == str(project)]
    current = [worker for worker in after["workers"] if worker["root"] == str(project)]
    worker = min(previous, key=lambda item: item["pid"])
    digest = hashlib.sha256(str(project.resolve()).encode("utf-8", "surrogatepass")).hexdigest()[:16]
    logs = (
        resolve_log_dir() / f"{session}.log",
        daemon_log_path(f"{worker['build']}-{digest}-{worker['shard']}"),
    )
    evidence = {
        "calls": [
            {"returncode": call.returncode, "stdout": call.stdout[-256:], "stderr": call.stderr[-256:]}
            for call in calls
        ],
        "host_before": {key: before[key] for key in ("pid", "build")},
        "host_after": {key: after[key] for key in ("pid", "build")},
        "workers_before": previous,
        "workers_after": current,
        "processes": {pid: reuse_process_state(pid) for pid in sorted({row["pid"] for row in previous + current})},
        "logs": {str(path): reuse_log_tail(path) for path in logs},
    }
    return json.dumps(evidence, ensure_ascii=False, indent=2).encode()[:8192].decode(errors="replace")


def test_allowed_and_blocked_verdicts(project: Path) -> None:
    session = uuid.uuid4().hex
    assert not denied(bash(project, session, "ls"))
    blocked = bash(project, session, "rm -rf build/")
    assert denied(blocked)
    assert "Recursive force-delete is forbidden" in blocked.stdout


def test_grok_plugin_hook_denies_a_shell_call_before_it_runs(project: Path) -> None:
    (project / ".claude" / "hooks" / "grok.py").write_text(GROK_HOOKS)
    manifest = json.loads((GROK_PLUGIN / ".grok-plugin" / "plugin.json").read_text())
    [group] = json.loads((GROK_PLUGIN / manifest["hooks"]).read_text())["hooks"]["PreToolUse"]
    [handler] = group["hooks"]
    session = uuid.uuid4().hex
    transcript = project / f"{session}.jsonl"
    transcript.touch()
    call = {"command": "touch PROHIBITED-MARKER", "explanation": "synthetic"}
    body = {
        "hookEventName": "pre_tool_use",
        "sessionId": session,
        "cwd": str(project),
        "workspaceRoot": str(project),
        "transcriptPath": str(transcript),
        "toolName": "run_terminal_command",
        "toolUseId": "call_1",
        "toolInput": call,
        "hook_event_name": "PreToolUse",
        "session_id": session,
        "transcript_path": str(transcript),
        "tool_name": "run_terminal_command",
        "tool_input": call,
        "tool_use_id": "call_1",
    }
    plugin_env = {name: str(GROK_PLUGIN) for name in ("GROK_PLUGIN_ROOT", "CLAUDE_PLUGIN_ROOT", "CURSOR_PLUGIN_ROOT")}
    result = subprocess.run(
        ["sh", "-c", handler["command"]],
        cwd=project,
        input=json.dumps(body),
        env=environment(project) | plugin_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert denied(result)
    assert "Synthetic prohibited action" in result.stdout


def test_worker_is_reused_across_events() -> None:
    with TemporaryDirectory(prefix="captain-hook-reuse-", dir=Path.home()) as directory:
        project = make_project(Path(directory))
        session = uuid.uuid4().hex
        calls = [bash(project, session, "ls")]
        assert not denied(calls[0])
        before = host_status(project)
        first = {worker["pid"] for worker in before["workers"] if worker["root"] == str(project)}
        assert first
        for _ in range(3):
            calls.append(bash(project, session, "ls"))
            assert not denied(calls[-1])
        after = host_status(project)
        final = {worker["pid"] for worker in after["workers"] if worker["root"] == str(project)}
        assert final == first, reuse_diagnostics(project, session, calls, before, after)


def test_concurrent_sessions_each_get_their_verdict(project: Path, tmp_path: Path) -> None:
    other = make_project(tmp_path / "other")
    cases = [
        (root, uuid.uuid4().hex, command, command.startswith("rm"))
        for root in (project, other)
        for _ in range(4)
        for command in ("ls", "rm -rf dist/")
    ]
    with ThreadPoolExecutor(len(cases)) as pool:
        results = list(pool.map(lambda case: bash(case[0], case[1], case[2]), cases))
    assert [denied(result) for result in results] == [case[3] for case in cases]


def test_async_hook_finishes_after_the_event_returns(project: Path, tmp_path: Path) -> None:
    marker = tmp_path / "async-marker"
    started = time.monotonic()
    result = dispatch(
        project,
        "PostToolUse",
        uuid.uuid4().hex,
        tool_name="Bash",
        tool_input={"command": "ls"},
        tool_response=str(marker),
    )
    returned = time.monotonic() - started
    assert result.returncode == 0, result.stderr
    assert returned < ASYNC_DELAY
    deadline = started + ASYNC_DELAY + 30
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert marker.read_text() == "recorded"


def test_a_burst_of_actor_dispatches_all_read_their_evidence(tmp_path: Path) -> None:
    project = tmp_path / "actor"
    hooks = project / ".claude" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "actor_burst.py").write_text(textwrap.dedent(ACTOR_HOOKS))
    session = uuid.uuid4().hex
    (project / f"{session}.jsonl").write_text(json.dumps(fixture_line(0, raw_text("user", "burst"))) + "\n")
    actor = {"CAPT_HOOK_ACTOR_JUDGE": "claude", "ANTHROPIC_API_KEY": "not-a-key"}
    markers = [tmp_path / f"marker-{index}" for index in range(ACTOR_BURST)]

    def post(marker: Path) -> subprocess.CompletedProcess[str]:
        return dispatch(
            project,
            "PostToolUse",
            session,
            env=actor,
            tool_name="Bash",
            tool_input={"command": "ls"},
            tool_response=str(marker),
        )

    with ThreadPoolExecutor(ACTOR_BURST) as pool:
        results = list(pool.map(post, markers))

    assert [(result.returncode, result.stderr[-512:]) for result in results] == [(0, "")] * ACTOR_BURST
    assert [marker.read_text() for marker in markers] == ["read"] * ACTOR_BURST
    assert "admission queue exhausted" not in worker_log(project)


def test_an_actor_keeps_one_worker_that_holds_its_keys(tmp_path: Path) -> None:
    with TemporaryDirectory(prefix="captain-hook-actor-", dir=Path.home()) as directory:
        project = Path(directory)
        hooks = project / ".claude" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "actor_worker.py").write_text(textwrap.dedent(ACTOR_WORKER_HOOKS))
        session = uuid.uuid4().hex
        planted = f"planted-actor-key-{uuid.uuid4().hex}"
        actor = {"CAPT_HOOK_ACTOR_JUDGE": "claude", "ANTHROPIC_API_KEY": planted, "ACTOR_INHERITED": "kept"}

        calls = [
            dispatch(project, "PreToolUse", session, env=actor, tool_name="Bash", tool_input={"command": "ls"})
            for _ in range(ACTOR_CALLS)
        ]

        assert [(call.returncode, call.stderr[-512:]) for call in calls] == [(0, "")] * ACTOR_CALLS
        assert [int(found) for found in REQUEST_ID.findall(worker_log(project))] == list(range(1, ACTOR_CALLS + 1))
        assert len(worker_pids(project)) == 1

        marker = tmp_path / "actor-worker"
        posted = dispatch(
            project,
            "PostToolUse",
            session,
            env=actor,
            tool_name="Bash",
            tool_input={"command": "ls"},
            tool_response=str(marker),
        )

        assert (posted.returncode, posted.stderr[-512:]) == (0, "")
        assert json.loads(marker.read_text()) == {
            "provider": "claude",
            "own_key": None,
            "child_has_key": False,
            "inherited": "kept",
        }
        host_files = [
            *resolve_log_dir().parent.rglob("*"),
            *(Path.home() / ".daemonkit" / "a").glob("*captain-hook*/*"),
        ]
        assert any(path.name == "capt-hookd.log" for path in host_files)
        assert any(path.name == "daemon.records" for path in host_files)
        showing = [path for path in host_files if path.is_file() and planted.encode() in path.read_bytes()]
        assert not showing
        assert planted not in json.dumps(host_status(project))
        environs = [(Path("/proc") / str(pid) / "environ").read_bytes() for pid in worker_pids(project)]
        assert environs
        assert not [environ for environ in environs if planted.encode() in environ]


def test_a_mismatched_build_is_fenced_from_the_host(project: Path) -> None:
    assert not denied(bash(project, uuid.uuid4().hex, "ls"))
    before = worker_pids(project)
    assert before
    refused = subprocess.run(
        [MISMATCH, "restart-workers"], env=environment(project), capture_output=True, text=True, timeout=30
    )
    assert refused.returncode == 1
    assert "requires the exact runtime build" in refused.stderr
    assert worker_pids(project) == before
    restarted = subprocess.run(
        [HOOK, "restart-workers"], env=environment(project), capture_output=True, text=True, timeout=30
    )
    assert restarted.returncode == 0, restarted.stderr
    assert worker_pids(project).isdisjoint(before)
