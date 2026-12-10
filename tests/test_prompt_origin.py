from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, get_args
from unittest.mock import MagicMock

import pytest
from cc_transcript.models import AttachmentEvent, UserEvent
from cc_transcript.parser import parse_event

from captain_hook import HarnessOrigin, prompt_origin
from captain_hook.events import UserPromptSubmitEvent, prompt_origin_marker_path
from captain_hook.tickets.context import machine_written
from captain_hook.turn import PromptOrigin
from captain_hook.util import reqenv
from captain_hook.util.paths import resolve_plugin_data_dir, sanitize_plugin_id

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
    actual = prompt_origin(
        source,
        first=case.get("first", False),
        has_root=case.get("has_root", False),
        harness=HarnessOrigin(**raw_harness) if (raw_harness := case.get("harness")) is not None else None,
    )
    assert actual == case["expected"]


@pytest.mark.parametrize(
    ("source", "harness", "expected"),
    [
        pytest.param(
            "Check the build status.",
            HarnessOrigin(kind="scheduled-trigger", via="marker"),
            "scheduled",
            id="scheduled-trigger",
        ),
        pytest.param(
            "Background task finished.",
            HarnessOrigin(kind="task-notification", via="marker"),
            "task_notification",
            id="task-notification",
        ),
        pytest.param(
            "Status update from peer.",
            HarnessOrigin(kind="peer", via="marker"),
            "peer",
            id="peer",
        ),
        pytest.param(
            "Run the nightly check.",
            HarnessOrigin(kind="sdk", via="payload"),
            "sdk_brief",
            id="sdk",
        ),
        pytest.param(
            '<channel source="plugin:cc-slack:channel" subject_id="subj-1" type="slack.message">\n'
            '{"type":"slack.message","operator":true,"from_claude":false,"text":"Go ahead."}\n'
            "</channel>",
            HarnessOrigin(kind="channel", via="marker", server="plugin:cc-slack:channel"),
            "slack_dm",
            id="channel-slack-dm",
        ),
        pytest.param(
            '<channel source="plugin:cc-slack:channel" type="slack.action">\n'
            '{"type":"slack.action","action_id":"approve"}\n'
            "</channel>",
            HarnessOrigin(kind="channel", via="marker", server="plugin:cc-slack:channel"),
            "slack_tap",
            id="channel-slack-tap",
        ),
        pytest.param(
            '<channel source="plugin:cc-inbox:channel" kind="note">\nPlaceholder.\n</channel>',
            HarnessOrigin(kind="channel", via="marker", server="plugin:cc-inbox:channel"),
            "channel",
            id="channel-inbox",
        ),
        pytest.param(
            "Plain channel payload with no envelope.",
            HarnessOrigin(kind="channel", via="marker", server="plugin:cc-inbox:channel"),
            "channel",
            id="channel-no-envelope",
        ),
        pytest.param(
            "Ship the release.",
            HarnessOrigin(kind="composer", via="marker"),
            "typed",
            id="composer-typed",
        ),
        pytest.param(
            "<command-name>/help</command-name>",
            HarnessOrigin(kind="composer", via="marker"),
            "command",
            id="composer-command",
        ),
        pytest.param(
            "Ship the release.",
            HarnessOrigin(kind="bridge", via="marker"),
            "typed",
            id="unmapped-kind",
        ),
    ],
)
def test_prompt_origin_harness_kind(
    source: str,
    harness: HarnessOrigin,
    expected: PromptOrigin,
) -> None:
    assert prompt_origin(source, harness=harness) == expected


def test_prompt_origin_user_prompt_submit_event() -> None:
    payload_scheduled = make_prompt_event(prompt="check the build", session_id=None, source="schedule_wakeup")
    assert prompt_origin(payload_scheduled) == "scheduled"

    write_marker("sess-event-sched", [marker_entry("scheduled-trigger", "check the build")])
    marker_scheduled = make_prompt_event(prompt="check the build", session_id="sess-event-sched")
    assert prompt_origin(marker_scheduled) == "scheduled"

    slack_tap = (
        '<channel source="plugin:cc-slack:channel" type="slack.action">\n'
        '{"type":"slack.action","action_id":"approve"}\n'
        "</channel>"
    )
    write_marker("sess-event-tap", [marker_entry("channel", slack_tap, server="plugin:cc-slack:channel")])
    assert prompt_origin(make_prompt_event(prompt=slack_tap, session_id="sess-event-tap")) == "slack_tap"

    write_marker("sess-event-chan", [marker_entry("channel", "plain channel body", server="plugin:cc-inbox:channel")])
    assert prompt_origin(make_prompt_event(prompt="plain channel body", session_id="sess-event-chan")) == "channel"

    composer_command = make_prompt_event(prompt="<command-name>/help</command-name>", session_id=None, source="user")
    assert prompt_origin(composer_command) == "command"

    unmarked = make_prompt_event(prompt="Ship the release.", session_id="sess-event-none")
    assert prompt_origin(unmarked) == "typed"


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


ROOT = Path(__file__).resolve().parents[1]
MOD_SOURCE = ROOT / "captain_hook" / "hooks" / "prompt_origin.ts"
MOD_TEST_MJS = ROOT / "tests" / "prompt_origin_mod.test.mjs"
NODE = shutil.which("node")


def node_version() -> tuple[int, int] | None:
    if NODE is None:
        return None
    raw = subprocess.run([NODE, "--version"], capture_output=True, text=True).stdout.strip().lstrip("v")
    parts = raw.split(".")
    return (int(parts[0]), int(parts[1])) if len(parts) >= 2 else None


def node_ts_args() -> list[str]:
    version = node_version()
    assert version is not None and NODE is not None
    needs_flag = (22, 6) <= version < (22, 18) or (23, 0) <= version < (23, 6)
    return [NODE, *(["--experimental-strip-types"] if needs_flag else []), "--test"]


NODE_VERSION = node_version()
requires_node_ts = pytest.mark.skipif(
    NODE_VERSION is None or NODE_VERSION < (22, 6),
    reason="node >= 22.6 required for native TypeScript stripping",
)


def make_prompt_event(
    *,
    prompt: str = "check the build",
    session_id: str | None = "sess-1",
    source: str | None = None,
) -> UserPromptSubmitEvent:
    raw: dict[str, Any] = {"prompt": prompt}
    if session_id is not None:
        raw["session_id"] = session_id
    if source is not None:
        raw["source"] = source
    return UserPromptSubmitEvent(_raw=raw, ctx=MagicMock())


def marker_entry(
    kind: str,
    text: str,
    *,
    written_at_ms: int | None = None,
    is_meta: bool = True,
    server: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "kind": kind,
        "isMeta": is_meta,
        "text": text,
        "writtenAtMs": int(time.time() * 1000) if written_at_ms is None else written_at_ms,
    }
    if server is not None:
        entry["server"] = server
    return entry


def write_marker(
    session_id: str,
    payload: list[dict[str, Any]] | dict[str, Any] | str | bytes,
    *,
    plugin_data_dir: Path | None = None,
) -> Path:
    path = (
        plugin_data_dir / "prompt-origin" / f"{session_id}.json"
        if plugin_data_dir is not None
        else prompt_origin_marker_path(session_id)
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    match payload:
        case bytes():
            path.write_bytes(payload)
        case str():
            path.write_text(payload, encoding="utf-8")
        case list() | dict():
            path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class TestPluginDataDirDerivation:
    def test_sanitizes_plugin_id_like_claude_code(self) -> None:
        assert sanitize_plugin_id("captain-hook@captain-hook") == "captain-hook-captain-hook"
        assert sanitize_plugin_id("0.1.0@inline") == "0-1-0-inline"

    def test_ignores_claude_plugin_data_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        config_dir = tmp_path / "claude-config"
        other_plugin_data = tmp_path / "other-plugin-data"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
        monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(other_plugin_data))
        assert resolve_plugin_data_dir() == config_dir / "plugins" / "data" / "captain-hook-captain-hook"

    def test_uses_claude_code_plugin_cache_dir_when_set(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cache = tmp_path / "plugin-cache"
        monkeypatch.setenv("CLAUDE_CODE_PLUGIN_CACHE_DIR", str(cache))
        assert resolve_plugin_data_dir() == cache / "data" / "captain-hook-captain-hook"

    def test_derives_from_claude_config_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        config_dir = tmp_path / "custom-claude"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
        assert resolve_plugin_data_dir() == config_dir / "plugins" / "data" / "captain-hook-captain-hook"

    def test_defaults_to_home_claude_plugins_data(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        assert resolve_plugin_data_dir() == Path.home() / ".claude" / "plugins" / "data" / "captain-hook-captain-hook"

    def test_ignores_claude_plugin_data_in_request_overrides(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "req-claude"
        other_plugin_data = tmp_path / "cc-notes-data"
        overrides = reqenv.RequestOverrides(
            env={
                "CLAUDE_CONFIG_DIR": str(config_dir),
                "CLAUDE_PLUGIN_DATA": str(other_plugin_data),
            },
            cwd=str(tmp_path),
            client_ppid=1,
            session_id="sess-req",
        )
        with reqenv.use_request(overrides):
            assert resolve_plugin_data_dir() == config_dir / "plugins" / "data" / "captain-hook-captain-hook"


class TestHarnessOrigin:
    def test_reads_captain_hook_marker_when_claude_plugin_data_points_to_other_plugin(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        other_plugin_data = tmp_path / "cc-notes-cc-notes"
        write_marker(
            "sess-1",
            [marker_entry("composer", "check the build", is_meta=False)],
            plugin_data_dir=other_plugin_data,
        )
        write_marker("sess-1", [marker_entry("scheduled-trigger", "check the build")])
        monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(other_plugin_data))
        evt = make_prompt_event(prompt="check the build", session_id="sess-1")
        assert evt.harness_origin == HarnessOrigin(kind="scheduled-trigger", via="marker", server=None)

    def test_scheduled_trigger_marker_matches_prefix(self) -> None:
        prompt = "run the scheduled check" + "!" * 250
        write_marker("sess-1", [marker_entry("scheduled-trigger", prompt[:200])])
        evt = make_prompt_event(prompt=prompt, session_id="sess-1")
        assert evt.harness_origin == HarnessOrigin(kind="scheduled-trigger", via="marker", server=None)

    def test_channel_marker_preserves_server(self) -> None:
        prompt = '<channel source="plugin:cc-inbox:channel">hello</channel>'
        write_marker("sess-chan", [marker_entry("channel", prompt, server="plugin:cc-inbox:channel")])
        evt = make_prompt_event(prompt=prompt, session_id="sess-chan")
        assert evt.harness_origin == HarnessOrigin(
            kind="channel",
            via="marker",
            server="plugin:cc-inbox:channel",
        )

    def test_matches_older_marker_behind_newer_non_matching_marker(self) -> None:
        now_ms = int(time.time() * 1000)
        write_marker(
            "sess-1",
            [
                marker_entry("scheduled-trigger", "check the build", written_at_ms=now_ms - 15_000),
                marker_entry(
                    "channel",
                    '<channel source="plugin:cc-inbox:channel">ping</channel>',
                    written_at_ms=now_ms - 1_000,
                    server="plugin:cc-inbox:channel",
                ),
            ],
        )
        evt = make_prompt_event(prompt="check the build", session_id="sess-1")
        assert evt.harness_origin == HarnessOrigin(kind="scheduled-trigger", via="marker", server=None)

    def test_newest_matching_marker_wins_when_owner_retypes_scheduled_prompt(self) -> None:
        now_ms = int(time.time() * 1000)
        write_marker(
            "sess-1",
            [
                marker_entry("scheduled-trigger", "check the build", written_at_ms=now_ms - 60_000),
                marker_entry("composer", "check the build", written_at_ms=now_ms - 1_000, is_meta=False),
            ],
        )
        evt = make_prompt_event(prompt="check the build", session_id="sess-1")
        assert evt.harness_origin == HarnessOrigin(kind="composer", via="marker", server=None)

    def test_marker_within_one_hour_matches(self) -> None:
        write_marker(
            "sess-1",
            [marker_entry("scheduled-trigger", "check the build", written_at_ms=int((time.time() - 3540.0) * 1000))],
        )
        evt = make_prompt_event(prompt="check the build", session_id="sess-1")
        assert evt.harness_origin == HarnessOrigin(kind="scheduled-trigger", via="marker", server=None)

    def test_marker_one_hour_old_returns_none(self) -> None:
        write_marker(
            "sess-1",
            [marker_entry("scheduled-trigger", "check the build", written_at_ms=int((time.time() - 3600.0) * 1000))],
        )
        assert make_prompt_event(prompt="check the build", session_id="sess-1").harness_origin is None

    def test_text_mismatch_returns_none(self) -> None:
        write_marker("sess-1", [marker_entry("scheduled-trigger", "some other prompt")])
        assert make_prompt_event(prompt="user typed prompt", session_id="sess-1").harness_origin is None

    def test_empty_marker_text_does_not_match_nonempty_prompt(self) -> None:
        write_marker("sess-1", [marker_entry("scheduled-trigger", "")])
        assert make_prompt_event(prompt="real prompt", session_id="sess-1").harness_origin is None

    @pytest.mark.parametrize(
        "corrupt",
        [
            pytest.param('[{"kind": "scheduled-tri', id="truncated-json"),
            pytest.param("", id="empty-file"),
            pytest.param(b'[{"kind": "scheduled-trigger", "text": "\xc3', id="truncated-utf8"),
            pytest.param("{}", id="non-array-json"),
            pytest.param("[]", id="empty-array"),
            pytest.param('[{"kind": "scheduled-trigger", "text": "check"}]', id="missing-timestamp"),
            pytest.param(
                '[{"kind": "scheduled-trigger", "text": "check", "writtenAtMs": true}]',
                id="boolean-timestamp",
            ),
        ],
    )
    def test_partial_or_malformed_marker_returns_none(self, corrupt: str | bytes) -> None:
        write_marker("sess-1", corrupt)
        assert make_prompt_event(prompt="check", session_id="sess-1").harness_origin is None

    def test_far_future_marker_returns_none(self) -> None:
        write_marker(
            "sess-1",
            [marker_entry("scheduled-trigger", "check the build", written_at_ms=int((time.time() + 30.0) * 1000))],
        )
        assert make_prompt_event(prompt="check the build", session_id="sess-1").harness_origin is None

    def test_missing_marker_returns_none(self) -> None:
        assert make_prompt_event(prompt="check the build", session_id="sess-missing").harness_origin is None

    def test_missing_session_id_returns_none(self) -> None:
        assert make_prompt_event(prompt="check the build", session_id=None).harness_origin is None

    def test_payload_schedule_wakeup_beats_contradicting_marker(self) -> None:
        write_marker("sess-1", [marker_entry("composer", "check the build", is_meta=False)])
        evt = make_prompt_event(prompt="check the build", session_id="sess-1", source="schedule_wakeup")
        assert evt.harness_origin == HarnessOrigin(kind="scheduled-trigger", via="payload", server=None)

    @pytest.mark.parametrize(
        ("source", "expected_kind"),
        [
            ("schedule_wakeup", "scheduled-trigger"),
            ("loop_wakeup", "scheduled-trigger"),
            ("user", "composer"),
            ("sdk", "sdk"),
            ("system", "system"),
            ("poll_event", "poll_event"),
        ],
    )
    def test_payload_source_mapping(self, source: str, expected_kind: str) -> None:
        evt = make_prompt_event(prompt="check", session_id=None, source=source)
        assert evt.harness_origin == HarnessOrigin(kind=expected_kind, via="payload", server=None)


class TestPromptOriginMod:
    @requires_node_ts
    def test_mod_unit_suite_and_python_round_trip(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        mod_dir = tmp_path / "mod"
        mod_dir.mkdir()
        (mod_dir / "package.json").write_text('{"type": "module"}\n', encoding="utf-8")
        mod_copy = mod_dir / "prompt_origin.ts"
        shutil.copyfile(MOD_SOURCE, mod_copy)
        roundtrip_dir = resolve_plugin_data_dir()
        env = os.environ | {
            "CAPTAIN_HOOK_MOD_URL": mod_copy.as_uri(),
            "CAPTAIN_HOOK_ROUNDTRIP_DIR": str(roundtrip_dir),
        }
        proc = subprocess.run(
            [*node_ts_args(), str(MOD_TEST_MJS)],
            capture_output=True,
            text=True,
            env=env,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr

        monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "other-plugin-data"))
        long_prompt = f"{'p' * 199}🚀 scheduled prompt body"
        scheduled_evt = make_prompt_event(prompt=long_prompt, session_id="rt-scheduled")
        assert scheduled_evt.harness_origin == HarnessOrigin(kind="scheduled-trigger", via="marker", server=None)

        retyped_evt = make_prompt_event(prompt="check deploy status", session_id="rt-retyped")
        assert retyped_evt.harness_origin == HarnessOrigin(kind="composer", via="marker", server=None)

        channel_evt = make_prompt_event(
            prompt='<channel source="plugin:cc-inbox:channel">hello</channel>',
            session_id="rt-channel",
        )
        assert channel_evt.harness_origin == HarnessOrigin(
            kind="channel",
            via="marker",
            server="plugin:cc-inbox:channel",
        )
