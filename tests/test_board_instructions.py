from __future__ import annotations

import asyncio

import pytest
from mcp.server.fastmcp.exceptions import ToolError

import kanban_pro.mcp as kmcp
from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import AugmentingBackend, ChangeLog, RecordingBackend
from kanban_pro.domain import Board, BoardPatch


@pytest.fixture(autouse=True)
def fresh_backend() -> None:
    kmcp.configure(
        RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "agent:test"),
        "memory",
    )


async def _board(ext: dict | None = None) -> Board:
    return await kmcp.create_board(Board(name="B", ext=ext or {}))


def _instr(board: Board) -> dict:
    return (board.ext or {}).get("instructions") or {}


def run(coro):
    return asyncio.run(coro)


def test_set_stamps_who_when_why() -> None:
    async def go() -> None:
        b = await _board()
        b = await kmcp.set_board_instructions(b.id, "estimate", "deploys add 70 min", "first")
        e = _instr(b)["estimate"]
        assert e["text"] == "deploys add 70 min"
        assert e["by"] == "agent:test"
        assert e["reason"] == "first"
        assert e["at"].endswith("+00:00")
        assert e["history"] == []

    run(go())


def test_replace_pushes_history_newest_first_capped_at_ten() -> None:
    async def go() -> None:
        b = await _board()
        for i in range(13):
            b = await kmcp.set_board_instructions(b.id, "estimate", f"v{i}", f"r{i}")
        e = _instr(b)["estimate"]
        assert e["text"] == "v12"
        assert len(e["history"]) == 10
        assert [h["text"] for h in e["history"]][:2] == ["v11", "v10"]
        assert e["history"][0]["reason"] == "r11"
        assert set(e["history"][0]) == {"text", "by", "at", "reason"}

    run(go())


def test_blank_text_removes_topic_and_then_the_key() -> None:
    async def go() -> None:
        b = await _board()
        await kmcp.set_board_instructions(b.id, "estimate", "a", "r")
        b = await kmcp.set_board_instructions(b.id, "review", "b", "r")
        b = await kmcp.set_board_instructions(b.id, "estimate", "  ", "obsolete")
        assert set(_instr(b)) == {"review"}
        b = await kmcp.set_board_instructions(b.id, "review", "", "obsolete")
        assert "instructions" not in (b.ext or {})

    run(go())


@pytest.mark.parametrize("topic", ["", "Estimate", "1a", "a_b", "a" * 41, "-x", "a b"])
def test_bad_topic_refused(topic: str) -> None:
    async def go() -> None:
        b = await _board()
        with pytest.raises(ToolError, match="topic"):
            await kmcp.set_board_instructions(b.id, topic, "t", "r")

    run(go())


@pytest.mark.parametrize("reason", ["", "   "])
def test_blank_reason_refused(reason: str) -> None:
    async def go() -> None:
        b = await _board()
        with pytest.raises(ToolError, match="reason"):
            await kmcp.set_board_instructions(b.id, "estimate", "t", reason)
        assert not _instr(await kmcp.get_board(b.id))

    run(go())


def test_identical_text_is_a_noop() -> None:
    async def go() -> None:
        b = await _board()
        b = await kmcp.set_board_instructions(b.id, "estimate", "same", "first")
        before = len(await kmcp.list_changes(since=0))
        again = await kmcp.set_board_instructions(b.id, "estimate", "same", "second")
        assert _instr(again) == _instr(b)
        assert _instr(again)["estimate"]["reason"] == "first"
        assert len(await kmcp.list_changes(since=0)) == before

    run(go())


def test_other_ext_keys_survive() -> None:
    async def go() -> None:
        b = await _board({"keep": {"a": 1}})
        b = await kmcp.update_board(b.id, BoardPatch(ext={"other": 2}))
        b = await kmcp.set_board_instructions(b.id, "estimate", "t", "r")
        assert b.ext["keep"] == {"a": 1} and b.ext["other"] == 2
        b = await kmcp.set_board_instructions(b.id, "estimate", "", "r")
        assert b.ext["keep"] == {"a": 1} and b.ext["other"] == 2

    run(go())
