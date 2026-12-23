"""What each adapter hands back to be stored: the records the page shows, and nothing else."""

import json
from pathlib import Path

import pytest

from sessionbin.adapters import parse

FIXTURES = sorted((Path(__file__).parent.parent / "fixtures").glob("*/*.json*"))

HIDDEN = "Always answer in French."


def jsonl(*records):
    return "\n".join(json.dumps(r) for r in records).encode()


def claude():
    text = {"role": "user", "content": "hello"}
    return jsonl(
        {"type": "attachment", "attachment": {"type": "instructions", "content": HIDDEN}},
        {"type": "api-request-blob", "message": {"role": "user", "content": HIDDEN}},
        {"type": "not-invented-yet", "text": HIDDEN},
        {"type": "user", "isMeta": True, "message": {"role": "user", "content": HIDDEN}},
        {"type": "user", "message": {"content": f"<local-command-caveat>{HIDDEN}"}},
        {"type": "user", "message": text, "toolUseResult": {"originalFile": HIDDEN}},
    )


def codex():
    def message(role, text):
        content = [{"type": "input_text", "text": text}]
        return {
            "type": "response_item",
            "payload": {"type": "message", "role": role, "content": content},
        }

    return jsonl(
        {"type": "session_meta", "payload": {"id": "x", "base_instructions": {"text": HIDDEN}}},
        {"type": "turn_context", "payload": {"model": "m1", "user_instructions": HIDDEN}},
        message("developer", HIDDEN),
        message("user", f"# AGENTS.md instructions\n{HIDDEN}"),
        message("user", "hello"),
        message("assistant", "hi"),
        {"type": "event_msg", "payload": {"type": "user_message", "message": HIDDEN}},
        {"type": "compacted", "payload": {"message": HIDDEN}},
    )


def pi():
    return jsonl(
        {"type": "session", "id": "x", "version": 3, "cwd": "/home/alice", "prompt": HIDDEN},
        {"type": "message", "message": {"role": "system", "sections": {"preamble": HIDDEN}}},
        {"type": "custom_message", "display": False, "content": HIDDEN},
        {"type": "message", "message": {"role": "user", "content": "hello"}},
    )


def opencode_1():
    info = {"id": "u", "role": "user", "system": HIDDEN}
    user = {"info": info, "parts": [{"type": "text", "text": "hello"}]}
    failed = {"info": {"role": "assistant", "error": {"data": HIDDEN}}, "parts": []}
    return json.dumps({"info": {"id": "x", "prompt": HIDDEN}, "messages": [user, failed]}).encode()


def opencode_2():
    messages = [
        {"type": "system", "text": HIDDEN},
        {"type": "synthetic", "text": HIDDEN},
        {"type": "skill", "name": "s", "text": HIDDEN},
        {"type": "user", "text": "hello"},
    ]
    return json.dumps({"info": {"id": "x", "prompt": HIDDEN}, "messages": messages}).encode()


@pytest.mark.parametrize("build", [claude, codex, pi, opencode_1, opencode_2])
def test_hidden_instructions_are_left_out(build):
    upload = build()
    assert HIDDEN.encode() in upload
    session, _ = parse(upload)
    assert b"hello" in session.raw
    assert HIDDEN.encode() not in session.raw


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: f"{p.parent.name}/{p.name[:24]}")
class TestFixtures:
    def test_parses_back_to_the_same_session(self, path):
        """`render` and a re-upload both start from the stored file, with nothing else to go on."""
        session, version = parse(path.read_bytes())
        assert parse(session.raw) == (session, version)

    def test_is_stable(self, path):
        session, _ = parse(path.read_bytes())
        assert parse(session.raw)[0].raw == session.raw
