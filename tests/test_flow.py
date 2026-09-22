"""Flow engine tests — per-board flow (board.flow, by column id): set_flow validation,
enforcement, force, per-card free-roam, unmodeled lanes, inline one-card flow,
list_transitions, and the delete_column cascade."""

from __future__ import annotations

import asyncio

import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import (
    FREE_ROAM,
    SCHEME_EXT_KEY,
    AugmentingBackend,
    ChangeLog,
    RecordingBackend,
)
from kanban_pro.domain import Board, BoardFlow, Card, Column, Placement
from kanban_pro.ports import Conflict


def _stack() -> tuple[RecordingBackend, ChangeLog]:
    log = ChangeLog()
    return RecordingBackend(AugmentingBackend(MemoryBackend()), log, "agent:t"), log


async def _board(be: RecordingBackend, *lanes: str) -> Board:
    return await be.create_board(Board(name="B", columns=[Column(name=n) for n in lanes]))


def _col(board: Board, name: str) -> str:
    return next(c.id for c in board.columns if c.name == name)


def _card(board: Board, lane: str, scheme: str | None = None) -> Card:
    ext = {SCHEME_EXT_KEY: scheme} if scheme else {}
    return Card(
        title="T", ext=ext, placements=[Placement(board_id=board.id, column_id=_col(board, lane))]
    )


async def _set_default_flow(be: RecordingBackend, board: Board) -> Board:
    """todo->doing, doing->{review,todo}, review->{done,doing} (staging left unmodeled)."""
    t = {
        _col(board, "todo"): [_col(board, "doing")],
        _col(board, "doing"): [_col(board, "review"), _col(board, "todo")],
        _col(board, "review"): [_col(board, "done"), _col(board, "doing")],
    }
    return await be.set_flow(board.id, BoardFlow(transitions=t))


def test_set_flow_validation() -> None:
    asyncio.run(_set_flow_validation())


async def _set_flow_validation() -> None:
    be, log = _stack()
    board = await _board(be, "todo", "doing", "done")
    # a dangling reference (column not on the board) is refused at the write
    with pytest.raises(Conflict, match="not on board"):
        await be.set_flow(board.id, BoardFlow(transitions={_col(board, "todo"): ["ghost"]}))
    # a valid flow persists on the board doc and emits a board.updated event
    saved = await be.set_flow(
        board.id, BoardFlow(transitions={_col(board, "todo"): [_col(board, "doing")]})
    )
    assert saved.flow is not None and saved.flow.transitions[_col(board, "todo")] == [
        _col(board, "doing")
    ]
    assert (await be.get_board(board.id)).flow is not None
    assert [e for e in await log.since(0) if e.entity == "board" and e.op == "updated"]


def test_enforcement_force_and_freeroam() -> None:
    asyncio.run(_enforcement())


async def _enforcement() -> None:
    be, log = _stack()
    board = await _board(be, "todo", "doing", "review", "done", "staging")
    await _set_default_flow(be, board)

    card = await be.create_card(_card(board, "todo"))
    await be.move_card(card.id, board.id, _col(board, "doing"), 0)  # todo->doing: allowed
    with pytest.raises(Conflict, match="does not allow"):
        await be.move_card(card.id, board.id, _col(board, "done"), 0)  # doing->done: denied

    # force: goes through AND the event is flagged
    await be.move_card(card.id, board.id, _col(board, "done"), 0, force=True)
    forced = [e for e in await log.since(0) if e.data.get("forced")]
    assert len(forced) == 1 and forced[0].op == "moved"

    # unmodeled endpoint: staging is named in no edge -> free both ways
    await be.move_card(card.id, board.id, _col(board, "staging"), 0)
    await be.move_card(card.id, board.id, _col(board, "todo"), 0)

    # free-roam card ignores the flow entirely
    roam = await be.create_card(_card(board, "todo", scheme=FREE_ROAM))
    await be.move_card(roam.id, board.id, _col(board, "done"), 0)


def test_no_flow_means_free() -> None:
    asyncio.run(_no_flow())


async def _no_flow() -> None:
    be, _ = _stack()  # board has no flow -> unrestricted
    board = await _board(be, "todo", "done")
    card = await be.create_card(_card(board, "todo"))
    await be.move_card(card.id, board.id, _col(board, "done"), 0)
    info = await be.transitions(card.id)
    assert info.source == "free"
    assert [o.name for o in info.options] == ["todo"]


def test_clear_flow_frees_the_board() -> None:
    asyncio.run(_clear_flow())


async def _clear_flow() -> None:
    be, _ = _stack()
    board = await _board(be, "todo", "doing", "review", "done", "staging")
    await _set_default_flow(be, board)
    await be.set_flow(board.id, BoardFlow())  # clear -> free-roam
    card = await be.create_card(_card(board, "doing"))
    await be.move_card(card.id, board.id, _col(board, "done"), 0)  # now permitted


def test_list_transitions() -> None:
    asyncio.run(_list_transitions())


async def _list_transitions() -> None:
    be, _ = _stack()
    board = await _board(be, "todo", "doing", "review", "done", "staging")
    await _set_default_flow(be, board)

    card = await be.create_card(_card(board, "doing"))
    info = await be.transitions(card.id)
    assert (info.source, info.resolved_scheme) == ("flow", "board")
    # explicit edges (review, todo) PLUS the unmodeled lane (staging, free to enter)
    assert sorted(o.name for o in info.options) == ["review", "staging", "todo"]

    parked = await be.create_card(_card(board, "staging"))
    info = await be.transitions(parked.id)  # unmodeled current column -> all moves free
    assert len(info.options) == 4 and info.note is not None

    roam = await be.create_card(_card(board, "todo", scheme=FREE_ROAM))
    info = await be.transitions(roam.id)
    assert (info.source, len(info.options)) == ("free-roam", 4)


_INLINE = {"states": ["todo", "done"], "transitions": [{"from": "todo", "to": "done"}]}


def test_inline_one_card_flow() -> None:
    asyncio.run(_inline())


async def _inline() -> None:
    be, _ = _stack()
    board = await _board(be, "todo", "doing", "review", "done")
    await _set_default_flow(be, board)
    card = await be.create_card(
        Card(
            title="T",
            ext={"kanban_pro.flow": _INLINE},
            placements=[Placement(board_id=board.id, column_id=_col(board, "todo"))],
        )
    )
    # inline allows todo->done though the board flow forbids it
    await be.move_card(card.id, board.id, _col(board, "done"), 0)
    info = await be.transitions(card.id)
    assert (info.source, info.resolved_scheme) == ("inline", "inline")
    with pytest.raises(Conflict, match="inline flow"):  # inline has no done->todo edge
        await be.move_card(card.id, board.id, _col(board, "todo"), 0)

    # malformed inline -> falls back to the board flow, flagged, never frozen
    bad = await be.create_card(
        Card(
            title="B",
            ext={"kanban_pro.flow": {"states": "nope"}},
            placements=[Placement(board_id=board.id, column_id=_col(board, "doing"))],
        )
    )
    info = await be.transitions(bad.id)
    assert info.resolved_scheme == "board"
    assert info.note is not None and "fell back" in info.note
    with pytest.raises(Conflict, match="board flow"):  # board flow forbids doing->done
        await be.move_card(bad.id, board.id, _col(board, "done"), 0)


def test_inline_flow_enforced_on_flowless_board() -> None:
    asyncio.run(_inline_no_flow())


async def _inline_no_flow() -> None:
    be, _ = _stack()  # board has no flow: free — but an inline flow still binds its card
    board = await _board(be, "todo", "doing", "done")
    card = await be.create_card(
        Card(
            title="T",
            ext={"kanban_pro.flow": _INLINE},
            placements=[Placement(board_id=board.id, column_id=_col(board, "todo"))],
        )
    )
    await be.move_card(card.id, board.id, _col(board, "done"), 0)  # inline permits
    with pytest.raises(Conflict, match="inline flow"):
        await be.move_card(card.id, board.id, _col(board, "todo"), 0)
    # a sibling card without an inline flow stays free
    free = await be.create_card(
        Card(title="F", placements=[Placement(board_id=board.id, column_id=_col(board, "done"))])
    )
    await be.move_card(free.id, board.id, _col(board, "todo"), 0)


def test_delete_column_cascades_into_flow() -> None:
    asyncio.run(_delete_column_cascade())


async def _delete_column_cascade() -> None:
    be, _ = _stack()
    board = await _board(be, "todo", "doing", "review", "done", "staging")
    await _set_default_flow(be, board)
    # deleting 'review' must strip it as both an edge source and a target
    await be.delete_column(_col(board, "review"))
    flow = (await be.get_board(board.id)).flow
    assert flow is not None
    review_id = next((c.id for c in board.columns if c.name == "review"), None)
    assert review_id not in flow.transitions  # source edge gone
    assert all(review_id not in tos for tos in flow.transitions.values())  # target refs gone
    # 'doing' kept its other edge (todo); only the review target was stripped
    assert flow.transitions[_col(board, "doing")] == [_col(board, "todo")]


# ── triage is the inbox: no assignee, no hierarchy ──────────────────────────────────────


async def _inbox_board(be: RecordingBackend) -> Board:
    from kanban_pro.domain import ColumnCategory as C

    return await be.create_board(
        Board(
            name="B",
            columns=[
                Column(name="triage", category=C.TRIAGE),
                Column(name="todo", category=C.BACKLOG),
                Column(name="ready", category=C.UNSTARTED),
            ],
        )
    )


def test_an_assigned_card_cannot_be_born_in_triage() -> None:
    async def run() -> None:
        be, _ = _stack()
        board = await _inbox_board(be)
        assigned = _card(board, "triage").model_copy(update={"assignees": ["rebaser"]})
        with pytest.raises(Conflict, match="inbox"):
            await be.create_card(assigned)
        routed = _card(board, "ready").model_copy(update={"assignees": ["rebaser"]})
        assert (await be.create_card(routed)).assignees == ["rebaser"]
        assert (await be.create_card(_card(board, "triage"))).assignees == []

    asyncio.run(run())


def test_an_inbox_card_cannot_be_assigned_or_moved_in_assigned() -> None:
    async def run() -> None:
        from kanban_pro.domain import CardPatch

        be, _ = _stack()
        board = await _inbox_board(be)
        inbox = await be.create_card(_card(board, "triage"))
        with pytest.raises(Conflict, match="inbox"):
            await be.update_card(inbox.id, CardPatch(assignees=["prepare"]))
        routed = await be.create_card(
            _card(board, "ready").model_copy(update={"assignees": ["prepare"]})
        )
        with pytest.raises(Conflict, match="inbox"):
            await be.move_card(routed.id, board.id, _col(board, "triage"), 0)
        # leaving the inbox with an assignee set on the way out is the normal promotion
        await be.update_card(inbox.id, CardPatch(assignees=[]))
        await be.move_card(inbox.id, board.id, _col(board, "ready"), 0)
        assert (await be.update_card(inbox.id, CardPatch(assignees=["prepare"]))).assignees == [
            "prepare"
        ]

    asyncio.run(run())


def test_a_parent_edge_onto_an_inbox_card_is_refused() -> None:
    async def run() -> None:
        from kanban_pro.domain import Relation, RelationKind

        be, _ = _stack()
        board = await _inbox_board(be)
        umbrella = await be.create_card(_card(board, "todo"))
        inbox = await be.create_card(_card(board, "triage"))
        with pytest.raises(Conflict, match="inbox"):
            await be.add_relation(
                Relation(kind=RelationKind.PARENT, from_card=umbrella.id, to_card=inbox.id)
            )
        await be.move_card(inbox.id, board.id, _col(board, "todo"), 0)
        rel = await be.add_relation(
            Relation(kind=RelationKind.PARENT, from_card=umbrella.id, to_card=inbox.id)
        )
        assert rel.kind == RelationKind.PARENT

    asyncio.run(run())


# ── waiting: a lane for someone outside the board, entered only with a named ask ────────


async def _waiting_board(be: RecordingBackend) -> Board:
    from kanban_pro.domain import BoardPatch
    from kanban_pro.domain import ColumnCategory as C

    board = await be.create_board(
        Board(
            name="B",
            columns=[
                Column(name="ready", category=C.UNSTARTED),
                Column(name="waiting", category=C.BACKLOG),
                Column(name="blocked", category=C.STARTED),
            ],
        )
    )
    return await be.update_board(
        board.id, BoardPatch(ext={"kanban_pro.waiting_columns": [_col(board, "waiting")]})
    )


def test_a_card_cannot_wait_on_nobody() -> None:
    async def run() -> None:
        be, _ = _stack()
        board = await _waiting_board(be)
        card = await be.create_card(_card(board, "ready"))
        with pytest.raises(Conflict, match="waiting lane"):
            await be.move_card(card.id, board.id, _col(board, "waiting"), 0)

    asyncio.run(run())


def test_a_named_ask_lets_a_card_wait_and_the_stamp_follows_it() -> None:
    async def run() -> None:
        from kanban_pro.core.work_report import record_work_report

        be, _ = _stack()
        board = await _waiting_board(be)
        card = await be.create_card(_card(board, "ready"))
        await record_work_report(
            be,
            card.id,
            "questions",
            {"id": "q1", "text": "which fields?", "for_actor": "human:ivo"},
        )
        with pytest.raises(Conflict, match="no `url`"):
            await be.move_card(card.id, board.id, _col(board, "waiting"), 0)
        await record_work_report(
            be,
            card.id,
            "questions",
            {
                "id": "q1",
                "text": "which fields?",
                "for_actor": "human:ivo",
                "url": "https://jira.example/browse/X-1?focusedCommentId=7",
            },
        )
        waiting = await be.move_card(card.id, board.id, _col(board, "waiting"), 0)
        stamp = waiting.ext["kanban_pro.waiting"]
        assert stamp["from"] == _col(board, "ready")
        assert stamp["on"] == "human:ivo" and stamp["since"]
        assert stamp["url"] == "https://jira.example/browse/X-1?focusedCommentId=7"
        back = await be.move_card(card.id, board.id, _col(board, "ready"), 0)
        assert "kanban_pro.waiting" not in (back.ext or {})

    asyncio.run(run())


def test_a_need_with_needed_from_counts_as_the_ask() -> None:
    async def run() -> None:
        from kanban_pro.core.work_report import record_work_report

        be, _ = _stack()
        board = await _waiting_board(be)
        card = await be.create_card(_card(board, "ready"))
        await record_work_report(
            be,
            card.id,
            "needs",
            {
                "id": "n1",
                "text": "the path list",
                "needed_from": "human:michal",
                "url": "https://chat.example/dm/michal/123",
            },
        )
        waiting = await be.move_card(card.id, board.id, _col(board, "waiting"), 0)
        assert waiting.ext["kanban_pro.waiting"]["on"] == "human:michal"
        assert waiting.ext["kanban_pro.waiting"]["url"] == "https://chat.example/dm/michal/123"

    asyncio.run(run())


# --- named routes: an alternative workflow on the board, chosen per card by name ---------

from kanban_pro.core import ROUTE_EXT_KEY  # noqa: E402


def _routed(board: Board, lane: str, route: str) -> Card:
    return Card(
        title="R",
        ext={ROUTE_EXT_KEY: route},
        placements=[Placement(board_id=board.id, column_id=_col(board, lane))],
    )


async def _set_short_route(be: RecordingBackend, board: Board, name: str = "short") -> Board:
    """todo->done directly; `review` shut out (a dead key: never a target, no out-edges)."""
    t = {
        _col(board, "todo"): [_col(board, "done")],
        _col(board, "review"): [],
    }
    return await be.set_route(board.id, name, BoardFlow(transitions=t))


def test_route_declared_and_enforced() -> None:
    asyncio.run(_route_enforced())


async def _route_enforced() -> None:
    be, _ = _stack()
    board = await _board(be, "todo", "doing", "review", "done")
    await _set_default_flow(be, board)
    board = await _set_short_route(be, board)
    assert set(board.routes) == {"short"}
    assert board.flow is not None and board.flow.transitions  # the default is untouched

    plain = await be.create_card(_card(board, "todo"))
    routed = await be.create_card(_routed(board, "todo", "short"))
    # the route permits todo->done; the board flow still forbids it for the plain card
    with pytest.raises(Conflict, match="board flow"):
        await be.move_card(plain.id, board.id, _col(board, "done"), 0)
    await be.move_card(routed.id, board.id, _col(board, "done"), 0)

    # a lane the route lists as a dead key cannot be entered on that route
    back = await be.create_card(_routed(board, "todo", "short"))
    with pytest.raises(Conflict, match="route 'short'"):
        await be.move_card(back.id, board.id, _col(board, "review"), 0)
    # ...but a lane the route never names stays free, exactly as on the board flow
    await be.move_card(back.id, board.id, _col(board, "doing"), 0)

    info = await be.transitions(routed.id)
    assert (info.source, info.resolved_scheme, info.route) == ("flow", "board", "short")
    info = await be.transitions(plain.id)
    assert info.route is None


def test_route_named_default_is_the_board_flow() -> None:
    asyncio.run(_route_default())


async def _route_default() -> None:
    be, _ = _stack()
    board = await _board(be, "todo", "doing", "review", "done")
    await _set_default_flow(be, board)
    card = await be.create_card(_routed(board, "todo", "default"))
    with pytest.raises(Conflict, match="board flow"):
        await be.move_card(card.id, board.id, _col(board, "done"), 0)
    assert (await be.transitions(card.id)).route is None
    with pytest.raises(Conflict, match="use set_flow"):
        await be.set_route(board.id, "default", BoardFlow())


def test_undeclared_route_moves_nothing() -> None:
    asyncio.run(_route_undeclared())


async def _route_undeclared() -> None:
    be, _ = _stack()
    board = await _board(be, "todo", "doing", "review", "done")
    await _set_default_flow(be, board)
    card = await be.create_card(_routed(board, "todo", "nope"))
    # never a silent fall back to the board flow: even the flow's own todo->doing is refused
    with pytest.raises(Conflict, match="does not declare"):
        await be.move_card(card.id, board.id, _col(board, "doing"), 0)
    info = await be.transitions(card.id)
    assert (info.route, info.options) == ("nope", [])
    assert info.note is not None and "does not declare" in info.note
    # force still moves it, as with any flow refusal
    await be.move_card(card.id, board.id, _col(board, "doing"), 0, force=True)


def test_set_route_validation_and_drop() -> None:
    asyncio.run(_route_validation())


async def _route_validation() -> None:
    be, _ = _stack()
    board = await _board(be, "todo", "doing", "done")
    with pytest.raises(Conflict, match="not on board"):
        await be.set_route(board.id, "short", BoardFlow(transitions={"b:nope": []}))
    with pytest.raises(Conflict, match="needs a name"):
        await be.set_route(board.id, "  ", BoardFlow())
    board = await be.set_route(
        board.id, "short", BoardFlow(transitions={_col(board, "todo"): [_col(board, "done")]})
    )
    assert "short" in board.routes
    board = await be.set_route(board.id, "short", None)  # {} on the tool -> None here
    assert board.routes == {}


def test_delete_column_strips_route_edges_too() -> None:
    asyncio.run(_route_cascade())


async def _route_cascade() -> None:
    be, _ = _stack()
    board = await _board(be, "todo", "doing", "review", "done")
    await _set_default_flow(be, board)
    await _set_short_route(be, board)
    review = _col(board, "review")
    await be.delete_column(review)
    board = await be.get_board(board.id)
    assert review not in board.routes["short"].transitions
    assert all(review not in t for t in board.routes["short"].transitions.values())
    assert review not in (board.flow.transitions if board.flow else {})


def test_a_child_inherits_its_parents_route_on_the_relation() -> None:
    asyncio.run(_route_inherited())


async def _route_inherited() -> None:
    from kanban_pro.domain import Relation, RelationKind

    be, _ = _stack()
    board = await _board(be, "todo", "doing", "review", "done")
    await _set_default_flow(be, board)
    await _set_short_route(be, board)
    parent = await be.create_card(_routed(board, "todo", "short"))
    child = await be.create_card(_card(board, "todo"))
    own = await be.create_card(
        Card(
            title="O",
            ext={ROUTE_EXT_KEY: "default"},
            placements=[Placement(board_id=board.id, column_id=_col(board, "todo"))],
        )
    )
    await be.add_relation(Relation(kind=RelationKind.PARENT, from_card=parent.id, to_card=child.id))
    await be.add_relation(Relation(kind=RelationKind.CHILD, from_card=own.id, to_card=parent.id))
    assert (await be.get_card(child.id)).ext[ROUTE_EXT_KEY] == "short"
    assert (await be.get_card(own.id)).ext[ROUTE_EXT_KEY] == "default"  # its own name stands
    # and the inherited route is enforced like any other
    await be.move_card(child.id, board.id, _col(board, "done"), 0)
