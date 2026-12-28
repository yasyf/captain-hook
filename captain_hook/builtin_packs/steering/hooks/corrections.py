from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from cc_transcript.models import (
    AssistantEvent,
    AttachmentEvent,
    QueuedCommand,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserEvent,
)
from cc_transcript.query import FileRef
from cc_transcript.render import Budget, clip, render_tool_call
from cc_transcript.tools import parse_tool_call

from captain_hook import Allow, Event, FileFixture, Input, LambdaCondition, T, Warn, llm_nudge, prompt_origin
from captain_hook.turn import typed_words

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from captain_hook import BaseHookEvent

READ_ONLY_TOOLS = frozenset({"Read", "Grep", "Glob", "ToolSearch"})
QUOTED_WORDS = re.compile(r"[\"“][^\"”]{12,}[\"”]")
ARTIFACT_GLOBS = (
    "**/CLAUDE.md",
    "**/CLAUDE.local.md",
    "**/AGENTS.md",
    "**/SKILL.md",
    "**/skills/*/references/*",
    "**/.claude/hooks/*",
    "**/hooks/hooks.json",
)
ARTIFACT_HINT = re.compile(r"CLAUDE|AGENTS|SKILL|skills/|hooks")
PATH_TOKEN = re.compile(r"[^\s\x00\"'`;|&<>(){}\[\]=,]+")


def newest_exchange(events: Sequence[object]) -> list[AssistantEvent | UserEvent | AttachmentEvent]:
    exchange: list[AssistantEvent | UserEvent | AttachmentEvent] = []
    answered = False
    for event in reversed(events):
        match event:
            case AssistantEvent():
                exchange.append(event)
                if answered and not any(isinstance(block, ToolUseBlock) for block in event.blocks):
                    break
                answered = False
            case UserEvent():
                exchange.append(event)
                answered = not any(isinstance(block, ToolResultBlock) for block in event.blocks)
            case AttachmentEvent():
                exchange.append(event)
            case _:
                pass
    return exchange[::-1]


def said(event: UserEvent | AttachmentEvent) -> str:
    match event:
        case UserEvent(text=text):
            return text
        case AttachmentEvent(detail=QueuedCommand(prompt=str() as prompt)):
            return prompt
        case _:
            return ""


def spoken(event: UserEvent | AttachmentEvent, opener: str | None) -> str | None:
    text = said(event)
    match prompt_origin(event, first=text == opener):
        case "typed" | "queued" if words := typed_words(text).strip():
            return f"[user]\n{clip(words, 4000)}"
        case "slack_dm":
            return f"[user, by Slack]\n{clip(text, 4000)}"
        case "peer" if QUOTED_WORDS.search(text):
            return f"[message from another agent]\n{clip(text, 4000)}"
        case _:
            return None


def acted(event: AssistantEvent) -> list[str]:
    lines: list[str] = []
    for block in event.blocks:
        match block:
            case TextBlock(text=text) if text.strip():
                lines.append(f"[agent]\n{clip(text, 2000)}")
            case ToolUseBlock(name=name) if name not in READ_ONLY_TOOLS:
                call = parse_tool_call(name, block.input, on_error="other")
                lines.append(
                    f"[agent called {name}]\n{clip(render_tool_call(call, budget=Budget(tool_chars=400)), 600)}"
                )
            case _:
                pass
    return lines


def strings(value: object) -> Iterator[str]:
    match value:
        case str():
            yield value
        case Mapping():
            for item in value.values():
                yield from strings(item)
        case list() | tuple():
            for item in value:
                yield from strings(item)
        case _:
            pass


def changed_since(path: Path, since: float) -> bool:
    try:
        return path.stat().st_mtime >= since
    except OSError:
        return False


def resolved(cwd: Path | None, token: str) -> Path:
    path = Path(os.path.expanduser(token))
    return cwd / path if cwd else path


def changed_artifact(evt: BaseHookEvent) -> bool:
    if not (exchange := newest_exchange(evt.ctx.t.current_turn.events)):
        return False
    since = exchange[0].meta.timestamp.timestamp()
    named = {
        resolved(evt.cwd, token)
        for event in exchange
        if isinstance(event, AssistantEvent)
        for block in event.blocks
        if isinstance(block, ToolUseBlock) and block.name not in READ_ONLY_TOOLS
        for text in strings(block.input)
        for token in PATH_TOKEN.findall(text)
        if ARTIFACT_HINT.search(token)
    }
    return any(
        path.is_absolute() and FileRef(str(path)).matches(*ARTIFACT_GLOBS) and changed_since(path, since)
        for path in named
    )


@dataclass(frozen=True, slots=True)
class NewestExchange:
    """What the user last said, by hand or quoted by another agent, and all the agent did about it."""

    tag: str = "exchange"
    required: bool = True

    def content(self, evt: BaseHookEvent) -> str | None:
        opener = evt.ctx.t.first_prompt
        heard = False
        lines: list[str] = []
        for event in newest_exchange(evt.ctx.t.current_turn.events):
            if isinstance(event, AssistantEvent):
                lines.extend(acted(event))
            elif words := spoken(event, opener):
                heard = True
                lines.append(words)
        return "\n\n".join(lines) if heard else None


CARD_POSTED = "I posted a card asking whether to start the index rebuild you ordered this morning."
STOP_ASKING = "you keep posting cards asking to start work i already ordered. stop doing that"
RELAYED = (
    'Another Claude session sent a message: <cross-session-message from="lead"> The user says, verbatim: '
    '"you keep posting cards asking to start work i already ordered. stop doing that" </cross-session-message>'
)
CARD_WITHDRAWN = "You're right. I withdrew the card and started the rebuild."
RULE_SCRIPT = """python3 - <<'EOF'
from pathlib import Path
rules = Path("~/repo/CLAUDE.md").expanduser()
rules.write_text(rules.read_text().replace("Ask first.", "Start."))
EOF"""


llm_nudge(
    """An AI agent is ending its turn. `<exchange>` holds, oldest first, the message the agent last
ended on, what the user then said, and everything the agent said and did since. Decide whether the user
corrected how agents or tools BEHAVE and the agent answered with a one-off only.

Fire only when both parts are clearly true.

1. The user's own words object to something an agent, bot, hook or tool did, or keeps doing, as conduct that
should not happen again: it asked for permission it already had, sat idle or waited when it should have acted,
guessed instead of checking, reported in the wrong form, skipped a step, posted in the wrong place. A
complaint put as a question, such as why it sat doing nothing, counts. Words count when they stand under
`[user]` or `[user, by Slack]`, or when `[message from another agent]` quotes the user verbatim. That agent's
own instructions, reports and paraphrases never count.

2. Nothing the agent did or said shows a change to the thing that produced the behavior, meaning a skill, a
prompt, a role or agent definition, a `CLAUDE.md`, `AGENTS.md` or style guide section, a hook, a config or the
tool's code. One-offs are not that change: an apology, an explanation of what went wrong, a promise to do
better, a message or steer that only corrects one agent, a withdrawn or reposted card, redone or restarted
work, a memory file, a note, a ledger line, a logged or filed record of the correction.

Do not fire when:
- the agent edited such an artifact, committed or opened a pull request for it, or says it already changed or is
  changing it;
- the agent handed the artifact change to another agent, session, lane or job, whatever tool it used;
- the agent asked the user which durable fix they want, or said why no artifact change applies;
- the user gave a task, a preference, a change of direction or details for the work in hand, a follow-up
  request, a plain question, an approval, a push to hurry, or praise;
- the user reported a fault in the product, bot or tool this session is building or fixing, or reviewed code,
  prose or a design the agent made, even harshly, and wants that work changed;
- the user asked for this one case only, or said to leave the rest alone;
- the objection is about one factual mistake, not about conduct;
- the exchange is cut short or unclear.

When unsure, do not fire: a needless interruption costs the user more than a missed one.""",
    message=(
        "A correction about how agents or tools behave is finished only when the artifact that produced the "
        "behavior changes, and this turn fixed just the one case. Edit that skill, prompt, `AGENTS.md` section, "
        "hook or code now, or launch an agent to do it."
    ),
    label="durable_correction_turn",
    events=Event.Stop,
    contexts=[NewestExchange()],
    max_context=48_000,
    transcript=False,
    lean_jev=True,
    once_per_turn=False,
    max_fires=None,
    skip_if=[LambdaCondition(lambda evt: evt.stop_hook_active), LambdaCondition(changed_artifact)],
    tests={
        Input(
            transcript=[T.assistant(CARD_POSTED), T.user(STOP_ASKING), T.assistant(CARD_WITHDRAWN)],
        ): Warn(pattern="the artifact that produced the behavior"),
        Input(
            transcript=[T.assistant(CARD_POSTED), T.user(RELAYED), T.assistant(CARD_WITHDRAWN)],
        ): Warn(pattern="launch an agent"),
        Input(
            transcript=[
                T.assistant(CARD_POSTED),
                T.user(STOP_ASKING),
                *T.tool_turn("Edit", file_path="skills/drive/SKILL.md", old_string="Ask first.", new_string="Start."),
                T.assistant("I withdrew the card and changed the skill's card section."),
            ],
            llm={"fire": False},
        ): Allow(),
        Input(
            file=FileFixture(home=True, name="repo/CLAUDE.md", content="Ask first.\n"),
            transcript=[
                T.assistant(CARD_POSTED),
                T.user(STOP_ASKING),
                *T.tool_turn("Bash", command=RULE_SCRIPT),
                T.assistant("I withdrew the card and changed the card rule."),
            ],
        ): Allow(),
        Input(
            transcript=[
                T.assistant(CARD_POSTED),
                T.user(STOP_ASKING),
                *T.tool_turn("Bash", command="cat ~/repo/AGENTS.md"),
                T.assistant(CARD_WITHDRAWN),
            ],
        ): Warn(pattern="the artifact that produced the behavior"),
        Input(
            transcript=[
                T.assistant(CARD_POSTED),
                T.user(STOP_ASKING),
                T.assistant(CARD_WITHDRAWN),
                T.user("Stop hook feedback:\nA correction is finished only when the artifact changes.", isMeta=True),
                T.assistant("Nothing else to change here."),
            ],
        ): Allow(),
        Input(
            transcript=[
                T.assistant(CARD_POSTED),
                T.user(STOP_ASKING),
                T.assistant(CARD_WITHDRAWN),
                T.user("<task-notification><summary>Rebuild finished</summary></task-notification>"),
                T.assistant("The rebuild finished."),
            ],
        ): Allow(),
        Input(
            transcript=[
                T.assistant("Waiting on the build."),
                T.user(
                    'Another Claude session sent a message: <agent-message from="ci"> Build 12 passed </agent-message>'
                ),
                T.assistant("The build passed."),
            ],
        ): Allow(),
        Input(transcript=[T.assistant("The build passed.")]): Allow(),
    },
)
