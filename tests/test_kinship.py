"""Board kinship — which cards are parents, which are subcards, and how the snapshot says so.

A parent and its children read as DUPLICATES on a board: the child is routinely the parent's own
title behind a `[BUILD]`/`[FIX]` prefix, so a board with a lot of breakdown looks like twice the
work it holds. The tiles can only tell them apart if the snapshot ships the kinship, so these
tests are about the snapshot's `_kin` key rather than about relations in the abstract.
"""

from __future__ import annotations

import asyncio

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.api import _attach_kinship
from kanban_pro.core import AugmentingBackend, ChangeLog, RecordingBackend
from kanban_pro.domain import Board, Card, Column, Placement, Relation, RelationKind
from kanban_pro.ports import KanbanBackend


def _stack() -> RecordingBackend:
    return RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "human:test")


async def _board(be: KanbanBackend, board_id: str) -> Board:
    return await be.create_board(Board(id=board_id, name=board_id, columns=[Column(name="todo")]))


async def _card(be: KanbanBackend, card_id: str, board: Board, title: str) -> Card:
    return await be.create_card(
        Card(
            id=card_id,
            title=title,
            placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
        )
    )


async def _kin_of(be: KanbanBackend, board_id: str) -> dict[str, dict]:
    cards = await be.list_cards(board_id)
    await _attach_kinship(be, board_id, cards)
    return {c.id: c.ext.get("_kin") for c in cards}


async def _test_a_parent_is_marked_with_its_subcard_count_and_a_child_names_its_parent() -> None:
    be = _stack()
    b = await _board(be, "b")
    await _card(be, "mum", b, "AIR-1: the bug")
    await _card(be, "kid1", b, "[BUILD] AIR-1: the bug")
    await _card(be, "kid2", b, "[FIX] AIR-1: the bug")
    for kid in ("kid1", "kid2"):
        await be.add_relation(Relation(kind=RelationKind.PARENT, from_card="mum", to_card=kid))

    kin = await _kin_of(be, "b")
    assert kin["mum"] == {"children": 2, "children_total": 2}
    assert kin["kid1"] == {"parent": "mum", "parent_on_board": True}
    assert kin["kid2"] == {"parent": "mum", "parent_on_board": True}


async def _test_the_child_relation_says_the_same_thing_from_the_other_side() -> None:
    """PARENT and CHILD are stored inverses, not two different facts. A breakdown recorded from
    the child's side must light up the same tiles as one recorded from the parent's, or which
    agent happened to write the edge would decide how the board reads."""
    be = _stack()
    b = await _board(be, "b")
    await _card(be, "mum", b, "parent")
    await _card(be, "kid", b, "child")
    await be.add_relation(Relation(kind=RelationKind.CHILD, from_card="kid", to_card="mum"))

    kin = await _kin_of(be, "b")
    assert kin["mum"] == {"children": 1, "children_total": 1}
    assert kin["kid"] == {"parent": "mum", "parent_on_board": True}


async def _test_a_child_on_another_board_is_counted_but_not_promised() -> None:
    """The tile shows what you can actually click through to. Counting an off-board child in the
    visible number would promise "2 subcards" on a board that can only show one."""
    be = _stack()
    here = await _board(be, "here")
    elsewhere = await _board(be, "elsewhere")
    await _card(be, "mum", here, "parent")
    await _card(be, "near", here, "child on this board")
    await _card(be, "far", elsewhere, "child on another board")
    for kid in ("near", "far"):
        await be.add_relation(Relation(kind=RelationKind.PARENT, from_card="mum", to_card=kid))

    kin = await _kin_of(be, "here")
    assert kin["mum"] == {"children": 1, "children_total": 2}
    # and the far child, seen from its own board, knows its parent is not there
    assert (await _kin_of(be, "elsewhere"))["far"] == {"parent": "mum", "parent_on_board": False}


async def _test_a_card_can_be_both_a_parent_and_a_subcard() -> None:
    """Breakdown nests. A middle card that got only one of its two marks would read as a leaf."""
    be = _stack()
    b = await _board(be, "b")
    for cid in ("top", "mid", "leaf"):
        await _card(be, cid, b, cid)
    await be.add_relation(Relation(kind=RelationKind.PARENT, from_card="top", to_card="mid"))
    await be.add_relation(Relation(kind=RelationKind.PARENT, from_card="mid", to_card="leaf"))

    kin = await _kin_of(be, "b")
    assert kin["mid"] == {
        "children": 1,
        "children_total": 1,
        "parent": "top",
        "parent_on_board": True,
    }


async def _test_unrelated_cards_and_other_relation_kinds_are_left_alone() -> None:
    """Only PARENT/CHILD indents a tile. `blocks` and `relates` are real edges that say nothing
    about whether this card is a piece of another card's work."""
    be = _stack()
    b = await _board(be, "b")
    for cid in ("a", "c", "lonely"):
        await _card(be, cid, b, cid)
    await be.add_relation(Relation(kind=RelationKind.BLOCKS, from_card="a", to_card="c"))
    await be.add_relation(Relation(kind=RelationKind.RELATES, from_card="a", to_card="c"))

    assert await _kin_of(be, "b") == {"a": None, "c": None, "lonely": None}


async def _test_a_backend_that_cannot_bulk_read_relations_costs_the_board_nothing() -> None:
    """Kinship is decoration. A backend with no bulk read must lose the marks, never the board —
    and must NOT be silently fallen back to a per-card loop, which on a 450-card board is 450
    queries against a snapshot that already runs one per card for comments."""

    class NoBulk:
        def __getattr__(self, name: str):
            raise AssertionError(f"nothing else should be called, got {name}")

        async def list_relations_for_board(self, board_id: str):
            raise NotImplementedError("this backend has no bulk relation read")

    cards = [Card(id="x", title="x", placements=[Placement(board_id="b", column_id="c")])]
    await _attach_kinship(NoBulk(), "b", cards)  # type: ignore[arg-type]
    assert "_kin" not in cards[0].ext


def test_a_parent_is_marked_with_its_subcard_count_and_a_child_names_its_parent() -> None:
    asyncio.run(_test_a_parent_is_marked_with_its_subcard_count_and_a_child_names_its_parent())


def test_the_child_relation_says_the_same_thing_from_the_other_side() -> None:
    asyncio.run(_test_the_child_relation_says_the_same_thing_from_the_other_side())


def test_a_child_on_another_board_is_counted_but_not_promised() -> None:
    asyncio.run(_test_a_child_on_another_board_is_counted_but_not_promised())


def test_a_card_can_be_both_a_parent_and_a_subcard() -> None:
    asyncio.run(_test_a_card_can_be_both_a_parent_and_a_subcard())


def test_unrelated_cards_and_other_relation_kinds_are_left_alone() -> None:
    asyncio.run(_test_unrelated_cards_and_other_relation_kinds_are_left_alone())


def test_a_backend_that_cannot_bulk_read_relations_costs_the_board_nothing() -> None:
    asyncio.run(_test_a_backend_that_cannot_bulk_read_relations_costs_the_board_nothing())
