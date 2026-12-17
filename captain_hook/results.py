from __future__ import annotations

from concurrent.futures import Future, wait
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from loguru import logger

from captain_hook.envelopes import (
    ADVISORY_SEPARATOR as ADVISORY_SEPARATOR,
)
from captain_hook.envelopes import (
    Envelope as Envelope,
)
from captain_hook.envelopes import (
    envelope_text as envelope_text,
)
from captain_hook.envelopes import (
    join_block_messages,
)
from captain_hook.harness.claude_code import format_permission_decision as format_permission_decision
from captain_hook.harness.registry import NormalizedEvent, current_adapter, current_dispatch
from captain_hook.types import Action, Event, HookResult, HookSpec, RegisteredHook
from captain_hook.util import reqenv

if TYPE_CHECKING:
    from collections.abc import Sequence

    from captain_hook.events import BaseHookEvent


def run_declarative(spec: HookSpec, evt: BaseHookEvent) -> HookResult | None:
    if not spec.message:
        return None
    return HookResult(action=Action.block if spec.block else Action.warn, message=spec.message, confirm=spec.confirm)


def closed_verdict(entry: RegisteredHook, status: str, reason: str) -> HookResult | None:
    """The block a fail-closed hook (``on_incomplete``) renders in place of the verdict it could not reach."""
    if entry.spec.on_incomplete is None:
        return None
    return HookResult(
        action=Action.block,
        message=f"{entry.name} could not judge this call ({status}: {reason}), and it fails closed. "
        f"{entry.spec.on_incomplete}",
    )


def collect_budget(margin: float) -> float | None:
    """Seconds left to wait on a running hook: the caller's deadline less *margin*, unbounded for the cold CLI."""
    return None if (left := reqenv.seconds_left()) is None else max(0.0, left - margin)


def settled(future: Future[HookResult | None], margin: float) -> bool:
    """Wait for *future* within what is left of the caller's deadline; ``False`` once that budget is spent.

    Recomputed per hook against the live clock, so the whole fold still ends by the caller's
    deadline however the waits stack up.
    """
    if future.done():
        return True
    done, _ = wait([future], timeout=collect_budget(margin))
    return bool(done)


def format_output(event: Event, result: HookResult, *, context: NormalizedEvent | None = None) -> Envelope | None:
    """Render a ``HookResult`` as the stdout the active harness expects for *event*.

    Delegates to the active harness adapter (``claude``, ``codex``, ``cursor``, or
    ``cursor_cloud``). Claude Code remains the default when no provider override or
    Cursor environment markers are present.
    """
    resolved_context = current_dispatch() if context is None else context
    return current_adapter().format_output(event, result, context=resolved_context)


@dataclass(frozen=True, slots=True)
class CombinedVerdict:
    """Harness-neutral result of folding one event's hook futures in registration order."""

    result: HookResult | None
    notices: tuple[str, ...] = ()


def fold_results(
    entries: Sequence[RegisteredHook],
    futures: Sequence[Future[HookResult | None]],
    margin: float,
) -> CombinedVerdict:
    """Fold running hook futures into one neutral verdict in registration order, deny-wins."""
    approval: HookResult | None = None
    rewrite: HookResult | None = None
    blocked = False
    hard_blocked = False
    blocks: list[str] = []
    warns: list[str] = []
    deny_advisories: list[str] = []
    notices: list[str] = []
    for index, entry in enumerate(entries):
        if blocked and entry.handler is not None and not entry.spec.advisory_on_deny:
            continue
        if (future := futures[index]).cancelled():
            if (result := closed_verdict(entry, "deadline", "the fan-out budget ran out before it started")) is None:
                continue
        elif not settled(future, margin):
            logger.bind(hook=entry.name).warning("caller deadline reached; abandoning this hook's verdict")
            reqenv.abandoned().append(entry.name)
            if (
                result := closed_verdict(entry, "deadline", "the caller's deadline arrived before its verdict")
            ) is None:
                continue
        else:
            result = future.result()
        if result is not None and result.system_message:
            notices.append(result.system_message)
        match result:
            case HookResult(action=Action.block, message=msg, confirm=confirm):
                blocked = True
                if not confirm:
                    hard_blocked = True
                if msg:
                    blocks.append(msg)
            case HookResult(action=Action.rewrite) as r if rewrite is None:
                rewrite = r
            case HookResult(action=Action.allow) as r if approval is None:
                approval = r
            case HookResult(action=Action.warn, message=msg) if msg:
                warns.append(msg)
                if entry.spec.advisory_on_deny:
                    deny_advisories.append(msg)
            case _:
                pass

    verdict: HookResult | None = None
    if blocked:
        verdict = HookResult(
            action=Action.block,
            message=join_block_messages(blocks, deny_advisories),
            confirm=not hard_blocked,
        )
    elif (winner := rewrite or approval) is not None:
        if rewrite and approval:
            winner = replace(rewrite, approve=True)
        if warns:
            winner = (
                replace(winner, note="\n\n".join(([winner.note] if winner.note else []) + warns))
                if winner.action is Action.rewrite
                else replace(winner, message="\n\n".join(warns))
            )
        verdict = winner
    elif warns:
        verdict = HookResult(action=Action.warn, message="\n\n".join(warns))
    return CombinedVerdict(result=verdict, notices=tuple(notices))


def format_verdict(event: Event, verdict: CombinedVerdict) -> Envelope | None:
    """Render a neutral :class:`CombinedVerdict` into the active harness adapter's envelope."""
    envelope = format_output(event, verdict.result) if verdict.result is not None else None
    adapter = current_adapter()
    envelope = adapter.finalize_envelope(event, envelope, context=current_dispatch())
    return adapter.attach_notices(event, envelope, verdict.notices)


def combine(
    event: Event,
    entries: Sequence[RegisteredHook],
    futures: Sequence[Future[HookResult | None]],
    margin: float,
) -> Envelope | None:
    """Fold the running hooks' results into one envelope in registration order, deny-wins.

    The fold drives the waiting: it reaches a hook, decides whether the verdicts so far leave it
    anything to say, and only then waits for it — so a hook a block already suppressed is never
    waited on, and its exception is never raised, exactly as a sequential dispatch never called it.
    A hook whose future is still unsettled when the caller's deadline arrives is abandoned: its
    verdict misses this reply, and its name joins :func:`captain_hook.util.reqenv.abandoned`. A
    fail-closed hook (``on_incomplete``) that never started or never settled blocks instead.

    Follows Claude Code's own ``deny > ask > allow`` precedence: a ``block`` from any matching hook
    beats an ``allow``/``rewrite``, so one hook's approval can never short-circuit another hook's
    block. ``warn`` messages registered with ``advisory_on_deny=True`` ride along on the deny — when
    any block fired the result is one block whose message joins the block messages, an advisory
    separator, then the opted-in warn messages (registration order, ``"\n\n"``-separated). Once a
    block has fired, a later *handler-backed* hook's result is dropped unless it opted into the deny
    advisory, so a block earlier in registration order renders the same envelope however the hooks
    interleaved. Message-only declarative hooks always count, but only opted-in warnings join the
    deny. Absent a block, a ``rewrite`` beats a plain ``allow``, so a broad approval must not drop
    another hook's rewrite, and the rewrite carries that approval (``approve=True``); a rewrite no hook
    approved grants nothing, leaving the call to Claude Code's permission flow. Among rewrites the
    first wins, else the first allow, else the accumulated warns surface alone. Warns are never lost
    to a winner either: they ride along on the winning allow/rewrite as its advisory context
    (``additionalContext``), joined after the rewrite's own note.
    """
    return format_verdict(event, fold_results(entries, futures, margin))
