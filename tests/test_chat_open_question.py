"""The note that rides a chat message to the agent when its card is waiting on a human.

A question and the reply to it meet in exactly one place — the chat send — and until this
existed only a Slack click could close one: a typed answer reached the agent as bare text,
got answered in prose, and the question stayed open while its asker reported it waiting.
"""

from __future__ import annotations

import json

from kanban_pro.api import _open_question_note
from kanban_pro.domain import Card


def _card(questions: list[dict] | None, **ext) -> Card:
    report = {"questions": questions} if questions is not None else None
    return Card(
        id="c1",
        title="T",
        ext={**({"work_report": report} if report else {}), **ext},
    )


def test_an_open_question_rides_the_message_with_its_id_and_options() -> None:
    note = _open_question_note(
        _card(
            [
                {
                    "id": "q-estimate",
                    "status": "open",
                    "text": "Approve the cost?",
                    "options": [{"label": "go ahead"}, {"label": "split it"}],
                }
            ]
        )
    )
    assert "waiting on Jan — question still open" in note, "one question, singular"
    assert "q-estimate: Approve the cost?" in note
    assert "option 1 — go ahead" in note and "option 2 — split it" in note
    assert "answer_work_report_question" in note


def test_the_note_mints_the_source_so_the_answer_reads_as_the_human_s() -> None:
    """An answer verde files carries `answered_by: agent:verde`, and a later session that
    finds no message behind it reads a real answer as a fabricated one. The source is minted
    here because this is where the human's words arrive."""
    note = _open_question_note(_card([{"id": "q1", "status": "open", "text": "Which?"}]))
    blob = note[note.index('{"channel"') :]
    source = json.loads(blob[: blob.index("}") + 1])
    assert source["channel"] == "chat" and source["kind"] == "typed"
    assert source["user"] == "human:jan" and source["card"] == "c1" and source["at"]


def test_a_closed_or_answered_question_rides_nothing() -> None:
    assert _open_question_note(_card([{"id": "q1", "status": "answered", "text": "Which?"}])) == ""
    assert _open_question_note(_card([{"id": "q1", "status": "canceled", "text": "Which?"}])) == ""
    answered = [{"id": "q1", "status": "open", "text": "W", "answer": "y"}]
    assert _open_question_note(_card(answered)) == ""


def test_a_card_with_nothing_open_adds_nothing_to_the_message() -> None:
    assert _open_question_note(_card(None)) == ""
    assert _open_question_note(_card([])) == ""
    assert _open_question_note(_card([{"id": "q1", "status": "open"}])) == "", "no text, no ask"


def test_every_open_question_is_named_not_only_the_first() -> None:
    note = _open_question_note(
        _card(
            [
                {"id": "q1", "status": "open", "text": "First?"},
                {"id": "q2", "status": "answered", "text": "Done?"},
                {"id": "q3", "status": "open", "text": "Second?"},
            ]
        )
    )
    assert "q1: First?" in note and "q3: Second?" in note and "q2" not in note
    assert "questions still open" in note


def test_a_status_note_filed_as_a_question_is_not_asked_of_jan() -> None:
    """`status: none` is the documented shape for a note in the questions list; the board
    counts it closed and so must the note, or Jan is told a card waits on him for
    "no open questions"."""
    note = _open_question_note(
        _card(
            [
                {"id": "q2", "status": "none", "text": "no open questions"},
                {"id": "q3", "status": "resolved", "text": "Which?"},
            ]
        )
    )
    assert note == ""
