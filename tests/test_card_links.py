"""A card carries its board-UI link, so no agent has to invent one.

`/boards/<board>?card=<id>` is the shape an agent writes when nothing has shown it one: a REST
path the UI does not serve, which 404s. The board UI routes on the hash. The fix is not to say
so in prose — a host in a prompt goes stale and a told string is misremembered — it is to hand
the answer over on the card.
"""

from __future__ import annotations

import asyncio
from typing import Any

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import AugmentingBackend, ChangeLog, ClaimStore, RecordingBackend
from kanban_pro.core.card_links import URL_EXT_KEY, CardLinks, card_url
from kanban_pro.domain import Board, Card, CardPatch, Column, ColumnCategory, Placement

BASE = "https://board.example:8747"
LANES = [("ready", ColumnCategory.UNSTARTED), ("running", ColumnCategory.STARTED)]


def _stack(base: str = BASE) -> CardLinks:
    store = MemoryBackend()
    inner = RecordingBackend(
        AugmentingBackend(store), ChangeLog(), "human:jan", claims=ClaimStore()
    )
    return CardLinks(inner, base)


async def _seed(
    be: CardLinks,
    *,
    title: str = "a card someone will be sent a link to",
    ext: dict[str, Any] | None = None,
) -> Card:
    board = await be.create_board(
        Board(
            id="letuska-crew",
            name="letuska-crew",
            columns=[Column(name=n, category=c) for n, c in LANES],
        )
    )
    col = next(c for c in board.columns if c.name == "running")
    card: Card = await be.create_card(
        Card(
            title=title, placements=[Placement(board_id=board.id, column_id=col.id)], ext=ext or {}
        )
    )
    return card


def test_the_link_is_the_hash_route_the_ui_actually_serves() -> None:
    assert card_url(BASE, "fw1fp69q", "letuska-crew") == (
        f"{BASE}/#board=letuska-crew&card=fw1fp69q"
    )


def test_a_card_with_no_placement_still_gets_an_openable_link() -> None:
    """`applyRoute` opens a named card with no board in the hash; a link is better than none."""
    assert card_url(BASE, "fw1fp69q") == f"{BASE}/#card=fw1fp69q"


def test_a_board_or_card_id_needing_escaping_is_escaped() -> None:
    assert card_url(BASE, "AIR-1 2", "a b") == f"{BASE}/#board=a%20b&card=AIR-1%202"


def test_every_read_path_carries_the_link() -> None:
    async def go() -> None:
        be = _stack()
        card = await _seed(be)
        want = f"{BASE}/#board=letuska-crew&card={card.id}"

        assert (await be.get_card(card.id)).ext[URL_EXT_KEY] == want
        assert (await be.list_cards("letuska-crew"))[0].ext[URL_EXT_KEY] == want

        queue = await be.list_work("human:jan")
        assert [i.card.ext[URL_EXT_KEY] for i in queue.items] == [want]

    asyncio.run(go())


def test_the_link_names_the_board_the_work_was_offered_from() -> None:
    """A card on two boards: the queue resolved which one it is offering, and that beats
    `placements[0]` — the reader lands where the work is."""

    async def go() -> None:
        be = _stack()
        card = await _seed(be)
        other = await be.create_board(
            Board(id="jan", name="jan", columns=[Column(name=n, category=c) for n, c in LANES])
        )
        col = next(c for c in other.columns if c.name == "ready")
        await be.add_placement(card.id, Placement(board_id=other.id, column_id=col.id))

        boards = {
            i.board_id: i.card.ext[URL_EXT_KEY] for i in (await be.list_work("human:jan")).items
        }
        assert boards["letuska-crew"].endswith(f"#board=letuska-crew&card={card.id}")
        assert boards["jan"].endswith(f"#board=jan&card={card.id}")

    asyncio.run(go())


def test_an_unset_base_stamps_nothing() -> None:
    """Every deployment that has never named its UI gets byte-for-byte what it had."""

    async def go() -> None:
        be = _stack(base="")
        card = await _seed(be)
        assert URL_EXT_KEY not in (await be.get_card(card.id)).ext

    asyncio.run(go())


def test_the_link_never_reaches_storage() -> None:
    """`copy_card` reads a card and creates another from it. Without the strip, one server's
    host would be persisted into a card and outlive the server. `_inner` is read directly here
    because reading back through the stack is exactly what would hide the problem."""

    async def go() -> None:
        be = _stack()
        card = await _seed(be)
        stamped = await be.get_card(card.id)

        copy = await be.create_card(
            Card(title="copy", placements=stamped.placements, ext=dict(stamped.ext))
        )
        raw = await be._inner.get_card(copy.id)
        assert URL_EXT_KEY not in raw.ext

        await be.update_card(card.id, CardPatch(ext=dict(stamped.ext)))
        raw = await be._inner.get_card(card.id)
        assert URL_EXT_KEY not in raw.ext

    asyncio.run(go())


def test_the_stamp_is_refreshed_not_trusted() -> None:
    """A card that somehow already holds the key gets this deployment's answer, not the old one."""

    async def go() -> None:
        be = _stack()
        card = await _seed(be, ext={URL_EXT_KEY: "http://elsewhere/boards/x?card=y"})
        assert (await be.get_card(card.id)).ext[URL_EXT_KEY].startswith(BASE)

    asyncio.run(go())
