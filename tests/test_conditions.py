from __future__ import annotations

import json
import re
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, get_args

import pytest
from cc_transcript.query import DEEP_LIFTS

from captain_hook import EditedSource, T, cli
from captain_hook.app import on
from captain_hook.conditions import (
    RewritingExistingPlan,
    UserSaid,
    check_condition,
    is_project_path,
    matches_conditions,
    workflow_opt_matches,
)
from captain_hook.events import (
    BaseHookEvent,
    PermissionRequestEvent,
    PreToolUseEvent,
    StopEvent,
    UserPromptSubmitEvent,
)
from captain_hook.primitives.commands import block_command, block_command_pattern
from captain_hook.snapshots.client import RemoteSession
from captain_hook.testing.helpers import fixture_line
from captain_hook.testing.snapshots import FixtureOwner
from captain_hook.types import (
    ALL_EVENTS,
    TOOL_EVENTS,
    Agent,
    And,
    Command,
    Content,
    CustomCondition,
    CwdHasFiles,
    Event,
    FilePath,
    FromSubagent,
    HookSpec,
    InPlanMode,
    LambdaCondition,
    Not,
    Or,
    Pattern,
    RanCommand,
    ReadFile,
    Regex,
    Runs,
    SkipPermissions,
    SourceEdits,
    StructuralConditionWarning,
    TCondition,
    TestFile,
    Tool,
    ToolInput,
    TouchedFile,
    UsedSkill,
    UsedTool,
    Waiting,
    WorkflowScript,
    condition_events,
)
from tests.helpers import (
    async_agent_launch,
    build_ctx,
    disk_fixture_session,
    fixture_session,
    make_event,
    make_transcript,
    make_transcript_ctx,
    notification_text,
    raw_assistant,
    raw_notification,
    raw_notification_attachment,
    raw_notification_enqueued,
    raw_queue_op,
    raw_text,
    raw_tool_result,
    raw_tool_use,
    waiting_evt,
    waiting_stop_evt,
    workflow_launch,
)


@pytest.fixture
def snapshot_owner() -> Iterator[FixtureOwner]:
    owner = FixtureOwner()
    try:
        yield owner
    finally:
        owner.close()


def messages_ctx(messages: list[dict[str, Any]] | None) -> Any:
    return build_ctx(transcript=fixture_session([]) if messages is None else disk_fixture_session(messages))


def make_tool_event(
    tool_name: str,
    tool_input: dict[str, Any] | None = None,
    ctx: Any = None,
    permission_mode: str | None = None,
) -> PreToolUseEvent:
    raw: dict[str, Any] = {"tool_name": tool_name, "tool_input": tool_input or {}}
    if permission_mode is not None:
        raw["permission_mode"] = permission_mode
    return PreToolUseEvent(_raw=raw, ctx=ctx or build_ctx())


class TestPatternCondition:
    @pytest.mark.parametrize(
        ("cond", "evt", "expected"),
        [
            pytest.param(
                Pattern("print($$$)"),
                make_tool_event("Edit", {"file_path": "a.py", "old_string": "", "new_string": "print('x')\n"}),
                True,
                id="string_pattern_matches",
            ),
            pytest.param(
                Pattern("print($$$)"),
                make_tool_event("Edit", {"file_path": "a.py", "old_string": "", "new_string": "logger.info('x')\n"}),
                False,
                id="string_pattern_no_match",
            ),
            pytest.param(
                Pattern("print($$$)"),
                make_tool_event("Edit", {"file_path": "a.py", "old_string": "", "new_string": "s = 'print(x)'\n"}),
                False,
                id="ignores_match_inside_string_literal",
            ),
            pytest.param(
                Pattern("panic($$$)"),
                make_tool_event(
                    "Edit", {"file_path": "main.go", "old_string": "", "new_string": 'func f() { panic("x") }\n'}
                ),
                True,
                id="language_inferred_from_extension",
            ),
            pytest.param(
                Pattern("panic($$$)", lang="go"),
                make_tool_event(
                    "Edit", {"file_path": "x.txt", "old_string": "", "new_string": 'func f() { panic("x") }\n'}
                ),
                True,
                id="lang_override_when_extension_unknown",
            ),
            pytest.param(
                Pattern("print($$$)"),
                make_tool_event("Edit", {"file_path": "notes.txt", "old_string": "", "new_string": "print('x')\n"}),
                False,
                id="unsupported_extension_no_match",
            ),
            pytest.param(
                Pattern("print($$$)"),
                make_tool_event("Read", {"file_path": "a.py"}),
                False,
                id="no_content_no_match",
            ),
            pytest.param(
                Pattern("os.system($CMD)"),
                make_tool_event("Edit", {"file_path": "a.py", "old_string": "", "new_string": 'os.system("ls")\n'}),
                True,
                id="captures_metavar",
            ),
        ],
    )
    def test_pattern(self, cond: TCondition, evt: PreToolUseEvent, expected: bool) -> None:
        assert check_condition(cond, evt) is expected

    def test_hashable_and_equal(self) -> None:
        assert hash(Pattern("print($$$)")) == hash(Pattern("print($$$)"))
        assert Pattern("print($$$)") == Pattern("print($$$)")
        assert Pattern("print($$$)", lang="go") != Pattern("print($$$)")


class TestToolCondition:
    @pytest.mark.parametrize(
        ("pattern", "tool_name", "expected"),
        [
            pytest.param("Edit|Write", "Edit", True, id="matches_edit"),
            pytest.param("Edit|Write", "Write", True, id="matches_write"),
            pytest.param("Edit|Write", "Bash", False, id="rejects_bash"),
            pytest.param("Bash", "Execute", True, id="bash_matches_execute"),
            pytest.param("Execute", "Bash", True, id="execute_matches_bash"),
            pytest.param("Write", "Create", True, id="write_matches_create"),
            pytest.param("Create", "Write", True, id="create_matches_write"),
            pytest.param("Agent", "Task", True, id="agent_matches_task"),
            pytest.param("Task", "Agent", True, id="task_matches_agent"),
            pytest.param("WebFetch", "FetchUrl", True, id="webfetch_matches_fetchurl"),
            pytest.param("FetchUrl", "WebFetch", True, id="fetchurl_matches_webfetch"),
            pytest.param("ExitPlanMode", "ExitSpecMode", True, id="exitplanmode_matches_exitspecmode"),
            pytest.param("ExitSpecMode", "ExitPlanMode", True, id="exitspecmode_matches_exitplanmode"),
        ],
    )
    def test_tool(self, pattern: str, tool_name: str, expected: bool) -> None:
        assert check_condition(Tool(pattern), make_tool_event(tool_name)) is expected

    def test_edit_tools_prebuilt(self) -> None:
        assert Tool.EditTools == Tool("Edit", "MultiEdit", "NotebookEdit", "Write")
        assert check_condition(Tool.EditTools, make_tool_event("NotebookEdit")) is True
        assert check_condition(Tool.EditTools, make_tool_event("Bash")) is False

    @pytest.mark.parametrize(
        ("event_cls", "expected"),
        [
            pytest.param(StopEvent, False, id="returns_false_for_stop_event"),
            pytest.param(UserPromptSubmitEvent, False, id="returns_false_for_user_prompt_event"),
        ],
    )
    def test_tool_non_tool_event(self, event_cls: type[BaseHookEvent], expected: bool) -> None:
        assert check_condition(Tool("Bash"), make_event(event_cls)) is expected


class TestFilePathCondition:
    @pytest.mark.parametrize(
        ("cond", "file_path", "expected"),
        [
            pytest.param(FilePath("*.py", "*.ts"), "a.py", True, id="matches_py"),
            pytest.param(FilePath("*.py", "*.ts"), "b.ts", True, id="matches_ts"),
            pytest.param(FilePath("*.py", "*.ts"), "c.rs", False, id="rejects_rs"),
        ],
    )
    def test_filepath_relative(self, cond: TCondition, file_path: str, expected: bool) -> None:
        evt = make_tool_event("Edit", {"file_path": file_path, "old_string": "", "new_string": ""})
        assert check_condition(cond, evt) is expected

    def test_filepath_returns_false_when_no_file(self) -> None:

        evt = make_tool_event("Bash", {"command": "echo hello"})
        assert check_condition(FilePath("*.py"), evt) is False

    def test_filepath_returns_false_for_stop_event(self) -> None:

        evt = make_event(StopEvent)
        assert check_condition(FilePath("*.py"), evt) is False

    @pytest.mark.parametrize(
        ("cond", "file_path", "expected"),
        [
            pytest.param(FilePath("*.py"), "a.py", True, id="matches_absolute_inside_project"),
            pytest.param(FilePath("*.py"), "/tmp/regex_check.py", False, id="rejects_absolute_outside_project"),
            pytest.param(
                FilePath("*.py", project_only=False),
                "/tmp/regex_check.py",
                True,
                id="opt_out_matches_absolute_outside_project",
            ),
        ],
    )
    def test_filepath_absolute(self, cond: TCondition, file_path: str, expected: bool, tmp_path: Path) -> None:
        path = file_path if file_path.startswith("/") else str(tmp_path / file_path)
        evt = make_tool_event(
            "Edit",
            {"file_path": path, "old_string": "", "new_string": ""},
            ctx=build_ctx(project_root=tmp_path),
        )
        assert check_condition(cond, evt) is expected

    def test_filepath_keyword_only_option(self) -> None:
        assert FilePath("*.py").project_only is True
        assert FilePath("*.py", project_only=False).project_only is False

    def test_filepath_rejects_unknown_kwarg(self) -> None:
        with pytest.raises(TypeError):
            FilePath("*.py", projectonly=False)  # type: ignore[call-arg]


class TestCommandCondition:
    @pytest.mark.parametrize(
        ("cond", "evt", "expected"),
        [
            pytest.param(
                Command(r"git\s+push\s+--force"),
                make_tool_event("Bash", {"command": "git push --force origin"}),
                True,
                id="matches_git_push_force",
            ),
            pytest.param(
                Command(r"git\s+push\s+--force"),
                make_tool_event("Bash", {"command": 'echo "git push --force"'}),
                True,
                id="matches_inside_echo",
            ),
            pytest.param(
                Command(r"git"),
                make_tool_event("Edit", {"file_path": "a.py", "old_string": "", "new_string": ""}),
                False,
                id="returns_false_for_edit_event",
            ),
            pytest.param(Command(r"git"), make_event(StopEvent), False, id="returns_false_for_stop_event"),
        ],
    )
    def test_command(self, cond: TCondition, evt: BaseHookEvent, expected: bool) -> None:
        assert check_condition(cond, evt) is expected

    @pytest.mark.filterwarnings("ignore::captain_hook.types.StructuralConditionWarning")
    def test_command_uses_search_not_match(self) -> None:

        evt = make_tool_event("Bash", {"command": "uv run mtest run bioqa/"})
        assert check_condition(Command(r"mtest\s+run"), evt) is True
        assert check_condition(Command(r"git"), evt) is False


class TestCommandNamePrefixWarning:
    @pytest.mark.parametrize(
        ("pattern", "spelling"),
        [
            pytest.param(
                r"\bgh\s+pr\s+create\b|\bgt\s+(submit|ship)\b|\bccx\s+vcs\s+ship\b",
                "Or(Runs('gh', 'pr', 'create'), Runs('gt', 'submit'), Runs('gt', 'ship'), Runs('ccx', 'vcs', 'ship'))",
                id="alternation_of_prefixes",
            ),
            pytest.param(r"git\s+stash", "Runs('git', 'stash')", id="two_token_prefix"),
            pytest.param(r"uv run pytest", "Runs('uv', 'run', 'pytest')", id="literal_spaces"),
            pytest.param(
                r"^npm\s+(run|exec)", "Or(Runs('npm', 'run'), Runs('npm', 'exec'))", id="start_anchored_group"
            ),
        ],
    )
    def test_warns_with_the_runs_spelling(self, pattern: str, spelling: str) -> None:
        with pytest.warns(StructuralConditionWarning, match=re.escape(spelling)):
            Command(pattern)

    @pytest.mark.parametrize(
        "pattern",
        [
            pytest.param(r"curl.*\|\s*sh", id="pipeline"),
            pytest.param(r"tee\s+>\s*out", id="redirect"),
            pytest.param(r"git\s+push\s+--force", id="long_flag"),
            pytest.param(r"rm\s+-rf", id="short_flag"),
            pytest.param(r"git\s+(rebase|reset|push\s+--force)", id="group_holding_a_flag"),
            pytest.param(r"^cat\s", id="partial_token"),
            pytest.param(r"git", id="bare_name"),
            pytest.param(r"^git\s+stash$", id="end_anchored_would_widen"),
            pytest.param(r"git" + r"\s+(a|b)" * 5, id="too_many_argvs_to_suggest"),
        ],
    )
    def test_silent_when_runs_cannot_say_it(self, pattern: str) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("error", StructuralConditionWarning)
            Command(pattern)

    def test_blames_the_author_not_the_primitive(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", StructuralConditionWarning)
            Command(r"git\s+stash")
            block_command(r"gh\s+pr\s+create", reason="no")
        assert [w.filename for w in caught] == [__file__, __file__]


class TestContentCondition:
    @pytest.mark.parametrize(
        ("cond", "evt", "expected"),
        [
            pytest.param(
                Content(r"import\s+pdb"),
                make_tool_event(
                    "Edit", {"file_path": "a.py", "old_string": "", "new_string": "import pdb; pdb.set_trace()"}
                ),
                True,
                id="matches_import_pdb",
            ),
            pytest.param(
                Content(r"import\s+pdb"),
                make_tool_event("Edit", {"file_path": "a.py", "old_string": "", "new_string": "import logging"}),
                False,
                id="rejects_import_logging",
            ),
            pytest.param(
                Content(r"import\s+pdb"),
                make_tool_event("Bash", {"command": "echo hi"}),
                False,
                id="returns_false_for_bash_event",
            ),
            pytest.param(Content(r"import"), make_event(StopEvent), False, id="returns_false_for_stop_event"),
        ],
    )
    def test_content(self, cond: TCondition, evt: BaseHookEvent, expected: bool) -> None:
        assert check_condition(cond, evt) is expected

    @pytest.mark.parametrize(
        ("cond", "expected"),
        [
            pytest.param(Content(r"import\s+re"), False, id="rejects_absolute_outside_project"),
            pytest.param(
                Content(r"import\s+re", project_only=False), True, id="opt_out_matches_absolute_outside_project"
            ),
        ],
    )
    def test_content_absolute_outside_project(self, cond: TCondition, expected: bool, tmp_path: Path) -> None:
        evt = make_tool_event(
            "Write",
            {"file_path": "/tmp/regex_check.py", "content": "import re"},
            ctx=build_ctx(project_root=tmp_path),
        )
        assert check_condition(cond, evt) is expected


class TestAgentCondition:
    @pytest.mark.parametrize(
        ("cond", "evt", "expected"),
        [
            pytest.param(
                Agent("cleanup|quality-gate"),
                make_tool_event("Agent", {"subagent_type": "cleanup", "prompt": "run cleanup"}),
                True,
                id="matches_cleanup",
            ),
            pytest.param(
                Agent("cleanup|quality-gate"),
                make_tool_event("Agent", {"subagent_type": "quality-gate", "prompt": "review code"}),
                True,
                id="matches_quality_gate",
            ),
            pytest.param(
                Agent("cleanup|quality-gate"),
                make_tool_event("Agent", {"subagent_type": "worker", "prompt": "do work"}),
                False,
                id="rejects_non_matching",
            ),
            pytest.param(
                Agent("cleanup"),
                make_tool_event("Bash", {"command": "echo hi"}),
                False,
                id="returns_false_for_bash",
            ),
            pytest.param(Agent("cleanup"), make_event(StopEvent), False, id="returns_false_for_stop"),
            pytest.param(
                Agent("quality-gate"),
                make_event(
                    PermissionRequestEvent,
                    {"tool_name": "Bash", "tool_input": {"command": "echo hi"}, "agent_type": "quality-gate"},
                ),
                True,
                id="matches_permission_request_raw_agent_type",
            ),
            pytest.param(
                Agent("quality-gate"),
                make_event(
                    PermissionRequestEvent,
                    {"tool_name": "Bash", "tool_input": {"command": "echo hi"}, "agent_type": "worker"},
                ),
                False,
                id="rejects_permission_request_other_agent",
            ),
        ],
    )
    def test_agent(self, cond: TCondition, evt: BaseHookEvent, expected: bool) -> None:
        assert check_condition(cond, evt) is expected


class TestToolInputCondition:
    @pytest.mark.parametrize(
        ("cond", "evt", "expected"),
        [
            pytest.param(
                ToolInput("model", r"(?i)\bhaiku\b"),
                make_tool_event("Agent", {"model": "haiku", "prompt": "do it"}),
                True,
                id="matches_haiku",
            ),
            pytest.param(
                ToolInput("model", r"(?i)\bhaiku\b"),
                make_tool_event("Agent", {"model": "claude-haiku-4-5", "prompt": "do it"}),
                True,
                id="matches_versioned_haiku",
            ),
            pytest.param(
                ToolInput("model", r"(?i)\bhaiku\b"),
                make_tool_event("Agent", {"model": "sonnet", "prompt": "do it"}),
                False,
                id="rejects_non_matching_model",
            ),
            pytest.param(
                ToolInput("model", r"(?i)\bhaiku\b"),
                make_tool_event("Agent", {"prompt": "do it"}),
                False,
                id="rejects_missing_field",
            ),
            pytest.param(
                ToolInput("edits", r"haiku"),
                make_tool_event("MultiEdit", {"file_path": "x.py", "edits": [{"old_string": "a", "new_string": "b"}]}),
                False,
                id="rejects_non_string_field",
            ),
            pytest.param(ToolInput("model", r"haiku"), make_event(StopEvent), False, id="returns_false_for_stop"),
        ],
    )
    def test_toolinput(self, cond: TCondition, evt: BaseHookEvent, expected: bool) -> None:
        assert check_condition(cond, evt) is expected


class TestWorkflowScriptCondition:
    def test_matches_inline_script(self) -> None:
        evt = make_tool_event("Workflow", {"script": "steps:\n  - agent: reviewer\n    model: 'haiku'\n"})
        assert check_condition(WorkflowScript(model="haiku"), evt) is True

    def test_rejects_inline_script_without_match(self) -> None:
        evt = make_tool_event("Workflow", {"script": "steps:\n  - agent: reviewer\n    model: 'sonnet'\n"})
        assert check_condition(WorkflowScript(model="haiku"), evt) is False

    @pytest.mark.parametrize(
        ("pinned", "expected"),
        [
            ("model: 'haiku'", True),
            ('model: "haiku"', True),
            ("model:'claude-haiku-4-5-20251001'", True),
            ("model: 'sonnet'", False),
            ("# a comment mentioning haiku with no pin", False),
        ],
        ids=["single-quoted", "double-quoted", "full-id-no-space", "other-model", "unpinned-mention"],
    )
    def test_model_matches_pinned_values_only(self, pinned: str, expected: bool) -> None:
        evt = make_tool_event("Workflow", {"script": f"await agent('x', {{ {pinned} }})"})
        assert check_condition(WorkflowScript(model="haiku"), evt) is expected

    def test_pattern_searches_raw_source(self) -> None:
        evt = make_tool_event("Workflow", {"script": "const FLEET = 12"})
        assert check_condition(WorkflowScript(r"FLEET = \d+"), evt) is True

    def test_requires_pattern_or_opts(self) -> None:
        with pytest.raises(ValueError, match="pattern and/or"):
            WorkflowScript()

    def test_pattern_and_opts_combine_and(self) -> None:
        cond = WorkflowScript(r"pipeline", model="haiku")
        pinned = make_tool_event("Workflow", {"script": "await agent('x', { model: 'haiku' })\nawait pipeline([])"})
        assert check_condition(cond, pinned) is True
        no_pipeline = make_tool_event("Workflow", {"script": "await agent('x', { model: 'haiku' })"})
        assert check_condition(cond, no_pipeline) is False

    def test_kwargs_normalized_order_insensitive_and_hashable(self) -> None:
        assert WorkflowScript(model="a", effort="b") == WorkflowScript(effort="b", model="a")
        assert hash(WorkflowScript(model="a", effort="b")) == hash(WorkflowScript(effort="b", model="a"))
        assert len({WorkflowScript(model="a", effort="b"), WorkflowScript(effort="b", model="a")}) == 1

    def test_workflow_opt_matches_reports_spans(self) -> None:
        source = "agent('x', {model: 'haiku'}); agent('y', {model: 'opus'})"
        matches = workflow_opt_matches(source, "model")
        assert [m.group(1) for m in matches] == ["haiku", "opus"]
        assert [source[m.start() : m.end()] for m in matches] == ["model: 'haiku'", "model: 'opus'"]

    @pytest.mark.parametrize(
        ("cond", "pinned", "expected"),
        [
            pytest.param(WorkflowScript(model="haiku"), 'model: "haiku"', True, id="double_quoted"),
            pytest.param(WorkflowScript(label=r"^mine:"), "label: `mine:${a.key}`", True, id="template_literal"),
            pytest.param(WorkflowScript(model=r"a\.model"), "model: a.model", True, id="bare_token_by_name"),
            pytest.param(WorkflowScript(model="haiku"), "model: a.model", False, id="bare_token_not_runtime_value"),
            pytest.param(WorkflowScript(retries=r"^3$"), "retries: 3", True, id="bare_number"),
            pytest.param(WorkflowScript(model="haiku"), 'model: "o\'haiku"', True, id="quote_mix_regression"),
            pytest.param(WorkflowScript(effort="high"), "effort: 'high'", True, id="per_key_high"),
            pytest.param(WorkflowScript(effort="low"), "effort: 'high'", False, id="per_key_reject"),
            pytest.param(WorkflowScript(effort="low"), "effort: 'very-low'", True, id="substring_documented"),
            pytest.param(
                WorkflowScript(effort=r"^low$"), "effort: 'very-low'", False, id="anchored_excludes_substring"
            ),
            pytest.param(WorkflowScript(model="high"), "effort: 'high'", False, id="cross_key_isolation"),
            pytest.param(WorkflowScript(agentType="x"), "subagentType: 'x'", False, id="key_boundary_word"),
        ],
    )
    def test_opt_value_forms(self, cond: WorkflowScript, pinned: str, expected: bool) -> None:
        evt = make_tool_event("Workflow", {"script": f"await agent('x', {{ {pinned} }})"})
        assert check_condition(cond, evt) is expected

    @pytest.mark.parametrize(
        ("script", "expected"),
        [
            pytest.param("await agent('x', { model: 'haiku', effort: 'low' })", True, id="both_pinned"),
            pytest.param("await agent('x', { model: 'haiku', effort: 'high' })", False, id="effort_mismatch"),
            pytest.param("await agent('x', { model: 'haiku' })", False, id="effort_absent"),
        ],
    )
    def test_multi_kwarg_ands(self, script: str, expected: bool) -> None:
        evt = make_tool_event("Workflow", {"script": script})
        assert check_condition(WorkflowScript(model="haiku", effort="low"), evt) is expected

    @pytest.mark.parametrize(
        ("script", "expected"),
        [
            pytest.param("// a comment mentioning model without a pin\nlog('go')", False, id="comment_prose_no_pin"),
            pytest.param('log(`uvx cc-transcript grep "model:" --tool Workflow`)', False, id="grep_line_in_template"),
        ],
    )
    def test_absence_and_adversarial(self, script: str, expected: bool) -> None:
        evt = make_tool_event("Workflow", {"script": script})
        assert check_condition(WorkflowScript(model="haiku"), evt) is expected

    def test_realism_mine_model_heuristics(self) -> None:
        script = (
            "const ANGLES = [{ key: 'a', model: 'opus' }]\n"
            "const found = await agent('mine', { label: `mine:${a.key}`, schema: SCHEMA, model: a.model })\n"
        )
        evt = make_tool_event("Workflow", {"script": script})
        assert check_condition(WorkflowScript(model="opus"), evt) is True
        assert check_condition(WorkflowScript(model="haiku"), evt) is False

    def test_valueless_key_does_not_swallow_next_line(self) -> None:
        # An empty `model:` at end of line must not capture the following line's token.
        evt = make_tool_event("Workflow", {"script": "steps:\n    model:\n    prompt: use haiku please\n"})
        assert check_condition(WorkflowScript(model=r"prompt"), evt) is False
        assert check_condition(WorkflowScript(model=r"haiku"), evt) is False

    def test_matches_script_path(self, tmp_path: Path) -> None:
        script = tmp_path / "wf.yaml"
        script.write_text("steps:\n  - agent: reviewer\n    model: 'haiku'\n")
        evt = make_tool_event("Workflow", {"script_path": str(script)})
        assert check_condition(WorkflowScript(model="haiku"), evt) is True

    def test_rejects_missing_script_path(self, tmp_path: Path) -> None:
        evt = make_tool_event("Workflow", {"script_path": str(tmp_path / "nope.yaml")})
        assert check_condition(WorkflowScript(r"haiku"), evt) is False

    def test_rejects_oversized_script_path(self, tmp_path: Path) -> None:
        script = tmp_path / "big.yaml"
        script.write_text("model: 'haiku'\n" + "x" * 1_000_001)
        evt = make_tool_event("Workflow", {"script_path": str(script)})
        assert check_condition(WorkflowScript(r"haiku"), evt) is False

    def test_returns_false_for_non_workflow_tool(self) -> None:
        evt = make_tool_event("Bash", {"command": "echo model: haiku"})
        assert check_condition(WorkflowScript(r"haiku"), evt) is False

    def test_returns_false_for_stop_event(self) -> None:
        assert check_condition(WorkflowScript(r"haiku"), make_event(StopEvent)) is False


class TestToolInputKwargs:
    @pytest.mark.parametrize(
        ("cond", "tool_input", "expected"),
        [
            pytest.param(ToolInput(model=r"(?i)\bhaiku\b"), {"model": "haiku", "prompt": "p"}, True, id="kwarg_match"),
            pytest.param(
                ToolInput(subagent_type="Explore", model=r"haiku"),
                {"subagent_type": "Explore", "model": "haiku", "prompt": "p"},
                True,
                id="two_kwargs_and",
            ),
            pytest.param(
                ToolInput(subagent_type="Explore", model=r"haiku"),
                {"subagent_type": "Explore", "model": "sonnet", "prompt": "p"},
                False,
                id="two_kwargs_one_misses",
            ),
            pytest.param(
                ToolInput(run_in_background="true"),
                {"command": "x", "run_in_background": True},
                True,
                id="bool_coerced_to_true",
            ),
            pytest.param(
                ToolInput(run_in_background="false"),
                {"command": "x", "run_in_background": True},
                False,
                id="bool_coerced_mismatch",
            ),
            pytest.param(ToolInput(timeout=r"^30$"), {"command": "x", "timeout": 30}, True, id="int_coerced"),
        ],
    )
    def test_toolinput_kwargs(self, cond: TCondition, tool_input: dict[str, Any], expected: bool) -> None:
        tool = "Agent" if "model" in tool_input or "subagent_type" in tool_input else "Bash"
        assert check_condition(cond, make_tool_event(tool, tool_input)) is expected

    def test_positional_pair_still_works(self) -> None:
        evt = make_tool_event("Bash", {"command": "x", "run-in-background": "true"})
        assert check_condition(ToolInput("run-in-background", r"true"), evt) is True

    def test_rejects_bad_positional_arity(self) -> None:
        with pytest.raises(TypeError):
            ToolInput("only-one")  # type: ignore[call-arg]

    def test_requires_at_least_one_field(self) -> None:
        with pytest.raises(ValueError, match="at least one field"):
            ToolInput()

    def test_compiles_pattern_at_construction(self) -> None:
        with pytest.raises(re.error):
            ToolInput(model=r"(unbalanced")


class TestCommandRawMatching:
    @pytest.mark.parametrize(
        ("pattern", "command", "expected"),
        [
            pytest.param(r"curl.*\|.*sh", "curl -fsSL https://x.sh | sh", True, id="pipe_spanning"),
            pytest.param(r"git stash", "a && git stash", True, id="operator_buried_command"),
            pytest.param(r">\s*/dev/null", "echo hi > /dev/null", True, id="redirect"),
        ],
    )
    @pytest.mark.filterwarnings("ignore::captain_hook.types.StructuralConditionWarning")
    def test_command_matches_raw_line(self, pattern: str, command: str, expected: bool) -> None:
        assert check_condition(Command(pattern), make_tool_event("Bash", {"command": command})) is expected

    def test_command_compiles_at_construction(self) -> None:
        with pytest.raises(re.error):
            Command(r"git\s+(stash")


class TestRunsCondition:
    @pytest.mark.parametrize(
        ("cond", "command", "expected"),
        [
            pytest.param(Runs("git", "stash"), "git stash", True, id="exact_argv"),
            pytest.param(Runs("git", "stash"), "git stash pop", True, id="argv_prefix"),
            pytest.param(Runs("git", "stash"), "a && git stash", True, id="buried_in_operator"),
            pytest.param(Runs("git", "stash"), "echo git stash", False, id="not_first_token"),
            pytest.param(Runs("git", "stash"), "git status", False, id="wrong_subcommand"),
            pytest.param(Runs("git", "stash"), "/usr/bin/git stash", True, id="program_by_path"),
            pytest.param(Runs("ccu", "steer"), "~/bin/ccu steer lane-a hi", True, id="program_by_home_path"),
            pytest.param(Runs("uv", "run", "pytest"), "uv run pytest -x", True, id="three_token_prefix"),
            pytest.param(Runs("git", "push"), "git -C /tmp push", True, id="git_C_value_flag"),
            pytest.param(Runs("git", "push"), "git -C/tmp push", True, id="git_C_attached"),
            pytest.param(Runs("git", "push"), "git --git-dir=/tmp/.git push", True, id="git_dir_flag"),
            pytest.param(Runs("git", "commit"), "git -c user.name=x --no-pager commit -m y", True, id="git_globals"),
            pytest.param(Runs("git", "switch", "-c"), "git -C /tmp switch -c feature", True, id="verb_flag_kept"),
            pytest.param(Runs("git", "push"), "git -C /tmp status", False, id="git_C_wrong_verb"),
            pytest.param(Runs("git", "push"), "git -C push", False, id="git_C_eats_the_verb"),
            pytest.param(Runs("git", "stash"), "git --help stash", False, id="help_is_not_the_verb"),
            pytest.param(Runs("git", "stash"), "git -C /tmp -h stash", False, id="short_help_is_not_the_verb"),
            pytest.param(Runs("git", "stash"), "git help stash", False, id="help_verb_is_not_stash"),
        ],
    )
    def test_runs(self, cond: TCondition, command: str, expected: bool) -> None:
        assert check_condition(cond, make_tool_event("Bash", {"command": command})) is expected

    def test_runs_false_for_non_bash(self) -> None:
        assert check_condition(Runs("git", "stash"), make_event(StopEvent)) is False


class TestCwdHasFilesCondition:
    def _event(self, cwd: str | None) -> PreToolUseEvent:
        raw: dict[str, Any] = {"tool_name": "Bash", "tool_input": {"command": "uv sync"}}
        if cwd is not None:
            raw["cwd"] = cwd
        return PreToolUseEvent(_raw=raw, ctx=build_ctx())

    def test_all_markers_present_matches(self, tmp_path: Path) -> None:
        (tmp_path / "Cargo.toml").write_text("[package]\n")
        (tmp_path / "pyproject.toml").write_text("[project]\n")
        assert check_condition(CwdHasFiles("Cargo.toml", "pyproject.toml"), self._event(str(tmp_path))) is True

    def test_missing_one_marker_fails_and_semantics(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text("[project]\n")  # Cargo.toml absent
        assert check_condition(CwdHasFiles("Cargo.toml", "pyproject.toml"), self._event(str(tmp_path))) is False

    def test_single_marker_present_matches(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text("[project]\n")
        assert check_condition(CwdHasFiles("pyproject.toml"), self._event(str(tmp_path))) is True

    def test_no_cwd_never_matches(self, tmp_path: Path) -> None:
        (tmp_path / "Cargo.toml").write_text("")
        (tmp_path / "pyproject.toml").write_text("")
        assert check_condition(CwdHasFiles("Cargo.toml", "pyproject.toml"), self._event(None)) is False

    def test_empty_names_never_matches(self, tmp_path: Path) -> None:
        assert check_condition(CwdHasFiles(), self._event(str(tmp_path))) is False

    def test_directory_named_like_marker_fails(self, tmp_path: Path) -> None:
        (tmp_path / "Cargo.toml").mkdir()  # a directory, not a file
        (tmp_path / "pyproject.toml").write_text("")
        assert check_condition(CwdHasFiles("Cargo.toml", "pyproject.toml"), self._event(str(tmp_path))) is False

    def test_event_agnostic_valid_events(self) -> None:
        assert condition_events(CwdHasFiles("Cargo.toml")) == ALL_EVENTS


class TestLambdaCondition:
    def test_wraps_callable_as_check(self) -> None:
        from captain_hook import LambdaCondition

        cond = LambdaCondition(lambda evt: evt.tool_name == "Bash")
        assert check_condition(cond, make_tool_event("Bash", {"command": "ls"})) is True
        assert (
            check_condition(cond, make_tool_event("Edit", {"file_path": "a.py", "old_string": "", "new_string": ""}))
            is False
        )

    def test_is_custom_condition_valid_on_all_events(self) -> None:
        from captain_hook import CustomCondition, LambdaCondition
        from captain_hook.types import ALL_EVENTS, condition_events

        cond = LambdaCondition(lambda evt: True)
        assert isinstance(cond, CustomCondition)
        assert condition_events(cond) == ALL_EVENTS


class TestCombinators:
    def test_and_all_match(self) -> None:
        evt = make_tool_event("Bash", {"command": "git stash"})
        assert check_condition(And(Tool("Bash"), Runs("git", "stash")), evt) is True
        assert check_condition(And(Tool("Edit"), Runs("git", "stash")), evt) is False

    def test_not_inverts(self) -> None:
        evt = make_tool_event("Bash", {"command": "git status"})
        assert check_condition(Not(Runs("git", "stash")), evt) is True
        assert check_condition(Not(Tool("Bash")), evt) is False

    def test_or_nesting_and_not(self) -> None:
        evt = make_tool_event("Edit", {"file_path": "a.py", "old_string": "", "new_string": ""})
        cond = Or(And(Tool("Edit", "Write"), FilePath("*.py")), Tool("Bash"))
        assert check_condition(cond, evt) is True


class TestConditionEvents:
    def test_restricted_classes_are_pinned(self) -> None:
        expected = {
            Tool: TOOL_EVENTS,
            ToolInput: TOOL_EVENTS,
            WorkflowScript: TOOL_EVENTS,
            Command: TOOL_EVENTS,
            Runs: TOOL_EVENTS,
            FilePath: TOOL_EVENTS,
            Content: TOOL_EVENTS,
            Pattern: TOOL_EVENTS,
            TestFile: TOOL_EVENTS,
            SourceEdits: TOOL_EVENTS,
            Agent: TOOL_EVENTS | Event.SubagentStart | Event.SubagentStop,
        }
        restricted = {
            condition_type: vars(condition_type)["valid_events"]
            for condition_type in get_args(TCondition)
            if "valid_events" in vars(condition_type) and vars(condition_type)["valid_events"] != ALL_EVENTS
        }

        assert restricted == expected
        assert {
            condition_type for condition_type in get_args(TCondition) if "valid_events" in vars(condition_type)
        } == {*expected, CustomCondition}
        assert vars(CustomCondition)["valid_events"] == ALL_EVENTS

    def test_and_intersects_child_events(self) -> None:
        assert condition_events(And(Agent("Explore"), Tool("Bash"))) == TOOL_EVENTS

    def test_or_unions_child_events(self) -> None:
        assert condition_events(Or(Agent("Explore"), Tool("Bash"))) == (
            TOOL_EVENTS | Event.SubagentStart | Event.SubagentStop
        )

    def test_not_is_valid_on_all_events(self) -> None:
        assert condition_events(Not(Tool("Bash"))) == ALL_EVENTS

    def test_nested_combinators_recurse(self) -> None:
        condition = And(Or(Agent("Explore"), Tool("Bash")), Runs("git", "status"))
        assert condition_events(condition) == TOOL_EVENTS

    def test_condition_without_restriction_is_valid_on_all_events(self) -> None:
        assert condition_events(InPlanMode()) == ALL_EVENTS

    def test_disjoint_registration_raises(self) -> None:
        condition = And(Tool("Bash"), InPlanMode())

        with pytest.raises(TypeError) as exc_info:

            @on(Event.SessionStart, only_if=[condition])
            def handler(evt: BaseHookEvent) -> None:
                return None

        assert str(exc_info.value) == (
            "And(conditions=(Tool(names=('Bash',)), InPlanMode())) in only_if can never match on "
            "<Event.SessionStart: 512> — it reads the current tool input, which only exists on "
            "<Event.PreToolUse|PostToolUse|PostToolUseFailure|PermissionRequest: 2055>."
        )


class TestVariadicNames:
    def test_tool_variadic_and_pipe_equivalent(self) -> None:
        assert Tool("Bash", "Execute") == Tool("Bash|Execute")
        assert check_condition(Tool("Edit", "Write"), make_tool_event("Write")) is True

    def test_agent_variadic_and_pipe_equivalent(self) -> None:
        assert Agent("Explore", "claude-code-guide") == Agent("Explore|claude-code-guide")
        evt = make_tool_event("Agent", {"subagent_type": "Explore", "prompt": "p"})
        assert check_condition(Agent("Explore", "claude-code-guide"), evt) is True


class TestTestFileCondition:
    @pytest.mark.parametrize(
        ("cond", "evt", "expected"),
        [
            pytest.param(
                TestFile(),
                make_tool_event("Edit", {"file_path": "tests/test_foo.py", "old_string": "", "new_string": ""}),
                True,
                id="matches_test_file",
            ),
            pytest.param(
                TestFile(),
                make_tool_event("Edit", {"file_path": "bioqa/main.py", "old_string": "", "new_string": ""}),
                False,
                id="rejects_non_test_file",
            ),
            pytest.param(
                TestFile(), make_tool_event("Bash", {"command": "echo hi"}), False, id="returns_false_for_bash"
            ),
            pytest.param(TestFile(), make_event(StopEvent), False, id="returns_false_for_stop"),
        ],
    )
    def test_testfile(self, cond: TCondition, evt: BaseHookEvent, expected: bool) -> None:
        assert check_condition(cond, evt) is expected

    @pytest.mark.parametrize(
        ("cond", "expected"),
        [
            pytest.param(TestFile(), False, id="rejects_absolute_outside_project"),
            pytest.param(TestFile(project_only=False), True, id="opt_out_matches_absolute_outside_project"),
        ],
    )
    def test_testfile_absolute_outside_project(self, cond: TCondition, expected: bool, tmp_path: Path) -> None:
        evt = make_tool_event(
            "Edit",
            {"file_path": "/tmp/test_regex_check.py", "old_string": "", "new_string": ""},
            ctx=build_ctx(project_root=tmp_path),
        )
        assert check_condition(cond, evt) is expected


class TestIsProjectPath:
    def test_relative_paths_always_in_project(self, tmp_path: Path) -> None:
        assert is_project_path("a.py", tmp_path) is True
        assert is_project_path(Path("src/a.py"), tmp_path) is True

    def test_absolute_inside_root(self, tmp_path: Path) -> None:
        inside = tmp_path / "src" / "a.py"
        assert is_project_path(str(inside), tmp_path) is True
        assert is_project_path(inside, tmp_path) is True

    def test_absolute_outside_root(self, tmp_path: Path) -> None:
        assert is_project_path("/tmp/claude-scratch/x.js", tmp_path) is False
        assert is_project_path(Path("/tmp/claude-scratch/x.js"), tmp_path) is False

    def test_no_root_always_in_project(self) -> None:
        assert is_project_path("/tmp/claude-scratch/x.js", None) is True
        assert is_project_path(Path("a.py"), None) is True


class TestSourceEditsCondition:
    def test_relative_source_matches(self, tmp_path: Path) -> None:
        evt = make_tool_event(
            "Edit",
            {"file_path": "a.py", "old_string": "", "new_string": ""},
            ctx=build_ctx(project_root=tmp_path),
        )
        assert check_condition(SourceEdits(), evt) is True

    @pytest.mark.parametrize(
        ("cond", "file_path", "expected"),
        [
            pytest.param(SourceEdits(), "a.py", True, id="matches_absolute_inside_project"),
            pytest.param(SourceEdits(), "/tmp/scratch/a.py", False, id="rejects_absolute_outside_project"),
            pytest.param(
                SourceEdits(project_only=False),
                "/tmp/scratch/a.py",
                True,
                id="opt_out_matches_absolute_outside_project",
            ),
        ],
    )
    def test_sourceedits_absolute(
        self, cond: TCondition, file_path: str, expected: bool, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        # Root basename must not start with "test_": the ``.py`` test-file glob matches any path
        # under a "test_"-prefixed ancestor, and pytest names the ``tmp_path`` dir after the test.
        root = tmp_path_factory.mktemp("repo")
        path = file_path if file_path.startswith("/") else str(root / file_path)
        evt = make_tool_event(
            "Edit",
            {"file_path": path, "old_string": "", "new_string": ""},
            ctx=build_ctx(project_root=root),
        )
        assert check_condition(cond, evt) is expected

    def test_project_only_default_true(self) -> None:
        assert SourceEdits().project_only is True
        assert SourceEdits(project_only=False).project_only is False

    def test_include_tests_paths_and_langs(self, tmp_path: Path) -> None:
        ctx = build_ctx(project_root=tmp_path)
        test_evt = make_tool_event(
            "Edit", {"file_path": "tests/test_a.py", "old_string": "", "new_string": ""}, ctx=ctx
        )
        assert check_condition(SourceEdits(), test_evt) is False
        assert check_condition(SourceEdits(include_tests=True), test_evt) is True

        src_evt = make_tool_event("Edit", {"file_path": "src/app.py", "old_string": "", "new_string": ""}, ctx=ctx)
        assert check_condition(SourceEdits(paths="src/**"), src_evt) is True
        assert check_condition(SourceEdits(paths="lib/**"), src_evt) is False

        ts_evt = make_tool_event("Edit", {"file_path": "a.ts", "old_string": "", "new_string": ""}, ctx=ctx)
        assert check_condition(SourceEdits(lang="ts"), ts_evt) is True
        assert check_condition(SourceEdits(lang="py"), ts_evt) is False


class TestEditedSourceScoping:
    def _check(self, tool: str, tool_input: dict[str, Any], root: Path) -> bool:
        ctx = build_ctx(transcript=make_transcript(T.assistant(T.tool(tool, **tool_input))), project_root=root)
        return EditedSource().check(make_event(StopEvent, ctx=ctx))

    def test_scratchpad_write_excluded(self, tmp_path: Path) -> None:
        tool_input = {
            "file_path": "/tmp/claude-scratch/wf_0be55dd2/r4.js",
            "content": "if (x.length < 1000) throw new Error('tripwire')",
        }
        assert self._check("Write", tool_input, tmp_path) is False

    def test_repo_relative_edit_included(self, tmp_path: Path) -> None:
        tool_input = {"file_path": "src/app.py", "old_string": "", "new_string": "x"}
        assert self._check("Edit", tool_input, tmp_path) is True

    def test_absolute_under_root_edit_included(self, tmp_path_factory: pytest.TempPathFactory) -> None:
        # Root basename must not start with "test_" (see TestSourceEditsCondition.test_sourceedits_absolute).
        root = tmp_path_factory.mktemp("repo")
        tool_input = {"file_path": str(root / "src" / "app.py"), "old_string": "", "new_string": "x"}
        assert self._check("Edit", tool_input, root) is True

    def test_exclude_suffixes_parameter_reclassifies_source(self, tmp_path: Path) -> None:
        # A .py edit is source by default; excluding .py demotes it to non-source (no review demanded).
        ctx = build_ctx(
            transcript=make_transcript(
                T.assistant(T.tool("Edit", file_path="src/app.py", old_string="", new_string="x"))
            ),
            project_root=tmp_path,
        )
        evt = make_event(StopEvent, ctx=ctx)
        assert EditedSource().check(evt) is True
        assert EditedSource(exclude_suffixes=(".py",)).check(evt) is False

    def test_root_source_edit_does_not_request_deep_inputs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cc_transcript.query import Session

        transcript = make_transcript(T.assistant(T.tool("Edit", file_path="src/app.py", old_string="", new_string="x")))
        ctx = build_ctx(transcript=transcript, project_root=tmp_path)
        monkeypatch.setattr(Session, "deep_inputs", lambda _: pytest.fail("root source edit requested deep inputs"))

        assert EditedSource().check(make_event(StopEvent, ctx=ctx)) is True

    @pytest.mark.parametrize(
        ("root_file", "child_file", "exclude_suffixes", "expected"),
        [
            ("README.md", "src/child.py", (".md",), True),
            ("src/main.py", "src/child.rs", (".py",), True),
            ("README.md", "docs/child.py", (".md",), False),
            ("/outside/main.py", "/outside/child.py", (), False),
            ("tests/test_main.py", "tests/test_child.py", (), False),
            (".claude/workflow.py", ".github/check.py", (), False),
        ],
    )
    def test_root_negative_keeps_deep_source_scope(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        root_file: str,
        child_file: str,
        exclude_suffixes: tuple[str, ...],
        expected: bool,
    ) -> None:
        from cc_transcript.query import Session

        transcript = make_transcript(T.assistant(T.tool("Edit", file_path=root_file, old_string="", new_string="x")))
        child = make_transcript(T.assistant(T.tool("Write", file_path=child_file, content="x")))
        calls = []

        def deep_inputs(session: Session) -> Iterator[Any]:
            calls.append(session)
            yield session.predicate_inputs
            yield child.predicate_inputs

        monkeypatch.setattr(Session, "deep_inputs", deep_inputs)
        evt = make_event(StopEvent, ctx=build_ctx(transcript=transcript, project_root=tmp_path))

        assert EditedSource(exclude_suffixes=exclude_suffixes).check(evt) is expected
        assert calls == [transcript]

    def test_root_source_edit_does_not_resolve_registered_history(
        self, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from captain_hook.snapshots.client import GraphSources
        from tests.test_snapshot_fixture_owner import write_messages

        root = tmp_path_factory.mktemp("repo")
        monkeypatch.setenv("TMPDIR", str(root))
        path = root / "root.jsonl"
        write_messages(
            path,
            raw_text("user", "edit"),
            raw_assistant(raw_tool_use("Edit", {"file_path": "src/app.py", "old_string": "a", "new_string": "b"})),
        )
        fixture = FixtureOwner()
        fixture.client.bind_tool_registry({})
        operations = []
        exchange = fixture.client._exchange

        def record(wrapper):
            operations.append(wrapper["request"]["operation"])
            return exchange(wrapper)

        fixture.client._exchange = record
        try:
            transcript = fixture.load(path).with_registered_sources(
                GraphSources(thread_ids=tuple(f"thread-{index}" for index in range(918)), roots=(root,))
            )
            try:
                before = fixture.client.call("stats")["data"]["counters"]
                evt = make_event(StopEvent, ctx=build_ctx(transcript=transcript, project_root=root))

                assert EditedSource().check(evt) is True

                after = fixture.client.call("stats")["data"]["counters"]
                assert not {"prepare_graph", "query_graph", "warm_registered", "locate"}.intersection(operations)
                assert after["discovery_entries_examined"] == before["discovery_entries_examined"] == 0
                assert after["source_opens"] == before["source_opens"]
                assert after["cold_parses"] == before["cold_parses"]
            finally:
                transcript.release()
        finally:
            fixture.close()

    @pytest.mark.parametrize(
        ("edited", "expected"),
        [
            pytest.param("src/app.py", True, id="source"),
            pytest.param("docs/guide.py", False, id="under-an-excluded-directory"),
            pytest.param("README.md", False, id="excluded-suffix"),
            pytest.param("tests/test_app.py", False, id="test-file"),
        ],
    )
    def test_a_remote_session_answers_without_paging_predicate_inputs(
        self,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
        edited: str,
        expected: bool,
    ) -> None:
        from captain_hook.snapshots.client import GraphSources
        from tests.test_snapshot_fixture_owner import write_messages

        root = tmp_path_factory.mktemp("repo")
        monkeypatch.setenv("TMPDIR", str(root))
        path = root / "root.jsonl"
        write_messages(
            path,
            raw_text("user", "edit"),
            raw_assistant(raw_tool_use("Edit", {"file_path": edited, "old_string": "a", "new_string": "b"})),
        )
        fixture = FixtureOwner()
        fixture.client.bind_tool_registry({})
        kinds = []
        exchange = fixture.client._exchange

        def record(wrapper):
            if isinstance(query := wrapper["request"].get("query"), dict):
                kinds.append(query["kind"])
            return exchange(wrapper)

        fixture.client._exchange = record
        try:
            transcript = fixture.load(path).with_registered_sources(GraphSources(thread_ids=(), roots=(root,)))
            try:
                evt = make_event(StopEvent, ctx=build_ctx(transcript=transcript, project_root=root))

                assert EditedSource().check(evt) is expected
                assert set(kinds) == {"has_source_edit"}
            finally:
                transcript.release()
        finally:
            fixture.close()


def skill_evt(skill: str) -> BaseHookEvent:
    ctx = build_ctx(transcript=make_transcript(T.user("go"), T.assistant(T.tool("Skill", skill=skill))))
    return make_tool_event("Bash", {"command": "echo"}, ctx=ctx)


def read_evt(path: str) -> BaseHookEvent:
    ctx = messages_ctx([T.assistant(T.tool("Read", file_path=path))])
    return make_tool_event("Bash", {"command": "echo"}, ctx=ctx)


class TestUsedSkillCondition:
    @pytest.mark.parametrize(
        ("cond", "skill", "expected"),
        [
            pytest.param(UsedSkill("codex"), "codex", True, id="bare_matches_bare"),
            pytest.param(UsedSkill("codex"), "codex:codex", True, id="bare_matches_plugin_suffix"),
            pytest.param(UsedSkill("slop-cop-check"), "slop-cop:slop-cop-check", True, id="suffix_across_plugin"),
            pytest.param(UsedSkill("codex", "agent-browser"), "agent-browser", True, id="variadic_second_name"),
            pytest.param(UsedSkill("codex|agent-browser"), "agent-browser", True, id="pipe_back_compat"),
            pytest.param(UsedSkill("codex"), "other", False, id="rejects_non_matching"),
            pytest.param(UsedSkill("codex"), "codex:other", False, id="rejects_wrong_suffix"),
        ],
    )
    def test_usedskill(self, cond: TCondition, skill: str, expected: bool) -> None:
        assert check_condition(cond, skill_evt(skill)) is expected

    def test_session_scope_spans_turns(self) -> None:
        ctx = build_ctx(
            transcript=make_transcript(
                T.user("run codex on this"),
                T.assistant(T.tool("Skill", skill="codex")),
                T.user("now continue"),
                T.assistant("ok"),
            )
        )
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(UsedSkill("codex", scope="session"), evt) is True
        assert check_condition(UsedSkill("codex"), evt) is False

    def test_default_scope_sees_current_turn(self) -> None:
        ctx = build_ctx(
            transcript=make_transcript(
                T.user("run codex on this"),
                T.assistant(T.tool("Skill", skill="codex")),
            )
        )
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(UsedSkill("codex"), evt) is True


class TestUsedToolCondition:
    def test_session_scope_spans_turns(self) -> None:
        ctx = build_ctx(
            transcript=make_transcript(
                T.user("plan this out"),
                T.assistant(T.tool("EnterPlanMode")),
                T.user("now continue"),
                T.assistant("ok"),
            )
        )
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(UsedTool("EnterPlanMode", scope="session"), evt) is True
        assert check_condition(UsedTool("EnterPlanMode"), evt) is False

    def test_default_scope_sees_current_turn(self) -> None:
        ctx = build_ctx(
            transcript=make_transcript(
                T.user("stop and replan"),
                T.assistant(T.tool("EnterPlanMode")),
            )
        )
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(UsedTool("EnterPlanMode"), evt) is True

    def test_pipe_and_variadic_names(self) -> None:
        ctx = build_ctx(transcript=make_transcript(T.user("go"), T.assistant(T.tool("Write", file_path="x.py"))))
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(UsedTool("Edit", "Write"), evt) is True
        assert check_condition(UsedTool("Edit|Write"), evt) is True
        assert check_condition(UsedTool("EnterPlanMode"), evt) is False


class TestUserSaidCondition:
    def test_regex_over_prompts(self) -> None:
        ctx = build_ctx(transcript=make_transcript(T.user("please just COMMIT it"), T.assistant("ok")))
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(UserSaid("just commit"), evt) is True
        assert check_condition(UserSaid(r"\bdeploy\b"), evt) is False

    def test_default_scope_sees_only_current_prompt(self) -> None:
        ctx = build_ctx(
            transcript=make_transcript(
                T.user("re-enter plan mode"),
                T.assistant("ok"),
                T.user("now fix the typo"),
                T.assistant("ok"),
            )
        )
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(UserSaid("plan mode", scope="session"), evt) is True
        assert check_condition(UserSaid("plan mode"), evt) is False
        assert check_condition(UserSaid("fix the typo"), evt) is True

    def test_session_scope_reads_prompts_past_a_turn_over_the_record_bound(
        self, tmp_path: Path, snapshot_owner: FixtureOwner
    ) -> None:
        path = tmp_path / "session.jsonl"
        lines = [raw_text("user", "re-enter plan mode"), raw_text("assistant", "ok"), raw_text("user", "now build it")]
        lines += [
            raw_assistant(raw_tool_use("Bash", {"command": f"echo {index} {'x' * 400_000}"}, f"b{index}"))
            for index in range(3)
        ]
        path.write_text("".join(json.dumps(fixture_line(index, line)) + "\n" for index, line in enumerate(lines)))
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=build_ctx(transcript=snapshot_owner.load(path)))
        assert check_condition(UserSaid("plan mode", scope="session"), evt) is True
        assert check_condition(UserSaid("deploy", scope="session"), evt) is False


class TestReadFileCondition:
    @pytest.mark.parametrize(
        ("cond", "path", "expected"),
        [
            pytest.param(ReadFile("*.md"), "/repo/STYLEGUIDE.md", True, id="glob_star_md"),
            pytest.param(ReadFile("STYLEGUIDE.md"), "/repo/sub/STYLEGUIDE.md", True, id="basename_any_dir"),
            pytest.param(ReadFile("**/docs/**"), "/repo/docs/guide/x.qmd", True, id="glob_recursive_dir"),
            pytest.param(ReadFile("**/docs/styleguide/**"), "/repo/docs/styleguide/a.md", True, id="glob_nested"),
            pytest.param(ReadFile("STYLEGUIDE.md", "**/docs/**"), "/repo/docs/x.md", True, id="any_of_globs"),
            pytest.param(ReadFile("docs/**"), "docs/guide/x.qmd", True, id="glob_relative_path"),
            pytest.param(ReadFile("*.md"), "/repo/main.py", False, id="rejects_non_matching_ext"),
            pytest.param(ReadFile("**/docs/**"), "/repo/src/main.py", False, id="rejects_wrong_dir"),
        ],
    )
    def test_readfile(self, cond: TCondition, path: str, expected: bool) -> None:
        assert check_condition(cond, read_evt(path)) is expected


class TestTouchedFileCondition:
    def test_touchedfile_matches_edit(self) -> None:

        ctx = make_transcript_ctx(has_edit_to_result=True)
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(TouchedFile("**/www/src/**"), evt) is True
        ctx.transcript.has_edit_to.assert_called_once_with("**/www/src/**", subagents=False)

    def test_touchedfile_rejects_non_matching(self) -> None:

        ctx = make_transcript_ctx(has_edit_to_result=False)
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(TouchedFile("**/www/src/**"), evt) is False


class TestRanCommandCondition:
    def test_rancommand_matches(self) -> None:

        ctx = make_transcript_ctx(has_command_result=True)
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(RanCommand("codex", "exec"), evt) is True
        ctx.transcript.has_command.assert_called_once_with("codex", "exec", subagents=True)

    def test_rancommand_rejects(self) -> None:

        ctx = make_transcript_ctx(has_command_result=False)
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(RanCommand("codex", "exec"), evt) is False

    @pytest.mark.parametrize(
        ("condition", "expected"),
        [
            pytest.param(RanCommand("drive", "job", "add"), True, id="session_by_default"),
            pytest.param(RanCommand("drive", "job", "add", scope="turn"), False, id="earlier_turn"),
            pytest.param(RanCommand(Regex(r"\bdrive job add\b"), scope="turn"), False, id="earlier_turn_regex"),
            pytest.param(RanCommand("cci", "post", scope="turn"), True, id="current_turn"),
        ],
    )
    def test_scope_bounds_the_search(self, condition: RanCommand, expected: bool) -> None:
        ctx = build_ctx(
            transcript=make_transcript(
                T.user("start the reader"),
                *T.tool_turn("Bash", command="drive job add reader --order o1"),
                T.user("now hand off its report"),
                *T.tool_turn("Bash", command="cci post --kind handoff"),
            )
        )
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(condition, evt) is expected
        assert matches_conditions(HookSpec(events=Event.PreToolUse, skip_if=(condition,)), evt) is not expected

    def test_a_call_whose_output_is_over_the_record_bound_is_kept_clipped(
        self, tmp_path: Path, snapshot_owner: FixtureOwner
    ) -> None:
        output = 'prod "log" line\n' * (2 * 1024 * 1024 // 16)
        path = tmp_path / "session.jsonl"
        lines = [
            raw_text("user", "read the prod logs"),
            raw_assistant(raw_tool_use("Bash", {"command": "cat prod.log"}, "big")),
            raw_tool_result("big", output, {"stdout": output}),
        ]
        path.write_text("".join(json.dumps(fixture_line(index, line)) + "\n" for index, line in enumerate(lines)))
        transcript = snapshot_owner.load(path)
        assert len(transcript.events) == 3
        (use,) = transcript.tool_calls.named("Bash").items
        assert use.call.command == "cat prod.log"
        assert len(use.result.content.encode()) < 1024 * 1024
        assert use.result.content.endswith(f"<clipped from {len(output)} bytes>")
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=build_ctx(transcript=transcript))
        assert check_condition(RanCommand("cat", "prod.log"), evt) is True


class TestInPlanModeCondition:
    @pytest.mark.parametrize(
        ("count_tools_map", "permission_mode", "expected"),
        [
            pytest.param({"EnterPlanMode": 2, "ExitPlanMode": 1}, None, True, id="matches_when_more_enter"),
            pytest.param({"EnterPlanMode": 1, "ExitPlanMode": 1}, None, False, id="rejects_when_equal"),
            pytest.param({}, None, False, id="rejects_when_zero"),
            pytest.param({}, "plan", True, id="matches_when_permission_mode_plan"),
            pytest.param({}, "default", False, id="rejects_when_permission_mode_default"),
            pytest.param(
                {"EnterPlanMode": 1, "ExitPlanMode": 0},
                None,
                True,
                id="falls_back_to_tool_count_when_permission_mode_unset",
            ),
        ],
    )
    def test_inplanmode(self, count_tools_map: dict[str, int], permission_mode: str | None, expected: bool) -> None:
        ctx = make_transcript_ctx(count_tools_map=count_tools_map)
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx, permission_mode=permission_mode)
        assert check_condition(InPlanMode(), evt) is expected


class TestRewritingExistingPlanCondition:
    def rewrite(self, plan: Path) -> PreToolUseEvent:
        ctx = build_ctx(
            transcript=fixture_session(
                [
                    T.assistant(T.tool("Write", file_path=str(plan), content="# Plan v1")),
                    T.assistant(T.tool("Write", file_path=str(plan), content="# Plan v2")),
                ]
            )
        )
        return make_tool_event("Write", {"file_path": str(plan), "content": "# Plan v2"}, ctx=ctx)

    @pytest.mark.parametrize(
        ("archive", "expected"),
        [
            pytest.param(None, True, id="matches_without_archive"),
            pytest.param("# Plan v0", True, id="matches_when_archive_differs"),
            pytest.param("# Plan v1", False, id="rejects_when_archive_holds_current_content"),
        ],
    )
    def test_archive_sibling(self, tmp_path: Path, archive: str | None, expected: bool) -> None:
        plan = tmp_path / "plans" / "p.md"
        plan.parent.mkdir()
        plan.write_text("# Plan v1")
        if archive is not None:
            (plan.parent / "p.2026-09-24-1530-pre-compact.md").write_text(archive)
        assert check_condition(RewritingExistingPlan(), self.rewrite(plan)) is expected

    def test_ignores_archive_of_another_plan(self, tmp_path: Path) -> None:
        plan = tmp_path / "plans" / "p.md"
        plan.parent.mkdir()
        plan.write_text("# Plan v1")
        (plan.parent / "q.2026-09-24-pre-compact.md").write_text("# Plan v1")
        assert check_condition(RewritingExistingPlan(), self.rewrite(plan)) is True


class TestWaitingCondition:
    @pytest.mark.parametrize(
        ("tool", "tool_input", "expected"),
        [
            pytest.param("Agent", {"prompt": "x", "run_in_background": True}, True, id="agent_run_in_background"),
            pytest.param("Agent", {"prompt": "x"}, True, id="fork_minimal_agent"),
            pytest.param("Agent", {"name": "x", "prompt": "y"}, True, id="fork_bare_agent"),
            pytest.param("Agent", {"subagent_type": "test-runner", "prompt": "y"}, False, id="typed_subagent"),
            pytest.param("Task", {"prompt": "x", "run_in_background": True}, True, id="task_run_in_background"),
            pytest.param("Task", {"name": "x", "prompt": "y"}, True, id="fork_bare_task"),
            pytest.param("Task", {"subagent_type": "general-purpose", "prompt": "y"}, False, id="typed_task"),
            pytest.param("Bash", {"command": "build", "run_in_background": True}, True, id="bash_run_in_background"),
            pytest.param(
                "Execute", {"command": "build", "run_in_background": True}, True, id="execute_alias_run_in_background"
            ),
            pytest.param("Bash", {"command": "ls"}, False, id="bash_sync"),
            pytest.param("Monitor", {"name": "build"}, True, id="monitor"),
            pytest.param("TeamCreate", {"members": []}, True, id="team_create"),
            pytest.param("ScheduleWakeup", {"delaySeconds": 600}, True, id="schedule_wakeup"),
            pytest.param("SendMessage", {"to": "agent-1", "message": "go"}, True, id="send_message"),
            pytest.param("mcp__pool__SendMessage", {"to": "agent-1", "message": "go"}, True, id="mcp_send_message"),
        ],
    )
    def test_single_tool_matches(self, tool: str, tool_input: dict[str, Any], expected: bool) -> None:

        ctx = messages_ctx([T.assistant(T.tool(tool, **tool_input))])
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(Waiting(), evt) is expected

    def test_only_sync_tools_rejects(self) -> None:

        ctx = messages_ctx(
            [
                T.assistant(
                    T.tool("Edit", file_path="a.py", old_string="", new_string=""),
                    T.tool("Read", file_path="a.py"),
                    T.tool("Grep", pattern="foo"),
                )
            ]
        )
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(Waiting(), evt) is False

    def test_walks_past_trailing_text_message(self) -> None:

        ctx = messages_ctx(
            [
                T.assistant(T.tool("Agent", prompt="x", run_in_background=True)),
                T.assistant("Spawned 4 background agents, waiting for them to report back."),
            ]
        )
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(Waiting(), evt) is True

    def test_async_launched_tool_result(self) -> None:

        raw = async_agent_launch(id="tu_x", input={"subagent_type": "general-purpose", "name": "ed", "prompt": "y"})
        assert check_condition(Waiting(), waiting_evt(raw)) is True

    def test_completed_tool_result_is_not_waiting(self) -> None:

        raw = [
            raw_assistant(raw_tool_use("Agent", {"subagent_type": "web-analyzer", "prompt": "y"}, "tu_x")),
            raw_tool_result(
                "tu_x", content=[{"type": "text", "text": "done"}], tool_use_result={"status": "completed"}
            ),
        ]
        assert check_condition(Waiting(), waiting_evt(raw)) is False

    def test_async_launched_then_notified_is_not_waiting(self) -> None:

        raw = [*async_agent_launch(id="tu_x"), *raw_notification("tu_x")]
        assert check_condition(Waiting(), waiting_evt(raw)) is False

    def test_async_launched_then_unrelated_notification_still_waiting(self) -> None:

        raw = [*async_agent_launch(id="tu_x"), *raw_notification("tu_other")]
        assert check_condition(Waiting(), waiting_evt(raw)) is True

    def test_workflow_launched_is_waiting(self) -> None:

        assert check_condition(Waiting(), waiting_evt(workflow_launch(id="toolu_wf"))) is True

    def test_workflow_then_notified_is_not_waiting(self) -> None:

        raw = [*workflow_launch(id="toolu_wf"), *raw_notification("toolu_wf", task_id="waux9o41y")]
        assert check_condition(Waiting(), waiting_evt(raw)) is False

    def test_workflow_then_unrelated_notification_still_waiting(self) -> None:

        raw = [*workflow_launch(id="toolu_wf"), *raw_notification("toolu_other", task_id="other-task")]
        assert check_condition(Waiting(), waiting_evt(raw)) is True

    def test_async_in_progress_with_sync_followup_still_waiting(self) -> None:

        raw = [
            *async_agent_launch(id="tu_x"),
            raw_assistant(raw_tool_use("Bash", {"command": "ls"}, "tu_y")),
            raw_tool_result("tu_y", content=[], tool_use_result={"status": "completed"}),
        ]
        assert check_condition(Waiting(), waiting_evt(raw)) is True

    def test_workflow_orphaned_across_user_message_still_waiting(self) -> None:

        raw = [*workflow_launch(id="toolu_wf"), T.user("actually, also update the changelog")]
        assert check_condition(Waiting(), waiting_evt(raw)) is True

    def test_workflow_orphaned_then_notified_in_later_turn_is_not_waiting(self) -> None:

        raw = [
            *workflow_launch(id="toolu_wf"),
            T.user("actually, also update the changelog"),
            *raw_notification("toolu_wf", task_id="waux9o41y"),
        ]
        assert check_condition(Waiting(), waiting_evt(raw)) is False

    def test_async_agent_orphaned_across_user_message_still_waiting(self) -> None:

        raw = [*async_agent_launch(id="tu_x"), T.user("while that runs, what's the plan?")]
        assert check_condition(Waiting(), waiting_evt(raw)) is True

    def test_empty_transcript_rejects(self) -> None:

        ctx = messages_ctx([])
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(Waiting(), evt) is False

    def test_no_transcript_rejects(self) -> None:

        ctx = messages_ctx(None)
        evt = make_tool_event("Bash", {"command": "echo"}, ctx=ctx)
        assert check_condition(Waiting(), evt) is False

    @pytest.mark.parametrize(
        ("messages", "expected"),
        [
            pytest.param(
                [*async_agent_launch(id="tu_x"), *raw_notification_enqueued("tu_x")],
                True,
                id="async_enqueue_only_is_waiting",
            ),
            pytest.param(
                [
                    *async_agent_launch(id="tu_x"),
                    *raw_notification_enqueued("tu_x"),
                    *raw_notification_attachment("tu_x"),
                ],
                False,
                id="async_enqueue_remove_attachment_delivered",
            ),
            pytest.param(
                [*async_agent_launch(id="tu_x"), *raw_notification_enqueued("tu_x"), raw_queue_op("remove")],
                False,
                id="async_enqueue_remove_dropped",
            ),
            pytest.param(
                [
                    *async_agent_launch(id="tu_x"),
                    raw_queue_op("enqueue", notification_text("tu_x")),
                    raw_queue_op("enqueue", "run the tests please"),
                    raw_queue_op("popAll", "run the tests please"),
                ],
                True,
                id="popall_drains_user_message_notification_survives",
            ),
            pytest.param(
                [
                    *async_agent_launch(id="tu_1"),
                    *async_agent_launch(id="tu_2"),
                    *raw_notification("tu_1"),
                    *raw_notification_enqueued("tu_2"),
                ],
                True,
                id="two_launches_second_still_enqueued",
            ),
            pytest.param(
                [*raw_notification_enqueued("tu_ghost")],
                True,
                id="resumed_orphan_no_launch_enqueued_notification",
            ),
            pytest.param(
                [*async_agent_launch(id="tu_x"), T.user(notification_text("tu_x"))],
                False,
                id="subagent_plain_user_delivery_no_queue_ops",
            ),
            pytest.param(
                [*async_agent_launch(id="tu_x")],
                True,
                id="subagent_launch_without_delivery",
            ),
            pytest.param(
                [
                    T.assistant(T.tool("Workflow", id="toolu_wf", script="return 1") | {"caller": {"type": "direct"}}),
                    T.user(T.result("boom", of="toolu_wf", is_error=True), toolUseResult={"status": "failed"}),
                ],
                False,
                id="workflow_errored_launch_not_waiting",
            ),
        ],
    )
    def test_notification_lifecycle_regressions(self, messages: list[dict[str, Any]], expected: bool) -> None:
        assert check_condition(Waiting(), waiting_evt(messages)) is expected

    @pytest.mark.parametrize(
        ("raw", "raw_messages", "expected"),
        [
            pytest.param(
                {
                    "background_tasks": [
                        {"id": "t1", "type": "shell", "status": "running", "description": "build", "command": "make"}
                    ]
                },
                [],
                True,
                id="background_tasks_nonempty_clean_transcript",
            ),
            pytest.param(
                {"session_crons": [{"id": "c1", "schedule": "0 9 * * *", "recurring": True, "prompt": "daily digest"}]},
                [],
                True,
                id="session_crons_nonempty_clean_transcript",
            ),
            pytest.param({"background_tasks": [], "session_crons": []}, [], False, id="empty_arrays_clean_transcript"),
            pytest.param(
                {},
                [*async_agent_launch(id="tu_x")],
                True,
                id="arrays_absent_falls_through_to_transcript_pending",
            ),
            pytest.param({}, [], False, id="arrays_absent_clean_transcript"),
            pytest.param(
                {"background_tasks": [{"id": "t1", "type": "shell", "status": "running"}]},
                [],
                True,
                id="background_task_missing_description_still_counts",
            ),
            pytest.param(
                {"background_tasks": None, "session_crons": None},
                [],
                False,
                id="null_arrays_read_as_empty",
            ),
            pytest.param(
                {"session_crons": [{"id": "c1", "schedule": "* * * * *"}]},
                [],
                True,
                id="session_cron_missing_fields_still_counts",
            ),
        ],
    )
    def test_stop_payload_layer(self, raw: dict[str, Any], raw_messages: list[dict[str, Any]], expected: bool) -> None:
        assert check_condition(Waiting(), waiting_stop_evt(raw, raw_messages)) is expected

    def test_monitor_task_serialized_as_shell_reads_as_monitor(self) -> None:
        payload = {
            "hook_event_name": "Stop",
            "stop_hook_active": False,
            "background_tasks": [
                {
                    "id": "bnwjp2hjq",
                    "type": "shell",
                    "status": "running",
                    "description": "capture monitor",
                    "command": "sleep 40; echo tick",
                },
                {
                    "id": "b97pmydzm",
                    "type": "shell",
                    "status": "running",
                    "description": "capture shell",
                    "command": "sleep 40",
                },
            ],
            "session_crons": [],
        }
        monitor = T.tool(
            "Monitor",
            id="toolu_01CgnnREjEwhsfnfrFEKQC4h",
            command="sleep 40; echo tick",
            description="capture monitor",
            timeout_ms=60000,
        )
        shell = T.tool(
            "Bash",
            id="toolu_012JXip5XPW48p86Fxc6bSP8",
            command="sleep 40",
            description="capture shell",
            run_in_background=True,
        )
        evt = waiting_stop_evt(
            payload,
            [
                T.assistant(monitor),
                T.user(
                    T.result(
                        "Monitor started (task bnwjp2hjq, expires in 1m unless the source ends first).", of=monitor
                    ),
                    toolUseResult={"taskId": "bnwjp2hjq", "timeoutMs": 60000, "persistent": False},
                ),
                T.assistant(shell),
                T.user(
                    T.result("Command running in background with ID: b97pmydzm.", of=shell),
                    toolUseResult={
                        "stdout": "",
                        "stderr": "",
                        "interrupted": False,
                        "isImage": False,
                        "noOutputExpected": False,
                        "backgroundTaskId": "b97pmydzm",
                    },
                ),
            ],
        )
        assert [(task.id, task.type, task.command) for task in evt.background_tasks] == [
            ("bnwjp2hjq", "monitor", "sleep 40; echo tick"),
            ("b97pmydzm", "shell", "sleep 40"),
        ]

    def test_stop_payload_composes_with_probe_over_captured_transcript(
        self, monkeypatch: pytest.MonkeyPatch, snapshot_owner: FixtureOwner
    ) -> None:
        transcript = snapshot_owner.load(Path(__file__).parent / "fixtures" / "hook_fires" / "fire-stop.jsonl")
        ctx = build_ctx(transcript=transcript)
        probe = RemoteSession.activity_probe

        def forbidden_probe(*args: Any, **kwargs: Any) -> bool:
            raise AssertionError("probe consulted despite a populated stop payload")

        monkeypatch.setattr(RemoteSession, "activity_probe", forbidden_probe)
        raw = {
            "background_tasks": [
                {"id": "t1", "type": "shell", "status": "running", "description": "build", "command": "make"}
            ]
        }
        assert check_condition(Waiting(), StopEvent(_raw=raw, ctx=ctx)) is True
        probes: list[bool] = []

        def spy_probe(session: RemoteSession, **kwargs: Any) -> bool:
            result = probe(session, **kwargs)
            probes.append(result)
            return result

        monkeypatch.setattr(RemoteSession, "activity_probe", spy_probe)
        result = check_condition(Waiting(), StopEvent(_raw={}, ctx=ctx))
        assert len(probes) == 1
        assert result is probes[0] is False

    def test_probe_keeps_pinned_transcript_until_reacquired(self, tmp_path: Path, snapshot_owner: FixtureOwner) -> None:
        path = tmp_path / "session.jsonl"
        path.write_text(json.dumps(fixture_line(0, raw_text("user", "hello"))) + "\n")
        ctx = build_ctx(transcript=snapshot_owner.load(path))
        assert check_condition(Waiting(), StopEvent(_raw={}, ctx=ctx)) is False
        before = snapshot_owner.client.call("stats")["data"]["counters"]
        assert check_condition(Waiting(), StopEvent(_raw={}, ctx=ctx)) is False
        with path.open("a") as stream:
            stream.write(
                json.dumps(fixture_line(1, raw_assistant(raw_tool_use("Monitor", {"name": "build"}, "m1")))) + "\n"
            )
        assert check_condition(Waiting(), StopEvent(_raw={}, ctx=ctx)) is False
        after = snapshot_owner.client.call("stats")["data"]["counters"]
        for name in ("source_opens", "source_bytes_read", "events_parsed"):
            assert after[name] == before[name]
        refreshed = build_ctx(transcript=snapshot_owner.load(path))
        assert check_condition(Waiting(), StopEvent(_raw={}, ctx=refreshed)) is True
        assert refreshed.transcript_ref != ctx.transcript_ref

    def test_probe_keeps_registry_binding_until_new_client(self, tmp_path: Path, snapshot_owner: FixtureOwner) -> None:
        path = tmp_path / "session.jsonl"
        path.write_text(
            json.dumps(
                fixture_line(0, raw_assistant(raw_tool_use("mcp__review__review_wait", {"name": "build"}, "m1")))
            )
            + "\n"
        )
        ctx = build_ctx(transcript=snapshot_owner.load(path))
        assert check_condition(Waiting(), StopEvent(_raw={}, ctx=ctx)) is False
        cli.reconcile_pack_tools({"review_wait": ("Monitor", None)})
        replacement = FixtureOwner()
        try:
            assert check_condition(Waiting(), StopEvent(_raw={}, ctx=ctx)) is False
            refreshed = build_ctx(transcript=replacement.load(path))
            assert check_condition(Waiting(), StopEvent(_raw={}, ctx=refreshed)) is True
        finally:
            replacement.close()
            cli.reconcile_pack_tools({})


class TestFromSubagentCondition:
    @pytest.mark.parametrize(
        ("raw_extra", "expected"),
        [
            pytest.param({"agent_id": "tm1"}, True, id="matches_when_agent_id_present"),
            pytest.param({}, False, id="rejects_when_agent_id_absent"),
        ],
    )
    def test_from_subagent(self, raw_extra: dict[str, Any], expected: bool) -> None:
        evt = make_event(PermissionRequestEvent, {"tool_name": "Bash", "tool_input": {"command": "echo"}} | raw_extra)
        assert check_condition(FromSubagent(), evt) is expected


class TestSkipPermissionsCondition:
    @pytest.mark.parametrize(
        "skip",
        [
            pytest.param(True, id="matches_when_bypass_available"),
            pytest.param(False, id="rejects_without_bypass"),
        ],
    )
    def test_skip_permissions(self, skip: bool) -> None:
        evt = make_event(PermissionRequestEvent, {"tool_name": "Bash", "tool_input": {"command": "echo"}})
        evt.__dict__["skip_permissions"] = skip
        assert check_condition(SkipPermissions(), evt) is skip


class TestPermissionRequestRegistration:
    def test_tool_conditions_register_without_error(self) -> None:
        from captain_hook.app import _state

        @on(Event.PermissionRequest, only_if=[Tool("Bash")], skip_if=[ToolInput("command", "x")])
        def handler(evt: BaseHookEvent) -> None:
            return None

        assert _state.hooks[-1].spec.events is Event.PermissionRequest


class TestOnlyIfSemantics:
    def test_only_if_all_must_match(self) -> None:

        spec = HookSpec(
            events=Event.PreToolUse,
            only_if=(Tool("Bash"), Runs("git", "push")),
        )
        evt_match = make_tool_event("Bash", {"command": "git push origin"})
        assert matches_conditions(spec, evt_match) is True

        evt_wrong_cmd = make_tool_event("Bash", {"command": "echo hello"})
        assert matches_conditions(spec, evt_wrong_cmd) is False

    def test_only_if_one_false_fails(self) -> None:

        spec = HookSpec(
            events=Event.PreToolUse,
            only_if=(Tool("Edit"), Command(r"git")),
        )
        evt = make_tool_event("Edit", {"file_path": "a.py", "old_string": "", "new_string": ""})
        assert matches_conditions(spec, evt) is False


class TestSkipIfSemantics:
    def test_skip_if_any_causes_skip(self) -> None:

        spec = HookSpec(
            events=Event.PreToolUse,
            skip_if=(TestFile(), FilePath("*.lock")),
        )
        evt_test = make_tool_event(
            "Edit",
            {
                "file_path": "tests/test_x.py",
                "old_string": "",
                "new_string": "",
            },
        )
        assert matches_conditions(spec, evt_test) is False

        evt_lock = make_tool_event(
            "Edit",
            {
                "file_path": "package.lock",
                "old_string": "",
                "new_string": "",
            },
        )
        assert matches_conditions(spec, evt_lock) is False

    def test_skip_if_none_true_passes(self) -> None:

        spec = HookSpec(
            events=Event.PreToolUse,
            skip_if=(TestFile(), FilePath("*.lock")),
        )
        evt = make_tool_event(
            "Edit",
            {
                "file_path": "bioqa/main.py",
                "old_string": "",
                "new_string": "",
            },
        )
        assert matches_conditions(spec, evt) is True


class TestCombinedConditions:
    def test_only_if_and_skip_if_combined(self) -> None:

        spec = HookSpec(
            events=Event.PreToolUse,
            only_if=(Tool("Edit"),),
            skip_if=(TestFile(),),
        )
        evt_non_test = make_tool_event(
            "Edit",
            {
                "file_path": "bioqa/main.py",
                "old_string": "",
                "new_string": "",
            },
        )
        assert matches_conditions(spec, evt_non_test) is True

        evt_test = make_tool_event(
            "Edit",
            {
                "file_path": "tests/test_x.py",
                "old_string": "",
                "new_string": "",
            },
        )
        assert matches_conditions(spec, evt_test) is False


class TestNonToolEventConditions:
    def test_conditions_on_user_prompt_graceful(self) -> None:

        evt = make_event(UserPromptSubmitEvent)
        assert check_condition(Tool("Bash"), evt) is False
        assert check_condition(Command(r"git"), evt) is False
        assert check_condition(Content(r"import"), evt) is False
        assert check_condition(FilePath("*.py"), evt) is False
        assert check_condition(TestFile(), evt) is False
        assert check_condition(Agent("cleanup"), evt) is False


class TestTokensToRegex:
    def test_simple_tokens(self) -> None:
        result = block_command_pattern(["git", "stash"])
        assert re.match(result, "git stash pop")
        assert re.match(result, "git  stash")

    def test_wildcard(self) -> None:
        result = block_command_pattern(["git", "*"])
        assert re.match(result, "git commit -m x")
        assert re.match(result, "git push")

    def test_pipe_alternation(self) -> None:
        result = block_command_pattern(["git", "commit|split"])
        assert re.match(result, "git commit -m x")
        assert re.match(result, "git split")
        assert not re.match(result, "git push")

    def test_empty_list_returns_empty_string(self) -> None:
        assert block_command_pattern([]) == ""


class TestEmptyConditions:
    @pytest.mark.parametrize(
        "spec",
        [
            pytest.param(HookSpec(events=Event.PreToolUse, only_if=()), id="empty_only_if_always_matches"),
            pytest.param(HookSpec(events=Event.PreToolUse, skip_if=()), id="empty_skip_if_never_skipped"),
            pytest.param(HookSpec(events=Event.PreToolUse, only_if=(), skip_if=()), id="both_empty_conditions_matches"),
        ],
    )
    def test_empty_conditions(self, spec: HookSpec) -> None:
        evt = make_tool_event("Bash", {"command": "echo hi"})
        assert matches_conditions(spec, evt) is True


class TestCustomCondition:
    def test_custom_condition_returns_true(self) -> None:
        from dataclasses import dataclass

        @dataclass(frozen=True, slots=True)
        class AlwaysTrue:
            def check(self, evt: BaseHookEvent) -> bool:
                return True

        evt = make_tool_event("Bash", {"command": "echo"})
        assert check_condition(AlwaysTrue(), evt) is True

    def test_custom_condition_returns_false(self) -> None:
        from dataclasses import dataclass

        @dataclass(frozen=True, slots=True)
        class AlwaysFalse:
            def check(self, evt: BaseHookEvent) -> bool:
                return False

        evt = make_tool_event("Bash", {"command": "echo"})
        assert check_condition(AlwaysFalse(), evt) is False

    def test_custom_condition_receives_event(self) -> None:
        from dataclasses import dataclass

        @dataclass(frozen=True, slots=True)
        class CheckToolName:
            expected: str

            def check(self, evt: BaseHookEvent) -> bool:
                return evt.tool_name == self.expected

        evt = make_tool_event("Edit", {"file_path": "a.py", "old_string": "", "new_string": ""})
        assert check_condition(CheckToolName("Edit"), evt) is True
        assert check_condition(CheckToolName("Bash"), evt) is False

    def test_custom_condition_in_skip_if(self) -> None:
        from dataclasses import dataclass

        @dataclass(frozen=True, slots=True)
        class AlwaysTrue:
            def check(self, evt: BaseHookEvent) -> bool:
                return True

        spec = HookSpec(
            events=Event.PreToolUse,
            skip_if=(AlwaysTrue(),),
        )
        evt = make_tool_event("Bash", {"command": "echo"})
        assert matches_conditions(spec, evt) is False

    def test_non_protocol_object_returns_false(self) -> None:
        from dataclasses import dataclass

        @dataclass(frozen=True, slots=True)
        class NotACondition:
            value: int

        evt = make_tool_event("Bash", {"command": "echo"})
        assert check_condition(NotACondition(42), evt) is False  # type: ignore[arg-type]


@pytest.fixture
def event_with_subagent_tool_use(
    tmp_path: Path, snapshot_owner: FixtureOwner
) -> Callable[[dict[str, Any]], BaseHookEvent]:
    def make(tool_use: dict[str, Any]) -> BaseHookEvent:
        session_dir = tmp_path / "session"
        subagents_dir = session_dir / "session" / "subagents"
        subagents_dir.mkdir(parents=True)

        session_file = session_dir / "session.jsonl"
        session_file.write_text(json.dumps(raw_text("user", "hi")) + "\n")

        sub1 = subagents_dir / "sub1.jsonl"
        sub1.write_text(json.dumps(raw_assistant(tool_use)) + "\n")

        return make_event(
            PreToolUseEvent,
            raw={"tool_name": "Bash", "tool_input": {"command": "echo"}},
            ctx=build_ctx(transcript=snapshot_owner.load(session_file)),
        )

    return make


class TestSubagentFlags:
    @pytest.mark.parametrize(
        ("tool_use", "default_cond", "explicit_cond", "default_expected", "explicit_expected"),
        [
            pytest.param(
                {"type": "tool_use", "name": "Skill", "input": {"skill": "codex"}, "id": "tu_a"},
                UsedSkill("codex"),
                UsedSkill("codex", subagents=False),
                True,
                False,
                id="UsedSkill",
            ),
            pytest.param(
                {"type": "tool_use", "name": "Bash", "input": {"command": "codex exec -p 'hi'"}, "id": "tu_b"},
                RanCommand("codex", "exec"),
                RanCommand("codex", "exec", subagents=False),
                True,
                False,
                id="RanCommand",
            ),
            pytest.param(
                {
                    "type": "tool_use",
                    "name": "Edit",
                    "input": {"file_path": "src/foo.py", "old_string": "", "new_string": ""},
                    "id": "tu_c",
                },
                TouchedFile("**/foo.py"),
                TouchedFile("**/foo.py", subagents=True),
                False,
                True,
                id="TouchedFile",
            ),
            pytest.param(
                {"type": "tool_use", "name": "Read", "input": {"file_path": "docs/TESTING.md"}, "id": "tu_d"},
                ReadFile("TESTING.md"),
                ReadFile("TESTING.md", subagents=False),
                True,
                False,
                id="ReadFile",
            ),
        ],
    )
    def test_condition_subagent_flag(
        self,
        event_with_subagent_tool_use: Callable[[dict[str, Any]], BaseHookEvent],
        tool_use: dict[str, Any],
        default_cond: TCondition,
        explicit_cond: TCondition,
        default_expected: bool,
        explicit_expected: bool,
    ) -> None:
        DEEP_LIFTS.clear()
        evt = event_with_subagent_tool_use(tool_use)
        assert check_condition(default_cond, evt) is default_expected
        assert check_condition(explicit_cond, evt) is explicit_expected
        assert len(DEEP_LIFTS) == 0


PYRIGHT_IN_SUBAGENT = {"type": "tool_use", "name": "Bash", "input": {"command": "uvx pyright src"}, "id": "tu_p"}


@pytest.fixture
def event_after_running(tmp_path: Path, snapshot_owner: FixtureOwner) -> Callable[[str], BaseHookEvent]:
    def make(command: str) -> BaseHookEvent:
        session_file = tmp_path / "session.jsonl"
        tool_use = raw_tool_use("Bash", dict(command=command), "tu_r")
        lines = [raw_text("user", "hi"), raw_assistant(tool_use)]
        session_file.write_text("".join(json.dumps(line) + "\n" for line in lines))
        return make_event(
            PreToolUseEvent,
            raw=dict(tool_name="Bash", tool_input=dict(command="echo")),
            ctx=build_ctx(transcript=snapshot_owner.load(session_file)),
        )

    return make


class TestRanCommandRegex:
    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            pytest.param("uv run pytest -x", True, id="uv_launcher"),
            pytest.param("pytest", True, id="bare"),
            pytest.param("poetry run pytest tests/", True, id="poetry_launcher"),
            pytest.param("sudo env pytest", True, id="wrappers"),
            pytest.param("ruff check .", False, id="unrelated"),
        ],
    )
    def test_one_regex_covers_every_launcher(
        self, event_after_running: Callable[[str], BaseHookEvent], command: str, expected: bool
    ) -> None:
        assert check_condition(RanCommand(Regex(r"\bpytest\b")), event_after_running(command)) is expected

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            pytest.param("a.out --run", True, id="literal_dot_matches"),
            pytest.param("axout --run", False, id="dot_is_not_a_wildcard"),
        ],
    )
    def test_literal_tokens_keep_metacharacters_literal(
        self, event_after_running: Callable[[str], BaseHookEvent], command: str, expected: bool
    ) -> None:
        assert check_condition(RanCommand("a.out"), event_after_running(command)) is expected

    def test_bare_regex_string_stays_a_literal_token(self, event_after_running: Callable[[str], BaseHookEvent]) -> None:
        evt = event_after_running("uv run pytest")
        assert check_condition(RanCommand(r"\bpytest\b"), evt) is False
        assert check_condition(RanCommand(Regex(r"\bpytest\b")), evt) is True

    @pytest.mark.parametrize(
        ("command", "skipped"),
        [
            pytest.param("poetry run pytest", True, id="regex_entry_matches"),
            pytest.param("make lint", True, id="literal_entry_matches"),
            pytest.param("ruff check .", False, id="neither_matches"),
        ],
    )
    def test_one_batched_walk_mixes_literal_and_regex_entries(
        self, event_after_running: Callable[[str], BaseHookEvent], command: str, skipped: bool
    ) -> None:
        skip_if = (RanCommand("make", "lint"), RanCommand(Regex(r"\bpytest\b")))
        spec = HookSpec(events=Event.PreToolUse, skip_if=skip_if)
        assert matches_conditions(spec, event_after_running(command)) is not skipped

    def test_regex_does_not_mix_with_tokens(self) -> None:
        with pytest.raises(TypeError, match="not a mix"):
            RanCommand(Regex(r"pytest"), "x")

    def test_regex_compiles_at_construction(self) -> None:
        with pytest.raises(re.error):
            Regex(r"(unbalanced")


class TestRanCommandSpellings:
    @pytest.mark.parametrize(
        ("skip_if", "expected"),
        [
            pytest.param((RanCommand("uv", "run", "ty", "check"), RanCommand("uvx", "pyright")), False, id="later"),
            pytest.param((RanCommand("uvx", "pyright"), RanCommand("uv", "run", "ty", "check")), False, id="first"),
            pytest.param((RanCommand("uv", "run", "ty", "check"), RanCommand("prek", "run", "ty")), True, id="none"),
            pytest.param(
                (RanCommand("uvx", "pyright", subagents=False), RanCommand("uv", "run", "ty", "check")),
                True,
                id="main_only",
            ),
            pytest.param(
                (RanCommand("uv", "run", "ty", "check", subagents=False), RanCommand("uvx", "pyright")),
                False,
                id="mixed_flags",
            ),
            pytest.param(
                (Tool("Edit"), RanCommand("prek", "run", "ty"), RanCommand("uvx", "pyright")), False, id="mixed"
            ),
            pytest.param((Or(RanCommand("prek", "run", "ty"), RanCommand("uvx", "pyright")),), False, id="or"),
        ],
    )
    def test_skip_if_spellings_match_one_by_one_evaluation(
        self,
        event_with_subagent_tool_use: Callable[[dict[str, Any]], BaseHookEvent],
        skip_if: tuple[TCondition, ...],
        expected: bool,
    ) -> None:
        evt = event_with_subagent_tool_use(PYRIGHT_IN_SUBAGENT)
        assert matches_conditions(HookSpec(events=Event.PreToolUse, skip_if=skip_if), evt) is expected
        assert (not any(check_condition(c, evt) for c in skip_if)) is expected

    @pytest.mark.parametrize("shape", ["skip_if", "or", "not_or"])
    def test_condition_between_spellings_still_runs(
        self,
        tmp_path: Path,
        event_with_subagent_tool_use: Callable[[dict[str, Any]], BaseHookEvent],
        shape: str,
    ) -> None:
        from captain_hook.session import SessionStore

        evt = event_with_subagent_tool_use(PYRIGHT_IN_SUBAGENT)
        evt.ctx.session = SessionStore(tmp_path / "state")
        once = LambdaCondition(lambda e: e.ctx.s.once("shared"))
        clauses = (RanCommand("missing"), once, RanCommand("uvx", "pyright"))
        match shape:
            case "skip_if":
                assert matches_conditions(HookSpec(events=Event.PreToolUse, skip_if=clauses), evt) is False
            case "or":
                assert check_condition(Or(*clauses), evt) is True
            case "not_or":
                assert check_condition(Not(Or(*clauses)), evt) is False
        assert check_condition(once, evt) is False

    def test_spellings_share_one_deep_walk(
        self,
        event_with_subagent_tool_use: Callable[[dict[str, Any]], BaseHookEvent],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cc_transcript.query import Session

        evt = event_with_subagent_tool_use(PYRIGHT_IN_SUBAGENT)
        evt.ctx.transcript = fixture_session([raw_text("user", "hi")], path=evt.ctx.t.path)
        walks: list[object] = []
        deep_inputs = Session.deep_inputs
        monkeypatch.setattr(Session, "deep_inputs", lambda self: walks.append(self) or deep_inputs(self))
        spec = HookSpec(
            events=Event.PreToolUse,
            skip_if=(RanCommand("uv", "run", "ty", "check"), RanCommand("prek", "run", "ty"), RanCommand("uvx", "ty")),
        )
        assert matches_conditions(spec, evt) is True
        assert len(walks) == 1


class TestCustomConditionFilesystem:
    def test_settings_based_condition(self, tmp_path: Any) -> None:
        import json
        from dataclasses import dataclass
        from pathlib import Path

        @dataclass(frozen=True, slots=True)
        class HasTag:
            tag: str

            def check(self, evt: BaseHookEvent) -> bool:
                if not (tp := evt._raw.get("transcript_path")):
                    return False
                p = Path(tp)
                settings = p.parent / f"{p.stem}.settings.json"
                if not settings.exists():
                    return False
                tags = json.loads(settings.read_text()).get("tags", [])
                return any(t.get("name") == self.tag for t in tags)

        transcript = tmp_path / "session.jsonl"
        transcript.touch()
        settings = tmp_path / "session.settings.json"
        settings.write_text(json.dumps({"tags": [{"name": "mission-worker"}]}))

        evt = make_event(StopEvent, raw={"transcript_path": str(transcript)})
        assert check_condition(HasTag("mission-worker"), evt) is True
        assert check_condition(HasTag("other"), evt) is False

    def test_settings_based_condition_no_file(self) -> None:
        from dataclasses import dataclass
        from pathlib import Path

        @dataclass(frozen=True, slots=True)
        class HasTag:
            tag: str

            def check(self, evt: BaseHookEvent) -> bool:
                if not (tp := evt._raw.get("transcript_path")):
                    return False
                p = Path(tp)
                settings = p.parent / f"{p.stem}.settings.json"
                return settings.exists()

        evt = make_event(StopEvent, raw={"transcript_path": "/nonexistent/session.jsonl"})
        assert check_condition(HasTag("anything"), evt) is False

    def test_settings_based_condition_no_transcript_path(self) -> None:
        from dataclasses import dataclass

        @dataclass(frozen=True, slots=True)
        class HasTag:
            tag: str

            def check(self, evt: BaseHookEvent) -> bool:
                return bool(evt._raw.get("transcript_path"))

        evt = make_event(StopEvent)
        assert check_condition(HasTag("anything"), evt) is False
