"""Per-operation ACL: a key's `allow` grants (BoardScopeBackend) and a board's own kill
switch (OperationPolicyBackend), which no key — confined or unconfined — can bypass.

Every test is written from the angle the feature exists for: a key that can otherwise only
READ a board should be able to do exactly the one thing it was granted there, nothing more;
and a board that has denied an operation must refuse it no matter who is asking.

NOTE on scope: `finish_card`, `declare_checks` and the other checks/report tool NAMES listed
in `core.addressing.CARD_PARAM` are MCP tool functions, not `KanbanBackend` attributes — they
never reach `BoardScopeBackend.__getattr__` under those names (their own internal writes go
through `move_card` / `update_card` / `add_comment`, which do). `move_card` and `update_card`
exercise the same write-refusal path `finish_card` would, so the tests below use those.
"""

from __future__ import annotations

import asyncio

import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.auth import KeyRing, KeyRingError, validate_grants
from kanban_pro.core import (
    ActorPolicyBackend,
    AugmentingBackend,
    BoardScopeBackend,
    ChangeLog,
    ClaimStore,
    DedupeStore,
    OperationPolicyBackend,
    RecordingBackend,
    ScopeViolation,
)
from kanban_pro.core.operation_policy import DENIED_OPERATIONS_EXT_KEY
from kanban_pro.domain import Board, Card, CardPatch, Column, Comment, Placement
from kanban_pro.ports import Conflict

JAN_TOKEN = "kp_" + "j" * 40


async def _world(
    denied: dict[str, list[str]] | None = None,
) -> tuple[MemoryBackend, dict[str, str]]:
    """Two boards, `signals` (with an optional kill-switch ext) and `other`, one card each."""
    store = MemoryBackend()
    ids: dict[str, str] = {}
    for name in ("signals", "other"):
        ext = {DENIED_OPERATIONS_EXT_KEY: denied[name]} if denied and name in denied else {}
        board = await store.create_board(
            Board(id=name, name=name, columns=[Column(name="todo")], ext=ext)
        )
        ids[name] = board.columns[0].id
    await store.create_card(
        Card(
            id="s1",
            title="s1",
            placements=[Placement(board_id="signals", column_id=ids["signals"])],
        )
    )
    await store.create_card(
        Card(id="o1", title="o1", placements=[Placement(board_id="other", column_id=ids["other"])])
    )
    return store, ids


def _stack(
    store: MemoryBackend,
    write: frozenset[str] | None = frozenset(),
    read: frozenset[str] | None = frozenset(),
    allow: frozenset[tuple[str, str]] = frozenset(),
    label: str | None = None,
) -> BoardScopeBackend:
    """The real stack, in the order `config.BackendStack.for_principal` builds it:
    BoardScope(OperationPolicy(ActorPolicy(Recording(inner))))."""
    policed = OperationPolicyBackend(
        ActorPolicyBackend(
            RecordingBackend(AugmentingBackend(store), ChangeLog(), "agent:jay"), "agent:jay"
        ),
        lambda: [{"name": "signals"}, {"name": "other"}],
    )
    return BoardScopeBackend(policed, write, read, allow, label)


async def _refused(call) -> str:
    try:
        await call()
    except Conflict as e:
        return str(e)
    raise AssertionError("expected a refusal, got none")


# ── B: per-key `allow` grants ────────────────────────────────────────────────────


def test_allow_grants_only_the_named_operation_on_a_read_board() -> None:
    asyncio.run(_allow_narrow_grant())


async def _allow_narrow_grant() -> None:
    store, ids = await _world()
    conn = _stack(
        store,
        write=frozenset(),
        read=frozenset({"signals"}),
        allow=frozenset({("signals", "add_comment")}),
        label="jay",
    )
    # granted: exactly what `allow` names
    posted = await conn.add_comment(Comment(card_id="s1", author="agent:jay", body="hi"))
    assert posted.card_id == "s1"

    # not granted: everything else stays refused, even on the same board
    await _refused(lambda: conn.update_card("s1", CardPatch(title="renamed")))
    await _refused(lambda: conn.move_card("s1", "other", ids["other"], 0))


def test_the_refusal_names_the_key_label_and_the_operation() -> None:
    asyncio.run(_refusal_message())


async def _refusal_message() -> None:
    store, ids = await _world()
    conn = _stack(
        store,
        read=frozenset({"signals"}),
        allow=frozenset({("signals", "add_comment")}),
        label="jay",
    )
    msg = await _refused(lambda: conn.move_card("s1", "signals", ids["signals"], 0))
    assert "jay" in msg
    assert "add_comment" in msg
    assert "move_card" in msg


def test_write_still_grants_every_operation() -> None:
    asyncio.run(_write_is_unnarrowed())


async def _write_is_unnarrowed() -> None:
    """The compatibility guarantee: `write = [board]` needs no `allow` at all."""
    store, ids = await _world()
    conn = _stack(store, write=frozenset({"signals"}))
    posted = await conn.add_comment(Comment(card_id="s1", author="agent:jay", body="hi"))
    assert posted.card_id == "s1"
    moved = await conn.update_card("s1", CardPatch(title="renamed"))
    assert moved.title == "renamed"


# ── D: board-level kill switch ───────────────────────────────────────────────────


def test_kill_switch_refuses_an_operation_the_key_would_otherwise_allow() -> None:
    asyncio.run(_kill_switch_confined())


async def _kill_switch_confined() -> None:
    store, ids = await _world(denied={"signals": ["update_card"]})
    conn = _stack(store, write=frozenset({"signals"}))
    msg = await _refused(lambda: conn.update_card("s1", CardPatch(title="renamed")))
    assert "signals" in msg
    assert "update_card" in msg
    # unrelated writes on the same board are untouched
    posted = await conn.add_comment(Comment(card_id="s1", author="agent:jay", body="still ok"))
    assert posted.card_id == "s1"


def test_kill_switch_binds_an_unconfined_connection_too() -> None:
    asyncio.run(_kill_switch_unconfined())


async def _kill_switch_unconfined() -> None:
    """The board's own refusal outranks any key — including Jan's own unconfined one."""
    store, ids = await _world(denied={"signals": ["update_card"]})
    conn = _stack(store, write=None, read=None)  # unconfined: no scope at all
    await _refused(lambda: conn.update_card("s1", CardPatch(title="renamed")))
    # and a board with no denylist at all is untouched
    moved = await conn.update_card("o1", CardPatch(title="renamed"))
    assert moved.title == "renamed"


def test_kill_switch_does_not_touch_reads() -> None:
    asyncio.run(_kill_switch_reads_pass())


async def _kill_switch_reads_pass() -> None:
    store, ids = await _world(denied={"signals": ["update_card", "get_card"]})
    conn = _stack(store, write=frozenset({"signals"}))
    # get_card is a READ (see actor_policy._READS) — the kill switch only ever gates writes,
    # so naming it in the denylist changes nothing.
    card = await conn.get_card("s1")
    assert card.id == "s1"


# ── keyfile / stdio validation ────────────────────────────────────────────────────


def _keyfile(body: str) -> str:
    return f'[keys.jan]\ntoken = "{JAN_TOKEN}"\nactor = "human:jan"\n{body}'


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ('write = ["x"]\nread = ["signals"]\nallow = { signals = ["not_a_real_op"] }', "unknown"),
        ('write = ["x"]\nallow = { signals = ["add_comment"] }', "neither"),
        (
            'write = ["signals"]\nallow = { signals = ["add_comment"] }',
            "already in .write.",
        ),
        ('write = ["*"]\nallow = { signals = ["add_comment"] }', "unconfined"),
        ('write = ["x"]\nread = ["signals"]\nallow = ["not", "a", "table"]', "table"),
    ],
)
def test_a_keyfile_allow_that_would_mislead_is_refused_at_load(body: str, match: str) -> None:
    with pytest.raises(KeyRingError, match=match):
        KeyRing.loads(_keyfile(body), "test")


def test_keyfile_allow_loads_into_the_principal() -> None:
    ring = KeyRing.loads(
        _keyfile('write = ["x"]\nread = ["signals"]\nallow = { signals = ["add_comment"] }'), "test"
    )
    principal = ring.resolve(JAN_TOKEN)
    assert principal is not None
    assert principal.allow == frozenset({("signals", "add_comment")})


def test_the_stdio_allow_path_matches_the_keyfile_path() -> None:
    """`--allow signals=add_comment` and `allow = { signals = ["add_comment"] }` must produce
    identical grants — both go through the one shared `validate_grants`."""
    from_keyfile = validate_grants(
        {"signals": ["add_comment"]}, frozenset({"x"}), frozenset({"signals"})
    )

    # the shape `main()` builds from repeated `--allow BOARD=OPERATION` flags
    cli_dict: dict[str, list[str]] = {}
    for item in ["signals=add_comment"]:
        board, _, op = item.partition("=")
        cli_dict.setdefault(board, []).append(op)
    from_cli = validate_grants(cli_dict, frozenset({"x"}), frozenset({"signals"}))

    assert from_keyfile == from_cli == frozenset({("signals", "add_comment")})


def test_a_backend_built_with_stdio_grants_enforces_them() -> None:
    asyncio.run(_stdio_grant_enforced())


async def _stdio_grant_enforced() -> None:
    store, ids = await _world()
    grants = validate_grants({"signals": ["add_comment"]}, frozenset(), frozenset({"signals"}))
    conn = _stack(store, write=frozenset(), read=frozenset({"signals"}), allow=grants, label="cli")
    posted = await conn.add_comment(Comment(card_id="s1", author="agent:jay", body="hi"))
    assert posted.card_id == "s1"
    await _refused(lambda: conn.update_card("s1", CardPatch(title="x")))


# ── allow never widens a read ──────────────────────────────────────────────────────


def test_allow_does_not_widen_reads() -> None:
    asyncio.run(_allow_is_write_only())


async def _allow_is_write_only() -> None:
    store, ids = await _world()
    conn = _stack(
        store,
        write=frozenset(),
        read=frozenset(),  # not even readable
        allow=frozenset({("signals", "add_comment")}),
    )
    with pytest.raises(ScopeViolation):
        await conn.get_card("s1")


# --- a grant that grants nothing is refused as loudly as one that grants too much ---


def test_grantable_operations_are_exactly_the_names_the_guard_can_intercept() -> None:
    """The guards are `__getattr__` decorators: a name that is not an attribute of the
    assembled stack is never seen by one. Deriving the grantable set from `CoreBackend`
    is what keeps a keyfile from naming an operation nothing enforces."""
    from kanban_pro.core.addressing import COMPOSITE_OPERATIONS, GRANTABLE_OPERATIONS

    # The REAL stack: `claim_card` and `raise_attention` are RecordingBackend's, so a stack
    # assembled without it answers this question wrongly and the assertion means nothing.
    recording = RecordingBackend(
        AugmentingBackend(MemoryBackend()),
        ChangeLog(None),
        "agent:x",
        claims=ClaimStore(None),
        dedupe=DedupeStore(None),
    )
    stack = BoardScopeBackend(
        OperationPolicyBackend(ActorPolicyBackend(recording, "agent:x"), lambda: [{"name": "b"}]),
        frozenset({"b"}),
    )
    for op in GRANTABLE_OPERATIONS:
        assert hasattr(stack, op), f"{op} is grantable but the guard cannot see it"
    for op in COMPOSITE_OPERATIONS:
        assert not hasattr(stack, op), f"{op} is reachable and should therefore be grantable"
    assert GRANTABLE_OPERATIONS and COMPOSITE_OPERATIONS


def test_keyfile_refuses_a_composite_operation_naming_what_to_grant_instead() -> None:
    text = (
        "[keys.j]\n"
        'token = "kp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"\n'
        'actor = "agent:j"\n'
        'read = ["signals"]\n'
        'allow = { signals = ["finish_card"] }\n'
    )
    with pytest.raises(KeyRingError) as exc:
        KeyRing.loads(text, "t")
    message = str(exc.value)
    assert "finish_card" in message
    assert "grant nothing" in message
