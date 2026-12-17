from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import orjson
from cc_transcript.parser import parse_events_from_bytes

from captain_hook.harness.pi import extract_pi_content_text, normalize_pi_tool
from captain_hook.util.caching import StampedCache

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cc_transcript.models import TranscriptEvent
    from cc_transcript.query import Session

PI_SKILL_BLOCK_RE = re.compile(
    r'\A<skill name="([^"]+)" location="([^"]+)">\n([\s\S]*?)\n</skill>(?:\n\n([\s\S]+))?\Z'
)
PI_SYSTEM_SKILL_RE = re.compile(
    r"<skill>\s*<name>([^<]+)</name>.*?<location>([^<]+)</location>\s*</skill>",
    re.DOTALL,
)
PI_SESSIONS: StampedCache[Path, tuple[int, int], Session] = StampedCache(32)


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
        entry_id = str(entry.get("id") or f"pi-{index}")
        parent_id = entry.get("parentId") if isinstance(entry.get("parentId"), str) else None
        ts = iso_timestamp(entry.get("timestamp"), header_ts)
        entry_type = entry.get("type")

        if entry_type == "compaction":
            out.append(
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
            )
            if isinstance(summary := entry.get("summary"), str) and summary:
                out.append(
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
            continue

        if entry_type == "custom_message":
            text = extract_pi_content_text(entry.get("content"))
            out.append(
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
            )
            continue

        if entry_type != "message" or not isinstance(msg := entry.get("message"), dict):
            continue

        role = msg.get("role")
        msg_ts = iso_timestamp(entry.get("timestamp") or msg.get("timestamp"), header_ts)

        if role == "system":
            skill_locations.update(parse_system_skills(msg.get("sections")))
            continue

        if role == "user":
            blocks = normalize_user_blocks(msg.get("content"))
            text = extract_pi_content_text(msg.get("content"))
            if match := PI_SKILL_BLOCK_RE.match(text):
                skill_name = match.group(1)
                trailing = (match.group(4) or "").strip()
                user_prompt = f"/skill:{skill_name} {trailing}".strip()
                skill_call_id = f"pi-skill-{entry_id}"
                out.append(
                    {
                        "type": "user",
                        "uuid": entry_id,
                        "parentUuid": parent_id,
                        "sessionId": session_id,
                        "timestamp": msg_ts,
                        "cwd": cwd,
                        "message": {"role": "user", "content": [{"type": "text", "text": user_prompt}]},
                    }
                )
                out.append(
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
                    }
                )
                out.append(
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
                    }
                )
                continue
            out.append(
                {
                    "type": "user",
                    "uuid": entry_id,
                    "parentUuid": parent_id,
                    "sessionId": session_id,
                    "timestamp": msg_ts,
                    "cwd": cwd,
                    "message": {"role": "user", "content": blocks},
                }
            )
            continue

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
            out.append(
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
            )
            continue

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
            out.append(
                {
                    "type": "user",
                    "uuid": entry_id,
                    "parentUuid": parent_id,
                    "sessionId": session_id,
                    "timestamp": msg_ts,
                    "cwd": cwd,
                    "message": {"role": "user", "content": result_blocks},
                }
            )
            continue

        if role == "bashExecution" and isinstance(command := msg.get("command"), str):
            bash_id = f"pi-bash-{entry_id}"
            out.append(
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
                }
            )
            out.append(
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
                }
            )
    return out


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
    if not claude_lines:
        return []
    return parse_events_from_bytes(b"\n".join(orjson.dumps(item) for item in claude_lines))


def load_pi_transcript(path: Path, *, tail: int | None = None) -> Session:
    """Load a pi v3 session JSONL file into a ``cc_transcript.query.Session``."""
    from captain_hook.snapshots.client import EvidenceIncomplete
    from captain_hook.transcripts import lift_session

    try:
        stat = path.stat()
    except FileNotFoundError as exc:
        raise EvidenceIncomplete("missing", f"pi transcript does not exist: {path}") from exc

    def read() -> Session:
        events = parse_pi_transcript_bytes(path.read_bytes(), session_id=path.stem)
        return lift_session(events, path=path)

    session = PI_SESSIONS.get(path, (stat.st_size, stat.st_mtime_ns), math.inf, read)
    if tail is None or len(session.events) <= tail:
        return session
    return lift_session(session.events[-tail:], path=path)
