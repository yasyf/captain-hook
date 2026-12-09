from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from cc_transcript.tools import BashCall

from captain_hook import Allow, Event, Input, LambdaCondition, Tool, on
from captain_hook.builtin_packs.general.hooks._sessions import (
    INLINE_SESSION,
    SpawnRecord,
    Spawns,
    Unreadable,
    backgrounds,
    call_names,
    read_ownership,
    spawned_rows,
    utc_now,
)

if TYPE_CHECKING:
    from captain_hook import BaseHookEvent, HookResult

spawn_recorder = partial(on, only_if=[Tool("Bash"), LambdaCondition(backgrounds)])


def pending_key(evt: BaseHookEvent) -> str:
    command = evt.input.command if isinstance(evt.input, BashCall) else ""
    return evt.tool_use_id or f"{evt.agent_id or 'main'}:{command}"


@spawn_recorder(
    Event.PreToolUse,
    tests={
        Input(command="nohup sleep 300 >/dev/null 2>&1 &", session_id=INLINE_SESSION): Allow(),
        Input(command="sleep 1 && echo done", session_id=INLINE_SESSION): Allow(),
    },
)
def note_background_launch(evt: BaseHookEvent) -> HookResult | None:
    with Spawns.mutate(evt) as spawns:
        spawns.pending[pending_key(evt)] = utc_now()
    return None


@spawn_recorder(
    Event.PostToolUse | Event.PostToolUseFailure,
    tests={
        Input(command="nohup sleep 300 >/dev/null 2>&1 &", session_id=INLINE_SESSION): Allow(),
        Input(command="sleep 300 &", session_id=INLINE_SESSION, error="Exit code 1"): Allow(),
    },
)
def record_background_spawns(evt: BaseHookEvent) -> HookResult | None:
    key = pending_key(evt)
    if (since := Spawns.load(evt).pending.get(key)) is None:
        return None
    ownership = read_ownership()
    names = call_names(evt)
    with Spawns.mutate(evt) as spawns:
        pending_count = len(spawns.pending)
        spawns.pending.pop(key, None)
        if isinstance(ownership, Unreadable):
            return None
        rows = ownership.table.rows
        kept = {
            record_key: record
            for record_key, record in spawns.records.items()
            if (row := rows.get(record.pid)) is not None and record.matches(row)
        }
        known_pgids = frozenset(record.pgid for record in kept.values())
        spawns.records = kept | {
            (record := SpawnRecord.of(row, evt.agent_id or "main")).key: record
            for row in spawned_rows(
                ownership,
                since,
                names,
                evt.session_id,
                known_pgids=known_pgids,
                max_orphans=max(1, pending_count),
            )
        }
    return None
