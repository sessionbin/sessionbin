import json
import logging
from datetime import datetime, timezone

from sessionbin.adapters.common import dump_record, pick, strip_ansi
from sessionbin.schema.types import Block, Session, Turn

ADAPTER_VERSION = 3

logger = logging.getLogger(__name__)

# `synthetic`, `system` and `skill` are text OpenCode injects for the model.
V2_SKIPPED_MESSAGE_TYPES = frozenset(
    {
        "agent-switched",
        "model-switched",
        "location-switched",
        "synthetic",
        "system",
        "skill",
        "compaction",
        "idle",
    }
)


def parse(raw: bytes) -> Session:
    return parse_doc(json.loads(raw))


def parse_doc(doc: dict) -> Session:
    session = Session(harness="opencode")

    turns: list[Turn] = []
    shown: list[dict] = []
    messages = doc.get("messages", [])

    # Version 1 wraps every message in `info` and `parts`; version 2 puts `type` on top.
    if any("type" in msg for msg in messages):
        session.turns, shown = parse_v2_messages(messages)
        session.raw = dump_doc(doc, shown)
        return session

    user_msg_ids: dict[str, int] = {}

    for msg in messages:
        msg_info = msg.get("info")
        if not isinstance(msg_info, dict):
            continue
        role = msg_info.get("role")
        if not role:
            continue
        parts = msg.get("parts", [])

        if role == "assistant" and "error" in msg_info and not parts:
            continue

        parent_id = msg_info.get("parentID")
        time_info = msg_info.get("time", {})
        timestamp = parse_millis(time_info.get("created"))
        completed = parse_millis(time_info.get("completed"))

        # What this loop reads, leaving out the likes of `system` and `path`.
        kept = pick(msg_info, "id", "role", "parentID", "modelID", "time")

        if role == "user":
            shown.append({"info": kept, "parts": parts})
            blocks = parse_parts(parts)
            turn = Turn(
                index=len(turns),
                role="user",
                timestamp=timestamp,
                blocks=blocks,
            )
            turns.append(turn)
            msg_id = msg_info.get("id")
            if msg_id:
                user_msg_ids[msg_id] = len(turns) - 1

        elif role == "assistant":
            blocks = parse_parts(parts)
            if not blocks:
                continue
            shown.append({"info": kept, "parts": parts})

            if parent_id and parent_id in user_msg_ids:
                user_turn_idx = user_msg_ids[parent_id]
                existing_idx = None
                for i in range(user_turn_idx + 1, len(turns)):
                    if turns[i].role == "assistant":
                        existing_idx = i
                        break
                    if turns[i].role == "user":
                        break

                if existing_idx is not None:
                    turns[existing_idx].blocks.extend(blocks)
                    if completed:
                        turns[existing_idx].ended_at = completed
                    continue

            turn = Turn(
                index=len(turns),
                role="assistant",
                timestamp=timestamp,
                blocks=blocks,
                ended_at=completed,
                model=msg_info.get("modelID"),
            )
            turns.append(turn)

    session.turns = turns
    session.raw = dump_doc(doc, shown)
    return session


def dump_doc(doc: dict, messages: list[dict]) -> bytes:
    return dump_record({"info": pick(doc.get("info", {}), "id", "version"), "messages": messages})


def parse_v2_messages(messages: list[dict]) -> tuple[list[Turn], list[dict]]:
    """Return the turns, and the messages they came from."""
    turns: list[Turn] = []
    shown: list[dict] = []
    for msg in messages:
        msg_type = msg.get("type")
        time_info = msg.get("time", {})
        timestamp = parse_millis(time_info.get("created"))

        if msg_type == "user":
            shown.append(msg)
            text = msg.get("text")
            blocks = [Block(kind="text", text=text)] if text else []
            turns.append(Turn(index=len(turns), role="user", timestamp=timestamp, blocks=blocks))

        elif msg_type == "shell":
            shown.append(msg)
            blocks = [Block(kind="text", text=format_shell(msg))]
            turns.append(Turn(index=len(turns), role="user", timestamp=timestamp, blocks=blocks))

        elif msg_type == "assistant":
            blocks = parse_v2_content(msg.get("content", []))
            if not blocks:
                continue
            shown.append(msg)
            model = msg.get("model", {}).get("id")
            completed = parse_millis(time_info.get("completed"))
            last = turns[-1] if turns else None
            # One message per model step, so consecutive ones are a single turn.
            if last and last.role == "assistant" and last.model == model:
                last.blocks.extend(blocks)
                last.ended_at = completed or last.ended_at
                continue
            turns.append(
                Turn(
                    index=len(turns),
                    role="assistant",
                    timestamp=timestamp,
                    blocks=blocks,
                    ended_at=completed,
                    model=model,
                )
            )

        elif msg_type not in V2_SKIPPED_MESSAGE_TYPES:
            logger.warning("skipping unknown message type %r", msg_type)
    return turns, shown


def parse_v2_content(content: list[dict]) -> list[Block]:
    blocks: list[Block] = []
    for part in content:
        part_type = part.get("type")
        if part_type in ("text", "reasoning"):
            text = part.get("text")
            if text:
                blocks.append(Block(kind="text" if part_type == "text" else "thinking", text=text))
        elif part_type == "tool":
            state = part.get("state", {})
            # A string while the model is still writing the call.
            tool_input = state.get("input")
            blocks.append(
                Block(
                    kind="tool_use",
                    tool_name=part.get("name"),
                    tool_input=tool_input if isinstance(tool_input, dict) else None,
                    tool_input_text=tool_input if isinstance(tool_input, str) else None,
                    tool_use_id=part.get("id"),
                )
            )
            status = state.get("status")
            if status in ("completed", "error"):
                output = "\n".join(c["text"] for c in state.get("content", []) if c.get("text"))
                blocks.append(
                    Block(
                        kind="tool_result",
                        tool_name=part.get("name"),
                        tool_use_id=part.get("id"),
                        tool_output=output or state.get("error", {}).get("message", ""),
                        is_error=status == "error",
                    )
                )
        else:
            logger.warning("skipping unknown content type %r", part_type)
    return blocks


def format_shell(msg: dict) -> str:
    """Render a `!command` run from the TUI, the way the Pi adapter does."""
    text = f"Ran `{msg.get('command', '')}`\n"
    output = strip_ansi((msg.get("output") or {}).get("output") or "").rstrip("\n")
    text += f"```\n{output}\n```" if output else "(no output)"
    if msg.get("exit"):
        text += f"\n\nCommand exited with code {msg['exit']}"
    return text


def parse_millis(ms: int | float | None) -> datetime | None:
    if not isinstance(ms, int | float):
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    except ValueError:
        return None


def parse_parts(parts: list[dict]) -> list[Block]:
    blocks: list[Block] = []
    for part in parts:
        part_type = part.get("type")

        if part_type == "text":
            text = part.get("text", "")
            if text:
                blocks.append(Block(kind="text", text=text))

        elif part_type == "reasoning":
            text = part.get("text", "")
            if text:
                blocks.append(Block(kind="thinking", text=text))

        elif part_type == "tool":
            tool_name = part.get("tool")
            call_id = part.get("callID")
            state = part.get("state", {})
            tool_input = state.get("input")

            blocks.append(
                Block(
                    kind="tool_use",
                    tool_name=tool_name,
                    tool_input=tool_input,
                    tool_use_id=call_id,
                )
            )

            status = state.get("status")
            if status in ("completed", "error"):
                output = state.get("output") or state.get("error", "")
                blocks.append(
                    Block(
                        kind="tool_result",
                        tool_name=tool_name,
                        tool_use_id=call_id,
                        tool_output=output,
                        is_error=status == "error",
                    )
                )

        elif part_type in ("step-start", "step-finish", "patch", "snapshot"):
            continue

        else:
            logger.warning("skipping unknown part type %r", part_type)

    return blocks
