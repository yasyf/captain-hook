from __future__ import annotations

import re
from typing import TYPE_CHECKING

from cc_transcript.models import AssistantEvent, UserEvent, tool_uses
from cc_transcript.notifications import Notifications
from cc_transcript.tools import BashCall, TaskCall, parse_tool_call, tool_name_matches
from spawnllm import Binary, BinaryAnswer, Refused

from captain_hook import (
    CONFIRMED,
    UNCONFIRMED,
    Allow,
    BaseHookEvent,
    Block,
    Cmd,
    Confirm,
    CustomCondition,
    Event,
    FromSubagent,
    HookResult,
    Input,
    RanCommand,
    Regex,
    Signal,
    Signals,
    T,
    Tool,
    UsedSkill,
    Warn,
    hook,
    on,
)
from captain_hook.primitives.llm import consume_signals, matched_signals
from captain_hook.signals import matching_signals
from captain_hook.state import PrimitiveState, record_fire

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

ASK_TOOLS = "AskUserQuestion|ExitPlanMode"
BOARD_ASK_VERBS: dict[str, str] = {
    "push": "a cc-present board push",
    "update-block": "a cc-present board block update",
}
SENTENCE_REST = r"(?:(?!\n\n)[^.])*?"
NO_COMMAND_FOR_YOU = (
    rf"(?!(?={SENTENCE_REST}[`\n]!\s)"
    rf"(?!{SENTENCE_REST}\b(?:choose|choice|pick|decide|either|whether|which|or|rather|prefer)\b))"
)

WAIT_LEAD = re.compile(r"(?i)^(?:also\s+)?(?:still\s+)?waiting on(?:\s+(?:\w+\s+)?things?)?\s*:?\s*")
PRODUCER = (
    r",\s+(?:which|that)\s+(?:only\s+)?[^,;.]+?(?:\s+(?:is|are)|['’](?:s|re))\s+(?:still\s+)?\w+ing\b"
    r"|,\s+(?:which|that)\s+only\s+[^,;.]+?\s+can\s+\w+"
)
PRODUCED_ITEM = rf"(?:(?!\s(?:and|or)\s)[^,;])+?(?:{PRODUCER})"
PRODUCED_ITEMS = re.compile(rf"(?i){PRODUCED_ITEM}(?:(?:,?\s+and\s+|;\s+|,\s+){PRODUCED_ITEM})*\.?")
DECISION = re.compile(
    r"(?i)\b(?:picks?|picking|choices?|choos(?:e|es|ing)|decid(?:e|es|ing)|decisions?|approv(?:e|es|ing|als?)"
    r"|confirm(?:s|ing|ations?)?|rulings?|rul(?:e|es|ing)\s+on|answers?|answering|sign(?:s|ing)?[- ]?offs?"
    r"|mak(?:e|es|ing)\s+(?:a\s+|the\s+)?call|your\s+call)\b"
)
BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")

PROSE_DECISION = (
    "One decision for you: the firewall rule is what forces three hand-rolled scripts. Keep it, and an "
    "unconfigured job fails instead of silently writing as the instance role; drop it after the follow-up "
    "lands and stock tags replace all three. The lane recommends keep now, drop later, and is proceeding on keep."
)

WAITING_ON_YOU = (
    "The rollback is approved and dispatched but not yet confirmed done.\n"
    "\n"
    "**Open problems**\n"
    "- **Release 1.2:** it is live with an unsigned binary. One priority PR fixes the signing step.\n"
    "\n"
    "**Progress**\n"
    "- **Foundation stack:** the three foundation PRs landed on `dev`.\n"
    "\n"
    "**Waiting on you**\n"
    "- Read the design doc and lift its hold.\n"
    "- The two console clicks for the cut-over.\n"
    "\n"
    "The announcement stays held until every target has deployed green."
)

STILL_WITH_YOU = (
    "The landing desk confirms two PRs landed on `dev` after the rate-limit block lifted.\n"
    "\n"
    "**Problems**\n"
    "- **Ejection missed:** the queue ejected a PR on a red test and the watch had crashed on an "
    "over-long state filename. The lane has the fix routed.\n"
    "\n"
    "**Still with you:** the delete list and the design doc are both held for your read."
)

CONSOLE_CLICKS = (
    "The announcement is now held until every target has deployed green.\n"
    "\n"
    "- **What did not change:** the cut-over lanes still start as soon as the trust update is applied, "
    "and the post also waits on that cut-over and your two console clicks.\n"
    "\n"
    "A failed target comes to you straight away instead of waiting for the full table."
)

GO_GIVEN = (
    "**Phase 0 is nearly through:** the pipeline PR is green and approved, waiting only on the review "
    "check.\n"
    "\n"
    "I gave the lane its GO for what follows the landing:\n"
    "\n"
    "1. Create the pipeline.\n"
    "2. Plan the two stacks read-only; I approve only an update-only change, and any create, delete, "
    "or replace comes to you.\n"
    "\n"
    "Once it's merged and proven I'll post the usage note under your standing authorization."
)

OWED_REPORT = (
    "None of the targets has deployed through the new pipeline yet. They all live in one stack, where "
    "the first deploy was refused.\n"
    "\n"
    "**Why they are blocked:** the pipeline keeps one guard. A deploy that pins one target refuses if "
    "the plan changes any other row.\n"
    "\n"
    "**What I owe you and don't have:**\n"
    "- The detail on which updates change an image versus config only.\n"
    "- A per-target table for the whole catch-up order.\n"
    "\n"
    "That report is overdue. I've told the desk to return it within ten minutes."
)

APPROVAL_CONDITIONS = (
    "**I approved the account-id design for code, with conditions.** One small module reads the id "
    "from the root stack's state once, before any program runs.\n"
    "\n"
    "My conditions:\n"
    "- It reads through the engine's existing state access, not a hand-rolled path.\n"
    "- Any role grant it needs is a separate small PR, and that apply comes to you.\n"
    "\n"
    "The three scaffold PRs are green and go to the desk."
)

SSO_LOGIN = (
    "Both already handled (lanes stopped, tasks deleted). Nothing new. Waiting on your SSO login "
    "(`! aws sso login --sso-session forge` and `! aws login`); every lane that depends on it is polling "
    "and will act on its own once it succeeds."
)

NAMED_WAIT = "Waiting on: the owner's review verdict for the memory stack, which the owner is producing."

NAMED_WAITS = (
    "The urgent-message watch ran its full 30 minutes with nothing to report, so I re-armed it.\n"
    "\n"
    "Waiting on two things:\n"
    "- The `/live-dashboard` skill, which workflow `wf_12526d50-6b2` is still building.\n"
    "- Your review verdict on the memory stack, which only you can give."
)

READY_FOR_YOUR_APPROVE = (
    "#412 is ready for your Approve: https://github.com/acme/app/pull/412. CI is green on head `963937dd7` and both "
    "review bots approved it.\n"
    "\n"
    "**What happens after you Approve, as you picked:** I merge it, cut a staging release, and run these against a "
    "test team on staging:\n"
    "- a direct download returns 200\n"
    "- a duplicate upload counts as stored\n"
    "\n"
    "I report each result to you before anything ships to production.\n"
    "\n"
    "The inbox connection that announces CI and review events dropped. A check now runs every 15 minutes instead, so "
    "your Approve can take up to 15 minutes to be picked up."
)

LAND_ASK = T.assistant(
    T.tool(
        "AskUserQuestion",
        questions=[{"question": "#412 is green and needs your own Approve. How do you want to land it?"}],
    )
)

DECIDE_LATER = (
    "The smoke-check fix merged and staging's builds passed.\n"
    "\n"
    "- **Prod release:** the release lane checks the dry run against the items you already said to ship, "
    "and comes back to me if anything new appears.\n"
    "\n"
    "One thing for you to decide later: the api tests never run at 1,000 items anywhere, and four files fail "
    "when they do. The options are to make the api step run at scale and fix the four, or leave it."
)

WONT_WITHOUT_YOUR_WORD = (
    "One thing for you later: the bench harness PR (#412) is red and unreviewed, and it reads the old index "
    'shapes that are about to be deleted. You picked "merge after round 2"; I\'d close it instead and keep the '
    "results, but I won't without your word."
)

WAITS_ON_YOU = "One thing waits on you: whether to close the bench harness PR (#412) instead of merging it."

CLOSE_ASK = T.assistant(
    T.tool("AskUserQuestion", questions=[{"question": "Close the bench harness PR (#412) instead of merging it?"}])
)

DESK_WAKE = (
    'Another Claude session sent a message: <agent-message from="landing-desk"> Two PRs landed '
    "as squashes on dev. </agent-message>"
)


STALLED_RELEASE = (
    "No change since the last check: the staging release failed its runner switch again, with 21 of 24 runners "
    "ready, so staging still serves the old build. The next check is in 20 minutes."
)

BLOCKED_RELEASE = (
    "Nothing new: the test lane went idle and holds its test chats for the rerun.\n"
    "\n"
    "Production waits on a staging release passing its runner switch, which is blocked on instance capacity "
    "while a batch runs. The 20-minute check wakes me when staging serves the new build."
)

RUNNING_RELEASE = (
    "Two of the three staging services now run the new build. The release is still applying, with no approve "
    "gate, and the runner has not applied yet.\n"
    "\n"
    "Its applied record wakes me, with a timer as fallback. I then start the test lane on the fork case."
)

RERUN_RUNNING = (
    "The build failed once on a flaky test and its rerun is running now. The watch on the rerun wakes me, and I "
    "merge on green."
)

DIAGNOSING = (
    "The staging release failed at one step: the runner switch gave up with 20 of 25 runners ready. The test "
    "lane is now diagnosing why those 5 never became ready, and its report wakes me."
)

TIMER_WAKE = "Recurring check: read whether staging serves the new build, and start the test lane if it does."


NARRATE_SIGNALS = Signals(
    [
        Signal(pattern=r"(?i)\bone (?:decision|thing) for you\b", weight=2),
        Signal(pattern=r"(?i)\bfor you to (?:decide|pick|choose)\b", weight=2),
        Signal(pattern=rf"(?i)\b(?:holding|waiting|waits) (?:for|on) (?:your|you)\b{NO_COMMAND_FOR_YOU}", weight=2),
        Signal(pattern=r"(?i)\b(?:still|now|back) (?:with|on) you\b", weight=2),
        Signal(pattern=r"(?i)\bheld (?:for|on|until) (?:your|you)\b", weight=2),
        Signal(pattern=rf"(?i)\b(?:needs?|awaits?|awaiting|requires?) (?:your|you)\b{NO_COMMAND_FOR_YOU}", weight=2),
        Signal(
            pattern=(
                r"(?i)\byour (?:\w+ ){0,2}"
                r"(?:reads?|reviews?|approv(?:es?|als?)|sign-?offs?|clicks?|hand[- ]?steps?)\b"
            ),
            weight=2,
        ),
        Signal(pattern=r"(?i)\byour (?:go|go-?ahead|word|nod|ok|okay)\b(?!-to)", weight=2),
        Signal(pattern=r"(?i)\b(?:after|once|when|until) you approve\b", weight=2),
        Signal(pattern=r"(?i)\bbring (?:it|them|this|that|these|those) (?:back )?to you\b", weight=2),
        Signal(
            pattern=r"(?i)\b(?:comes?|goes) (?:back )?to you for (?:an? )?(?:approval|review|read|sign-?off)\b",
            weight=2,
        ),
        Signal(pattern=r"(?i)\b(?:comes?|goes) (?:back )?to you\b", weight=1),
        Signal(pattern=r"(?i)\bowe you\b", weight=1),
        Signal(pattern=r"(?i)\b(?:let me know|tell me) (?:which|what|if|whether|how)\b", weight=2),
        Signal(pattern=r"(?i)\byour (?:call|pick|decision|choice|move|shout)\b", weight=2),
        Signal(pattern=r"(?i)\byours? to (?:decide|call|choose)\b", weight=2),
        Signal(pattern=r"(?i)\bup to you\b", weight=2),
        Signal(pattern=r"(?i)\bsay the word\b", weight=2),
        Signal(pattern=r"(?i)\bif you(?:'|’)?d (?:rather|prefer)\b", weight=2),
        Signal(pattern=r"(?i)\bleave (?:it|that|this|them) (?:up )?to you\b", weight=2),
        Signal(pattern=r"(?i)\bwhich (?:one )?(?:do|would) you (?:want|prefer|like)\b", weight=2),
        Signal(pattern=r"(?i)\b(?:should I|want me to|shall I)\b[^.?!]*[.?!]", weight=2),
        Signal(pattern=r"(?i)\brecommends?\b[^.]*\b(?:proceeding|going ahead) (?:on|with)\b", weight=2),
        Signal(pattern=r"\?\s*$", weight=1),
        Signal(pattern=r"(?im)^\s*(?:[-*]\s*)?(?:option\s+[A-D1-4]\b|\(?[a-d]\)\s)", weight=1),
    ],
    threshold=2,
    window=6,
    scope="text",
)


def produced(waits: str) -> bool:
    return PRODUCED_ITEMS.fullmatch(waits) is not None and DECISION.search(waits) is None


def undeclared_prose(closing: str) -> str | None:
    rest: list[str] = []
    declared = awaiting = listing = False
    for line in closing.splitlines():
        if (awaiting or listing) and (bullet := BULLET.match(line)):
            if not produced(line[bullet.end() :].strip()):
                return None
            awaiting, listing = False, True
            continue
        if not line.strip():
            continue
        if awaiting:
            return None
        listing = False
        for sentence in SENTENCE_BREAK.split(line):
            if (lead := WAIT_LEAD.match(sentence)) is None:
                rest.append(sentence)
            elif waits := sentence[lead.end() :].strip():
                if not produced(waits):
                    return None
                declared = True
            else:
                declared = awaiting = True
    return None if awaiting or not declared else "\n".join(rest)


class AskedLast(CustomCondition):
    """True when the turn's last act was an ask tool call with no prose after it."""

    def check(self, evt: BaseHookEvent) -> bool:
        since = evt.ctx.t.after(tool=ASK_TOOLS)
        return evt.ctx.t.has_tool(ASK_TOOLS, subagents=False) and not (
            (count := len(since)) and since.assistant_text(count, max_per_msg=1)
        )


class WaitsNamed(CustomCondition):
    """True when the closing message's waits each name their producer and nothing else in it trips the gate."""

    def check(self, evt: BaseHookEvent) -> bool:
        rest = undeclared_prose(evt.ctx.t.assistant_text(1, max_per_msg=20000))
        return rest is not None and not matching_signals(NARRATE_SIGNALS.patterns, rest)


class ContinuingStop(CustomCondition):
    """True when this Stop continues a turn an earlier Stop block already extended."""

    def check(self, evt: BaseHookEvent) -> bool:
        return evt.stop_hook_active


class AskToolDisallowed(CustomCondition):
    """True when the session was launched without the `AskUserQuestion` tool."""

    def check(self, evt: BaseHookEvent) -> bool:
        return "AskUserQuestion" in evt.disallowed_tools


NARRATE_QUESTIONS = {
    "leaves_on_user": Binary(
        "Does the closing message leave something pending on the user, the human reading it, that the user could act "
        "on now: a decision or choice, a question to answer, an approval, a read or review of a PR, design, or list, a "
        "click or hand step, or a go-ahead?",
        yes="Something waits on the user's decision, answer, approval, read, click, or go-ahead.",
        no="Nothing waits on the user; the message only reports work, plans, or what others are doing.",
    ),
    "still_produced": Binary(
        "Is everything waiting on the user something that is still being produced by someone else, such as a lane, a "
        "review, CI, or a report, with the closing message naming what it waits on?",
        yes="The user cannot act yet; the message names the work still being produced and who produces it.",
        no="The user could act on at least one item now.",
    ),
    "asked_covered": Binary(
        "Is every item the closing message leaves on the user among the questions listed in asked_with_tool_this_turn?"
    ),
}
LEAVES_ON_USER = 0.65
EXEMPT = 0.45
NARRATE_MESSAGE = (
    "Your closing message leaves something waiting on the user in prose. "
    "Put it on the board with `cc-present`, ask it with `AskUserQuestion` only when nothing else is in flight, "
    "or state what it waits on and who is producing it."
)
YES = BinaryAnswer(p_yes=0.97, confidence=0.94)
NO = BinaryAnswer(p_yes=0.03, confidence=0.94)
BLOCKING = {"leaves_on_user": YES, "still_produced": NO, "asked_covered": NO}
CLEAR = {"leaves_on_user": NO, "still_produced": NO, "asked_covered": NO}


def board_asks(command: str) -> list[str]:
    if (cmd := Cmd.parse(command)) is None:
        return []
    return [
        BOARD_ASK_VERBS[call.verb_argv[1]]
        for call in cmd.calls("cc-present")
        if len(call.verb_argv) >= 2 and call.verb_argv[1] in BOARD_ASK_VERBS
    ]


def asked_this_turn(events: Sequence[object]) -> list[str]:
    asked: list[str] = []
    for use in (use for event in events if isinstance(event, AssistantEvent) for use in tool_uses(event)):
        match use.name:
            case "AskUserQuestion":
                asked.extend(question.get("question", "") for question in use.input.get("questions") or ())
            case "ExitPlanMode":
                asked.append("a plan submitted for approval with ExitPlanMode")
            case _ if tool_name_matches(use.name, "Bash") and isinstance(
                call := parse_tool_call(use.name, use.input, on_error="other"), BashCall
            ):
                asked.extend(board_asks(call.command))
    return asked


def narration(evt: BaseHookEvent) -> dict[str, object]:
    events = evt.ctx.t.current_turn.events
    opener = next(
        (
            event.text
            for event in reversed(events)
            if isinstance(event, UserEvent) and event.text and not event.text.startswith("Stop hook feedback:")
        ),
        "",
    )
    return {
        "turn_opener": opener[-2000:],
        "asked_with_tool_this_turn": asked_this_turn(events),
        "closing_message": evt.ctx.t.assistant_text(1, max_per_msg=20000)[-6000:],
    }


def judged(evt: BaseHookEvent, signals: Signals, hook: str, questions: Mapping[str, Binary]) -> Mapping[str, object]:
    if not matched_signals(evt, signals, hook):
        return {}
    if (decision := evt.decide(narration(evt), questions)) is None:
        return {}
    return decision.answers if consume_signals(evt, signals, hook) is not None else {}


@on(
    Event.Stop,
    skip_if=[
        FromSubagent(),
        ContinuingStop(),
        AskToolDisallowed(),
        AskedLast(),
        WaitsNamed(),
        UsedSkill("present", scope="session", subagents=False),
        RanCommand(Regex(r"^(?:\S*/)?cc-present start\b"), subagents=False),
    ],
    tests={
        Input(decide=BLOCKING, transcript=[T.assistant(PROSE_DECISION)]): Warn(pattern="AskUserQuestion"),
        Input(
            decide=BLOCKING, transcript=[T.assistant("Holding for your pick: rebase onto dev or cherry-pick the fix?")]
        ): Warn(pattern="AskUserQuestion"),
        Input(
            decide=BLOCKING,
            transcript=[
                T.assistant(
                    "Both stacks are green and the boot stack is four PRs deep.\n\n"
                    "Still yours to decide at the end: the pool PRs."
                )
            ],
        ): Warn(pattern="AskUserQuestion"),
        Input(
            decide=BLOCKING,
            transcript=[T.assistant("Still yours to decide: the pool PRs.")],
            background_tasks=[
                {"id": "t1", "type": "subagent", "status": "running", "description": "pr-watcher on the pool PRs"}
            ],
        ): Warn(pattern="AskUserQuestion"),
        Input(
            decide=BLOCKING,
            transcript=[
                T.assistant("Still yours to decide: the pool PRs."),
                *(T.assistant(T.tool("Read", file_path=f"api/src/f{n}.ts")) for n in range(8)),
            ],
        ): Warn(pattern="AskUserQuestion"),
        Input(
            decide=BLOCKING,
            transcript=[T.assistant("The cap is 30 slots today — up to you whether we raise it or shed jobs.")],
        ): Warn(pattern="AskUserQuestion"),
        Input(decide=BLOCKING, transcript=[T.user("what is waiting on me?"), T.assistant(STILL_WITH_YOU)]): Warn(
            pattern="AskUserQuestion"
        ),
        Input(decide=BLOCKING, transcript=[T.user("where is the drive?"), T.assistant(CONSOLE_CLICKS)]): Warn(
            pattern="AskUserQuestion"
        ),
        Input(
            decide=BLOCKING,
            transcript=[
                T.user("roll back the release now"),
                T.assistant(T.tool("AskUserQuestion", questions=[{"question": "Roll back the release?"}])),
                T.assistant(T.tool("AskUserQuestion", questions=[{"question": "Prove the stack apply?"}])),
                T.assistant(WAITING_ON_YOU),
            ],
        ): Warn(pattern="AskUserQuestion"),
        Input(
            decide=BLOCKING,
            transcript=[
                T.assistant(T.tool("AskUserQuestion", questions=[{"question": "Rebase onto dev?"}])),
                T.assistant("Still yours to decide: the pool PRs."),
                *(T.assistant(T.tool("Read", file_path=f"api/src/f{n}.ts")) for n in range(3)),
            ],
        ): Warn(pattern="AskUserQuestion"),
        Input(
            decide=BLOCKING,
            transcript=[
                T.user("what is the overall status of the deploy cli?"),
                T.assistant(T.tool("AskUserQuestion", questions=[{"question": "Hold the design PR?"}])),
                T.assistant("Holding the design PR as you chose."),
                T.user(DESK_WAKE),
                T.assistant(STILL_WITH_YOU),
            ],
        ): Warn(pattern="AskUserQuestion"),
        Input(
            decide=BLOCKING,
            transcript=[
                T.user("status?"),
                T.assistant("Desk relayed the answers."),
                T.user(DESK_WAKE),
                T.assistant(STILL_WITH_YOU),
            ],
            state=[PrimitiveState(last_fired_at=2)],
        ): Warn(pattern="AskUserQuestion"),
        Input(
            transcript=[
                T.assistant(PROSE_DECISION),
                T.assistant(T.tool("AskUserQuestion", questions=[{"question": "Keep the firewall rule?"}])),
            ]
        ): Allow(),
        Input(
            decide=BLOCKING, transcript=[T.assistant("The narrow ci plan is ready; it comes to you for approval.")]
        ): Warn(pattern="AskUserQuestion"),
        Input(transcript=[T.assistant("Applied the fix to your go-to helper; CI is green.")]): Allow(),
        Input(
            agent_id="tm1",
            transcript=[T.assistant("Holding for your pick: rebase onto dev or cherry-pick the fix?")],
        ): Allow(),
        Input(
            disallowed_tools=("AskUserQuestion", "EnterPlanMode", "ExitPlanMode"),
            transcript=[T.assistant("Holding for your pick: rebase onto dev or cherry-pick the fix?")],
        ): Allow(),
        Input(
            transcript=[
                T.assistant(
                    "The gate now tells the session:\n\n```\nHolding for your pick: rebase onto dev or "
                    "cherry-pick the fix?\n```\n\nShipped the fix; CI is green."
                )
            ],
            decide=CLEAR,
        ): Allow(),
        Input(transcript=[T.user("status?"), T.assistant(GO_GIVEN)]): Allow(),
        Input(transcript=[T.user("what about api and restate?"), T.assistant(OWED_REPORT)]): Allow(),
        Input(transcript=[T.user(DESK_WAKE), T.assistant(APPROVAL_CONDITIONS)]): Allow(),
        Input(
            transcript=[
                T.assistant(T.tool("Skill", skill="cc-present:present")),
                T.assistant(
                    "Board is live at http://localhost:4173; if you'd rather skip the board, say 'use defaults'."
                ),
            ]
        ): Allow(),
        Input(
            transcript=[
                T.assistant(
                    T.tool(
                        "Bash",
                        command="/Users/me/.claude/plugins/cache/cc-present/bin/cc-present start --session x --doc y",
                    )
                ),
                T.assistant("Your call on the board."),
            ]
        ): Allow(),
        Input(transcript=[T.assistant("Shipped the fix; CI is green.")]): Allow(),
        Input(transcript=[T.assistant(SSO_LOGIN)]): Allow(),
        Input(
            decide=BLOCKING,
            transcript=[
                T.assistant("Waiting on you to choose staging or production before running `! aws sso login`.")
            ],
        ): Warn(pattern="AskUserQuestion"),
        Input(
            transcript=[T.assistant("The S3 proof is blocked.\n\nWaiting on your SSO login:\n```\n! aws login\n```")]
        ): Allow(),
        Input(
            decide=BLOCKING, transcript=[T.assistant("Waiting on your SSO login before the S3 proof can run.")]
        ): Warn(pattern="AskUserQuestion"),
        Input(
            decide=BLOCKING,
            transcript=[T.assistant(f"{SSO_LOGIN}\n\nAlso your call: rebase onto dev or cherry-pick the fix?")],
        ): Warn(pattern="AskUserQuestion"),
        Input(transcript=[T.user(DESK_WAKE), T.assistant(NAMED_WAIT)]): Allow(),
        Input(transcript=[T.assistant("Holding for your pick on the pool PRs."), T.assistant(NAMED_WAITS)]): Allow(),
        Input(decide=BLOCKING, transcript=[T.assistant("Let me know which.")]): Warn(pattern="AskUserQuestion"),
        Input(decide=BLOCKING, transcript=[T.assistant("Waiting on your pick, which only you can make.")]): Warn(
            pattern="AskUserQuestion"
        ),
        Input(
            decide=BLOCKING,
            transcript=[
                T.assistant("Waiting on your release plan, which only you can approve.\nThe watch is re-armed.")
            ],
        ): Warn(pattern="AskUserQuestion"),
        Input(transcript=[T.assistant(f"{NAMED_WAIT}\nThe watch is re-armed.")]): Allow(),
        Input(decide=BLOCKING, transcript=[T.assistant(f"{NAMED_WAIT} Let me know which.")]): Warn(
            pattern="AskUserQuestion"
        ),
        Input(
            decide=BLOCKING,
            transcript=[
                T.assistant(
                    "Waiting on your review verdict, which the owner is producing.\nCan you approve the deployment?"
                )
            ],
        ): Warn(pattern="AskUserQuestion"),
        Input(
            decide=BLOCKING,
            transcript=[T.assistant("Waiting on your approval and the CI report, which the CI lane is producing.")],
        ): Warn(pattern="AskUserQuestion"),
        Input(
            decide=BLOCKING,
            transcript=[
                T.assistant("Waiting on two things:\n- The diff, which the review lane is producing.\n- Your pick.")
            ],
        ): Warn(pattern="AskUserQuestion"),
        Input(
            decide=BLOCKING | {"still_produced": YES},
            transcript=[T.assistant("The narrow ci plan comes to you for approval once the plan lane returns it.")],
        ): Allow(),
        Input(
            decide=BLOCKING | {"asked_covered": YES},
            transcript=[T.assistant("Holding for your pick: rebase onto dev or cherry-pick the fix?")],
        ): Allow(),
        Input(
            decide=BLOCKING | {"leaves_on_user": Refused()},
            transcript=[T.assistant("Holding for your pick: rebase onto dev or cherry-pick the fix?")],
        ): Allow(),
        Input(
            decide={"error": TimeoutError()},
            transcript=[T.assistant("Holding for your pick: rebase onto dev or cherry-pick the fix?")],
        ): Allow(),
        Input(
            transcript=[T.assistant("Both pool PRs are merged; nothing is left to decide.")],
            decide=CLEAR,
        ): Allow(),
        Input(
            transcript=[T.assistant("Why did the build fail? Let me know which key went stale: the lockfile.")],
            decide=CLEAR,
        ): Allow(),
        Input(
            decide=BLOCKING,
            transcript=[T.assistant("Holding for your pick: merge now or wait for the follow-up?")],
        ): Warn(pattern="board with `cc-present`"),
        Input(
            decide=BLOCKING,
            transcript=[
                T.user("land it"),
                LAND_ASK,
                T.assistant(T.tool("Bash", command="gh pr view 412")),
                T.assistant(READY_FOR_YOUR_APPROVE),
            ],
        ): Warn(pattern="AskUserQuestion"),
        Input(
            transcript=[
                T.user("land it"),
                LAND_ASK,
                T.assistant(READY_FOR_YOUR_APPROVE),
                T.assistant(T.tool("AskUserQuestion", questions=[{"question": "Merge #412?"}])),
            ]
        ): Allow(),
        Input(transcript=[T.assistant("I approve only an update-only plan; anything else comes to you.")]): Allow(),
        Input(decide=BLOCKING, transcript=[T.user(DESK_WAKE), T.assistant(DECIDE_LATER)]): Warn(
            pattern="AskUserQuestion"
        ),
        Input(decide=BLOCKING, transcript=[T.user(DESK_WAKE), T.assistant(WONT_WITHOUT_YOUR_WORD)]): Warn(
            pattern="AskUserQuestion"
        ),
        Input(decide=BLOCKING, transcript=[T.user("anything else?"), T.assistant(WAITS_ON_YOU)]): Warn(
            pattern="AskUserQuestion"
        ),
        Input(transcript=[T.user("anything else?"), T.assistant(WAITS_ON_YOU), CLOSE_ASK]): Allow(),
        Input(
            decide=BLOCKING | {"asked_covered": YES},
            transcript=[T.user("anything else?"), CLOSE_ASK, T.assistant(WAITS_ON_YOU)],
        ): Allow(),
        Input(
            transcript=[
                T.assistant(
                    "The release lane checks the dry run against the items you already said to ship, "
                    "and comes back to me if anything new appears."
                )
            ]
        ): Allow(),
        Input(
            transcript=[T.assistant("The chat PR waits on the run-search PR and rebases once that one lands.")]
        ): Allow(),
        Input(
            transcript=[
                T.assistant('You picked "merge after round 2", so the bench harness PR merges once round 2 lands.')
            ]
        ): Allow(),
        Input(
            transcript=[T.assistant('I check the builder\'s diff when its run ends, then bring you "Merge #N?".')]
        ): Allow(),
    },
)
def narrate_then_wait(evt: BaseHookEvent) -> HookResult | None:
    match judged(evt, NARRATE_SIGNALS, "narrate_then_wait", NARRATE_QUESTIONS):
        case {
            "leaves_on_user": BinaryAnswer(p_yes=leaves),
            "still_produced": BinaryAnswer(p_yes=produced),
            "asked_covered": BinaryAnswer(p_yes=covered),
        } if leaves >= LEAVES_ON_USER and max(produced, covered) < EXEMPT:
            record_fire(evt)
            return evt.warn(NARRATE_MESSAGE)
        case _:
            return None


STALLED_SIGNALS = Signals(
    [
        Signal(
            pattern=(
                r"(?i)\b(?:wait(?:s|ing)? (?:on|for)|wakes? me|next check|fallback (?:timer|wake)"
                r"|re-?arm(?:ed|ing)?)\b"
            ),
            weight=1,
        ),
        Signal(
            pattern=(
                r"(?i)\b(?:no change|nothing (?:new|has changed|changed)|unchanged|has not (?:moved|changed)"
                r"|still (?:failing|blocked|red|stuck|down)|failed|is blocked|blocked (?:on|by)|gave up"
                r"|timed out|stuck)\b"
            ),
            weight=1,
        ),
    ],
    threshold=2,
    window=1,
    scope="text",
    thinking=False,
)
STALLED_QUESTIONS = {
    "stalled": Binary(
        "Does the closing message end the turn waiting on a step that it says failed, is blocked, or has not changed "
        "since the last check, rather than on work that is still running?",
        yes=(
            "The awaited step failed, is blocked, or is unchanged since the last check, and nothing is running "
            "toward it."
        ),
        no="What the turn waits on is still running, or the message waits on nothing.",
    ),
    "moved": Binary(
        "Does the closing message say this turn started something that can move that step, or other work that does "
        "not depend on it: a fix, a diagnosis, another route, work handed to an agent, or a question put to the user?",
        yes="The turn started a fix, a diagnosis, another route, independent work, or asked the user.",
        no="The turn only checked, re-armed a check or a timer, and kept waiting.",
    ),
}
STALLED = 0.5
MOVED = 0.45
STALLED_MESSAGE = (
    "A turn never ends waiting on a step that failed, is blocked, or has not moved since the last check. "
    "Start its fix or the work that does not depend on it now, or put what only the user can unblock on the "
    "board with `cc-present`."
)
IDLE = {"stalled": YES, "moved": NO}


WATCH = T.tool("Monitor", id="toolu_watch", description="CI on #411", command="ci watch 411")
BACKGROUND_WAIT = T.tool("Bash", id="toolu_wait", command="ci agent wait a1", run_in_background=True)
BACKGROUND_AGENT = T.tool("Agent", id="toolu_agent", prompt="Fix the red test on #411.", run_in_background=True)
WATCH_ENDED = (
    "<task-notification>\n<task-id>b1</task-id>\n<tool-use-id>toolu_watch</tool-use-id>\n"
    "<status>completed</status>\n<summary>Monitor stream ended</summary>\n</task-notification>"
)


class WatchOpen(CustomCondition):
    """True when a watch or background command this turn started has not reported its end."""

    def check(self, evt: BaseHookEvent) -> bool:
        if not (transcript := evt.ctx.t):
            return False
        notifications = Notifications.from_events(transcript.events)
        return any(
            not notifications.completed(use.ref.tool_use_id)
            for use in transcript.current_turn.tool_calls.items
            if use.result is not None
            and not use.result.is_error
            and (
                tool_name_matches(use.call.name, "Monitor")
                or (isinstance(use.call, BashCall | TaskCall) and use.call.run_in_background)
            )
        )


@on(
    Event.Stop,
    skip_if=[FromSubagent(), ContinuingStop(), WatchOpen()],
    tests={
        Input(decide=IDLE, transcript=[T.assistant(STALLED_RELEASE)]): Warn(pattern="Start its fix"),
        Input(
            decide=IDLE,
            transcript=[
                T.assistant(BACKGROUND_WAIT),
                T.user(T.result("Command running in background", of=BACKGROUND_WAIT)),
                T.assistant(STALLED_RELEASE),
            ],
        ): Allow(),
        Input(
            decide=IDLE,
            transcript=[
                T.assistant(WATCH),
                T.user(T.result("Monitor started", of=WATCH)),
                T.user(WATCH_ENDED),
                T.assistant(STALLED_RELEASE),
            ],
        ): Warn(pattern="Start its fix"),
        Input(decide=IDLE, transcript=[T.user(TIMER_WAKE), T.assistant(BLOCKED_RELEASE)]): Warn(
            pattern="Start its fix"
        ),
        Input(transcript=[T.assistant(RUNNING_RELEASE)]): Allow(),
        Input(decide={"stalled": NO, "moved": NO}, transcript=[T.assistant(RERUN_RUNNING)]): Allow(),
        Input(decide={"stalled": YES, "moved": YES}, transcript=[T.assistant(DIAGNOSING)]): Allow(),
        Input(decide={"stalled": Refused(), "moved": NO}, transcript=[T.assistant(STALLED_RELEASE)]): Allow(),
        Input(decide={"error": TimeoutError()}, transcript=[T.assistant(STALLED_RELEASE)]): Allow(),
        Input(agent_id="tm1", transcript=[T.assistant(STALLED_RELEASE)]): Allow(),
        Input(transcript=[T.assistant("The build failed on a lint error; I fixed it and CI is green.")]): Allow(),
        Input(transcript=[T.assistant("Waiting on the CI run, which the watch on #412 reports.")]): Allow(),
    },
)
def wait_on_stalled_step(evt: BaseHookEvent) -> HookResult | None:
    match judged(evt, STALLED_SIGNALS, "wait_on_stalled_step", STALLED_QUESTIONS):
        case {"stalled": BinaryAnswer(p_yes=stalled), "moved": BinaryAnswer(p_yes=moved)} if (
            stalled >= STALLED and moved < MOVED
        ):
            record_fire(evt)
            return evt.warn(STALLED_MESSAGE)
        case _:
            return None


PR_CONTEXT = re.compile(r"(?i)#\d+|\bPR\b|\bpull request\b|\bmerg(?:e|es|ed|ing)\b|\bland(?:s|ing)?\b")
APPROVAL_HANDOFF = re.compile(
    r"(?i)\byou(?:r own)? approve\b|\b(?:click|press|hit) (?:the )?approve\b"
    r"|\bapprove (?:it |this |the pr |#\d+ )?on github\b"
)
LEADING_APPROVE = re.compile(r"(?i)^\s*approve\b")


class HandsOffPrApproval(CustomCondition):
    """True when an ask about landing a PR tells the user to approve it themselves instead of asking to merge."""

    def check(self, evt: BaseHookEvent) -> bool:
        questions = evt.input.raw.get("questions") or ()
        labels = [option.get("label", "") for question in questions for option in question.get("options") or ()]
        text = "\n".join(
            [
                *(question.get("question", "") for question in questions),
                *labels,
                *(option.get("description", "") for question in questions for option in question.get("options") or ()),
            ]
        )
        return PR_CONTEXT.search(text) is not None and (
            APPROVAL_HANDOFF.search(text) is not None or any(LEADING_APPROVE.match(label) for label in labels)
        )


def land_ask(question: str, *options: tuple[str, str]) -> Input:
    return Input(
        tool="AskUserQuestion",
        tool_input={
            "questions": [
                {
                    "question": question,
                    "header": "Land PR",
                    "options": [{"label": label, "description": description} for label, description in options],
                }
            ]
        },
    )


def merge_ask(*transcript: dict[str, object], decide: dict[str, BinaryAnswer] | None = None) -> Input:
    return Input(
        tool="AskUserQuestion",
        tool_input={"questions": [{"question": "Merge #412?", "options": [{"label": "Merge"}, {"label": "Hold"}]}]},
        transcript=list(transcript),
        decide=decide,
    )


hook(
    Event.PreToolUse,
    only_if=[Tool("AskUserQuestion"), WatchOpen()],
    message=(
        "`AskUserQuestion` holds the session until it is answered, so nothing a running watch or background "
        "command reports reaches it. Put the question on the board with `cc-present` and keep working, or ask once "
        "nothing else is running."
    ),
    block=True,
    confirm=Confirm(
        rule=(
            "A question that holds the session is asked while a watch or background command it started is still "
            "running on work the answer does not decide."
        )
    ),
    tests={
        merge_ask(
            T.assistant(WATCH),
            T.user(T.result("Monitor started", of=WATCH)),
            T.assistant("The watch on #411 is armed."),
            decide=CONFIRMED,
        ): Block(pattern="cc-present"),
        merge_ask(
            T.assistant(BACKGROUND_WAIT),
            T.user(T.result("Command running in background", of=BACKGROUND_WAIT)),
            decide=CONFIRMED,
        ): Block(pattern="cc-present"),
        merge_ask(
            T.assistant(BACKGROUND_AGENT),
            T.user(T.result("Async agent launched", of=BACKGROUND_AGENT)),
            decide=CONFIRMED,
        ): Block(pattern="cc-present"),
        merge_ask(
            T.assistant(WATCH),
            T.user(T.result("Monitor started", of=WATCH)),
            T.assistant("The watch on #412 is armed."),
            decide=UNCONFIRMED,
        ): Allow(),
        merge_ask(
            T.assistant(WATCH),
            T.user(T.result("Monitor started", of=WATCH)),
            T.assistant("The watch on #411 is armed."),
            T.user("and #413?"),
            T.assistant("#413 is green."),
        ): Allow(),
        merge_ask(
            T.assistant(WATCH),
            T.user(T.result("Monitor started", of=WATCH)),
            T.user(WATCH_ENDED),
            T.assistant("CI is green on #411."),
        ): Allow(),
        merge_ask(T.assistant(WATCH), T.user(T.result("Monitor refused", of=WATCH, is_error=True))): Allow(),
        merge_ask(*T.tool_turn("Bash", command="gh pr view 412")): Allow(),
        merge_ask(T.user("land it"), T.assistant("#412 is green and approved.")): Allow(),
    },
)

hook(
    Event.PreToolUse,
    only_if=[Tool("AskUserQuestion"), HandsOffPrApproval()],
    message=(
        "The user's pick on a ready PR is the approval, so never ask them to approve or click Approve on GitHub. "
        "Ask `Merge #<N>?` with options such as `Merge, staging, then prod`, and merge on that pick."
    ),
    block=True,
    tests={
        land_ask(
            "#412 is green and bot-approved. How do you want to land it?",
            ("Approve, staging test, then prod", "You Approve on GitHub; I merge after"),
            ("Hold", "Leave it open."),
        ): Block(pattern="Merge #<N>"),
        land_ask(
            "#412 needs your own Approve on GitHub before I merge. Ready?",
            ("Done, merge it", "I clicked Approve."),
            ("Hold", "Leave it open."),
        ): Block(pattern="Merge #<N>"),
        land_ask(
            "Merge #412 now?",
            ("Merge, staging, then prod", "I merge now, test on staging, then release."),
            ("Don't merge yet", "It stays open while you look at the diff."),
        ): Allow(),
        land_ask(
            "Approve the cache plan?",
            ("Approve", "I build it as written."),
            ("Revise", "I change the plan first."),
        ): Allow(),
        land_ask(
            "Merge #412? Both review bots approved head 963937dd7.",
            ("Merge", "I merge now."),
            ("Hold", "Leave it open."),
        ): Allow(),
    },
)
