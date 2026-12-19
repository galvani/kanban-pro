"""Per-card waits: validation refusals, stamping, change-log events, idempotency, listing."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import AugmentingBackend, ChangeLog, ClaimStore, RecordingBackend
from kanban_pro.core import waits as w
from kanban_pro.domain import Board, Card, CardPatch, Column, ColumnCategory, Placement
from kanban_pro.ports import Conflict


def _stack(actor: str = "agent:prepare") -> RecordingBackend:
    return RecordingBackend(
        AugmentingBackend(MemoryBackend()), ChangeLog(), actor, claims=ClaimStore()
    )


async def _board(be: RecordingBackend, name: str = "B") -> Board:
    return await be.create_board(
        Board(
            name=name,
            columns=[
                Column(name="todo"),
                Column(name="done", category=ColumnCategory.DONE),
            ],
        )
    )


async def _card(be: RecordingBackend, board: Board, title: str = "T") -> Card:
    return await be.create_card(
        Card(title=title, placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )


def _in(days: float = 6) -> str:
    return w.format_utc(datetime.now(UTC) + timedelta(days=days))


def _wait(card: str, **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "for": [{"type": "card_in_lane", "card": card, "lane": "done"}],
        "then": {"kind": "assign", "role": "prepare"},
        "deadline": _in(),
    }
    return {**base, **over}


def run(fn: Callable[[RecordingBackend, Board, Card], Awaitable[None]]) -> None:
    async def go() -> None:
        be = _stack()
        board = await _board(be)
        card = await _card(be, board)
        await fn(be, board, card)

    asyncio.run(go())


async def _wait_events(be: RecordingBackend) -> list[Any]:
    return [e for e in await be.changelog.since(0, limit=500) if e.entity == "wait"]


REFUSALS: list[tuple[str, Callable[[str], dict[str, Any]], str]] = [
    (
        "unknown condition type",
        lambda c: _wait(c, **{"for": [{"type": "moon_phase", "card": c}]}),
        "unknown condition type",
    ),
    (
        "unknown condition field",
        lambda c: _wait(c, **{"for": [{"type": "card_archived", "card": c, "extra": 1}]}),
        "unknown field",
    ),
    (
        "missing deadline",
        lambda c: {k: v for k, v in _wait(c).items() if k != "deadline"},
        "deadline",
    ),
    ("past deadline", lambda c: _wait(c, deadline=_in(-1)), "past"),
    ("over 90 days", lambda c: _wait(c, deadline=_in(91)), "90 days"),
    ("unknown action kind", lambda c: _wait(c, then={"kind": "explode"}), "unknown action kind"),
    (
        "unknown action field",
        lambda c: _wait(c, then={"kind": "assign", "role": "x", "q": 1}),
        "unknown field",
    ),
    (
        "lane not on the board",
        lambda c: _wait(c, **{"for": [{"type": "card_in_lane", "card": c, "lane": "nowhere"}]}),
        "not a lane",
    ),
    (
        "move to a lane not on the board",
        lambda c: _wait(c, then={"kind": "move", "lane": "nowhere"}),
        "not a lane",
    ),
    (
        "unknown card",
        lambda c: _wait(c, **{"for": [{"type": "card_archived", "card": "nope-1"}]}),
        "does not exist",
    ),
    (
        "bad ticket",
        lambda c: _wait(c, **{"for": [{"type": "ticket_commented", "ticket": "air-1"}]}),
        "AIR-3161",
    ),
    (
        "bad iid",
        lambda c: _wait(c, **{"for": [{"type": "mr_merged", "project": "a/b", "iid": 0}]}),
        "positive integer",
    ),
    ("no conditions", lambda c: _wait(c, **{"for": []}), "1 to 8"),
    (
        "too many conditions",
        lambda c: _wait(c, **{"for": [{"type": "card_archived", "card": c}] * 9}),
        "limit is 8",
    ),
    ("note too long", lambda c: _wait(c, note="x" * 301), "limit is 300"),
    (
        "ask_jan too long",
        lambda c: _wait(c, then={"kind": "ask_jan", "text": "x" * 501}),
        "limit is 500",
    ),
    (
        "comment too long",
        lambda c: _wait(c, then={"kind": "comment", "text": "x" * 2001}),
        "limit is 2000",
    ),
    ("unknown wait field", lambda c: _wait(c, state="fired"), "unknown field"),
]


@pytest.mark.parametrize(("label", "build", "message"), REFUSALS, ids=[r[0] for r in REFUSALS])
def test_add_wait_refuses(label: str, build: Callable[[str], dict[str, Any]], message: str) -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        with pytest.raises(Conflict, match=message):
            await w.add_wait(be, card.id, build(card.id))
        assert w.open_waits(await be.get_card(card.id)) == []

    run(body)


def _chain(card: str, links: int) -> dict[str, Any]:
    inner: dict[str, Any] = _wait(card)
    for _ in range(links):
        inner = _wait(card, then={"kind": "wait", **inner})
    return inner


def test_nesting_limit() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        await w.add_wait(be, card.id, _chain(card.id, 3))
        with pytest.raises(Conflict, match="nest at most 3"):
            await w.add_wait(be, card.id, _chain(card.id, 4))

    run(body)


def test_nested_wait_is_validated_like_a_top_level_one() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        bad = _wait(card.id, then={"kind": "wait", **_wait(card.id, deadline=_in(-1))})
        with pytest.raises(Conflict, match="past"):
            await w.add_wait(be, card.id, bad)

    run(body)


def test_twenty_open_waits_then_refused() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        for _ in range(20):
            await w.add_wait(be, card.id, _wait(card.id))
        with pytest.raises(Conflict, match="20 open waits"):
            await w.add_wait(be, card.id, _wait(card.id))
        first = w.open_waits(await be.get_card(card.id))[0]["id"]
        await w.cancel_wait(be, card.id, first, "room")
        await w.add_wait(be, card.id, _wait(card.id))

    run(body)


def test_category_lane_and_cross_board_lane() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        other_board = await be.create_board(Board(name="O", columns=[Column(name="review")]))
        other = await _card(be, other_board, "other")
        ok = _wait(
            card.id, **{"for": [{"type": "card_in_lane", "card": other.id, "lane": "review"}]}
        )
        await w.add_wait(be, card.id, ok)
        await w.add_wait(
            be,
            card.id,
            _wait(
                card.id,
                **{"for": [{"type": "card_in_lane", "card": card.id, "lane": "category:done"}]},
            ),
        )
        with pytest.raises(Conflict, match="not a lane"):
            await w.add_wait(
                be,
                card.id,
                _wait(
                    card.id, **{"for": [{"type": "card_in_lane", "card": other.id, "lane": "done"}]}
                ),
            )
        with pytest.raises(Conflict, match="not a lane"):
            await w.add_wait(
                be,
                card.id,
                _wait(
                    card.id,
                    **{
                        "for": [{"type": "card_in_lane", "card": card.id, "lane": "category:bogus"}]
                    },
                ),
            )

    run(body)


def test_self_reference_and_every_external_condition_are_accepted() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        conditions = [
            {"type": "card_in_lane", "card": card.id, "lane": "done"},
            {"type": "check_passed", "card": card.id, "key": "tests"},
            {"type": "question_answered", "card": card.id, "question": "q2"},
            {"type": "card_archived", "card": card.id},
            {"type": "ticket_commented", "ticket": "AIR-3161", "by": "Jan"},
            {"type": "ticket_status", "ticket": "AIR-3161", "category": "done"},
            {"type": "mr_merged", "project": "grp/repo", "iid": 12},
            {"type": "commit_landed", "card": card.id},
            {"type": "jay_note", "card": card.id},
        ]
        stored = await w.add_wait(be, card.id, _wait(card.id, **{"for": conditions[:8]}))
        assert len(stored["for"]) == 8
        await w.add_wait(be, card.id, _wait(card.id, **{"for": conditions[8:]}))

    run(body)


def test_stamping_and_stored_shape() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        stored = await w.add_wait(
            be,
            card.id,
            _wait(
                card.id,
                note="  waiting for review  ",
                on_deadline={"kind": "ask_jan", "text": "still stuck?"},
            ),
        )
        assert stored["id"].startswith("w-") and len(stored["id"]) == 8
        assert stored["id"][2:].isalnum() and stored["id"] == stored["id"].lower()
        assert stored["by"] == "agent:prepare"
        assert stored["state"] == "open" and stored["met"] == []
        assert stored["resolved_at"] is None and stored["resolution"] is None
        assert stored["note"] == "waiting for review"
        assert stored["at"].endswith("Z") and stored["deadline"].endswith("Z")
        assert (await be.get_card(card.id)).ext[w.WAITS_EXT_KEY] == [stored]

    run(body)


def test_naive_and_offset_deadlines() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        naive = (datetime.now(UTC) + timedelta(days=2)).replace(tzinfo=None).isoformat()
        with pytest.raises(Conflict, match="no timezone"):
            await w.add_wait(be, card.id, _wait(card.id, deadline=naive))
        offset = (
            (datetime.now(UTC) + timedelta(days=2))
            .astimezone(timezone(timedelta(hours=2)))
            .isoformat()
        )
        stored = await w.add_wait(be, card.id, _wait(card.id, deadline=offset))
        assert stored["deadline"].endswith("Z")

    run(body)


def test_the_ext_key_is_protected() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        with pytest.raises(Conflict, match="add_wait"):
            await be.update_card(card.id, CardPatch(ext={w.WAITS_EXT_KEY: []}))
        with pytest.raises(Conflict, match="add_wait"):
            await be.create_card(
                Card(
                    title="forged",
                    ext={w.WAITS_EXT_KEY: []},
                    placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
                )
            )

    run(body)


def test_each_operation_appends_its_change_log_event() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        conds = [
            {"type": "card_in_lane", "card": card.id, "lane": "done"},
            {"type": "jay_note", "card": card.id},
        ]
        a = await w.add_wait(be, card.id, _wait(card.id, **{"for": conds}))
        b = await w.add_wait(be, card.id, _wait(card.id))
        c = await w.add_wait(be, card.id, _wait(card.id))
        await w.mark_wait_met(be, card.id, a["id"], 1, "evt-7")
        await w.cancel_wait(be, card.id, b["id"], "not needed")
        await w.resolve_wait(be, card.id, a["id"], "fired", "all conditions held")
        await w.resolve_wait(be, card.id, c["id"], "expired", "deadline passed")
        events = await _wait_events(be)
        assert [e.op for e in events] == [
            "added",
            "added",
            "added",
            "met",
            "cancelled",
            "fired",
            "expired",
        ]
        for e in events:
            assert e.entity_id == card.id and e.board_id == board.id
            assert e.actor == "agent:prepare" and e.kind == f"wait.{e.op}"
            assert e.data["card_id"] == card.id and e.data["wait"]["id"] == e.data["wait_id"]
        met = events[3]
        assert met.data["wait"]["met"] == [1] and met.data["event_id"] == "evt-7"
        assert events[4].data["wait"]["state"] == "cancelled"
        assert events[4].data["wait"]["resolution"] == "not needed"
        assert events[5].data["wait"]["state"] == "fired" and events[5].data["wait"]["resolved_at"]
        assert events[6].data["wait"]["state"] == "expired"

    run(body)


def test_mark_met_is_idempotent_and_refuses_board_state() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        conds = [
            {"type": "card_archived", "card": card.id},
            {"type": "mr_merged", "project": "a/b", "iid": 3},
        ]
        wait = await w.add_wait(be, card.id, _wait(card.id, **{"for": conds}))
        with pytest.raises(Conflict, match="board-state"):
            await w.mark_wait_met(be, card.id, wait["id"], 0)
        with pytest.raises(Conflict, match="invalid"):
            await w.mark_wait_met(be, card.id, wait["id"], 5)
        first = await w.mark_wait_met(be, card.id, wait["id"], 1, "e1")
        again = await w.mark_wait_met(be, card.id, wait["id"], 1, "e2")
        assert first["met"] == again["met"] == [1]
        assert [e.op for e in await _wait_events(be)] == ["added", "met"]
        await w.cancel_wait(be, card.id, wait["id"], "done")
        with pytest.raises(Conflict, match="open wait"):
            await w.mark_wait_met(be, card.id, wait["id"], 1)

    run(body)


def test_resolve_is_idempotent_and_only_from_open() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        wait = await w.add_wait(be, card.id, _wait(card.id))
        with pytest.raises(Conflict, match="fired.*expired"):
            await w.resolve_wait(be, card.id, wait["id"], "open", "x")
        with pytest.raises(Conflict, match="no wait"):
            await w.resolve_wait(be, card.id, "w-zzzzzz", "fired", "x")
        one = await w.resolve_wait(be, card.id, wait["id"], "fired", "ran")
        two = await w.resolve_wait(be, card.id, wait["id"], "fired", "ran again")
        assert one == two and two["resolution"] == "ran"
        with pytest.raises(Conflict, match="already fired"):
            await w.resolve_wait(be, card.id, wait["id"], "expired", "late")
        with pytest.raises(Conflict, match="already fired"):
            await w.cancel_wait(be, card.id, wait["id"], "late")
        assert [e.op for e in await _wait_events(be)] == ["added", "fired"]

    run(body)


def test_cancel_twice_is_idempotent() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        wait = await w.add_wait(be, card.id, _wait(card.id))
        await w.cancel_wait(be, card.id, wait["id"], "r")
        await w.cancel_wait(be, card.id, wait["id"], "r")
        assert [e.op for e in await _wait_events(be)] == ["added", "cancelled"]

    run(body)


def test_idempotency_key_replays_add() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        one = await w.add_wait(be, card.id, _wait(card.id), idempotency_key="k1")
        two = await w.add_wait(be, card.id, _wait(card.id), idempotency_key="k1")
        assert one == two
        assert len(w.open_waits(await be.get_card(card.id))) == 1

    run(body)


def test_list_open_waits_across_boards() -> None:
    async def body(be: RecordingBackend, board: Board, card: Card) -> None:
        other_board = await _board(be, "Other")
        other = await _card(be, other_board, "o")
        a = await w.add_wait(be, card.id, _wait(card.id))
        gone = await w.add_wait(be, card.id, _wait(card.id))
        await w.cancel_wait(be, card.id, gone["id"], "r")
        b = await w.add_wait(be, other.id, _wait(other.id))
        done = await w.add_wait(be, other.id, _wait(other.id))
        await w.resolve_wait(be, other.id, done["id"], "fired", "ok")

        every = await w.list_open_waits(be)
        assert {(r["card_id"], r["board_id"], r["wait"]["id"]) for r in every} == {
            (card.id, board.id, a["id"]),
            (other.id, other_board.id, b["id"]),
        }
        only = await w.list_open_waits(be, other_board.id)
        assert [(r["card_id"], r["wait"]["id"]) for r in only] == [(other.id, b["id"])]

    run(body)


def test_pure_validators_do_not_touch_a_backend() -> None:
    now = datetime.now(UTC)
    shape = w.validate_wait_shape(_wait("c1"), now)
    assert shape["note"] is None and shape["on_deadline"] is None
    before = deepcopy(shape)
    assert w.collect_references(shape) == ({"c1"}, {("c1", "done")}, set())
    assert shape == before
    assert w.new_wait_id({"w-aaaaaa"}) != "w-aaaaaa"
