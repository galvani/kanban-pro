"""A forced move survives a routed stack."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import AugmentingBackend, ChangeLog, RecordingBackend
from kanban_pro.core.actor_policy import ActorPolicyBackend
from kanban_pro.core.checks import declare_checks, record_check_result
from kanban_pro.core.routing import RoutingBackend
from kanban_pro.core.verification import CHECK_GATE_EXT_KEY
from kanban_pro.core.work import ClaimStore
from kanban_pro.domain import (
    Board,
    BoardFlow,
    BoardPatch,
    Card,
    Column,
    ColumnCategory,
    Placement,
)
from kanban_pro.ports import Conflict


class World:
    def __init__(self, routed: bool = False) -> None:
        inner: Any = AugmentingBackend(MemoryBackend())
        self.inner = RoutingBackend(inner, []) if routed else inner
        self.log = ChangeLog()
        self.claims = ClaimStore()

    def as_(self, actor: str) -> ActorPolicyBackend:
        rec = RecordingBackend(self.inner, self.log, actor, claims=self.claims)
        return ActorPolicyBackend(rec, actor)


async def _board(be: Any) -> Board:
    board: Board = await be.create_board(
        Board(
            name="B",
            columns=[
                Column(name="todo", category=ColumnCategory.BACKLOG),
                Column(name="running", category=ColumnCategory.STARTED),
                Column(name="waiting-for-mr", category=ColumnCategory.STARTED),
                Column(name="done", category=ColumnCategory.DONE),
                Column(name="wont-do", category=ColumnCategory.CANCELED),
            ],
        )
    )
    col = {c.name: c.id for c in board.columns}
    await be.update_board(
        board.id,
        BoardPatch(ext={CHECK_GATE_EXT_KEY: [col["waiting-for-mr"], col["done"]]}),
    )
    fresh: Board = await be.get_board(board.id)
    return fresh


def _col(board: Board, name: str) -> str:
    return next(c.id for c in board.columns if c.name == name)


async def _card(be: Any, board: Board, lane: str = "todo", title: str = "T") -> Card:
    card: Card = await be.create_card(
        Card(title=title, placements=[Placement(board_id=board.id, column_id=_col(board, lane))])
    )
    return card


async def _work(be: Any, card_id: str) -> None:
    await be.claim_card(card_id)
    await be.release_claim(card_id)


async def _check(be: Any, card_id: str, key: str) -> None:
    await declare_checks(be, card_id, [{"key": key, "text": f"{key} holds"}])


async def _pass(be: Any, card_id: str, key: str) -> None:
    await record_check_result(be, card_id, key, "passed", f"$ verify {key}\nok")


# --- force ---------------------------------------------------------------------------------


def test_force_crosses_a_missing_edge_on_a_routed_stack() -> None:
    asyncio.run(_force_routed())


async def _force_routed() -> None:
    world = World(routed=True)
    be = world.as_("agent:t")
    board = await _board(be)
    await be.set_flow(
        board.id,
        BoardFlow(
            transitions={
                _col(board, "running"): [_col(board, "todo")],
                _col(board, "todo"): [_col(board, "wont-do")],
            }
        ),
    )
    card = await _card(be, board, "running")
    with pytest.raises(Conflict, match="does not allow"):
        await be.move_card(card.id, board.id, _col(board, "wont-do"), 0)
    moved = await be.move_card(card.id, board.id, _col(board, "wont-do"), 0, force=True)
    assert moved.placements[0].column_id == _col(board, "wont-do")
    last = (await world.log.since(0, limit=1000))[-1]
    assert (last.op, last.data.get("forced")) == ("moved", True)


# --- the self-graded close -----------------------------------------------------------------
