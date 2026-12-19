"""Stored status of questions/needs follows their content, not the string the writer sent."""

from __future__ import annotations

import asyncio

import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import AugmentingBackend, ChangeLog, RecordingBackend
from kanban_pro.core.work_report import open_questions, record_work_report
from kanban_pro.domain import Board, Card, Column, Placement
from kanban_pro.ports import Conflict
from tests.asks import ASK, ASK_CONTEXT


def _stack() -> RecordingBackend:
    return RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "human:test")


async def _card(backend: RecordingBackend) -> Card:
    board = await backend.create_board(Board(name="B", columns=[Column(name="todo")]))
    return await backend.create_card(
        Card(title="T", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )


def _rows(card: Card, section: str) -> list[dict]:
    return card.ext["work_report"][section]


def test_an_answered_question_is_stored_answered_whatever_status_came_with_it() -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        card = await record_work_report(
            backend,
            card.id,
            "questions",
            {"id": "q1", "text": "which db?", "status": "open", **ASK},
        )
        assert open_questions(card)
        card = await record_work_report(
            backend, card.id, "questions", {"id": "q1", "answer": "postgres", "status": "open"}
        )
        (q,) = _rows(card, "questions")
        assert q["status"] == "answered"
        assert open_questions(card) == []
        card = await record_work_report(
            backend, card.id, "questions", {"id": "q2", "text": "which auth?", "answer": "oidc"}
        )
        assert _rows(card, "questions")[1]["status"] == "answered"

    asyncio.run(run())


def test_closed_shaped_needs_are_stored_resolved_and_known_stays_known() -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        for status in ("done", "closed", "satisfied", "resolved", "Done"):
            card = await record_work_report(
                backend, card.id, "needs", {"id": status, "text": "x", "status": status}
            )
        card = await record_work_report(
            backend, card.id, "needs", {"id": "r", "text": "prod access", "resolution": "granted"}
        )
        card = await record_work_report(
            backend, card.id, "needs", {"id": "k", "text": "SATISFIED", "status": "known"}
        )
        card = await record_work_report(
            backend, card.id, "needs", {"id": "o", "text": "still", **ASK_CONTEXT}
        )
        by_id = {n["id"]: n for n in _rows(card, "needs")}
        closed = ("done", "closed", "satisfied", "resolved", "Done")
        assert {by_id[s]["status"] for s in closed} == {"resolved"}
        assert by_id["r"]["status"] == "resolved"
        assert by_id["k"]["status"] == "known"
        assert "status" not in by_id["o"]

    asyncio.run(run())


@pytest.mark.parametrize("section", ["questions", "needs"])
def test_an_unknown_status_is_refused_with_the_vocabulary(section: str) -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        with pytest.raises(Conflict) as err:
            await record_work_report(
                backend, card.id, section, {"id": "x", "text": "t", "status": "pending"}
            )
        message = str(err.value)
        assert "'pending'" in message
        assert "'open'" in message and "'resolved'" in message
        assert "work_report" not in (await backend.get_card(card.id)).ext

    asyncio.run(run())


def test_plan_statuses_are_not_touched() -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        card = await record_work_report(
            backend, card.id, "plan", {"id": "p1", "text": "ship", "status": "Doing"}
        )
        assert _rows(card, "plan")[0]["status"] == "Doing"

    asyncio.run(run())


def test_an_answered_question_may_not_be_reworded() -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        await record_work_report(
            backend, card.id, "questions", {"id": "q1", "text": "which db?", **ASK}
        )
        await record_work_report(
            backend, card.id, "questions", {"id": "q1", "status": "answered", "answer": "pg"}
        )
        with pytest.raises(Conflict) as err:
            await record_work_report(
                backend, card.id, "questions", {"id": "q1", "text": "which cache?"}
            )
        assert "'q1'" in str(err.value) and "new question" in str(err.value)
        # same text, or no text at all, is a plain field update
        card = await record_work_report(
            backend, card.id, "questions", {"id": "q1", "text": "which db?", "context": "c"}
        )
        card = await record_work_report(
            backend, card.id, "questions", {"id": "q1", "answered_by": "human:jan"}
        )
        (q,) = _rows(card, "questions")
        assert q["text"] == "which db?" and q["context"] == "c" and q["answered_by"] == "human:jan"

    asyncio.run(run())


@pytest.mark.parametrize(
    "text", ["RESOLVED — Jan answered", "Satisfied. estimate approved", "done, pushed"]
)
def test_a_need_closed_only_in_prose_is_refused(text: str) -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        for status in ({}, {"status": "open"}):
            with pytest.raises(Conflict) as err:
                await record_work_report(
                    backend, card.id, "needs", {"id": "p", "text": text, **status}
                )
            assert "status: resolved" in str(err.value)
        card = await record_work_report(
            backend, card.id, "needs", {"id": "p", "text": text, "status": "resolved"}
        )
        assert _rows(card, "needs")[0]["status"] == "resolved"
        card = await record_work_report(
            backend,
            card.id,
            "needs",
            {"id": "q", "text": "Resolved timing is unknown", "status": "known"},
        )
        assert {n["id"]: n["status"] for n in _rows(card, "needs")}["q"] == "known"

    asyncio.run(run())


@pytest.mark.parametrize(
    "text",
    [
        "none — all declared checks passed; no open questions.",
        "nothing",
        "None.",
        "n/a",
        "no needs",
        "nothing needed from anyone — the contract is complete",
    ],
)
def test_a_need_that_says_there_is_none_is_stored_none(text: str) -> None:
    """An agent filling the section wrote these as rows; stored open, each one sat on Jan's
    desk as a blank ask with a Resolve button."""

    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        card = await record_work_report(backend, card.id, "needs", {"id": "n1", "text": text})
        assert _rows(card, "needs")[0]["status"] == "none"

    asyncio.run(run())


@pytest.mark.parametrize(
    "text",
    [
        "None of the fixtures load; seed the brands table",
        "Nothing renders on /admin until the API is up",
        "no-reply address for the mailer",
        "n/a-rated stock images",
    ],
)
def test_a_real_need_that_starts_with_none_stays_open(text: str) -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        card = await record_work_report(
            backend, card.id, "needs", {"id": "n1", "text": text, **ASK_CONTEXT}
        )
        assert _rows(card, "needs")[0].get("status", "open") == "open"

    asyncio.run(run())


def test_an_agent_may_not_re_answer_a_question_a_person_answered() -> None:
    async def run() -> None:
        inner = AugmentingBackend(MemoryBackend())
        jan = RecordingBackend(inner, ChangeLog(), "human:jan")
        agent = RecordingBackend(inner, ChangeLog(), "agent:verde")
        card = await _card(jan)
        await record_work_report(
            agent, card.id, "questions", {"id": "q1", "text": "one more?", **ASK}
        )
        await record_work_report(
            jan,
            card.id,
            "questions",
            {"id": "q1", "answer": "one more round", "answered_by": "human:jan"},
        )
        for item in (
            {"id": "q1", "answer": "one more round (option 1)", "answered_by": "agent:verde"},
            {"id": "q1", "answered_by": "agent:verde"},
            {"id": "q1", "status": "canceled"},
        ):
            with pytest.raises(Conflict, match="answered by human:jan"):
                await record_work_report(agent, card.id, "questions", item)
        with pytest.raises(Conflict, match="answered by human:jan"):
            await record_work_report(agent, card.id, "questions", {"id": "q1"}, op="remove")

        card = await record_work_report(agent, card.id, "questions", {"id": "q1", "context": "c"})
        (q,) = _rows(card, "questions")
        assert (q["answer"], q["answered_by"], q["context"]) == ("one more round", "human:jan", "c")

    asyncio.run(run())


def test_an_agent_still_relays_a_persons_answer_to_an_open_question() -> None:
    async def run() -> None:
        agent = _stack_as("agent:verde")
        card = await _card(agent)
        await record_work_report(agent, card.id, "questions", {"id": "q1", "text": "go?", **ASK})
        card = await record_work_report(
            agent,
            card.id,
            "questions",
            {"id": "q1", "answer": "ano", "answered_by": "human:jan", "relayed_by": "agent:verde"},
        )
        assert _rows(card, "questions")[0]["answered_by"] == "human:jan"

    asyncio.run(run())


def _stack_as(actor: str) -> RecordingBackend:
    return RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), actor)
