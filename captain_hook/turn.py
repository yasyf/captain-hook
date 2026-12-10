from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Literal, TypeGuard

from cc_transcript.models import AttachmentEvent, QueuedCommand, ToolResultBlock, UserEvent
from cc_transcript.query import Session

from captain_hook.util import reqenv

if TYPE_CHECKING:
    from captain_hook.signals.nlp import Clause

INJECTED_BLOCK = re.compile(
    r"<(task-notification|channel|system-reminder|teammate-message|agent-message|cross-session-message|pasted_content)"
    r"\b[^>]*>.*?</\1\b[^>]*>",
    re.DOTALL,
)
SLACK_CHANNEL_SOURCES = frozenset({"plugin:cc-slack:channel", "plugin:cc-slack:cc-slack"})
SLACK_CHANNEL_TAG = re.compile(r"\A\s*<channel\s+(?P<attrs>[^>]*)>(?P<body>.*)</channel>\s*\Z", re.DOTALL)
CHANNEL_ATTRS = re.compile(r'\s*(?:[A-Za-z_][A-Za-z0-9_-]*="[^"]*"(?:\s+|\Z))+')
CHANNEL_ATTR = re.compile(r'([A-Za-z_][A-Za-z0-9_-]*)="([^"]*)"')
CHANNEL_PREFIX = re.compile(r"\A\s*<channel(?=[\s>/]|\Z)")
TASK_NOTIFICATION_PREFIX = re.compile(r"\A\s*<task-notification(?=[\s>/]|\Z)")
PEER_PREFIX = re.compile(
    r"\A\s*(?:<(?:agent-message|cross-session-message|teammate-message)(?=[\s>/]|\Z)"
    r"|Another Claude session sent a message"
    r"|\[Cross-session delivery notice\])"
)
COMMAND_PREFIX = re.compile(
    r"\A\s*(?:<(?:command-name|command-message|local-command(?:-[a-z-]+)?|system-reminder|user-prompt-submit-hook)"
    r"(?=[\s>/]|\Z)"
    r"|Caveat: The messages below"
    r"|Stop hook feedback:)"
)
AGENT_LAUNCH_ENV_VARS = ("CLAUDE_JOB_DIR", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_LONG_RUNNING_LANE")

EnvelopeOrigin = Literal["slack_dm", "slack_tap", "channel", "task_notification", "peer", "command"]
PromptOrigin = Literal[
    "typed",
    "queued",
    "slack_dm",
    "slack_tap",
    "channel",
    "task_notification",
    "peer",
    "sdk_brief",
    "lane_brief",
    "command",
]


def is_json_object(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def channel_origin(text: str) -> Literal["slack_dm", "slack_tap", "channel"]:
    if not (match := SLACK_CHANNEL_TAG.match(text)):
        return "channel"
    attrs_raw = match.group("attrs")
    if not CHANNEL_ATTRS.fullmatch(attrs_raw):
        return "channel"
    attrs = {item.group(1): item.group(2) for item in CHANNEL_ATTR.finditer(attrs_raw)}
    if attrs.get("source") not in SLACK_CHANNEL_SOURCES:
        return "channel"
    tag_type = attrs.get("type")
    if tag_type == "slack.action":
        return "slack_tap"
    if tag_type not in (None, "slack.message"):
        return "channel"
    try:
        payload: object = json.loads(match.group("body"))
    except json.JSONDecodeError:
        return "channel"
    if not is_json_object(payload):
        return "channel"
    body_type = payload.get("type")
    if tag_type is None and body_type == "slack.action":
        return "slack_tap"
    if body_type not in (None, "slack.message") or (tag_type is None and body_type != "slack.message"):
        return "channel"
    if payload.get("operator") is not True or payload.get("from_claude"):
        return "channel"
    thread_owner = payload.get("thread_owner")
    if thread_owner is not None and not (is_json_object(thread_owner) and thread_owner.get("ended") is True):
        return "channel"
    return "slack_dm"


def text_envelope(text: str) -> EnvelopeOrigin | None:
    if CHANNEL_PREFIX.match(text):
        return channel_origin(text)
    if TASK_NOTIFICATION_PREFIX.match(text):
        return "task_notification"
    if PEER_PREFIX.match(text):
        return "peer"
    if COMMAND_PREFIX.match(text):
        return "command"
    return None


def is_agent_launched(*, has_root: bool = False, entrypoint: str | None = None) -> bool:
    if has_root:
        return True
    if any(reqenv.getenv(var) for var in AGENT_LAUNCH_ENV_VARS):
        return True
    if reqenv.getenv("CLAUDE_CODE_SESSION_ATTENDED") == "0":
        return True
    effective = entrypoint if entrypoint is not None else (reqenv.getenv("CLAUDE_CODE_ENTRYPOINT") or "")
    return bool(effective) and effective != "cli"


def unmarked_origin(
    *,
    first: bool,
    has_root: bool,
    entrypoint: str | None = None,
) -> Literal["typed", "sdk_brief", "lane_brief"]:
    headless = entrypoint.startswith("sdk") if entrypoint is not None else reqenv.is_headless()
    if headless:
        return "sdk_brief"
    if first and is_agent_launched(has_root=has_root, entrypoint=entrypoint):
        return "lane_brief"
    return "typed"


def non_owner_origin(envelope: EnvelopeOrigin | None, fallback: PromptOrigin = "command") -> PromptOrigin:
    match envelope:
        case "task_notification" | "peer" | "channel" | "command":
            return envelope
        case "slack_dm" | "slack_tap":
            return "channel"
        case None:
            return fallback


def user_event_origin(event: UserEvent, *, first: bool, has_root: bool) -> PromptOrigin:
    envelope = text_envelope(event.text)
    if event.is_agent_injected:
        return "task_notification" if envelope == "task_notification" else "peer"
    if (
        event.meta.is_compact_summary
        or event.interrupted
        or event.source_tool_use_id is not None
        or any(isinstance(block, ToolResultBlock) for block in event.blocks)
    ):
        return "command"
    if event.meta.is_sidechain:
        return non_owner_origin(envelope, "lane_brief" if first else "command")
    if event.mcp_meta:
        return non_owner_origin(envelope, "channel")
    if event.prompt_source == "sdk":
        return non_owner_origin(envelope, "sdk_brief")
    if event.meta.is_meta or event.prompt_source == "system":
        if event.prompt_source in (None, "typed", "queued", "system"):
            match envelope:
                case "slack_dm" | "slack_tap":
                    return envelope
                case _:
                    pass
        return non_owner_origin(envelope)
    if event.prompt_source not in (None, "typed", "queued"):
        return non_owner_origin(envelope)
    if envelope is not None:
        return envelope
    if event.prompt_source == "queued":
        return "queued"
    return unmarked_origin(first=first, has_root=has_root, entrypoint=event.meta.entrypoint)


def attachment_event_origin(event: AttachmentEvent) -> PromptOrigin:
    detail = event.detail
    if not isinstance(detail, QueuedCommand):
        return "command"
    if detail.command_mode == "task-notification":
        return "task_notification"
    if detail.origin == "peer":
        return "peer"
    envelope = text_envelope(detail.prompt or "")
    if event.meta.is_sidechain or detail.command_mode not in (None, "prompt"):
        return "channel" if detail.origin == "channel" else non_owner_origin(envelope)
    if detail.origin == "channel":
        match envelope:
            case "slack_dm" | "slack_tap":
                return envelope
            case _:
                return "channel"
    if detail.origin == "human":
        return envelope if envelope is not None else "queued"
    return non_owner_origin(envelope)


def typed_words(prompt: str) -> str:
    """The words a person typed in *prompt*, with every block the harness or another agent injected cut out.

    A task notification, channel message, system reminder, agent or cross-session message, or pasted
    content opens or joins a turn's prompt without anyone typing it, so it never directs the agent.

    Example:
        >>> typed_words("<task-notification><result>I plan the release</result></task-notification>").strip()
        ''
    """
    return INJECTED_BLOCK.sub(" ", prompt)


def prompt_origin(
    source: str | UserEvent | AttachmentEvent,
    *,
    first: bool = False,
    has_root: bool = False,
) -> PromptOrigin:
    """Classify where a prompt or transcript user turn came from.

    Accepts either raw ``UserPromptSubmit`` prompt text or a parsed transcript
    :class:`~cc_transcript.models.UserEvent` / :class:`~cc_transcript.models.AttachmentEvent`.
    Text inputs match leading harness envelopes, parse cc-slack channel JSON for ``operator``,
    ``from_claude``, and ``thread_owner``, and treat ``type="slack.action"`` as ``"slack_tap"``.
    Transcript events apply the metadata conjunction on ``prompt_source``, ``is_meta``,
    ``is_agent_injected``, queued ``origin``, and ``command_mode`` before classifying the text.

    Args:
        source: Raw prompt text from ``UserPromptSubmit`` or a parsed transcript event.
        first: Whether this is the session's opening prompt. In an agent-launched ``--bg``
            session, an unmarked first prompt classifies as ``"lane_brief"`` while later typed
            prompts remain ``"typed"``.
        has_root: Whether the session carries a spawning ``root_transcript``, marking it as
            agent-launched alongside the harness environment markers.

    Returns:
        One of ``"typed"``, ``"queued"``, ``"slack_dm"``, ``"slack_tap"``, ``"channel"``,
        ``"task_notification"``, ``"peer"``, ``"sdk_brief"``, ``"lane_brief"``, or
        ``"command"``.
    """
    match source:
        case str():
            if (envelope := text_envelope(source)) is not None:
                return envelope
            return unmarked_origin(first=first, has_root=has_root)
        case UserEvent():
            return user_event_origin(source, first=first, has_root=has_root)
        case AttachmentEvent():
            return attachment_event_origin(source)


class Turn(Session):
    """The current turn as a one-turn :class:`~cc_transcript.query.Session` view.

    What ``evt.ctx.turn`` returns: the full windowed transcript surface
    (``user_text``, ``has_tool``, ``tool_calls``, …) plus prompt matching, so
    hooks can test the turn's opening prompt without importing the NLP machinery.
    """

    __slots__ = ()

    def matches(self, *patterns: str | Clause) -> bool:
        """Whether the words a person typed in the turn's opening prompt match any pattern.

        A string pattern is a case-insensitive regex; a
        :class:`~captain_hook.Clause` runs the dependency-clause scan.
        Injected blocks never match: see :func:`typed_words`.

        Example:
            >>> evt.ctx.turn.matches(Clause(noun=Phrase("work"), verb=Phrase("stop", "halt")))
        """
        from captain_hook.signals.nlp import scan_text

        return scan_text(typed_words(self.user_text), patterns)
