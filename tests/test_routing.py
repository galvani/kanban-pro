"""RoutingBackend — per-board adapter routing under one shared change-log.

No network, ever: the routed side is a `FakeRemoteAdapter` (`BaseAdapter` subclass, the
`FakeJiraClient` pattern from `test_jira_adapter.py` applied to a whole adapter) rather
than `JiraAdapter` itself — this is routing's own contract, not Jira's.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from kanban_pro import config
from kanban_pro.adapters._base import BaseAdapter
from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core.augment import AugmentingBackend
from kanban_pro.core.changelog import ChangeLog
from kanban_pro.core.ext_store import ExtStore
from kanban_pro.core.polling import load_state, poll_once, run_poller, save_state
from kanban_pro.core.routing import (
    AmbiguousCardId,
    Route,
    RoutingBackend,
    readable_scope,
    reset_readable_scope,
)
from kanban_pro.domain import (
    Board,
    Card,
    Column,
    Comment,
    Placement,
    Relation,
)
from kanban_pro.domain import RelationKind as RK
from kanban_pro.ports import Capability, Conflict, NotFound

# --- the fake remote (see module docstring) ---


class FakeRemoteAdapter(BaseAdapter):
    """A minimal `ContributesComments` + `PollsChanges` remote, entirely in memory."""

    capabilities = frozenset({Capability.LABELS})

    def __init__(self) -> None:
        self.boards: dict[str, Board] = {}
        self.cards: dict[str, Card] = {}
        self.comments: dict[str, list[Comment]] = {}
        self.changes: dict[str, list[Card]] = {}
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def list_boards(self) -> list[Board]:
        self.calls.append(("list_boards", ()))
        return list(self.boards.values())

    async def get_board(self, board_id: str) -> Board:
        self.calls.append(("get_board", (board_id,)))
        try:
            return self.boards[board_id]
        except KeyError:
            raise NotFound(f"no such board {board_id!r}") from None

    async def list_cards(self, board_id: str, include_archived: bool = False) -> list[Card]:
        self.calls.append(("list_cards", (board_id,)))
        return [c for c in self.cards.values() if any(p.board_id == board_id for p in c.placements)]

    async def get_card(self, card_id: str, board_id: str | None = None) -> Card:
        self.calls.append(("get_card", (card_id, board_id)))
        try:
            return self.cards[card_id]
        except KeyError:
            raise NotFound(f"no such card {card_id!r}") from None

    async def contributed_comments(self, card_id: str) -> list[Comment]:
        self.calls.append(("contributed_comments", (card_id,)))
        return self.comments.get(card_id, [])

    async def changed_since(self, board_id: str, minutes: int) -> list[Card]:
        self.calls.append(("changed_since", (board_id, minutes)))
        return self.changes.get(board_id, [])


def _remote_card(card_id: str, board_id: str, column_id: str) -> Card:
    return Card(
        id=card_id, title=card_id, placements=[Placement(board_id=board_id, column_id=column_id)]
    )


async def _world() -> tuple[MemoryBackend, FakeRemoteAdapter, RoutingBackend, dict[str, str]]:
    """A native "default" board plus a routed "REM" board — remote ids shaped `REM-n`."""
    default = MemoryBackend()
    cols: dict[str, str] = {}
    board = await default.create_board(
        Board(id="default", name="default", columns=[Column(name="todo")])
    )
    cols["default"] = board.columns[0].id
    await default.create_card(
        Card(
            id="d1",
            title="d1",
            placements=[Placement(board_id="default", column_id=cols["default"])],
        )
    )

    remote = FakeRemoteAdapter()
    remote.boards["REM"] = Board(id="REM", name="REM", columns=[Column(id="col", name="open")])
    remote.cards["REM-1"] = _remote_card("REM-1", "REM", "col")

    def owns(card_id: str) -> bool:
        return card_id.startswith("REM-")

    route = Route(backend=remote, boards=frozenset({"REM"}), owns_card_id=owns)
    router = RoutingBackend(default, [route])
    return default, remote, router, cols


def test_list_boards_spans_default_and_routes() -> None:
    asyncio.run(_list_boards_spans())


async def _list_boards_spans() -> None:
    _, _, router, _ = await _world()
    boards = await router.list_boards()
    ids = [b.id for b in boards]
    assert ids == ["default", "REM"]  # default first
    assert "_route" not in boards[0].ext
    assert boards[1].ext["_route"] == {
        "adapter": "remote",
        "writes": [],
        "readonly": True,
        "kind": "external",
        "site": "",
    }


def test_board_addressed_call_reaches_the_right_backend() -> None:
    asyncio.run(_board_addressed())


async def _board_addressed() -> None:
    default, remote, router, _ = await _world()
    board = await router.get_board("REM")
    assert board.id == "REM"
    assert ("get_board", ("REM",)) in remote.calls
    native = await router.get_board("default")
    assert native.id == "default"


def test_card_addressed_call_reaches_the_right_backend_by_predicate() -> None:
    asyncio.run(_card_addressed())


async def _card_addressed() -> None:
    default, remote, router, _ = await _world()
    remote_card = await router.get_card("REM-1")
    assert remote_card.title == "REM-1"
    native_card = await router.get_card("d1")
    assert native_card.title == "d1"


def test_capabilities_for_reports_the_routed_boards_own_set() -> None:
    asyncio.run(_capabilities_for())


async def _capabilities_for() -> None:
    default, remote, router, _ = await _world()
    assert await router.capabilities_for("REM") == remote.capabilities
    assert await router.capabilities_for("default") == default.capabilities
    assert remote.capabilities != default.capabilities  # the two answers must actually differ


def test_ambiguity_refuses_naming_both_boards() -> None:
    asyncio.run(_ambiguity_refuses())


async def _ambiguity_refuses() -> None:
    """A native board whose `seq:` scheme mints the SAME shape a routed board uses."""
    default, remote, _router, _cols = await _world()
    # a second native board sharing the "REM" prefix — the DRILL/DRILL collision from Jan.
    await default.create_board(
        Board(id="also-rem", name="also-rem", id_scheme="seq:REM", columns=[Column(name="todo")])
    )
    route = Route(
        backend=remote, boards=frozenset({"REM"}), owns_card_id=lambda c: c.startswith("REM-")
    )
    router = RoutingBackend(default, [route])
    with pytest.raises(AmbiguousCardId) as excinfo:
        await router.get_card("REM-1")
    assert excinfo.value.candidates == frozenset({"REM", "also-rem"})
    assert "board_id" in str(excinfo.value)


def test_get_card_with_board_id_resolves_an_ambiguous_id() -> None:
    asyncio.run(_ambiguous_but_board_id_given())


async def _ambiguous_but_board_id_given() -> None:
    default, remote, _router, _cols = await _world()
    await default.create_board(
        Board(id="also-rem", name="also-rem", id_scheme="seq:REM", columns=[Column(name="todo")])
    )
    route = Route(
        backend=remote, boards=frozenset({"REM"}), owns_card_id=lambda c: c.startswith("REM-")
    )
    router = RoutingBackend(default, [route])
    card = await router.get_card("REM-1", board_id="REM")
    assert card.title == "REM-1"


def test_scoped_ambiguity_resolves_when_only_one_candidate_is_readable() -> None:
    asyncio.run(_scoped_resolves())


async def _scoped_resolves() -> None:
    default, remote, _router, _cols = await _world()
    await default.create_board(
        Board(id="also-rem", name="also-rem", id_scheme="seq:REM", columns=[Column(name="todo")])
    )
    route = Route(
        backend=remote, boards=frozenset({"REM"}), owns_card_id=lambda c: c.startswith("REM-")
    )
    router = RoutingBackend(default, [route])
    token = readable_scope(frozenset({"REM"}))  # this connection cannot see "also-rem"
    try:
        card = await router.get_card("REM-1")
    finally:
        reset_readable_scope(token)
    assert card.title == "REM-1"


def test_scoped_ambiguity_with_no_readable_candidate_is_not_found() -> None:
    asyncio.run(_scoped_not_found())


async def _scoped_not_found() -> None:
    """Neither candidate is readable: NotFound, and the message names no board."""
    default, remote, _router, _cols = await _world()
    await default.create_board(
        Board(id="also-rem", name="also-rem", id_scheme="seq:REM", columns=[Column(name="todo")])
    )
    route = Route(
        backend=remote, boards=frozenset({"REM"}), owns_card_id=lambda c: c.startswith("REM-")
    )
    router = RoutingBackend(default, [route])
    token = readable_scope(frozenset({"unrelated"}))
    try:
        with pytest.raises(NotFound) as excinfo:
            await router.get_card("REM-1")
    finally:
        reset_readable_scope(token)
    # the card id itself ("REM-1") is fine to echo — the caller supplied it. Nothing else
    # may appear: naming either board would tell this connection something exists on a
    # board it cannot read.
    assert str(excinfo.value) == "card 'REM-1' not found"


def test_scoped_ambiguity_with_two_readable_candidates_names_only_those() -> None:
    asyncio.run(_scoped_narrowed_ambiguous())


async def _scoped_narrowed_ambiguous() -> None:
    default, remote, _router, _cols = await _world()
    await default.create_board(
        Board(id="also-rem", name="also-rem", id_scheme="seq:REM", columns=[Column(name="todo")])
    )
    await default.create_board(
        Board(id="third", name="third", id_scheme="seq:OTHER", columns=[Column(name="todo")])
    )
    route = Route(
        backend=remote, boards=frozenset({"REM"}), owns_card_id=lambda c: c.startswith("REM-")
    )
    router = RoutingBackend(default, [route])
    token = readable_scope(frozenset({"REM", "also-rem"}))  # not "third" — irrelevant here anyway
    try:
        with pytest.raises(AmbiguousCardId) as excinfo:
            await router.get_card("REM-1")
    finally:
        reset_readable_scope(token)
    assert excinfo.value.candidates == frozenset({"REM", "also-rem"})


def test_unconfined_connection_sees_the_full_ambiguity() -> None:
    """No `readable_scope` bound at all — the raw, unnarrowed candidate set."""
    asyncio.run(_unconfined_full_ambiguity())


async def _unconfined_full_ambiguity() -> None:
    default, remote, _router, _cols = await _world()
    await default.create_board(
        Board(id="also-rem", name="also-rem", id_scheme="seq:REM", columns=[Column(name="todo")])
    )
    route = Route(
        backend=remote, boards=frozenset({"REM"}), owns_card_id=lambda c: c.startswith("REM-")
    )
    router = RoutingBackend(default, [route])
    with pytest.raises(AmbiguousCardId) as excinfo:
        await router.get_card("REM-1")
    assert excinfo.value.candidates == frozenset({"REM", "also-rem"})


def test_move_card_across_backends_refuses_and_writes_nothing() -> None:
    asyncio.run(_move_across_backends_refuses())


async def _move_across_backends_refuses() -> None:
    default, remote, router, cols = await _world()
    with pytest.raises(Conflict):
        await router.move_card("d1", "REM", "col", 0)
    # nothing moved: the native card is exactly where it started.
    still = await default.get_card("d1")
    assert still.placements[0].board_id == "default"


def test_unresolvable_call_goes_to_the_default_unrefused() -> None:
    asyncio.run(_unresolvable_goes_to_default())


async def _unresolvable_goes_to_default() -> None:
    default, remote, router, _cols = await _world()
    created = await router.create_board(Board(id="fresh", name="fresh"))
    assert created.id == "fresh"
    assert await default.get_board("fresh")  # landed on the default, not refused


# --- comment merge (AugmentingBackend.list_comments + ContributesComments) -----------


async def _routed_comments_world() -> tuple[RoutingBackend, FakeRemoteAdapter, MemoryBackend]:
    default = MemoryBackend()
    await default.create_board(Board(id="default", name="default", columns=[Column(name="todo")]))
    remote = FakeRemoteAdapter()
    remote.boards["REM"] = Board(id="REM", name="REM", columns=[Column(id="col", name="open")])
    remote.cards["REM-1"] = _remote_card("REM-1", "REM", "col")
    overlay = MemoryBackend()
    await overlay.create_board(Board(id="REM", name="REM", columns=[Column(id="col", name="open")]))
    await overlay.create_card(_remote_card("REM-1", "REM", "col"), overwrite=True)
    route_backend = AugmentingBackend(remote, overlay=overlay)
    route = Route(
        backend=route_backend,
        boards=frozenset({"REM"}),
        owns_card_id=lambda c: c.startswith("REM-"),
    )
    router = RoutingBackend(default, [route])
    return router, remote, overlay


def test_list_comments_merges_both_streams_in_time_order() -> None:
    asyncio.run(_merge_in_time_order())


async def _merge_in_time_order() -> None:
    router, remote, overlay = await _routed_comments_world()
    # Jira-shaped: offset-aware. Local: naive. Both in ONE list — this is the TypeError
    # guard (see ContributesComments' docstring): remove the UTC normalisation and this
    # raises instead of sorting.
    remote.comments["REM-1"] = [
        Comment(
            id="c-jira",
            card_id="REM-1",
            author="reporter",
            body="from jira",
            created_at=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
            ext={"origin": "jira"},
        )
    ]
    await overlay.add_comment(
        Comment(
            id="c-local",
            card_id="REM-1",
            author="agent",
            body="from us",
            created_at=datetime(2026, 1, 1, 10, 0),  # naive, and EARLIER
        )
    )
    comments = await router.list_comments("REM-1")
    assert [c.id for c in comments] == ["c-local", "c-jira"]
    assert comments[0].ext.get("origin") == "local"
    assert comments[1].ext.get("origin") == "jira"


def test_comment_with_no_created_at_sorts_last() -> None:
    asyncio.run(_none_sorts_last())


async def _none_sorts_last() -> None:
    router, remote, overlay = await _routed_comments_world()
    remote.comments["REM-1"] = [
        Comment(
            id="c-undated",
            card_id="REM-1",
            author="reporter",
            body="?",
            created_at=None,
            ext={"origin": "jira"},
        )
    ]
    await overlay.add_comment(
        Comment(
            id="c-dated",
            card_id="REM-1",
            author="agent",
            body="dated",
            created_at=datetime(2026, 1, 1),
        )
    )
    comments = await router.list_comments("REM-1")
    assert [c.id for c in comments] == ["c-dated", "c-undated"]


def test_add_comment_on_routed_card_lands_in_overlay_not_remote() -> None:
    asyncio.run(_add_comment_local_only())


async def _add_comment_local_only() -> None:
    router, remote, overlay = await _routed_comments_world()
    remote.calls.clear()
    added = await router.add_comment(
        Comment(id="new", card_id="REM-1", author="agent", body="hello")
    )
    assert added.id == "new"
    assert remote.calls == []  # zero calls to the remote — comments never reach Jira
    assert (await overlay.list_comments("REM-1"))[0].id == "new"


class AcceptingRemote(FakeRemoteAdapter):
    """`FakeRemoteAdapter` that also implements `AcceptsComments`, answering `accepts`."""

    def __init__(self, accepts: bool) -> None:
        super().__init__()
        self.accepts = accepts
        self.accepted: list[Comment] = []

    async def accepts_comments(self, card_id: str) -> bool:
        self.calls.append(("accepts_comments", (card_id,)))
        return self.accepts

    async def accept_comment(self, comment: Comment) -> Comment:
        self.calls.append(("accept_comment", (comment.card_id,)))
        self.accepted.append(comment)
        return comment.model_copy(update={"id": "jira:REM-1:1", "ext": {"origin": "jira"}})


async def _accepting_world(
    accepts: bool,
) -> tuple[AugmentingBackend, AcceptingRemote, MemoryBackend]:
    remote = AcceptingRemote(accepts)
    remote.boards["REM"] = Board(id="REM", name="REM", columns=[Column(id="col", name="open")])
    remote.cards["REM-1"] = _remote_card("REM-1", "REM", "col")
    overlay = MemoryBackend()
    await overlay.create_board(Board(id="REM", name="REM", columns=[Column(id="col", name="open")]))
    await overlay.create_card(_remote_card("REM-1", "REM", "col"), overwrite=True)
    return AugmentingBackend(remote, overlay=overlay), remote, overlay


def test_add_comment_goes_to_an_accepting_adapter_and_skips_the_overlay() -> None:
    asyncio.run(_add_comment_accepted())


async def _add_comment_accepted() -> None:
    backend, remote, overlay = await _accepting_world(accepts=True)
    added = await backend.add_comment(Comment(id="new", card_id="REM-1", author="a", body="hi"))
    assert added.id == "jira:REM-1:1"
    assert [c[0] for c in remote.calls] == ["accepts_comments", "accept_comment"]
    assert await overlay.list_comments("REM-1") == []


def test_add_comment_stays_local_when_the_adapter_declines() -> None:
    asyncio.run(_add_comment_declined())


async def _add_comment_declined() -> None:
    backend, remote, overlay = await _accepting_world(accepts=False)
    added = await backend.add_comment(Comment(id="new", card_id="REM-1", author="a", body="hi"))
    assert added.id == "new"
    assert [c[0] for c in remote.calls] == ["accepts_comments"]
    assert remote.accepted == []
    assert [c.id for c in await overlay.list_comments("REM-1")] == ["new"]


class CreatingRemote(FakeRemoteAdapter):
    """`FakeRemoteAdapter` that mints its own ids and places the card where IT decides."""

    async def list_columns(self, board_id: str) -> list[Column]:
        return (await self.get_board(board_id)).columns

    async def create_card(self, card: Card, *, overwrite: bool = False) -> Card:
        self.calls.append(("create_card", (card.placements[0].board_id, overwrite)))
        created = card.model_copy(
            update={
                "id": f"REM-{len(self.cards) + 1}",
                "placements": [Placement(board_id="REM", column_id="col")],
                "ext": {"remote": {"issue_type": card.ext.get("remote", {}).get("issue_type")}},
            }
        )
        self.cards[created.id] = created
        return created


def test_create_card_on_a_routed_board_reaches_that_adapter_and_keeps_its_answer() -> None:
    asyncio.run(_create_routed())


async def _create_routed() -> None:
    default = MemoryBackend()
    await default.create_board(Board(id="default", name="default", columns=[Column(name="todo")]))
    remote = CreatingRemote()
    remote.boards["REM"] = Board(id="REM", name="REM", columns=[Column(id="col", name="open")])
    route = Route(
        backend=AugmentingBackend(remote, overlay=default, ext_store=ExtStore()),
        boards=frozenset({"REM"}),
        owns_card_id=lambda card_id: card_id.startswith("REM-"),
    )
    router = RoutingBackend(default, [route])
    created = await router.create_card(
        Card(
            title="new",
            placements=[Placement(board_id="REM", column_id="asked-for")],
            ext={"remote": {"issue_type": "Bug"}, "kanban_pro.origin": {"id": "x"}},
        )
    )
    assert remote.calls[-1] == ("create_card", ("REM", False))
    assert created.id == "REM-1"
    assert created.placements == [Placement(board_id="REM", column_id="col")]
    assert created.ext["remote"] == {"issue_type": "Bug"}
    assert created.ext["kanban_pro.origin"] == {"id": "x"}
    assert (await router.get_card("REM-1")).ext["remote"] == {"issue_type": "Bug"}
    assert await default.list_cards("default") == []


# --- add_relation across backends refuses ---------------------------------------------


def test_add_relation_across_backends_refuses() -> None:
    asyncio.run(_relation_across_backends())


async def _relation_across_backends() -> None:
    default, remote, router, _cols = await _world()
    with pytest.raises(Conflict):
        await router.add_relation(Relation(kind=RK.RELATES, from_card="d1", to_card="REM-1"))


def test_a_relation_may_join_a_native_card_to_a_routed_one_when_the_route_overlays_the_default():
    asyncio.run(_relation_over_shared_store())


async def _relation_over_shared_store() -> None:
    """The production shape: the Jira route's overlay IS the default store, so a native card
    duplicating an issue is one relation row, listed from either end."""
    default = AugmentingBackend(MemoryBackend())
    board = await default.create_board(
        Board(id="default", name="default", columns=[Column(name="todo")])
    )
    col = board.columns[0].id
    await default.create_card(
        Card(id="d1", title="d1", placements=[Placement(board_id="default", column_id=col)])
    )
    remote = FakeRemoteAdapter()
    remote.boards["REM"] = Board(id="REM", name="REM", columns=[Column(id="col", name="open")])
    remote.cards["REM-1"] = _remote_card("REM-1", "REM", "col")
    route = Route(
        backend=AugmentingBackend(remote, overlay=default._adapter),
        boards=frozenset({"REM"}),
        owns_card_id=lambda c: c.startswith("REM-"),
    )
    router = RoutingBackend(default, [route])
    added = await router.add_relation(Relation(kind=RK.DUPLICATES, from_card="d1", to_card="REM-1"))
    assert added.to_card == "REM-1"
    assert [r.from_card for r in await router.list_relations("REM-1")] == ["d1"]
    assert [r.to_card for r in await router.list_relations("d1")] == ["REM-1"]


def test_a_copy_whose_link_is_refused_is_taken_back_not_left_as_a_stray():
    asyncio.run(_copy_rolled_back())


async def _copy_rolled_back() -> None:
    from kanban_pro.core.copy import copy_card

    default, remote, router, cols = await _world()
    before = {c.id for c in await router.list_cards("default")}
    with pytest.raises(Conflict):
        await copy_card(router, "REM-1", "default", cols["default"])
    assert {c.id for c in await router.list_cards("default")} == before


def test_a_transitions_query_crosses_the_routing_layer_for_native_and_routed_cards():
    asyncio.run(_transitions_through_routing())


async def _transitions_through_routing() -> None:
    from kanban_pro.core.changelog import ChangeLog as CL
    from kanban_pro.core.recording import RecordingBackend

    default = AugmentingBackend(MemoryBackend())
    board = await default.create_board(
        Board(id="default", name="default", columns=[Column(name="todo")])
    )
    col = board.columns[0].id
    await default.create_card(
        Card(id="d1", title="d1", placements=[Placement(board_id="default", column_id=col)])
    )
    remote = FakeRemoteAdapter()
    remote.boards["REM"] = Board(id="REM", name="REM", columns=[Column(id="col", name="open")])
    remote.cards["REM-1"] = _remote_card("REM-1", "REM", "col")
    route = Route(
        backend=AugmentingBackend(remote),
        boards=frozenset({"REM"}),
        owns_card_id=lambda c: c.startswith("REM-"),
    )
    recording = RecordingBackend(RoutingBackend(default, [route]), CL(None), actor="human:jan")
    native = await recording.transitions("d1", "default")
    assert native.current_column_id == col
    routed = await recording.transitions("REM-1")
    assert routed.board_id == "REM"


# --- polling ----------------------------------------------------------------------------


def test_poll_once_appends_one_event_per_changed_card() -> None:
    asyncio.run(_poll_appends())


async def _poll_appends() -> None:
    remote = FakeRemoteAdapter()
    remote.boards["REM"] = Board(id="REM", name="REM", columns=[Column(id="col", name="open")])
    route_backend = AugmentingBackend(remote)
    route = Route(
        backend=route_backend,
        boards=frozenset({"REM"}),
        owns_card_id=lambda c: c.startswith("REM-"),
    )
    changelog = ChangeLog(None)
    state: dict[str, datetime] = {}

    remote.changes["REM"] = [
        _remote_card("REM-1", "REM", "col").model_copy(
            update={"updated_at": datetime(2026, 1, 1, tzinfo=UTC)}
        ),
        _remote_card("REM-2", "REM", "col").model_copy(
            update={"updated_at": datetime(2026, 1, 2, tzinfo=UTC)}
        ),
    ]
    appended = await poll_once([route], changelog, state)
    assert appended == 2
    events = await changelog.since(0)
    assert {e.entity_id for e in events} == {"REM-1", "REM-2"}
    assert all(e.kind == "card.updated" for e in events)

    # a second pass with nothing new appends nothing.
    appended_again = await poll_once([route], changelog, state)
    assert appended_again == 0


def _polled_route(remote: FakeRemoteAdapter, minutes: int = 5) -> Route:
    return Route(
        backend=AugmentingBackend(remote),
        boards=frozenset({"REM"}),
        owns_card_id=lambda c: c.startswith("REM-"),
        poll_minutes=minutes,
    )


def test_a_card_born_since_the_watermark_is_created_and_an_older_one_updated() -> None:
    asyncio.run(_born_is_created())


async def _born_is_created() -> None:
    remote = FakeRemoteAdapter()
    remote.boards["REM"] = Board(id="REM", name="REM", columns=[Column(id="col", name="open")])
    route = _polled_route(remote)
    changelog = ChangeLog(None)
    mark = datetime(2026, 1, 1, tzinfo=UTC)
    state: dict[str, datetime] = {"REM": mark}
    remote.changes["REM"] = [
        _remote_card("REM-1", "REM", "col").model_copy(
            update={
                "created_at": datetime(2025, 12, 1, tzinfo=UTC),
                "updated_at": datetime(2026, 1, 2, tzinfo=UTC),
                "assignees": ["x"],
            }
        ),
        _remote_card("REM-2", "REM", "col").model_copy(
            update={
                "created_at": datetime(2026, 1, 3, tzinfo=UTC),
                "updated_at": datetime(2026, 1, 3, tzinfo=UTC),
            }
        ),
    ]
    assert await poll_once([route], changelog, state) == 2
    by_id = {e.entity_id: e for e in await changelog.since(0)}
    assert by_id["REM-1"].op == "updated"
    assert by_id["REM-2"].op == "created"
    assert by_id["REM-2"].data["column_id"] == "col"
    assert by_id["REM-1"].data["assignees"] == ["x"]
    assert state["REM"] == datetime(2026, 1, 3, tzinfo=UTC)


def test_the_first_pass_has_no_watermark_and_reports_history_as_updated() -> None:
    asyncio.run(_first_pass_updated())


async def _first_pass_updated() -> None:
    remote = FakeRemoteAdapter()
    route = _polled_route(remote)
    remote.changes["REM"] = [
        _remote_card("REM-9", "REM", "col").model_copy(
            update={
                "created_at": datetime(2026, 1, 3, tzinfo=UTC),
                "updated_at": datetime(2026, 1, 3, tzinfo=UTC),
            }
        ),
    ]
    changelog = ChangeLog(None)
    await poll_once([route], changelog, {})
    [event] = await changelog.since(0)
    assert event.op == "updated"


def test_a_quiet_first_pass_still_leaves_a_watermark_so_no_window_is_skipped() -> None:
    asyncio.run(_quiet_first_pass())


async def _quiet_first_pass() -> None:
    remote = FakeRemoteAdapter()
    route = _polled_route(remote)
    state: dict[str, datetime] = {}
    before = datetime.now(UTC)
    assert await poll_once([route], ChangeLog(None), state) == 0
    assert before <= state["REM"] <= datetime.now(UTC)


def test_watermarks_survive_a_restart_and_an_unreadable_file_starts_afresh(tmp_path) -> None:
    path = tmp_path / "poll-default.json"
    save_state(path, {"REM": datetime(2026, 1, 3, 4, 5, tzinfo=UTC)})
    assert load_state(path) == {"REM": datetime(2026, 1, 3, 4, 5, tzinfo=UTC)}
    assert load_state(None) == {}
    assert load_state(tmp_path / "absent.json") == {}
    path.write_text("not json")
    assert load_state(path) == {}


def test_the_poller_loop_polls_persists_and_waits_out_the_interval(tmp_path) -> None:
    asyncio.run(_loop_once(tmp_path))


async def _loop_once(tmp_path) -> None:
    remote = FakeRemoteAdapter()
    route = _polled_route(remote, minutes=1)
    remote.changes["REM"] = [
        _remote_card("REM-1", "REM", "col").model_copy(
            update={"updated_at": datetime(2026, 1, 2, tzinfo=UTC)}
        ),
    ]
    changelog = ChangeLog(None)
    path = tmp_path / "poll.json"
    task = asyncio.create_task(run_poller([route], changelog, path))
    for _ in range(50):
        await asyncio.sleep(0.01)
        if path.exists():
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [c for c in remote.calls if c[0] == "changed_since"] == [("changed_since", ("REM", 1))]
    assert len(await changelog.since(0)) == 1
    assert load_state(path) == {"REM": datetime(2026, 1, 2, tzinfo=UTC)}


def test_a_route_with_poll_minutes_zero_is_never_polled() -> None:
    asyncio.run(_never_polled())


async def _never_polled() -> None:
    remote = FakeRemoteAdapter()
    await run_poller([_polled_route(remote, minutes=0)], ChangeLog(None), None)
    assert remote.calls == []


def test_no_routes_file_guard_creates_no_route_and_makes_no_outbound_call() -> None:
    asyncio.run(_no_routes_file())


async def _no_routes_file() -> None:
    """`open_stack()` under the suite-wide fixture (tests/conftest.py) must build a plain
    stack — no `RoutingBackend` in it at all — the moment there is no routes.toml."""
    stack = await config.open_stack("memory")
    assert isinstance(stack.inner, AugmentingBackend)  # not RoutingBackend
