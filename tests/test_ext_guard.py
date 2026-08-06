"""`ext` must be a mapping — refused at the WRITE, not discovered on a later read.

Card bcf69f40, 2026-07-28: a worker persisted the card's whole `ext` double-encoded — a JSON
string holding the object. Nothing failed at write time. Seven minutes later the board UI died,
because `list_cards` validates every card and ONE bad row 500'd `/api/boards/default`, with a
Pydantic traceback naming a card the reader had never touched.

The gap was not the patch model: `CardPatch.ext` is typed `dict | None`, so pydantic rejects a
string at the boundary. It is `model_copy(update={"ext": ...})`, which does NOT re-validate — so
anything reaching the store that way serialises cleanly and rots silently.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from kanban_pro.adapters.native import NativeStore
from kanban_pro.domain import Board, Card, Column, ColumnCategory, Placement
from kanban_pro.ports import Conflict, refuse_malformed_ext


def test_a_mapping_ext_is_accepted() -> None:
    refuse_malformed_ext({"work": {"dispatches": 1}}, where="save")
    refuse_malformed_ext({}, where="save")
    refuse_malformed_ext(None, where="save")  # "untouched", not "malformed"


@pytest.mark.parametrize(
    "bad",
    ['{"work": {"dispatches": 1}}', 42, ["work"], True],
    ids=["json-string", "int", "list", "bool"],
)
def test_a_non_mapping_ext_is_refused(bad: object) -> None:
    with pytest.raises(Conflict) as e:
        refuse_malformed_ext(bad, where="save card 'c1'")
    assert "must be an object" in str(e.value)
    assert "save card 'c1'" in str(e.value), "the refusal must name the write that did it"


def test_the_store_refuses_a_double_encoded_ext(tmp_path: Path) -> None:
    """The bcf69f40 shape, end to end: a Card carrying a serialized ext must not reach the disk.

    `model_copy` is the real-world route — it skips validation, which is exactly why the bad value
    got as far as the database last time.
    """

    async def go() -> None:
        store = await NativeStore.open(tmp_path / "k.db")
        board = await store.create_board(
            Board(name="B", columns=[Column(name="ready", category=ColumnCategory.UNSTARTED)])
        )
        card = await store.create_card(
            Card(
                title="VLM-84 Part B",
                placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
                ext={"work": {"dispatches": 1}},
            )
        )

        corrupted = card.model_copy(update={"ext": '{"work": {"dispatches": 2}}'})
        with pytest.raises(Conflict):
            await store.create_card(corrupted, overwrite=True)

        # and the card on disk is still the GOOD one — a refused write changes nothing
        reloaded = await store.get_card(card.id)
        assert reloaded.ext["work"] == {"dispatches": 1}

    asyncio.run(go())


def test_a_board_stays_listable_after_a_refused_write(tmp_path: Path) -> None:
    """The failure that actually hurt was collateral: one bad row broke the whole board read."""

    async def go() -> None:
        store = await NativeStore.open(tmp_path / "k.db")
        board = await store.create_board(
            Board(name="B", columns=[Column(name="ready", category=ColumnCategory.UNSTARTED)])
        )
        place = [Placement(board_id=board.id, column_id=board.columns[0].id)]
        good = await store.create_card(Card(title="innocent bystander", placements=place))
        victim = await store.create_card(Card(title="the one being written", placements=place))

        with pytest.raises(Conflict):
            await store.create_card(
                victim.model_copy(update={"ext": '{"work": {}}'}), overwrite=True
            )

        cards = await store.list_cards(board.id)
        assert {c.id for c in cards} == {good.id, victim.id}

    asyncio.run(go())
