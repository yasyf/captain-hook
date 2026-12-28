from __future__ import annotations

import importlib.resources
import json
from typing import Any

from captain_hook.types import CLAUDE_EVENTS, Event

PLUGIN_PREFIX = '"${CLAUDE_PLUGIN_ROOT}/bin/hook"'
GROK_UNSUPPORTED_EVENTS = {Event.PermissionRequest.name, Event.MessageDisplay.name}


def load_plugin_hooks() -> dict[str, Any]:
    """Read the shipped plugin ``hooks/hooks.json`` from the installed package data."""
    resource = importlib.resources.files("captain_hook") / "hooks" / "hooks.json"
    return json.loads(resource.read_text())


def expected_command(name: str) -> str:
    return f"{PLUGIN_PREFIX} run {name}"


class TestPluginHooksJson:
    def test_parses_to_a_hooks_mapping(self) -> None:
        assert isinstance(load_plugin_hooks()["hooks"], dict)

    def test_ships_in_the_installed_package(self) -> None:
        # importlib.resources resolves against the installed package, so this only passes
        # when hooks/hooks.json is packaged as data alongside the module.
        assert (importlib.resources.files("captain_hook") / "hooks" / "hooks.json").is_file()

    def test_covers_every_event_enum_member(self) -> None:
        assert set(load_plugin_hooks()["hooks"]) == {name for e in CLAUDE_EVENTS if (name := e.name)}

    def test_every_event_registers_exactly_the_binrun_hook(self) -> None:
        hooks = load_plugin_hooks()["hooks"]
        for name in (n for e in CLAUDE_EVENTS if (n := e.name)):
            [group] = hooks[name]
            timeout = {"timeout": 10} if name == Event.MessageDisplay.name else {}
            assert group["hooks"] == [{"type": "command", "command": expected_command(name)} | timeout]

    def test_ships_no_raw_review_or_sweep_entries(self) -> None:
        # The reviewer and sweep are native `run <Event>` dispatch now; no raw entry survives.
        commands = [
            entry["command"]
            for group in (grp for groups in load_plugin_hooks()["hooks"].values() for grp in groups)
            for entry in group["hooks"]
        ]
        assert not any("review run" in c or "review sweep" in c for c in commands)

    def test_registers_packaged_prompt_origin_module(self) -> None:
        modules: list[str] = load_plugin_hooks()["modules"]
        assert modules == ["./prompt_origin.ts"]
        hooks_dir = importlib.resources.files("captain_hook") / "hooks"
        for rel in modules:
            assert (hooks_dir / rel.removeprefix("./")).is_file()


class TestGrokPluginHooks:
    def test_grok_manifest_points_at_the_grok_hooks_file(self) -> None:
        manifest = json.loads((importlib.resources.files("captain_hook") / ".grok-plugin" / "plugin.json").read_text())
        assert manifest == {"name": "captain-hook", "hooks": "./hooks/grok-hooks.json"}

    def test_grok_hooks_are_the_plugin_hooks_minus_grok_unsupported_events(self) -> None:
        resource = importlib.resources.files("captain_hook") / "hooks" / "grok-hooks.json"
        hooks = load_plugin_hooks()["hooks"]
        assert json.loads(resource.read_text()) == {
            "hooks": {name: groups for name, groups in hooks.items() if name not in GROK_UNSUPPORTED_EVENTS}
        }
