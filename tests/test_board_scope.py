"""BoardScopeBackend — confinement of a connection to a named set of boards.

The scope exists so one agent can be given its own board without being able to reach the
shared one. Every test is written from that angle: what a scoped connection must NOT be
able to do, and what an unscoped one (Jan's) must keep being able to do.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import (
    ActorPolicyBackend,
    AugmentingBackend,
    BoardScopeBackend,
    ChangeLog,
    RecordingBackend,
    RoutingBackend,
    ScopedChangeLog,
    ScopeViolation,
    WorkQueue,
)
from kanban_pro.domain import Board, Card, Column, Comment, Placement


async def _world() -> tuple[MemoryBackend, dict[str, str]]:
    """Two boards; a card on each, and one living on BOTH — the shape a hand-off makes."""
    store = MemoryBackend()
    ids: dict[str, str] = {}
    for name in ("default", "verde"):
        board = await store.create_board(Board(id=name, name=name, columns=[Column(name="todo")]))
        ids[name] = board.columns[0].id
    for key, boards in (("d1", ["default"]), ("v1", ["verde"]), ("both", ["verde", "default"])):
        await store.create_card(
            Card(
                id=key,
                title=key,
                placements=[Placement(board_id=b, column_id=ids[b]) for b in boards],
            )
        )
    return store, ids


def _scoped(store: MemoryBackend) -> BoardScopeBackend:
    return BoardScopeBackend(store, frozenset({"verde"}))


async def _refused(call) -> str:
    """Run `call`, require a ScopeViolation, hand back the message."""
    try:
        await call()
    except ScopeViolation as e:
        return str(e)
    raise AssertionError("a call outside the scope must be refused, not quietly served")


def test_unscoped_is_a_transparent_passthrough() -> None:
    asyncio.run(_passthrough())


async def _passthrough() -> None:
    """Every existing client — Jan's UI and his own MCP connection — must be unaffected."""
    store, _ = await _world()
    conn = BoardScopeBackend(store, None)
    assert {b.id for b in await conn.list_boards()} == {"default", "verde"}
    assert (await conn.get_card("d1")).title == "d1"


def test_scope_confines_reads_as_well_as_writes() -> None:
    asyncio.run(_reads_confined())


async def _reads_confined() -> None:
    """Confinement, not attribution: an agent with its own board should not be able to
    enumerate someone else's. This is where the scope differs from ActorPolicyBackend,
    which lets anyone read and only guards writes."""
    store, _ = await _world()
    conn = _scoped(store)
    assert {b.id for b in await conn.list_boards()} == {"verde"}
    await _refused(lambda: conn.list_cards("default"))
    await _refused(lambda: conn.get_card("d1"))


def test_its_own_board_still_works_end_to_end() -> None:
    asyncio.run(_own_board_works())


async def _own_board_works() -> None:
    """A scope that also blocked the agent's own work would be useless."""
    store, ids = await _world()
    conn = _scoped(store)
    assert {c.id for c in await conn.list_cards("verde")} == {"v1", "both"}
    assert (await conn.get_card("v1")).title == "v1"
    made = await conn.create_card(
        Card(title="new", placements=[Placement(board_id="verde", column_id=ids["verde"])])
    )
    assert made.id
    ok = await conn.add_comment(Comment(card_id="v1", author="agent:verde", body="hi"))
    assert ok.card_id == "v1"


def test_capabilities_for_answers_for_a_readable_board() -> None:
    asyncio.run(_capabilities_for_readable())


async def _capabilities_for_readable() -> None:
    store, _ = await _world()
    router = RoutingBackend(store)
    conn = _scoped(router)
    assert await conn.capabilities_for("verde") == store.capabilities


def test_capabilities_for_refuses_a_board_outside_the_scope() -> None:
    asyncio.run(_capabilities_for_out_of_scope())


async def _capabilities_for_out_of_scope() -> None:
    """Same rule as every other board-addressed read: out of scope is refused, not answered
    and not silently narrowed — a caller must not learn what an unreachable board offers."""
    store, _ = await _world()
    router = RoutingBackend(store)
    conn = _scoped(router)
    await _refused(lambda: conn.capabilities_for("default"))


def test_a_card_on_both_boards_is_reachable() -> None:
    asyncio.run(_shared_card())


async def _shared_card() -> None:
    """Membership is an INTERSECTION test. A card placed on both boards is legitimately the
    scoped agent's business — and that is exactly how work gets handed to it."""
    store, _ = await _world()
    assert (await _scoped(store).get_card("both")).title == "both"


def test_cards_cannot_be_dragged_across_the_boundary() -> None:
    asyncio.run(_no_smuggling())


async def _no_smuggling() -> None:
    """Both directions. Checking only the DESTINATION would let a scoped agent pull any card
    off the shared board into its own; checking only the SOURCE would let it push its own
    cards out."""
    store, ids = await _world()
    conn = _scoped(store)
    await _refused(lambda: conn.move_card("d1", "verde", ids["verde"], 0))
    await _refused(lambda: conn.move_card("v1", "default", ids["default"], 0))
    await _refused(
        lambda: conn.add_placement("v1", Placement(board_id="default", column_id=ids["default"]))
    )
    await _refused(
        lambda: conn.create_card(
            Card(title="x", placements=[Placement(board_id="default", column_id=ids["default"])])
        )
    )


def test_a_comment_is_resolved_through_its_card() -> None:
    asyncio.run(_comment_scoped())


async def _comment_scoped() -> None:
    """add_comment names no board at all — if the layer could not resolve it, the easiest
    write in the API would be the hole."""
    store, _ = await _world()
    await _refused(
        lambda: _scoped(store).add_comment(Comment(card_id="d1", author="agent:verde", body="hi"))
    )


def test_an_unresolvable_call_fails_closed() -> None:
    asyncio.run(_default_deny())


async def _default_deny() -> None:
    """The load-bearing property. `delete_comment(comment_id)` cannot be mapped to a board by
    this layer, so it must be REFUSED — if unresolvable calls failed open, every method added
    later would silently escape the scope, and nobody would find out from a test."""
    store, _ = await _world()
    message = await _refused(lambda: _scoped(store).delete_comment("whatever"))
    assert "could not be resolved to a board" in message


def test_the_refusal_does_not_send_the_agent_hunting_for_a_setting() -> None:
    asyncio.run(_message_is_honest())


async def _message_is_honest() -> None:
    """The message is the only thing the scoped agent sees. It must say the scope is bound
    host-side, and name BOTH ways it can be — the API key or the server flags — because an
    agent told only about `--board` on a keyed server is sent to fix the wrong thing."""
    store, _ = await _world()
    message = await _refused(lambda: _scoped(store).list_cards("default"))
    assert "--board" in message
    assert "API key" in message
    assert "Ask the operator" in message


def test_a_connection_granted_nothing_is_told_that_is_what_happened() -> None:
    asyncio.run(_granted_nothing())


async def _granted_nothing() -> None:
    """An empty scope is a REAL grant of nothing, and the likeliest cause is a key whose
    `write`/`read` was never written. "can see []" alone reads like a bug in the server."""
    store, _ = await _world()
    conn = BoardScopeBackend(store, frozenset())
    assert await conn.list_boards() == []
    message = await _refused(lambda: conn.list_cards("default"))
    assert "NO board at all" in message
    assert "grants nothing, never everything" in message


def test_list_work_is_filtered_and_keeps_its_shape() -> None:
    asyncio.run(_work_queue_scoped())


async def _work_queue_scoped() -> None:
    """list_work is the FIRST tool an agent is told to use, and the one this layer got wrong.

    It returns a WorkQueue, not a list. A pydantic model iterates as (field_name, value)
    pairs, so filtering it as a sequence yields tuples with no `board_id` — and a
    "keep what has no board" rule then keeps all of them. The filter passed everything
    through while appearing to work, which is the fail-OPEN this whole layer exists to
    avoid. Assert both halves: the shape survives, and the other board's work is gone.
    """
    store, ids = await _world()
    full = RecordingBackend(AugmentingBackend(store), ChangeLog(), "agent:verde")
    conn = BoardScopeBackend(full, frozenset({"verde"}))

    queue = await conn.list_work()
    assert isinstance(queue, WorkQueue), "a list here means the model was iterated as a sequence"
    assert queue.items, "the scoped agent must still see its OWN work"
    assert {i.board_id for i in queue.items} == {"verde"}
    assert "d1" not in {i.card.id for i in queue.items}

    # An EXPLICIT board_id outside the scope is refused, not filtered to empty: "you cannot
    # see that board" and "that board has no work" are different answers, and a poller told
    # the second one idles forever believing it.
    with pytest.raises(ScopeViolation):
        await conn.list_work(board_id="default")
    named = await conn.list_work(board_id="verde")
    assert {i.board_id for i in named.items} == {"verde"}


def _rw_ro(store: MemoryBackend) -> BoardScopeBackend:
    """verde's real shape: writable on its own board, read-only on the shared one."""
    return BoardScopeBackend(store, frozenset({"verde"}), frozenset({"default"}))


def test_read_only_board_is_visible_but_unwritable() -> None:
    asyncio.run(_ro_board())


async def _ro_board() -> None:
    """The case this two-level scope exists for: an agent must SEE the shared board to do
    its job — read the ticket it is asked about — without being able to change it."""
    store, ids = await _world()
    conn = _rw_ro(store)

    assert {b.id for b in await conn.list_boards()} == {"default", "verde"}
    assert {c.id for c in await conn.list_cards("default")} == {"d1", "both"}
    assert (await conn.get_card("d1")).title == "d1"

    from kanban_pro.domain import CardPatch

    msg = await _refused(lambda: conn.update_card("d1", CardPatch(title="mine now")))
    assert "READ-ONLY" in msg, "the refusal must distinguish read-only from invisible"
    await _refused(lambda: conn.archive_card("d1"))
    await _refused(lambda: conn.add_comment(Comment(card_id="d1", author="agent:verde", body="no")))
    await _refused(
        lambda: conn.create_card(
            Card(title="x", placements=[Placement(board_id="default", column_id=ids["default"])])
        )
    )


def test_writes_to_its_own_board_still_pass() -> None:
    asyncio.run(_rw_still_works())


async def _rw_still_works() -> None:
    store, ids = await _world()
    conn = _rw_ro(store)
    made = await conn.create_card(
        Card(title="new", placements=[Placement(board_id="verde", column_id=ids["verde"])])
    )
    assert made.id
    assert (await conn.add_comment(Comment(card_id="v1", author="agent:verde", body="ok"))).card_id


def test_a_board_it_cannot_see_at_all_reads_differently() -> None:
    asyncio.run(_invisible_board())


async def _invisible_board() -> None:
    """Write-denied and see-nothing are different problems with different fixes; a caller
    told only "out of scope" cannot tell whether it asked for too much or for the wrong
    thing."""
    store, _ = await _world()
    conn = BoardScopeBackend(store, frozenset({"verde"}))  # no read-only board at all
    msg = await _refused(lambda: conn.list_cards("default"))
    assert "READ-ONLY" not in msg
    assert "can see ['verde']" in msg


def test_changelog_is_filtered_for_a_scoped_connection() -> None:
    asyncio.run(_changelog_scoped())


async def _changelog_scoped() -> None:
    """`list_changes` reads the log DIRECTLY off RecordingBackend, below the decorator — so
    the guard has to live in the log. And it cannot just test `event.board_id`: on a real
    board 80% of events have none (comment.added above all), so testing that field alone
    either hides the agent's own history or publishes every comment body on the shared
    board. Board-less events are resolved through the card ids in their payload.
    """
    store, ids = await _world()
    log = ChangeLog()
    writer = RecordingBackend(AugmentingBackend(store), log, "human:jan")
    await writer.add_comment(Comment(card_id="d1", author="human:jan", body="THEIR SECRET"))
    await writer.add_comment(Comment(card_id="v1", author="human:jan", body="verde's own"))

    raw = await log.since(0, 100)
    assert any(e.board_id is None for e in raw), "the fixture must reproduce board-less events"

    scoped = ScopedChangeLog(log, frozenset({"verde"}), store.get_card)
    bodies = json.dumps([e.model_dump(mode="json") for e in await scoped.since(0, 100)])
    assert "THEIR SECRET" not in bodies or "d1" not in bodies
    seen = {e.entity_id for e in await scoped.since(0, 100)}
    d1_events = {e.entity_id for e in raw if e.data.get("card_id") == "d1"}
    assert not (seen & d1_events), "a comment on the other board's card must not be in the feed"
    v1_events = {e.entity_id for e in raw if e.data.get("card_id") == "v1"}
    assert seen & v1_events, "the agent must still see its OWN comment history"


def test_scope_works_through_the_REAL_stack_not_just_a_bare_store() -> None:
    asyncio.run(_production_stack())


async def _production_stack() -> None:
    """The fixture bug that hid a total outage, and the reason this test exists.

    Every other test here wraps a bare MemoryBackend, whose methods carry their real
    signatures. In production BoardScopeBackend sits on top of ActorPolicyBackend, which
    returned a plain `(*args, **kwargs)` closure — so `inspect.signature` reported no named
    parameters, this layer could bind neither `board_id` nor `card_id`, and default-deny
    refused EVERY WRITE, including writes to the agent's own board. The guard was not
    leaky, it was total, and a green suite said nothing because the fixture was one layer
    short of the real thing. Build the stack the way build_backend builds it.
    """
    store, ids = await _world()
    stack = ActorPolicyBackend(
        RecordingBackend(AugmentingBackend(store), ChangeLog(), "agent:verde"), "agent:verde"
    )
    conn = BoardScopeBackend(stack, frozenset({"verde"}), frozenset({"default"}))

    # writes to its OWN board must go through
    own = await conn.add_comment(Comment(card_id="v1", author="agent:verde", body="mine"))
    assert own.card_id == "v1"
    made = await conn.create_card(
        Card(
            title="through the stack",
            placements=[Placement(board_id="verde", column_id=ids["verde"])],
        )
    )
    assert made.id

    # and the read-only board must still refuse writes, by the READ-ONLY rule specifically
    msg = await _refused(
        lambda: conn.add_comment(Comment(card_id="d1", author="agent:verde", body="no"))
    )
    assert "READ-ONLY" in msg, f"refused for the wrong reason: {msg}"
    assert (await conn.get_card("d1")).title == "d1"  # reading it is still fine
