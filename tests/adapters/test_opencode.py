import json
from collections import Counter
from datetime import datetime, timezone

import pytest

from sessionbin.adapters.opencode import parse, parse_millis, parse_parts


def export(*, info_overrides=None, messages=None):
    info = {
        "id": "ses_test",
        "title": "Test session",
        "directory": "/home/alice/project",
        "version": "1.15.0",
        "agent": "build",
        "model": {"id": "claude-sonnet-4-6", "providerID": "test"},
        "time": {"created": 1700000000000, "updated": 1700000060000},
    }
    if info_overrides:
        info.update(info_overrides)
    doc = {"info": info, "messages": messages or []}
    return json.dumps(doc).encode()


def user_msg(text="hello", msg_id="msg_u1"):
    return {
        "info": {
            "id": msg_id,
            "sessionID": "ses_test",
            "role": "user",
            "time": {"created": 1700000000000},
        },
        "parts": [{"type": "text", "text": text, "id": "prt_1"}],
    }


def assistant_msg(parts, parent_id="msg_u1", msg_id="msg_a1", model="claude-sonnet-4-6"):
    return {
        "info": {
            "id": msg_id,
            "sessionID": "ses_test",
            "role": "assistant",
            "parentID": parent_id,
            "time": {"created": 1700000001000, "completed": 1700000002000},
            "modelID": model,
            "providerID": "test",
            "finish": "stop",
        },
        "parts": parts,
    }


class TestParse:
    def test_minimal_session(self):
        raw = export(messages=[user_msg(), assistant_msg([{"type": "text", "text": "hi"}])])
        session = parse(raw)
        assert session.harness == "opencode"
        assert len(session.turns) == 2
        assert session.turns[0].role == "user"
        assert session.turns[0].index == 0
        assert session.turns[1].role == "assistant"
        assert session.turns[1].index == 1

    def test_model_from_assistant_message(self):
        raw = export(messages=[user_msg(), assistant_msg([{"type": "text", "text": "hi"}])])
        session = parse(raw)
        assert session.models == ["claude-sonnet-4-6"]
        assert session.turns[1].model == "claude-sonnet-4-6"

    def test_selected_model_that_produced_nothing_is_not_reported(self):
        raw = export(
            info_overrides={"model": {"id": "claude-opus-4"}},
            messages=[user_msg(), assistant_msg([{"type": "text", "text": "hi"}])],
        )
        assert parse(raw).models == ["claude-sonnet-4-6"]

    def test_models_are_listed_in_order_of_first_use(self):
        raw = export(
            messages=[
                user_msg(msg_id="msg_u1"),
                assistant_msg([{"type": "text", "text": "hi"}], model="big-pickle"),
                user_msg(text="again", msg_id="msg_u2"),
                assistant_msg(
                    [{"type": "text", "text": "hi again"}],
                    parent_id="msg_u2",
                    msg_id="msg_a2",
                ),
            ],
        )
        assert parse(raw).models == ["big-pickle", "claude-sonnet-4-6"]

    def test_empty_messages(self):
        raw = export(messages=[])
        session = parse(raw)
        assert len(session.turns) == 0
        assert session.started_at is None

    def test_timestamp_from_millis(self):
        raw = export(messages=[user_msg()])
        session = parse(raw)
        ts = session.turns[0].timestamp
        assert ts is not None
        assert ts.year == 2023
        assert ts.tzinfo is not None


class TestTurnGrouping:
    def test_assistant_messages_merged_by_parent(self):
        msgs = [
            user_msg(msg_id="msg_u1"),
            assistant_msg(
                [{"type": "text", "text": "first"}],
                parent_id="msg_u1",
                msg_id="msg_a1",
            ),
            assistant_msg(
                [{"type": "text", "text": "second"}],
                parent_id="msg_u1",
                msg_id="msg_a2",
            ),
        ]
        session = parse(export(messages=msgs))
        assert len(session.turns) == 2
        assert session.turns[1].role == "assistant"
        texts = [b.text for b in session.turns[1].blocks if b.kind == "text"]
        assert texts == ["first", "second"]

    def test_separate_user_turns(self):
        msgs = [
            user_msg("q1", msg_id="msg_u1"),
            assistant_msg([{"type": "text", "text": "a1"}], parent_id="msg_u1"),
            user_msg("q2", msg_id="msg_u2"),
            assistant_msg(
                [{"type": "text", "text": "a2"}],
                parent_id="msg_u2",
                msg_id="msg_a2",
            ),
        ]
        session = parse(export(messages=msgs))
        assert len(session.turns) == 4
        assert [t.role for t in session.turns] == ["user", "assistant", "user", "assistant"]


class TestPartMapping:
    def test_text(self):
        blocks = parse_parts([{"type": "text", "text": "hello"}])
        assert len(blocks) == 1
        assert blocks[0].kind == "text"
        assert blocks[0].text == "hello"

    def test_empty_text_skipped(self):
        blocks = parse_parts([{"type": "text", "text": ""}])
        assert blocks == []

    def test_reasoning_to_thinking(self):
        blocks = parse_parts([{"type": "reasoning", "text": "hmm", "time": {"start": 1, "end": 2}}])
        assert blocks[0].kind == "thinking"
        assert blocks[0].text == "hmm"

    def test_structural_parts_skipped(self):
        parts = [
            {"type": "step-start"},
            {"type": "step-finish", "reason": "stop", "tokens": {}, "cost": 0},
            {"type": "patch", "hash": "abc", "files": []},
            {"type": "snapshot", "snapshot": "abc"},
        ]
        blocks = parse_parts(parts)
        assert blocks == []

    def test_unknown_part_warns(self, caplog):
        blocks = parse_parts([{"type": "mystery"}])
        assert blocks == []
        assert "unknown part type" in caplog.text


class TestToolParts:
    def test_completed_tool_produces_use_and_result(self):
        parts = [
            {
                "type": "tool",
                "tool": "bash",
                "callID": "call_1",
                "state": {
                    "status": "completed",
                    "input": {"command": "ls"},
                    "output": "file.txt\n",
                    "title": "List files",
                    "time": {"start": 1, "end": 2},
                },
            }
        ]
        blocks = parse_parts(parts)
        assert len(blocks) == 2
        assert blocks[0].kind == "tool_use"
        assert blocks[0].tool_name == "bash"
        assert blocks[0].tool_input == {"command": "ls"}
        assert blocks[0].tool_use_id == "call_1"
        assert blocks[1].kind == "tool_result"
        assert blocks[1].tool_output == "file.txt\n"
        assert blocks[1].tool_use_id == "call_1"
        assert blocks[1].is_error is False

    def test_error_tool_sets_is_error(self):
        parts = [
            {
                "type": "tool",
                "tool": "bash",
                "callID": "call_2",
                "state": {
                    "status": "error",
                    "input": {"command": "bad"},
                    "error": "command not found",
                    "time": {"start": 1, "end": 2},
                },
            }
        ]
        blocks = parse_parts(parts)
        assert len(blocks) == 2
        assert blocks[1].kind == "tool_result"
        assert blocks[1].is_error is True
        assert blocks[1].tool_output == "command not found"

    def test_pending_tool_no_result(self):
        parts = [
            {
                "type": "tool",
                "tool": "bash",
                "callID": "call_3",
                "state": {"status": "pending", "input": {"command": "ls"}, "raw": ""},
            }
        ]
        blocks = parse_parts(parts)
        assert len(blocks) == 1
        assert blocks[0].kind == "tool_use"


class TestErrorMessages:
    def test_error_assistant_skipped(self):
        error_msg = {
            "info": {
                "id": "msg_err",
                "sessionID": "ses_test",
                "role": "assistant",
                "parentID": "msg_u1",
                "time": {"created": 1700000001000, "completed": 1700000002000},
                "error": {"name": "APIError", "data": {"message": "403 Forbidden"}},
            },
            "parts": [],
        }
        msgs = [user_msg(), error_msg]
        session = parse(export(messages=msgs))
        assert len(session.turns) == 1
        assert session.turns[0].role == "user"


class TestParseMillis:
    def test_valid(self):
        dt = parse_millis(1700000000000)
        assert dt is not None
        assert dt.year == 2023
        assert dt.tzinfo is not None

    def test_none(self):
        assert parse_millis(None) is None


class TestSessionEnd:
    def test_end_comes_from_last_completed(self, opencode_fixtures_dir):
        fixture = opencode_fixtures_dir / "basic_addition.json"
        session = parse(fixture.read_bytes())
        # First message created 1778871414360, last completed 1778871597905.
        assert session.started_at == datetime(2026, 5, 15, 18, 56, 54, 360000, tzinfo=timezone.utc)
        assert session.ended_at == datetime(2026, 5, 15, 18, 59, 57, 905000, tzinfo=timezone.utc)
        assert (session.ended_at - session.started_at).total_seconds() == pytest.approx(183.545)

    def test_turn_end_set_on_assistant_turns(self, opencode_fixtures_dir):
        fixture = opencode_fixtures_dir / "basic_addition.json"
        session = parse(fixture.read_bytes())
        assistant_turns = [t for t in session.turns if t.role == "assistant"]
        assert assistant_turns
        for turn in assistant_turns:
            assert turn.ended_at is not None
            assert turn.timestamp is not None
            assert turn.ended_at >= turn.timestamp


class TestFixtureSmoke:
    @pytest.fixture(
        params=[
            "two_plus_two.json",
            "basic_addition.json",
            "git_origin_change.json",
            "agents_md_symlink.json",
            "v2_tool_calls.json",
        ]
    )
    def session(self, request, opencode_fixtures_dir):
        fixture = opencode_fixtures_dir / request.param
        return parse(fixture.read_bytes())

    def test_has_turns(self, session):
        assert len(session.turns) > 0

    def test_harness(self, session):
        assert session.harness == "opencode"

    def test_metadata_populated(self, session):
        assert session.model is not None
        assert session.started_at is not None
        assert session.ended_at is not None

    def test_session_never_ends_before_its_last_turn_starts(self, session):
        assert session.ended_at is not None
        assert session.started_at is not None
        assert session.ended_at >= max(t.timestamp for t in session.turns if t.timestamp)

    def test_user_and_assistant_turns(self, session):
        roles = {t.role for t in session.turns}
        assert "user" in roles
        assert "assistant" in roles

    def test_block_types_present(self, session):
        kinds = Counter(b.kind for t in session.turns for b in t.blocks)
        assert kinds["text"] > 0


def v2_msg(msg_type, msg_id="msg_1", created=1700000000000, **fields):
    return {"id": msg_id, "type": msg_type, "time": {"created": created}, **fields}


def v2_assistant(content, model="m1", **fields):
    return v2_msg("assistant", model={"id": model, "providerID": "p"}, content=content, **fields)


class TestVersion2:
    """OpenCode 2 exports flat messages, with no `info`, `parts`, or `parentID`."""

    def test_real_session(self, opencode_fixtures_dir, caplog):
        session = parse((opencode_fixtures_dir / "v2_tool_calls.json").read_bytes())
        user, assistant = session.turns
        assert user.blocks[0].text.startswith("Write hello.py")
        assert session.models == ["glimmer15"]
        calls = [b.tool_name for b in assistant.blocks if b.kind == "tool_use"]
        assert calls == ["write", "shell", "read"]
        results = [(b.tool_output, b.is_error) for b in assistant.blocks if b.kind == "tool_result"]
        assert results == [
            ("Created file successfully: hello.py", False),
            ("4\n", False),
            ("File not found: missing.txt", True),
        ]
        assert assistant.blocks[-1].text.startswith("Running `hello.py`")
        assert assistant.ended_at == parse_millis(1798030577435)
        assert not caplog.text

    def test_bookkeeping_is_skipped_quietly(self, caplog):
        kinds = [
            "agent-switched",
            "model-switched",
            "location-switched",
            "synthetic",
            "system",
            "skill",
            "compaction",
            "idle",
        ]
        session = parse(export(messages=[v2_msg(k, text="hidden") for k in kinds]))
        assert session.turns == []
        assert not caplog.text

    def test_unknown_type_warns(self, caplog):
        assert parse(export(messages=[v2_msg("mystery")])).turns == []
        assert "unknown message type 'mystery'" in caplog.text

    def test_shell_command_is_the_users(self):
        shell = v2_msg("shell", command="ls", status="exited", exit=2, output={"output": "oops\n"})
        (turn,) = parse(export(messages=[shell])).turns
        assert turn.role == "user"
        assert turn.blocks[0].text == "Ran `ls`\n```\noops\n```\n\nCommand exited with code 2"

    def test_model_change_starts_a_new_turn(self):
        text = [{"type": "text", "text": "hi"}]
        session = parse(export(messages=[v2_assistant(text), v2_assistant(text, model="m2")]))
        assert [t.model for t in session.turns] == ["m1", "m2"]

    def test_unfinished_tool_call_has_no_result(self):
        tool = {"type": "tool", "id": "c", "name": "write"}
        streaming = {**tool, "state": {"status": "streaming", "input": '{"path": "a'}}
        running = {**tool, "state": {"status": "running", "input": {"path": "a"}}}
        (turn,) = parse(export(messages=[v2_assistant([streaming, running])])).turns
        assert [b.kind for b in turn.blocks] == ["tool_use", "tool_use"]
        assert turn.blocks[0].tool_input_text == '{"path": "a'
        assert turn.blocks[1].tool_input == {"path": "a"}

    def test_assistant_error_without_content_is_skipped(self):
        failed = v2_assistant([], error={"type": "provider", "message": "overloaded"})
        assert parse(export(messages=[failed])).turns == []
