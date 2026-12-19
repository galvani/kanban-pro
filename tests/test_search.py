"""Cross-board search — `GET /api/search`.

The feature exists because the board UI could only answer "what is in this lane": with nine
boards, finding a card meant opening each one and reading it. These tests pin the three things
that make the answer usable rather than merely present — that it RANKS (an id beats a title
beats a spec), that it crosses boards, and that it never crosses a board SCOPE.
"""

from __future__ import annotations

import asyncio

import httpx

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.api import create_app
from kanban_pro.core import (
    ActorPolicyBackend,
    AugmentingBackend,
    BoardScopeBackend,
    ChangeLog,
    RecordingBackend,
)
from kanban_pro.domain import Board, Card, Column, Placement
from kanban_pro.ports import KanbanBackend


def _client(backend: KanbanBackend) -> httpx.AsyncClient:
    app = create_app(backend=backend, profile="memory", actor="human:test")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def _world() -> RecordingBackend:
    """Two boards, and cards that collide on the same word in different fields."""
    store = MemoryBackend()
    lanes: dict[str, str] = {}
    for name in ("default", "verde"):
        board = await store.create_board(Board(id=name, name=name, columns=[Column(name="todo")]))
        lanes[name] = board.columns[0].id

    async def card(cid: str, board: str, title: str, desc: str = "", **kw: object) -> None:
        await store.create_card(
            Card(
                id=cid,
                title=title,
                description=desc or None,
                placements=[Placement(board_id=board, column_id=lanes[board])],
                **kw,  # type: ignore[arg-type]
            )
        )

    await card("AIR-2915", "default", "Hydration mismatch in the review list")
    await card("c-title", "default", "Rework the hydration guard")
    await card("c-spec", "verde", "Nothing to do with it", "the hydration story, told at length")
    await card("c-far", "verde", "Teach verde to sweep the board every morning")
    await card("c-gone", "verde", "Retired hydration experiment", archived=True)
    return RecordingBackend(AugmentingBackend(store), ChangeLog(), "human:test")


def test_ranks_id_over_title_over_spec() -> None:
    asyncio.run(_ranks_id_over_title_over_spec())


async def _ranks_id_over_title_over_spec() -> None:
    backend = await _world()
    async with _client(backend) as client:
        d = (await client.get("/api/search", params={"q": "hydration"})).json()
        assert [r["id"] for r in d["rows"]] == ["AIR-2915", "c-title", "c-spec"]
        assert [r["matched"] for r in d["rows"]] == ["title", "title", "spec"]
        # a spec-only hit must SHOW why it is in the list, or the row looks like a bug
        assert "hydration story" in d["rows"][-1]["snippet"]
        assert d["boards"] == 2

        # an exact id is the strongest signal there is: typing one goes straight to that card
        d = (await client.get("/api/search", params={"q": "AIR-2915"})).json()
        assert [r["id"] for r in d["rows"]] == ["AIR-2915"]
        assert d["rows"][0]["matched"] == "id"


def test_crosses_boards_and_reports_where() -> None:
    asyncio.run(_crosses_boards_and_reports_where())


async def _crosses_boards_and_reports_where() -> None:
    backend = await _world()
    async with _client(backend) as client:
        d = (await client.get("/api/search", params={"q": "sweep"})).json()
        assert len(d["rows"]) == 1
        row = d["rows"][0]
        # the row has to carry its own board: the UI switches boards before opening the card,
        # because the detail panel's legal moves are board-scoped
        assert (row["id"], row["board_id"], row["board"], row["lane"]) == (
            "c-far",
            "verde",
            "verde",
            "todo",
        )


def test_all_terms_must_match() -> None:
    asyncio.run(_all_terms_must_match())


async def _all_terms_must_match() -> None:
    backend = await _world()
    async with _client(backend) as client:
        # "hydration" alone hits three cards; adding a word that only one of them carries must
        # NARROW the list. OR-ing the terms would rank a one-word match above the two-word one.
        d = (await client.get("/api/search", params={"q": "hydration guard"})).json()
        assert [r["id"] for r in d["rows"]] == ["c-title"]

        d = (await client.get("/api/search", params={"q": "hydration nonesuch"})).json()
        assert d["rows"] == []
        assert d["scanned"] > 0  # it looked; it did not find

        # a blank query is not a request to list everything
        assert (await client.get("/api/search", params={"q": "   "})).json()["rows"] == []


def test_archived_only_when_nothing_live_matches() -> None:
    asyncio.run(_archived_only_when_nothing_live_matches())


async def _archived_only_when_nothing_live_matches() -> None:
    backend = await _world()
    async with _client(backend) as client:
        # "hydration" matches live cards, so the archived one stays out of the way
        d = (await client.get("/api/search", params={"q": "hydration"})).json()
        assert "c-gone" not in [r["id"] for r in d["rows"]]
        assert d["archived_only"] is False

        # ...but a query only an archived card answers falls back rather than saying "nothing"
        d = (await client.get("/api/search", params={"q": "experiment"})).json()
        assert [r["id"] for r in d["rows"]] == ["c-gone"]
        assert d["archived_only"] is True
        assert d["rows"][0]["archived"] is True


def test_scope_confines_the_search() -> None:
    asyncio.run(_scope_confines_the_search())


async def _scope_confines_the_search() -> None:
    """A confined connection must not be able to search its way out of its boards.

    This is the whole reason the scan walks `list_boards`/`list_cards` on the CALLER's backend
    instead of going straight at the store: BoardScopeBackend already filters those, so the
    confinement holds without search knowing that scopes exist.
    """
    backend = await _world()
    scoped = BoardScopeBackend(ActorPolicyBackend(backend, "agent:verde"), frozenset({"verde"}))
    async with _client(scoped) as client:
        d = (await client.get("/api/search", params={"q": "hydration"})).json()
        assert [r["id"] for r in d["rows"]] == ["c-spec"]  # the two `default` cards are invisible
        assert d["boards"] == 1

        # not even by its exact id, which is the one string that would otherwise walk straight in
        assert (await client.get("/api/search", params={"q": "AIR-2915"})).json()["rows"] == []
