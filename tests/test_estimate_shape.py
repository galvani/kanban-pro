"""An estimate is stored in one shape however its writer spelled the figures."""

from __future__ import annotations

import asyncio

import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import AugmentingBackend, ChangeLog, RecordingBackend
from kanban_pro.core.protected import internal_write
from kanban_pro.core.work_report import canonical_estimate, record_work_report
from kanban_pro.domain import Board, Card, CardPatch, Column, Placement

CANONICAL = {
    "prepare_min": 15,
    "chain_min": 40,
    "chain_runs": 2,
    "reserve_min": 19,
    "reserve_pct": 35,
    "remaining_min": 59,
    "total_min": 74,
}


@pytest.mark.parametrize(
    "written",
    [
        {"effort": dict(CANONICAL)},
        {
            "effort": {
                "prepare_minutes_spent": 15,
                "chain_minutes": 40,
                "chain_runs": 2,
                "reserve_percent": 35,
                "reserve_minutes": 19,
                "remaining_minutes": 59,
                "total_minutes": 74,
            }
        },
        {
            "effort_prepare_min": 15,
            "effort_chain_min": 40,
            "effort_chain_runs": 2,
            "effort_reserve_min": 19,
            "effort_reserve_pct": 35,
            "effort_remaining_min": 59,
            "effort_total_min": 74,
        },
        {
            "spent_so_far_min": 15,
            "chain_min": 40,
            "chain_worker_runs": 2,
            "reserve_min": 19,
            "reserve_pct": 35,
            "still_ahead_min": 59,
            "total_min": 74,
        },
        {
            "effort_minutes": {
                "prepare": 15,
                "chain": 40,
                "chain_runs": 2,
                "reserve": 19,
                "reserve_pct": 35,
                "remaining": 59,
                "total": 74,
            }
        },
        {
            "effort": {"chain_min": "40", "total_min": "74.0"},
            "prepare_min": 15,
            "reserve_minutes": 19,
            "reserve_percent": 35,
            "remaining_min": 59,
            "chain_runs": 2,
        },
    ],
)
def test_every_spelling_lands_under_effort_with_one_name_each(written: dict) -> None:
    estimate = {"size": "S", **written, "confidence": "medium"}
    assert canonical_estimate(estimate) == {
        "size": "S",
        "effort": CANONICAL,
        "confidence": "medium",
    }


def test_prose_and_unknown_keys_stay_where_they_were() -> None:
    estimate = {
        "size": "M",
        "working_set": "5 files",
        "effort": {"chain_min": 30, "chain_detail": "two runs, one review", "total_min": 54},
        "effort_note": "reserve = 35% at medium confidence",
        "effort_total_min_previous": 60,
        "confidence": "medium",
    }
    assert canonical_estimate(estimate) == {
        "size": "M",
        "working_set": "5 files",
        "effort": {"chain_min": 30, "total_min": 54, "chain_detail": "two runs, one review"},
        "effort_note": "reserve = 35% at medium confidence",
        "effort_total_min_previous": 60,
        "confidence": "medium",
    }


def test_a_figure_that_is_not_a_number_is_left_alone() -> None:
    estimate = {"effort": {"chain_min": "about forty", "total_min": 74}}
    assert canonical_estimate(estimate) == {"effort": {"total_min": 74, "chain_min": "about forty"}}


def test_a_string_estimate_or_a_string_effort_is_untouched() -> None:
    assert canonical_estimate("~2h") == "~2h"
    prose = {"size": "S", "effort": "about two hours"}
    assert canonical_estimate(prose) == prose


def test_the_canonical_shape_is_a_fixed_point() -> None:
    once = canonical_estimate({"size": "S", "effort_minutes": {"chain": 40, "total": 74}})
    assert canonical_estimate(once) == once


def _stack() -> RecordingBackend:
    return RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "human:test")


async def _card(backend: RecordingBackend) -> Card:
    board = await backend.create_board(Board(name="B", columns=[Column(name="todo")]))
    return await backend.create_card(
        Card(title="T", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )


def test_record_work_report_stores_the_estimate_canonically() -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        card = await record_work_report(
            backend,
            card.id,
            "estimate",
            {"size": "S", "chain_minutes": 40, "total_minutes": 74, "confidence": "high"},
        )
        assert card.ext["work_report"]["estimate"] == {
            "size": "S",
            "confidence": "high",
            "effort": {"chain_min": 40, "total_min": 74},
        }

    asyncio.run(run())


def test_any_later_write_brings_a_stored_estimate_into_shape() -> None:
    async def run() -> None:
        backend = _stack()
        card = await _card(backend)
        with internal_write():
            await backend.update_card(
                card.id,
                CardPatch(
                    ext={"work_report": {"estimate": {"effort_chain_min": 40, "total_min": 74}}}
                ),
            )
        card = await record_work_report(backend, card.id, "about", {"text": "a bug"})
        assert card.ext["work_report"]["estimate"] == {"effort": {"chain_min": 40, "total_min": 74}}

    asyncio.run(run())
