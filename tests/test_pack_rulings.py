from __future__ import annotations

import importlib
import subprocess
from typing import TYPE_CHECKING

import pytest

from captain_hook.builtin_packs.general.hooks import rulings
from captain_hook.builtin_packs.general.hooks.rulings import (
    LEDGER_RULING,
    RULING_CHARS,
    SHORTLIST,
    SLACK_RULING,
    Contradiction,
    Review,
    Ruling,
    RulingsVerdict,
    acks,
    binding_sentence,
    durable_rulings,
    nudge,
    shortlist,
)
from captain_hook.results import format_output
from captain_hook.types import Event

if TYPE_CHECKING:
    from pathlib import Path

LEDGER = Ruling(*LEDGER_RULING)
SLACK = Ruling(*SLACK_RULING)
PROXY = Ruling(
    "1987d4d0000000000000000000000000000000000", "Who owns Platy?", "Go owns Platy; TypeScript adds no verbs."
)


def test_shortlist_ranks_rulings_sharing_rare_terms_with_the_diff() -> None:
    diff = "+\tapplied := ledger.LastApplied(stack)\n+\t// pulumi stack outputs"
    assert shortlist([SLACK, PROXY, LEDGER], diff) == (LEDGER,)


def test_shortlist_caps_the_list() -> None:
    many = [Ruling(f"{n:07x}", f"ledger rule {n}", "the ledger records") for n in range(15)]
    assert len(shortlist([*many, SLACK], "ledger records", size=3)) == 3
    assert len(shortlist([*many, SLACK], "ledger records")) == SHORTLIST == 8


def test_binding_sentence_extracts_the_rule_and_drops_metadata() -> None:
    assert (
        binding_sentence("No. A stack's applied commit is read from Pulumi. Extra history follows.")
        == "No. A stack's applied commit is read from Pulumi."
    )
    assert (
        binding_sentence("Yes, now and as needed\nQuestion: May I restart the host?\nOptions: Yes | No")
        == "Yes, now and as needed"
    )
    assert (
        binding_sentence(
            "Round 6 board (cc-present session abc), submitted Oct 22.\n\n"
            "Resolution: sync is the durability barrier; park is async housekeeping. Background notes follow."
        )
        == "sync is the durability barrier; park is async housekeeping."
    )
    assert (
        binding_sentence(
            "PROVISIONAL by recommendation (owner awake): option 1. A workflow run is a session of its own. Later note."
        )
        == "A workflow run is a session of its own."
    )
    clipped = binding_sentence("word " * 120)
    assert len(clipped) <= 300 and clipped.endswith("…")


def test_ruling_render_keeps_body_up_to_ruling_chars() -> None:
    body = "Yes, switch it.\n\nSecond paragraph names the forbidden flag `--legacy` and must survive render."
    rendered = Ruling("ec2881eeea", "Drop legacy flag?", body).render()
    assert rendered == f'<ruling id="ec2881e">\nDrop legacy flag?\n{body}\n</ruling>'

    long_body = "rule " * 300
    assert RULING_CHARS == 800
    assert (
        Ruling("ec2881eeea", "Long rule?", long_body).render()
        == f'<ruling id="ec2881e">\nLong rule?\n{long_body[:RULING_CHARS]}\n</ruling>'
    )


def test_review_uses_zero_context_diff_and_strips_unchanged_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    from captain_hook.testing.helpers import mock_tool_event

    seen: list[tuple[str, ...]] = []
    raw_diff = (
        "diff --git a/resolve.go b/resolve.go\n"
        "index 1111111..2222222 100644\n"
        "--- a/resolve.go\n"
        "+++ b/resolve.go\n"
        "@@ -10,3 +10,4 @@\n"
        " unchanged_context\n"
        "+\tapplied := ledger.LastApplied(stack)\n"
    )

    def fake_run(cwd: str, *argv: str) -> str | None:
        seen.append(argv)
        if argv[:2] == ("git", "symbolic-ref"):
            return "origin/dev\n"
        if argv[:2] == ("git", "merge-base"):
            return "4b825dc\n"
        if argv[:2] == ("git", "diff"):
            return raw_diff
        return ""

    monkeypatch.setattr(rulings, "run", fake_run)
    monkeypatch.setattr(rulings, "durable_rulings", lambda cwd: (LEDGER, SLACK))

    evt = mock_tool_event("Bash", command="git push")
    found = rulings.review(evt, rulings.Ship(str(tmp_path), uncommitted=False))

    assert found is not None
    assert ("git", "diff", "-U0", "--no-color", "--no-ext-diff", "4b825dc", "HEAD") in seen
    assert "unchanged_context" not in found.diff
    assert "index 1111111" not in found.diff
    assert "+\tapplied := ledger.LastApplied(stack)" in found.diff
    assert found.rulings == (LEDGER,)


def test_acks_read_command_comments_and_message_lines() -> None:
    message = "release: read pulumi\n\nccx: rules-ack=ec2881e rules-ack=4ffc9a5\n"
    command = "ccx vcs ship -m 'x'  # ccx:rules-ack=1987d4d"
    assert acks(command, message) == {"ec2881e", "4ffc9a5", "1987d4d"}


def test_acks_ignore_quoted_annotations_and_other_keys() -> None:
    assert acks("printf '%s' 'ccx:rules-ack=ec2881e'; git push  # ccx:raw", "ccx: raw role=fix") == set()


def test_shortlist_keeps_a_sole_remaining_ruling() -> None:
    assert shortlist([LEDGER], "+\tapplied := ledger.LastApplied(stack)") == (LEDGER,)


def test_named_drops_ids_the_shortlist_never_offered() -> None:
    review = Review("diff", (LEDGER,))
    verdict = RulingsVerdict(
        contradictions=[
            Contradiction(ruling="ec2881eeea", sentence="reads the ledger"),
            Contradiction(ruling="2d2c6c8", sentence="not offered"),
            Contradiction(ruling="ec2881e", sentence="  "),
        ]
    )
    assert review.named(verdict) == [(LEDGER, "reads the ledger")]


def test_nudge_shows_the_sentence_to_the_user_without_approving_the_call() -> None:
    result = nudge([(LEDGER, "resolve.go reads the applied commit from the ledger.")])
    assert "permissionDecision" not in format_output(Event.PreToolUse, result)["hookSpecificOutput"]
    assert "`ec2881e`" in (result.message or "")
    assert "resolve.go reads the applied commit from the ledger." in (result.system_message or "")


def test_durable_rulings_is_empty_when_ccn_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    durable_rulings.cache_clear()
    monkeypatch.setattr(
        rulings.subprocess,
        "run",
        lambda argv, **_: subprocess.CompletedProcess(argv, 1, stdout="", stderr="not a cc-notes repo"),
    )
    assert durable_rulings(str(tmp_path)) == ()
    durable_rulings.cache_clear()


def test_judge_failure_fails_open() -> None:
    from captain_hook.app import _state
    from captain_hook.dispatch import run_handler
    from captain_hook.testing.helpers import (
        hermetic_request,
        input_to_event,
        isolated_state_root,
        pinned_caches,
        stubbed_commands,
    )
    from captain_hook.testing.types import Input
    from captain_hook.types import Event

    importlib.reload(rulings)
    entry = next(hook for hook in _state.hooks if hook.name.endswith("rules_nudge"))
    key = Input(command="gt submit", commands=rulings.BRANCH, llm={"error": TimeoutError()})
    durable_rulings.cache_clear()
    with (
        isolated_state_root(),
        pinned_caches(),
        hermetic_request(key.env, key.cwd, key.session_id),
        stubbed_commands(key.commands),
    ):
        assert run_handler(entry, input_to_event(Event.PreToolUse, key, "Bash")) is None
    durable_rulings.cache_clear()


@pytest.mark.parametrize(
    "command",
    [
        'cd "$w" && ccx vcs ship',
        'cd "$w" && git push',
        'git -C "$w" push',
        'git -C"$w" push',
        'git -C "$(pwd)" push',
    ],
)
def test_shipping_skips_non_literal_cd_and_git_c_targets(tmp_path: Path, command: str) -> None:
    from captain_hook.testing.helpers import mock_tool_event

    assert rulings.shipping(mock_tool_event("Bash", command=command, cwd=str(tmp_path))) is None
    assert rulings.shipping(mock_tool_event("Bash", command=command)) is None


def test_shipping_keeps_literal_cd_and_git_c_targets(tmp_path: Path) -> None:
    from captain_hook.testing.helpers import mock_tool_event

    repo = tmp_path / "repo"
    repo.mkdir()

    assert rulings.shipping(
        mock_tool_event("Bash", command=f"cd '{repo}' && ccx vcs ship", cwd=str(tmp_path))
    ) == rulings.Ship(str(repo.resolve()), uncommitted=True)
    assert rulings.shipping(
        mock_tool_event("Bash", command="git -C repo push", cwd=str(tmp_path))
    ) == rulings.Ship(str(repo), uncommitted=False)
