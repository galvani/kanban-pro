"""Move guards: force through a routed stack, the self-graded close, and open children."""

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
    Relation,
    RelationKind,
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


def test_late_self_graded_check_cannot_close_a_card() -> None:
    asyncio.run(_late_self_graded())


async def _late_self_graded() -> None:
    world = World()
    verde, prepare = world.as_("agent:verde"), world.as_("verde:prepare")
    board = await _board(verde)
    card = await _card(verde, board, "running")
    await _work(prepare, card.id)
    await _check(verde, card.id, "routed-to-build")
    await _pass(verde, card.id, "routed-to-build")
    with pytest.raises(Conflict, match=r"declared and passed.*routed-to-build.*verde:prepare"):
        await verde.move_card(card.id, board.id, _col(board, "done"), 0)
    await verde.move_card(card.id, board.id, _col(board, "done"), 0, force=True)


def test_prepare_shape_closes() -> None:
    asyncio.run(_prepare_shape())


async def _prepare_shape() -> None:
    world = World()
    prepare, builder = world.as_("verde:prepare"), world.as_("verde:builder")
    board = await _board(prepare)
    card = await _card(prepare, board, "running")
    await declare_checks(
        prepare,
        card.id,
        [
            {"key": "spec-written", "text": "spec"},
            {"key": "plan-complete", "text": "plan"},
            {"key": "tests", "text": "suite green"},
        ],
    )
    await _pass(prepare, card.id, "spec-written")
    await _pass(prepare, card.id, "plan-complete")
    await builder.claim_card(card.id)
    await _pass(builder, card.id, "tests")
    await builder.release_claim(card.id)
    await builder.move_card(card.id, board.id, _col(board, "done"), 0)


def test_contract_declared_before_the_work_closes() -> None:
    asyncio.run(_declared_at_mint())


async def _declared_at_mint() -> None:
    world = World()
    verde, prepare = world.as_("agent:verde"), world.as_("verde:prepare")
    board = await _board(verde)
    card = await _card(verde, board, "running")
    await _check(verde, card.id, "delivered")
    await _work(prepare, card.id)
    await _pass(verde, card.id, "delivered")
    await verde.move_card(card.id, board.id, _col(board, "done"), 0)


def test_late_self_graded_check_into_a_lane_that_is_not_done() -> None:
    asyncio.run(_rebaser_shape())


async def _rebaser_shape() -> None:
    world = World()
    rebaser, prepare = world.as_("agent:rebaser"), world.as_("agent:prepare")
    board = await _board(rebaser)
    card = await _card(rebaser, board, "running")
    await _work(prepare, card.id)
    await _check(rebaser, card.id, "child-pushed")
    await _pass(rebaser, card.id, "child-pushed")
    await rebaser.move_card(card.id, board.id, _col(board, "waiting-for-mr"), 0)


# --- open children -------------------------------------------------------------------------


def test_parent_cannot_close_over_an_open_child() -> None:
    asyncio.run(_open_child())


async def _open_child() -> None:
    world = World()
    be = world.as_("human:jan")
    board = await _board(be)
    parent = await _card(be, board, "running", "parent")
    kid = await _card(be, board, "running", "kid")
    other = await _card(be, board, "running", "other")
    await be.add_relation(Relation(kind=RelationKind.PARENT, from_card=parent.id, to_card=kid.id))
    await be.add_relation(Relation(kind=RelationKind.CHILD, from_card=other.id, to_card=parent.id))
    await _check(world.as_("agent:spec"), parent.id, "ok")
    await _pass(be, parent.id, "ok")
    with pytest.raises(Conflict, match=rf"{kid.id}.*{other.id}|{other.id}.*{kid.id}"):
        await be.move_card(parent.id, board.id, _col(board, "done"), 0)
    await be.move_card(kid.id, board.id, _col(board, "wont-do"), 0)
    with pytest.raises(Conflict, match=other.id):
        await be.move_card(parent.id, board.id, _col(board, "done"), 0)
    await be.move_card(parent.id, board.id, _col(board, "done"), 0, force=True)
    await be.move_card(parent.id, board.id, _col(board, "running"), 0, force=True)
    await _check(world.as_("agent:spec"), other.id, "ok")
    await _pass(be, other.id, "ok")
    await be.move_card(other.id, board.id, _col(board, "done"), 0)
    await be.move_card(parent.id, board.id, _col(board, "done"), 0)


def test_an_open_parent_does_not_hold_its_child() -> None:
    asyncio.run(_child_closes())


async def _child_closes() -> None:
    world = World()
    be = world.as_("human:jan")
    board = await _board(be)
    parent = await _card(be, board, "running", "parent")
    kid = await _card(be, board, "running", "kid")
    await be.add_relation(Relation(kind=RelationKind.PARENT, from_card=parent.id, to_card=kid.id))
    await _check(world.as_("agent:spec"), kid.id, "ok")
    await _pass(be, kid.id, "ok")
    await be.move_card(kid.id, board.id, _col(board, "done"), 0)
