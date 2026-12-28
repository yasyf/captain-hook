"""``Decide``: the one judge every ticket declaration shares, reading the user's words over an action."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache
from importlib.metadata import version
from time import perf_counter
from typing import TYPE_CHECKING, Literal

from loguru import logger
from pydantic import BaseModel, Field
from spawnllm import Label, LabelAnswer

from captain_hook.conditions import UserSaid
from captain_hook.prompt import Prompt
from captain_hook.tickets import store
from captain_hook.tickets.conditions import CustomTicketCondition, UserAnswered, found
from captain_hook.util import reqenv

if TYPE_CHECKING:
    from loguru import Logger
    from spawnllm import Decision

    from captain_hook.contexts import PromptContext
    from captain_hook.tickets.context import Context
    from captain_hook.tickets.records import Evidence, Proposal
    from captain_hook.types import TCondition

UNPERMITTED = "none"
SURE = 0.8
JEV_UNSETTLED = "Jev found no single user approval that permits exactly this action."
DETAIL_SHOWN = 600
QUOTED_RUN = 20


class Verdict(BaseModel):
    """The judge's answer: whether the action goes ahead, why, and the evidence it rests on."""

    reason: str
    allow: bool
    relied_on: list[str] = Field(default_factory=list[str])
    refusal: str = ""

    @property
    def explained(self) -> str:
        return self.refusal or self.reason


class Undecided(Exception):
    """The judge had nothing to judge, so its rule finds nothing."""

    def __init__(self, cause: str) -> None:
        super().__init__(f"the judge gave no verdict ({cause})")
        self.cause = cause


class FailedOpen(Exception):
    """The judge was not sure, so the action goes ahead once, unchecked, on :meth:`Tickets.unchecked`."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


def render_evidence(items: Sequence[Evidence]) -> str | None:
    blocks: list[str] = []
    for item in items:
        said = f" said {store.stamp(item.said_at)}" if item.said_at else ""
        detail = f"\n{item.detail[:DETAIL_SHOWN]}" if item.detail else ""
        blocks.append(f"[{item.id}] {item.source}{said}{detail}\nquote: {item.quote}")
    return "\n\n".join(blocks) or None


def render_action(action: Proposal) -> str:
    payload = json.dumps(dict(action.payload), indent=1, default=str, ensure_ascii=False)
    return f"{action.summary}\nplace: {dict(action.place)}\npayload: {payload}"


def permits_question(items: Sequence[Evidence]) -> Label:
    return Label(
        "Which one <evidence> item, in the user's own words and under <rules>, permits exactly the action in "
        "<action>? Pick none when no single item does, when the action goes beyond the item's words, or when unsure.",
        {UNPERMITTED: "No single evidence item permits this action.", **dict.fromkeys(item.id for item in items)},
    )


def quick_verdict(decision: Decision) -> Verdict | None:
    """Jev's verdict when it is sure either way, else ``None``.

    Sure means at least :data:`SURE` of its probability on one side: on ``none`` it refuses, and spread over the
    items, as it is between two answers that each permit the action, it allows citing the likeliest.
    """
    match decision.answers["permits"]:
        case LabelAnswer(probabilities=probabilities) if probabilities.get(UNPERMITTED, 0.0) >= SURE:
            return Verdict(reason=f"{decision.model} is sure no single item permits exactly this action", allow=False)
        case LabelAnswer(probabilities=probabilities) if 1 - probabilities.get(UNPERMITTED, 0.0) >= SURE:
            pick = max((ident for ident in probabilities if ident != UNPERMITTED), key=probabilities.__getitem__)
            return Verdict(
                reason=f"{decision.model} read {pick} as permitting exactly this action", allow=True, relied_on=[pick]
            )
        case _:
            return None


def unsure(ctx: Context, items: Sequence[Evidence], why: str) -> FailedOpen:
    cause = f"{why} whether the {len(items)} item(s) it read permit this action"
    decision_log().bind(kind=ctx.kind, reason=cause).warning("the judge failed open")
    return FailedOpen(cause)


def tail(ident: str) -> str:
    return ident.rpartition(":")[2]


def quotes(ident: str, item: Evidence) -> bool:
    """Whether the citation *ident* carries the item's words, or is a long run of them, instead of its id."""
    return bool(item.quote) and (item.quote in ident or (len(ident) >= QUOTED_RUN and ident in item.quote))


def cited(items: Sequence[Evidence], ids: Sequence[str]) -> list[Evidence]:
    """The items *ids* name: an id copied whole or inside a longer line, one whose tail after the last colon
    survived a mangled prefix, or one whose words the citation quotes."""
    named = {ident.strip().strip("[]") for ident in ids}
    tails = {tail(ident) for ident in named}
    return [
        item
        for item in items
        if any(item.id in ident or quotes(ident, item) for ident in named)
        or item.id.partition(":")[2] in named
        or tail(item.id) in tails
    ]


@cache
def decision_build() -> str:
    return version("capt-hook")


def decision_log() -> Logger:
    from captain_hook.snapshots.client import CURRENT_CLIENT

    client = CURRENT_CLIENT.get()
    return logger.bind(
        capt_build=decision_build(),
        worker_pid=os.getpid(),
        request_prefix=client.request_prefix if client is not None else None,
    )


@contextmanager
def decision_stage(kind: str, stage: str) -> Iterator[None]:
    started = perf_counter()
    try:
        yield
    finally:
        elapsed_ms = round((perf_counter() - started) * 1000, 3)
        decision_log().bind(kind=kind, stage=stage, elapsed_ms=elapsed_ms).info("ticket decision stage")


@dataclass(frozen=True, slots=True)
class Decide(CustomTicketCondition):
    """TypeSafe Jev's reading of the user's words: the evidence the action goes ahead on, if any.

    Jev alone judges, picking the one evidence item that permits exactly this action under ``rules``. Sure an item
    permits it, the action goes ahead citing that item; sure none does, the rule finds nothing. Otherwise the judge
    raises :class:`FailedOpen`: when Jev is unsure, declines to answer, fails, times out, or the evidence is too long
    to send it. The declaration then lets this one action go ahead unchecked, unless a later rule holds. With no
    evidence the rule finds nothing.

    Attributes:
        rules: The hook's rules for this kind of action, in prose.
        over: The conditions whose evidence the judge reads; the user's words and answers by default.
        contexts: Extra prompt contexts the hook renders, such as the destination.
        deadline: Seconds the judge may take before it fails.
        transcript: Recent-session window the judge reads, as ``transcript_evidence`` takes it.
        root_transcript: The spawning session's window, for a lane.
        tool_results: Whether the transcript windows carry tool output.
    """

    rules: str
    over: tuple[TCondition, ...] = (UserSaid(), UserAnswered(approved=False))
    contexts: Sequence[PromptContext] = ()
    deadline: float = 20
    transcript: bool | int | Literal["recent", "full"] = False
    root_transcript: bool | int | Literal["recent", "full"] = False
    tool_results: bool = False

    def items(self, ctx: Context) -> list[Evidence]:
        return [item for condition in self.over if (part := found(condition, ctx)) for item in part]

    def evidence(self, ctx: Context) -> list[Evidence] | None:
        if ctx.evt is None:
            raise Undecided("the context carries no event to judge")
        with decision_stage(ctx.kind, "evidence"):
            items = self.items(ctx)
        if not items:
            return None
        verdict = self.verdict(ctx, items)
        if not verdict.allow:
            logger.bind(kind=ctx.kind, reason=verdict.reason).info("the judge refused")
            ctx.refusals.append(verdict.reason)
            return None
        return cited(items, verdict.relied_on) or None

    def verdict(self, ctx: Context, items: Sequence[Evidence]) -> Verdict:
        from captain_hook.snapshots.client import EvidenceIncomplete

        assert ctx.evt is not None
        left = reqenv.seconds_left()
        try:
            with reqenv.deadline_in(self.deadline if left is None else min(self.deadline, left)):
                decision = self.quick(ctx, items)
        except EvidenceIncomplete:
            raise
        except Exception as exc:
            detail = str(exc).partition("\n")[0]
            raise unsure(
                ctx,
                items,
                f"Jev gave no verdict ({type(exc).__name__}{f': {detail}' if detail else ''}), so it never said",
            ) from exc
        if decision is None:
            raise unsure(ctx, items, "the evidence is too long to send Jev, so it never said")
        if (verdict := quick_verdict(decision)) is not None:
            return verdict
        raise unsure(ctx, items, f"{decision.model} was not sure")

    def quick(self, ctx: Context, items: Sequence[Evidence]) -> Decision | None:
        """Jev's decision over *items*, or ``None`` when the prompt is too long to send it."""
        from spawnllm import JEV, DecideError, DecideKeyMissing

        from captain_hook.context import VERDICT_TIMEOUT_SECONDS, record_decide_failure
        from captain_hook.contexts import apply_contexts, with_defaults
        from captain_hook.primitives.llm import VERDICT_STATE_CHARS, verdict_state

        assert ctx.evt is not None
        prompt = (
            Prompt()
            .context("rules", self.rules)
            .context("evidence", render_evidence(items))
            .context("action", render_action(ctx.action))
        )
        with decision_stage(ctx.kind, "contexts"):
            built = apply_contexts(prompt, ctx.evt, with_defaults(self.contexts))
        if built is None or len(str(Prompt(contexts=built.contexts))) >= VERDICT_STATE_CHARS:
            return None
        with decision_stage(ctx.kind, "transcript"):
            state = verdict_state(
                ctx.evt.ctx.transcript_evidence(
                    transcript=self.transcript, tool_results=self.tool_results, root_transcript=self.root_transcript
                ),
                built,
            )
        try:
            with decision_stage(ctx.kind, "jev"):
                decision = ctx.evt.ctx.decide(
                    state, {"permits": permits_question(items)}, provider=JEV, timeout=VERDICT_TIMEOUT_SECONDS
                )
        except (DecideError, DecideKeyMissing) as exc:
            record_decide_failure("jev", exc, str(ctx.evt.cwd) if ctx.evt.cwd else None)
            raise
        return decision
