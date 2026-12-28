from __future__ import annotations

import json
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import orjson
from cc_transcript.parser import parse_events_from_bytes
from cc_transcript.query import Session
from cc_transcript.tools import expand_tool_names, matches_names

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from cc_transcript.activity import ToolUse
    from cc_transcript.models import TranscriptEvent
    from cc_transcript.notifications import Notifications

PI_TOOL_ALIASES: dict[str, str] = {
    "bash": "Bash",
    "powershell": "Bash",
    "read": "Read",
    "write": "Write",
    "edit": "Edit",
    "grep": "Grep",
    "find": "Glob",
    "ls": "LS",
}
BACKGROUND_TOOLS: frozenset[str] = expand_tool_names("Agent|Task|Bash") | frozenset({"exec_command"})
TASK_TOOLS: frozenset[str] = frozenset({"Agent", "Task"})
PI_SKILL_BLOCK_RE = re.compile(
    r'\A<skill name="([^"]+)" location="([^"]+)">\n([\s\S]*?)\n</skill>(?:\n\n([\s\S]+))?\Z'
)
PI_SYSTEM_SKILL_RE = re.compile(
    r"<skill>\s*<name>([^<]+)</name>.*?<location>([^<]+)</location>\s*</skill>",
    re.DOTALL,
)
PI_INDEX_MAX_ENTRIES = 32
PI_INDEX_LOCK = threading.Lock()
PI_INDEXES: OrderedDict[Path, PiTranscriptIndex] = OrderedDict()


def parse_json_payload(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped or stripped[0] not in "{[":
        return value
    try:
        parsed = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return value
    return parsed if isinstance(parsed, dict | list) else value


def extract_pi_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        )
    return ""


def normalize_pi_edit_span(span: Any) -> dict[str, Any]:
    if not isinstance(span, dict):
        return {}
    out = dict(span)
    if "oldText" in out and "old_string" not in out:
        out["old_string"] = out.pop("oldText")
    if "newText" in out and "new_string" not in out:
        out["new_string"] = out.pop("newText")
    return out


def normalize_pi_mcp_tool(raw_name: str) -> str:
    if not raw_name.startswith("mcp__"):
        return raw_name
    parts = raw_name.split("__", 2)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        return raw_name
    server, tool = parts[1], parts[2]
    if "-" not in server and "_" in server and not server.startswith("plugin_"):
        return f"mcp__{server.replace('_', '-')}__{tool}"
    return raw_name


def normalize_pi_tool(raw_name: str, raw_input: Any) -> tuple[str, dict[str, Any]]:
    canonical = PI_TOOL_ALIASES.get(raw_name) or normalize_pi_mcp_tool(raw_name)
    parsed = parse_json_payload(raw_input) if isinstance(raw_input, str) else raw_input
    if not isinstance(parsed, dict):
        return canonical, {}
    inp: dict[str, Any] = dict(parsed)
    if canonical in ("Read", "Write"):
        if "path" in inp and "file_path" not in inp:
            inp["file_path"] = inp.pop("path")
        return canonical, inp
    if canonical == "Edit":
        if "path" in inp and "file_path" not in inp:
            inp["file_path"] = inp.pop("path")
        raw_edits = inp.get("edits")
        if isinstance(raw_edits, list) and len(raw_edits) == 1 and isinstance(raw_edits[0], dict):
            span = normalize_pi_edit_span(raw_edits[0])
            inp.pop("edits")
            inp.update(span)
            return "Edit", inp
        if isinstance(raw_edits, list):
            inp["edits"] = [normalize_pi_edit_span(item) for item in raw_edits]
            return "MultiEdit", inp
        if "oldText" in inp and "old_string" not in inp:
            inp["old_string"] = inp.pop("oldText")
        if "newText" in inp and "new_string" not in inp:
            inp["new_string"] = inp.pop("newText")
        return "Edit", inp
    if canonical == "Grep":
        if "ignoreCase" in inp and "-i" not in inp:
            inp["-i"] = inp.pop("ignoreCase")
        if "context" in inp and "-C" not in inp:
            inp["-C"] = inp.pop("context")
        if "limit" in inp and "head_limit" not in inp:
            inp["head_limit"] = inp.pop("limit")
        return canonical, inp
    return canonical, inp


def ephemeral_wait(use: ToolUse, waiting_tools: frozenset[str]) -> bool:
    name = use.call.name
    if matches_names(name, waiting_tools):
        return True
    raw = use.call.raw
    if matches_names(name, BACKGROUND_TOOLS) and raw.get("run_in_background") is True:
        return True
    return matches_names(name, TASK_TOOLS) and not isinstance(raw.get("subagent_type"), str)


def pending_async(use: ToolUse, notifications: Notifications) -> bool:
    tool_use_id = use.ref.tool_use_id
    if tool_use_id is None:
        return False
    if use.call.name in TASK_TOOLS:
        return use.result is not None and use.result.is_async and not notifications.completed(tool_use_id)
    return use.call.name == "Workflow" and not notifications.completed(tool_use_id)


class PiSession(Session):
    __slots__ = ()

    def activity_probe(
        self,
        *,
        waiting_tools: Collection[str],
        tool_registry_generation: str,
        human_facing_tools: Collection[str] = (),
    ) -> bool:
        waiting = frozenset(waiting_tools)
        notifications = self.notifications
        return (
            notifications.has_pending
            or any(ephemeral_wait(use, waiting) for use in self.current_turn.tool_calls)
            or any(pending_async(use, notifications) for use in self.tool_calls)
        )


@dataclass(slots=True)
class PiTranscriptIndex:
    path: Path
    dev: int
    ino: int
    header_sid: str
    header_cwd: str = ""
    header_ts: str = ""
    offset: int = 0
    size: int = 0
    mtime_ns: int = 0
    entries: list[dict[str, Any]] = field(default_factory=list)
    by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    has_tree_ids: bool = False
    active_leaf_id: str | None = None
    branch_length: int = 0
    skill_locations: dict[str, str] = field(default_factory=dict)
    synthetic_skill_ids: set[str] = field(default_factory=set)
    branch_events: list[TranscriptEvent] = field(default_factory=list)
    full_session: PiSession | None = None
    tail_sessions: dict[int, PiSession] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)


def is_pi_header(obj: object) -> bool:
    return (
        isinstance(obj, dict)
        and obj.get("type") == "session"
        and isinstance(obj.get("version"), int)
        and isinstance(obj.get("id"), str)
    )


def is_pi_transcript_bytes(raw: bytes) -> bool:
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            obj = orjson.loads(line)
        except orjson.JSONDecodeError:
            return False
        return is_pi_header(obj)
    return False


def is_pi_transcript_path(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            for line in handle:
                if not line.strip():
                    continue
                return is_pi_header(orjson.loads(line))
    except (OSError, orjson.JSONDecodeError):
        return False
    return False


def iso_timestamp(value: Any, fallback: str) -> str:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, int | float) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value) / 1000.0, tz=UTC).isoformat().replace("+00:00", "Z")
    return fallback


def parse_system_skills(sections: object) -> dict[str, str]:
    if not isinstance(sections, dict):
        return {}
    raw_skills = sections.get("skills")
    if not isinstance(raw_skills, str):
        return {}
    return {
        str(Path(location.strip())): name.strip()
        for name, location in PI_SYSTEM_SKILL_RE.findall(raw_skills)
    }


def resolve_skill_name(path_str: str, skill_locations: dict[str, str], cwd: str) -> str | None:
    candidate = Path(path_str)
    if not candidate.is_absolute() and cwd:
        candidate = Path(cwd) / candidate
    key = str(candidate)
    if (known := skill_locations.get(key)) is not None:
        return known
    if (known := skill_locations.get(path_str)) is not None:
        return known
    if candidate.name == "SKILL.md" and candidate.parent.name:
        return candidate.parent.name
    return None


def active_branch(entries: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    tree_entries = [entry for entry in entries if isinstance(entry.get("id"), str)]
    if not tree_entries:
        return list(entries)
    by_id = {entry["id"]: entry for entry in tree_entries}
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    cur: dict[str, Any] | None = tree_entries[-1]
    while cur is not None and (entry_id := cur.get("id")) not in seen:
        seen.add(entry_id)
        chain.append(cur)
        parent_id = cur.get("parentId")
        cur = by_id.get(parent_id) if isinstance(parent_id, str) else None
    chain.reverse()
    return chain


def normalize_user_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    blocks: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        match block.get("type"):
            case "text" if isinstance(text := block.get("text"), str):
                blocks.append({"type": "text", "text": text})
            case "image":
                blocks.append(block)
    return blocks


def translate_pi_entry(
    entry: dict[str, Any],
    index: int,
    *,
    session_id: str,
    cwd: str,
    header_ts: str,
    skill_locations: dict[str, str],
    synthetic_skill_ids: set[str],
) -> list[dict[str, Any]]:
    entry_id = str(entry.get("id") or f"pi-{index}")
    parent_id = entry.get("parentId") if isinstance(entry.get("parentId"), str) else None
    ts = iso_timestamp(entry.get("timestamp"), header_ts)
    entry_type = entry.get("type")

    if entry_type == "compaction":
        lines: list[dict[str, Any]] = [
            {
                "type": "system",
                "subtype": "compact_boundary",
                "uuid": entry_id,
                "parentUuid": parent_id,
                "sessionId": session_id,
                "timestamp": ts,
                "cwd": cwd,
                "content": "Conversation compacted",
                "compactMetadata": {"trigger": "auto", "preTokens": int(entry.get("tokensBefore") or 0)},
            }
        ]
        if isinstance(summary := entry.get("summary"), str) and summary:
            lines.append(
                {
                    "type": "user",
                    "uuid": f"{entry_id}-summary",
                    "parentUuid": entry_id,
                    "sessionId": session_id,
                    "timestamp": ts,
                    "cwd": cwd,
                    "isCompactSummary": True,
                    "message": {"role": "user", "content": [{"type": "text", "text": summary}]},
                }
            )
        return lines

    if entry_type == "custom_message":
        text = extract_pi_content_text(entry.get("content"))
        return [
            {
                "type": "user",
                "uuid": entry_id,
                "parentUuid": parent_id,
                "sessionId": session_id,
                "timestamp": ts,
                "cwd": cwd,
                "isMeta": True,
                "message": {"role": "user", "content": [{"type": "text", "text": text}]},
            }
        ]

    if entry_type != "message" or not isinstance(msg := entry.get("message"), dict):
        return []

    role = msg.get("role")
    msg_ts = iso_timestamp(entry.get("timestamp") or msg.get("timestamp"), header_ts)

    if role == "system":
        skill_locations.update(parse_system_skills(msg.get("sections")))
        return []

    if role == "user":
        blocks = normalize_user_blocks(msg.get("content"))
        text = extract_pi_content_text(msg.get("content"))
        if match := PI_SKILL_BLOCK_RE.match(text):
            skill_name = match.group(1)
            trailing = (match.group(4) or "").strip()
            user_prompt = f"/skill:{skill_name} {trailing}".strip()
            skill_call_id = f"pi-skill-{entry_id}"
            return [
                {
                    "type": "user",
                    "uuid": entry_id,
                    "parentUuid": parent_id,
                    "sessionId": session_id,
                    "timestamp": msg_ts,
                    "cwd": cwd,
                    "message": {"role": "user", "content": [{"type": "text", "text": user_prompt}]},
                },
                {
                    "type": "assistant",
                    "uuid": f"{entry_id}-skill-call",
                    "parentUuid": entry_id,
                    "sessionId": session_id,
                    "timestamp": msg_ts,
                    "cwd": cwd,
                    "message": {
                        "role": "assistant",
                        "model": "",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": skill_call_id,
                                "name": "Skill",
                                "input": {"skill": skill_name, **({"args": trailing} if trailing else {})},
                            }
                        ],
                    },
                },
                {
                    "type": "user",
                    "uuid": f"{entry_id}-skill-result",
                    "parentUuid": f"{entry_id}-skill-call",
                    "sessionId": session_id,
                    "timestamp": msg_ts,
                    "cwd": cwd,
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": skill_call_id, "content": "", "is_error": False}
                        ],
                    },
                },
            ]
        return [
            {
                "type": "user",
                "uuid": entry_id,
                "parentUuid": parent_id,
                "sessionId": session_id,
                "timestamp": msg_ts,
                "cwd": cwd,
                "message": {"role": "user", "content": blocks},
            }
        ]

    if role == "assistant":
        claude_blocks: list[dict[str, Any]] = []
        for block in msg.get("content") or ():
            if not isinstance(block, dict):
                continue
            match block.get("type"):
                case "text" if isinstance(text := block.get("text"), str):
                    claude_blocks.append({"type": "text", "text": text})
                case "thinking":
                    claude_blocks.append({"type": "thinking", "thinking": str(block.get("thinking") or "")})
                case "toolCall" if isinstance(call_id := block.get("id"), str) and isinstance(
                    raw_name := block.get("name"), str
                ):
                    canonical_tool, normalized_inp = normalize_pi_tool(raw_name, block.get("arguments"))
                    claude_blocks.append(
                        {
                            "type": "tool_use",
                            "id": call_id,
                            "name": canonical_tool,
                            "input": normalized_inp,
                        }
                    )
                    if (
                        canonical_tool == "Read"
                        and isinstance(file_path := normalized_inp.get("file_path"), str)
                        and (skill_name := resolve_skill_name(file_path, skill_locations, cwd)) is not None
                    ):
                        skill_id = f"{call_id}__skill"
                        synthetic_skill_ids.add(skill_id)
                        claude_blocks.append(
                            {
                                "type": "tool_use",
                                "id": skill_id,
                                "name": "Skill",
                                "input": {"skill": skill_name},
                            }
                        )
        return [
            {
                "type": "assistant",
                "uuid": entry_id,
                "parentUuid": parent_id,
                "sessionId": session_id,
                "timestamp": msg_ts,
                "cwd": cwd,
                "message": {
                    "role": "assistant",
                    "model": str(msg.get("model") or ""),
                    "content": claude_blocks,
                },
            }
        ]

    if role == "toolResult" and isinstance(call_id := msg.get("toolCallId"), str):
        text = extract_pi_content_text(msg.get("content"))
        is_error = bool(msg.get("isError", False))
        result_blocks: list[dict[str, Any]] = [
            {"type": "tool_result", "tool_use_id": call_id, "content": text, "is_error": is_error}
        ]
        skill_id = f"{call_id}__skill"
        if skill_id in synthetic_skill_ids:
            result_blocks.append(
                {"type": "tool_result", "tool_use_id": skill_id, "content": "", "is_error": is_error}
            )
        line: dict[str, Any] = {
            "type": "user",
            "uuid": entry_id,
            "parentUuid": parent_id,
            "sessionId": session_id,
            "timestamp": msg_ts,
            "cwd": cwd,
            "message": {"role": "user", "content": result_blocks},
        }
        if isinstance(details := msg.get("details"), dict):
            line["toolUseResult"] = details
        return [line]

    if role == "bashExecution" and isinstance(command := msg.get("command"), str):
        bash_id = f"pi-bash-{entry_id}"
        return [
            {
                "type": "assistant",
                "uuid": f"{entry_id}-bash-call",
                "parentUuid": parent_id,
                "sessionId": session_id,
                "timestamp": msg_ts,
                "cwd": cwd,
                "message": {
                    "role": "assistant",
                    "model": "",
                    "content": [{"type": "tool_use", "id": bash_id, "name": "Bash", "input": {"command": command}}],
                },
            },
            {
                "type": "user",
                "uuid": entry_id,
                "parentUuid": f"{entry_id}-bash-call",
                "sessionId": session_id,
                "timestamp": msg_ts,
                "cwd": cwd,
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": bash_id,
                            "content": str(msg.get("output") or ""),
                            "is_error": bool(msg.get("exitCode")),
                        }
                    ],
                },
            },
        ]

    return []


def pi_entries_to_claude_lines(
    raw_entries: Sequence[dict[str, Any]],
    *,
    session_id: str,
    cwd: str,
    header_ts: str,
    walk_tree: bool = True,
) -> list[dict[str, Any]]:
    entries = active_branch(raw_entries) if walk_tree else list(raw_entries)
    skill_locations: dict[str, str] = {}
    synthetic_skill_ids: set[str] = set()
    out: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        out.extend(
            translate_pi_entry(
                entry,
                index,
                session_id=session_id,
                cwd=cwd,
                header_ts=header_ts,
                skill_locations=skill_locations,
                synthetic_skill_ids=synthetic_skill_ids,
            )
        )
    return out


def parse_claude_lines(claude_lines: Sequence[dict[str, Any]]) -> list[TranscriptEvent]:
    if not claude_lines:
        return []
    return parse_events_from_bytes(b"\n".join(orjson.dumps(item) for item in claude_lines))


def parse_pi_transcript_bytes(
    raw: bytes,
    *,
    session_id: str = "unknown",
    cwd: str = "",
    walk_tree: bool = True,
) -> list[TranscriptEvent]:
    """Parse a pi v3 session JSONL buffer into ``cc_transcript`` native events."""
    header_sid = session_id
    header_cwd = cwd
    header_ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    entries: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            obj = orjson.loads(line)
        except orjson.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if is_pi_header(obj):
            header_sid = str(obj["id"])
            header_cwd = str(obj.get("cwd") or "")
            header_ts = iso_timestamp(obj.get("timestamp"), header_ts)
            continue
        entries.append(obj)
    claude_lines = pi_entries_to_claude_lines(
        entries,
        session_id=header_sid,
        cwd=header_cwd,
        header_ts=header_ts,
        walk_tree=walk_tree,
    )
    return parse_claude_lines(claude_lines)


def reset_pi_index(index: PiTranscriptIndex, dev: int, ino: int) -> None:
    index.dev = dev
    index.ino = ino
    index.header_sid = index.path.stem
    index.header_cwd = ""
    index.header_ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    index.offset = 0
    index.size = 0
    index.mtime_ns = 0
    index.entries.clear()
    index.by_id.clear()
    index.has_tree_ids = False
    index.active_leaf_id = None
    index.branch_length = 0
    index.skill_locations.clear()
    index.synthetic_skill_ids.clear()
    index.branch_events.clear()
    index.full_session = None
    index.tail_sessions.clear()


def ingest_pi_chunk(index: PiTranscriptIndex, chunk: bytes) -> int:
    consumed = 0
    needs_rebuild = False
    pending_claude_lines: list[dict[str, Any]] = []

    for raw_line in chunk.splitlines(keepends=True):
        terminated = raw_line.endswith(b"\n")
        if not raw_line.strip():
            if terminated:
                consumed += len(raw_line)
            continue
        try:
            obj = orjson.loads(raw_line)
        except orjson.JSONDecodeError:
            if terminated:
                consumed += len(raw_line)
                continue
            break
        if not terminated and not isinstance(obj, dict):
            break
        consumed += len(raw_line)
        if not isinstance(obj, dict):
            continue
        if is_pi_header(obj):
            index.header_sid = str(obj["id"])
            index.header_cwd = str(obj.get("cwd") or "")
            index.header_ts = iso_timestamp(obj.get("timestamp"), index.header_ts)
            if index.entries:
                needs_rebuild = True
            continue

        index.entries.append(obj)
        entry_id = obj.get("id")
        if isinstance(entry_id, str):
            if not index.has_tree_ids and len(index.entries) > 1:
                index.has_tree_ids = True
                index.by_id[entry_id] = obj
                index.active_leaf_id = entry_id
                needs_rebuild = True
                continue
            index.has_tree_ids = True
            prev_leaf = index.active_leaf_id
            parent_id = obj.get("parentId") if isinstance(obj.get("parentId"), str) else None
            overwrites = entry_id in index.by_id
            index.by_id[entry_id] = obj
            index.active_leaf_id = entry_id
            extends_leaf = (
                not needs_rebuild
                and not overwrites
                and (
                    (prev_leaf is None and (parent_id is None or parent_id not in index.by_id))
                    or (prev_leaf is not None and parent_id == prev_leaf)
                )
            )
            if extends_leaf:
                pending_claude_lines.extend(
                    translate_pi_entry(
                        obj,
                        index.branch_length,
                        session_id=index.header_sid,
                        cwd=index.header_cwd,
                        header_ts=index.header_ts,
                        skill_locations=index.skill_locations,
                        synthetic_skill_ids=index.synthetic_skill_ids,
                    )
                )
                index.branch_length += 1
            else:
                needs_rebuild = True
        elif not index.has_tree_ids:
            if not needs_rebuild:
                pending_claude_lines.extend(
                    translate_pi_entry(
                        obj,
                        index.branch_length,
                        session_id=index.header_sid,
                        cwd=index.header_cwd,
                        header_ts=index.header_ts,
                        skill_locations=index.skill_locations,
                        synthetic_skill_ids=index.synthetic_skill_ids,
                    )
                )
                index.branch_length += 1

    if needs_rebuild:
        branch = active_branch(index.entries)
        index.skill_locations.clear()
        index.synthetic_skill_ids.clear()
        rebuilt_lines: list[dict[str, Any]] = []
        for pos, entry in enumerate(branch):
            rebuilt_lines.extend(
                translate_pi_entry(
                    entry,
                    pos,
                    session_id=index.header_sid,
                    cwd=index.header_cwd,
                    header_ts=index.header_ts,
                    skill_locations=index.skill_locations,
                    synthetic_skill_ids=index.synthetic_skill_ids,
                )
            )
        index.branch_length = len(branch)
        index.branch_events = parse_claude_lines(rebuilt_lines)
        index.full_session = None
        index.tail_sessions.clear()
    elif pending_claude_lines:
        index.branch_events.extend(parse_claude_lines(pending_claude_lines))
        index.full_session = None
        index.tail_sessions.clear()

    return consumed


def sync_pi_index(index: PiTranscriptIndex) -> None:
    from captain_hook.snapshots.client import EvidenceIncomplete

    try:
        stat = index.path.stat()
    except FileNotFoundError as exc:
        raise EvidenceIncomplete("missing", f"pi transcript does not exist: {index.path}") from exc

    same_inode = index.dev == stat.st_dev and index.ino == stat.st_ino
    if same_inode and index.size == stat.st_size and index.mtime_ns == stat.st_mtime_ns and index.offset == stat.st_size:
        return
    if not same_inode or stat.st_size < index.offset or (stat.st_size == index.offset and stat.st_mtime_ns != index.mtime_ns):
        reset_pi_index(index, stat.st_dev, stat.st_ino)

    try:
        with index.path.open("rb") as handle:
            if index.offset:
                handle.seek(index.offset)
            chunk = handle.read()
    except FileNotFoundError as exc:
        raise EvidenceIncomplete("missing", f"pi transcript does not exist: {index.path}") from exc

    consumed = ingest_pi_chunk(index, chunk)
    index.offset += consumed
    index.size = stat.st_size
    index.mtime_ns = stat.st_mtime_ns


def get_pi_index(path: Path) -> PiTranscriptIndex:
    from captain_hook.snapshots.client import EvidenceIncomplete

    with PI_INDEX_LOCK:
        index = PI_INDEXES.get(path)
        if index is not None:
            PI_INDEXES.move_to_end(path)
            return index
        try:
            stat = path.stat()
        except FileNotFoundError as exc:
            raise EvidenceIncomplete("missing", f"pi transcript does not exist: {path}") from exc
        index = PiTranscriptIndex(
            path=path,
            dev=stat.st_dev,
            ino=stat.st_ino,
            header_sid=path.stem,
            header_ts=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        )
        PI_INDEXES[path] = index
        if len(PI_INDEXES) > PI_INDEX_MAX_ENTRIES:
            PI_INDEXES.popitem(last=False)
        return index


def lift_pi_session(events: Sequence[TranscriptEvent], *, path: Path) -> PiSession:
    from captain_hook.transcripts import lift_session

    session = lift_session(events, path=path)
    return PiSession(session.turns, session.path, session.attachments)


def load_pi_transcript(path: Path, *, tail: int | None = None) -> PiSession:
    """Load a pi v3 session JSONL file into a :class:`PiSession`."""
    index = get_pi_index(path)
    with index.lock:
        sync_pi_index(index)
        if tail is None or tail <= 0 or len(index.branch_events) <= tail:
            if index.full_session is None:
                index.full_session = lift_pi_session(index.branch_events, path=path)
            return index.full_session
        cached = index.tail_sessions.get(tail)
        if cached is not None:
            return cached
        session = lift_pi_session(index.branch_events[-tail:], path=path)
        index.tail_sessions[tail] = session
        return session
