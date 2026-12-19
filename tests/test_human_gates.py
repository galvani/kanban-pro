"""A human gate is closed by the human it names — core/human_gates.py."""

from __future__ import annotations

import asyncio

import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import AugmentingBackend, ChangeLog, RecordingBackend
from kanban_pro.core.checks import declare_checks, record_check_result
from kanban_pro.core.human_gates import HUMAN_GATES_EXT_KEY, HUMAN_GATES_RELAY_EXT_KEY
from kanban_pro.core.work_report import answer_work_report_question, record_work_report
from kanban_pro.domain import Board, BoardPatch, Card, Column, Placement
from kanban_pro.ports import Conflict
from tests.asks import ASK


def _stack(actor: str) -> RecordingBackend:
    return RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), actor)


async def _gated_card(be: RecordingBackend, *, lane: str = "estimate", gates: bool = True) -> Card:
    board = await be.create_board(
        Board(name="B", columns=[Column(name="estimate"), Column(name="ready")])
    )
    cols = {c.name: c.id for c in board.columns}
    if gates:
        await be.update_board(
            board.id,
            BoardPatch(
                ext={
                    HUMAN_GATES_EXT_KEY: {
                        cols["estimate"]: "your approval",
                        "estimate-approved": "your approval",
                    },
                    HUMAN_GATES_RELAY_EXT_KEY: ["agent:orchestrator"],
                }
            ),
        )
    card = await be.create_card(
        Card(title="T", placements=[Placement(board_id=board.id, column_id=cols[lane])])
    )
    await declare_checks(
        be,
        card.id,
        [
            {"key": "estimate-approved", "text": "his word"},
            {"key": "static", "text": "lint"},
        ],
    )
    await record_work_report(be, card.id, "questions", {"id": "q1", "text": "Approve?", **ASK})
    await be.raise_attention(card.id, "Approve?")
    return card


def _run(coro):
    return asyncio.run(coro)


def test_a_worker_cannot_clear_the_flag_on_a_gated_card() -> None:
    async def go():
        be = _stack("verde:prepare")
        card = await _gated_card(be)
        with pytest.raises(Conflict, match="closed by that person"):
            await be.clear_attention(card.id, "answered")

    _run(go())


def test_a_worker_cannot_answer_the_question_on_a_gated_card() -> None:
    async def go():
        be = _stack("verde:prepare")
        card = await _gated_card(be)
        with pytest.raises(Conflict, match="answer_work_report_question"):
            await answer_work_report_question(be, card.id, "q1", "approved, he said")

    _run(go())


def test_a_worker_cannot_record_a_gate_check_but_may_record_its_own() -> None:
    async def go():
        be = _stack("verde:prepare")
        card = await _gated_card(be)
        with pytest.raises(Conflict, match="estimate-approved"):
            await record_check_result(be, card.id, "estimate-approved", "passed", "$ read\nok")
        updated = await record_check_result(be, card.id, "static", "passed", "$ lint\nclean")
        assert {c.key: c.status for c in updated.checks}["static"] == "passed"

    _run(go())


def test_a_human_closes_the_gate() -> None:
    async def go():
        be = _stack("human:jan")
        card = await _gated_card(be)
        await answer_work_report_question(be, card.id, "q1", "approved")
        await record_check_result(be, card.id, "estimate-approved", "passed", "Jan: approved")
        cleared = await be.clear_attention(card.id, "answered")
        assert "kanban_pro.attention" not in cleared.ext

    _run(go())


def test_the_relay_closes_the_gate_on_the_persons_behalf() -> None:
    async def go():
        be = _stack("agent:orchestrator")
        card = await _gated_card(be)
        await answer_work_report_question(be, card.id, "q1", "Jan clicked approve")
        await record_check_result(be, card.id, "estimate-approved", "passed", "Jan clicked")
        await be.clear_attention(card.id, "answered: q1")

    _run(go())


def test_a_card_outside_the_gate_column_is_not_guarded() -> None:
    async def go():
        be = _stack("verde:prepare")
        card = await _gated_card(be, lane="ready")
        await answer_work_report_question(be, card.id, "q1", "moot")
        await be.clear_attention(card.id, "moot")
        with pytest.raises(Conflict, match="estimate-approved"):
            await record_check_result(be, card.id, "estimate-approved", "passed", "$ x\ny")

    _run(go())


def test_a_board_without_gates_is_untouched() -> None:
    async def go():
        be = _stack("verde:prepare")
        card = await _gated_card(be, gates=False)
        await answer_work_report_question(be, card.id, "q1", "fine")
        await be.clear_attention(card.id, "fine")
        await record_check_result(be, card.id, "estimate-approved", "passed", "$ x\ny")

    _run(go())
