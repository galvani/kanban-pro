"""An open ask addressed to Jan carries the context he needs to decide it, or it is refused."""

from __future__ import annotations

import asyncio

import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import AugmentingBackend, ChangeLog, RecordingBackend
from kanban_pro.core.protected import internal_write
from kanban_pro.core.work_report import (
    answer_work_report_question,
    cancel_work_report_question,
    open_questions,
    record_work_report,
)
from kanban_pro.domain import Board, Card, CardPatch, Column, Placement
from kanban_pro.ports import Conflict
from tests.asks import ASK, ASK_CONTEXT

JAN = [{}, {"for_actor": "human:jan"}, {"for_actor": "human"}, {"for_actor": ""}]


def _stack() -> RecordingBackend:
    return RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "agent:prepare")


async def _card(backend: RecordingBackend) -> Card:
    board = await backend.create_board(Board(name="B", columns=[Column(name="todo")]))
    return await backend.create_card(
        Card(title="T", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )


async def _seed_bare(backend: RecordingBackend, card: Card) -> None:
    report = {
        "questions": [{"id": "q1", "text": "Which db?"}],
        "needs": [{"id": "n1", "text": "staging restore", "needed_from": "human:jan"}],
    }
    with internal_write():
        await backend.update_card(card.id, CardPatch(ext={"work_report": report}))


@pytest.mark.parametrize("addressee", JAN)
def test_a_question_to_jan_without_context_is_refused_naming_the_field(addressee) -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        item = {"id": "q1", "text": "Which db?", "options": ASK["options"], **addressee}
        with pytest.raises(Conflict) as err:
            await record_work_report(backend, card.id, "questions", item)
        message = str(err.value)
        assert "'q1'" in message and "`context`" in message and "`options`" not in message

    asyncio.run(run())


def test_a_question_to_jan_without_an_option_that_says_then_is_refused() -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        for options in (None, ["yes", "no"], [{"label": "yes"}]):
            item = {"id": "q1", "text": "Which db?", **ASK_CONTEXT, "options": options}
            with pytest.raises(Conflict) as err:
                await record_work_report(backend, card.id, "questions", item)
            assert "`options`" in str(err.value) and "`then`" in str(err.value)
            assert "`context` —" not in str(err.value)

    asyncio.run(run())


def test_a_question_to_jan_with_context_and_a_consequence_is_stored_open() -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        card = await record_work_report(
            backend, card.id, "questions", {"id": "q1", "text": "Which db?", **ASK}
        )
        assert [q["id"] for q in open_questions(card)] == ["q1"]

    asyncio.run(run())


@pytest.mark.parametrize("addressee", [{"needed_from": "human:jan"}, {"needed_from": "human"}, {}])
def test_a_need_on_jan_without_context_is_refused(addressee) -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        with pytest.raises(Conflict) as err:
            await record_work_report(
                backend, card.id, "needs", {"id": "n1", "text": "staging restore", **addressee}
            )
        assert "need 'n1'" in str(err.value) and "`context`" in str(err.value)
        card = await record_work_report(
            backend,
            card.id,
            "needs",
            {"id": "n1", "text": "staging restore", **addressee, **ASK_CONTEXT},
        )
        assert card.ext["work_report"]["needs"][0]["context"] == ASK_CONTEXT["context"]

    asyncio.run(run())


def test_an_ask_to_someone_else_or_a_closed_item_is_not_this_guards_business() -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        for i, item in enumerate(
            [
                {"text": "field list?", "for_actor": "human:ivo"},
                {"text": "retry?", "for_actor": "agent:verde"},
                {"text": "no open questions", "status": "none"},
                {"text": "which cache?", "answer": "redis"},
            ]
        ):
            await record_work_report(backend, card.id, "questions", {"id": f"q{i}", **item})
        for i, item in enumerate(
            [
                {"text": "an AWS login", "needed_from": "human:ivo"},
                {"text": "none — all checks passed"},
                {"text": "a login", "status": "known"},
                {"text": "a login", "resolution": "granted"},
            ]
        ):
            await record_work_report(backend, card.id, "needs", {"id": f"n{i}", **item})

    asyncio.run(run())


def test_a_bare_ask_already_on_the_card_can_be_closed_but_not_changed_without_context() -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        await _seed_bare(backend, card)
        with pytest.raises(Conflict):
            await record_work_report(
                backend, card.id, "questions", {"id": "q1", "url": "https://x/1"}
            )
        with pytest.raises(Conflict):
            await record_work_report(backend, card.id, "needs", {"id": "n1", "url": "https://x"})
        card = await record_work_report(backend, card.id, "questions", {"id": "q1", **ASK})
        assert card.ext["work_report"]["questions"][0]["context"] == ASK["context"]

        card = await answer_work_report_question(backend, card.id, "q1", "postgres")
        assert card.ext["work_report"]["questions"][0]["status"] == "answered"
        card = await record_work_report(
            backend, card.id, "needs", {"id": "n1", "resolution": "restored"}
        )
        assert card.ext["work_report"]["needs"][0]["status"] == "resolved"

    asyncio.run(run())


def test_cancel_and_remove_close_a_bare_ask_without_being_refused() -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        await _seed_bare(backend, card)
        card = await cancel_work_report_question(backend, card.id, "q1", "moot")
        assert card.ext["work_report"]["questions"][0]["status"] == "canceled"
        card = await record_work_report(backend, card.id, "needs", {"id": "n1"}, op="remove")
        assert card.ext["work_report"]["needs"] == []

    asyncio.run(run())
