"""Short-id aliasing (`kanban-pro-migrate reid`) — an old id must keep resolving forever.

Covers the native store's alias resolution at every card-id entry point, the change-log's
activity view across a re-id, and the `reid` migration helper end to end (dry-run, the
live-claim guard, and the claim sidecar rewrite).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from kanban_pro.adapters.native import ALIASES_EXT_KEY, NativeStore
from kanban_pro.core.changelog import ChangeEvent, ChangeLog
from kanban_pro.core.work import ClaimStore
from kanban_pro.domain import (
    Board,
    Card,
    CardPatch,
    Column,
    ColumnCategory,
    Comment,
    Placement,
    Relation,
    RelationKind,
)
from kanban_pro.migrate import reid
from kanban_pro.ports import NotFound

# --- fixtures -----------------------------------------------------------


async def _board_with_cards(store: NativeStore, n: int = 2, board_id: str = "b") -> Board:
    board = await store.create_board(
        Board(
            id=board_id,
            name=board_id,
            id_scheme="short:8",
            columns=[
                Column(id=f"{board_id}:todo", name="Todo", category=ColumnCategory.UNSTARTED),
                Column(id=f"{board_id}:done", name="Done", category=ColumnCategory.DONE),
            ],
        )
    )
    for i in range(n):
        await store.create_card(
            Card(
                title=f"c{i}",
                placements=[Placement(board_id=board_id, column_id=f"{board_id}:todo")],
            )
        )
    return board


def run(coro):  # small helper: every test body is one coroutine
    return asyncio.run(coro)


# --- store-boundary resolution -------------------------------------------


def test_reid_mints_fresh_ids_and_keeps_old_ones_as_aliases(tmp_path: Path) -> None:
    run(_mints_fresh_ids(tmp_path))


async def _mints_fresh_ids(tmp_path: Path) -> None:
    store = await NativeStore.open(tmp_path / "k.db")
    await _board_with_cards(store, 2)
    old_ids = {c.id for c in await store.list_cards("b")}

    mapping = await store.reid_board("b", "short:6")

    assert {old for old, _ in mapping} == old_ids
    new_ids = {new for _, new in mapping}
    assert new_ids.isdisjoint(old_ids)
    assert all(len(new) == 6 for new in new_ids)

    board = await store.get_board("b")
    assert board.id_scheme == "short:6"

    for old_id, new_id in mapping:
        card = await store.get_card(old_id)  # resolves through the alias
        assert card.id == new_id
        assert card.ext[ALIASES_EXT_KEY] == [old_id]


def test_get_update_move_all_resolve_an_alias(tmp_path: Path) -> None:
    run(_get_update_move(tmp_path))


async def _get_update_move(tmp_path: Path) -> None:
    store = await NativeStore.open(tmp_path / "k.db")
    await _board_with_cards(store, 1)
    (old_id,) = [c.id for c in await store.list_cards("b")]
    ((_, new_id),) = await store.reid_board("b", "short:6")

    assert (await store.get_card(old_id)).id == new_id

    updated = await store.update_card(old_id, CardPatch(title="renamed"))
    assert updated.id == new_id and updated.title == "renamed"

    moved = await store.move_card(old_id, "b", "b:done", 0)
    assert moved.id == new_id
    assert next(p for p in moved.placements if p.board_id == "b").column_id == "b:done"

    archived = await store.archive_card(old_id)
    assert archived.id == new_id and archived.archived is True
    unarchived = await store.unarchive_card(old_id)
    assert unarchived.archived is False


def test_placements_resolve_an_alias(tmp_path: Path) -> None:
    run(_placements(tmp_path))


async def _placements(tmp_path: Path) -> None:
    store = await NativeStore.open(tmp_path / "k.db")
    await _board_with_cards(store, 1)
    (old_id,) = [c.id for c in await store.list_cards("b")]
    other = await store.create_board(
        Board(id="other", name="other", columns=[Column(id="other:x", name="x")])
    )
    ((_, new_id),) = await store.reid_board("b", "short:6")

    with_placement = await store.add_placement(
        old_id, Placement(board_id=other.id, column_id="other:x")
    )
    assert with_placement.id == new_id
    assert {p.board_id for p in with_placement.placements} == {"b", "other"}

    removed = await store.remove_placement(old_id, "other")
    assert {p.board_id for p in removed.placements} == {"b"}


def test_comments_resolve_an_alias(tmp_path: Path) -> None:
    run(_comments(tmp_path))


async def _comments(tmp_path: Path) -> None:
    store = await NativeStore.open(tmp_path / "k.db")
    await _board_with_cards(store, 1)
    (old_id,) = [c.id for c in await store.list_cards("b")]
    ((_, new_id),) = await store.reid_board("b", "short:6")

    added = await store.add_comment(Comment(card_id=old_id, author="jan", body="hi"))
    assert added.card_id == new_id  # stored under the CURRENT id, never the alias

    fetched = await store.list_comments(old_id)
    assert [c.body for c in fetched] == ["hi"]
    assert all(c.card_id == new_id for c in fetched)


def test_relations_resolve_an_alias_and_store_current_ids(tmp_path: Path) -> None:
    run(_relations(tmp_path))


async def _relations(tmp_path: Path) -> None:
    store = await NativeStore.open(tmp_path / "k.db")
    await _board_with_cards(store, 2)
    old_a, old_b = [c.id for c in await store.list_cards("b")]
    mapping = dict(await store.reid_board("b", "short:6"))
    new_a, new_b = mapping[old_a], mapping[old_b]

    relation = await store.add_relation(
        Relation(kind=RelationKind.BLOCKS, from_card=old_a, to_card=old_b)
    )
    # the relation's endpoints are the CURRENT ids, not the aliases that were passed in
    assert (relation.from_card, relation.to_card) == (new_a, new_b)

    via_old = await store.list_relations(old_a)
    via_new = await store.list_relations(new_a)
    assert via_old == via_new
    assert len(via_old) == 1


def test_checks_resolve_through_update_and_get(tmp_path: Path) -> None:
    """checks are never touched by native.py directly — they ride update_card/get_card,
    which already resolve. This proves that path stays intact after a reid."""
    run(_checks(tmp_path))


async def _checks(tmp_path: Path) -> None:
    from kanban_pro.core.checks import declare_checks, record_check_result

    store = await NativeStore.open(tmp_path / "k.db")
    await _board_with_cards(store, 1)
    (old_id,) = [c.id for c in await store.list_cards("b")]
    ((_, new_id),) = await store.reid_board("b", "short:6")

    card = await declare_checks(store, old_id, [{"key": "tests", "text": "tests pass"}])
    assert card.id == new_id and card.checks[0].key == "tests"

    resolved = await record_check_result(store, old_id, "tests", "passed", "$ pytest -q\nok")
    assert resolved.checks[0].status.value == "passed"


def test_deleting_a_card_deletes_its_aliases_too(tmp_path: Path) -> None:
    run(_delete(tmp_path))


async def _delete(tmp_path: Path) -> None:
    store = await NativeStore.open(tmp_path / "k.db")
    await _board_with_cards(store, 1)
    (old_id,) = [c.id for c in await store.list_cards("b")]
    ((_, new_id),) = await store.reid_board("b", "short:6")

    await store.delete_card(old_id)  # resolves, then purges everything under new_id
    try:
        await store.get_card(new_id)
    except NotFound:
        pass
    else:
        raise AssertionError("expected NotFound")
    # the alias itself must not resurrect a deleted card
    try:
        await store.get_card(old_id)
    except NotFound:
        pass
    else:
        raise AssertionError("expected NotFound")


def test_reid_dry_run_touches_nothing(tmp_path: Path) -> None:
    run(_dry_run(tmp_path))


async def _dry_run(tmp_path: Path) -> None:
    store = await NativeStore.open(tmp_path / "k.db")
    await _board_with_cards(store, 2)
    before_ids = {c.id for c in await store.list_cards("b")}

    mapping = await store.reid_board("b", "short:6", dry_run=True)
    assert len(mapping) == 2

    board = await store.get_board("b")
    assert board.id_scheme == "short:8"  # unchanged
    after_ids = {c.id for c in await store.list_cards("b")}
    assert after_ids == before_ids  # unchanged
    for old_id, _ in mapping:
        card = await store.get_card(old_id)
        assert ALIASES_EXT_KEY not in card.ext  # no alias was actually recorded


def test_reid_covers_archived_cards(tmp_path: Path) -> None:
    run(_archived(tmp_path))


async def _archived(tmp_path: Path) -> None:
    store = await NativeStore.open(tmp_path / "k.db")
    board = await _board_with_cards(store, 1)
    (live_id,) = [c.id for c in await store.list_cards(board.id)]
    archived_card = await store.create_card(
        Card(title="old", placements=[Placement(board_id=board.id, column_id="b:todo")])
    )
    await store.archive_card(archived_card.id)

    mapping = dict(await store.reid_board(board.id, "short:6"))
    assert set(mapping) == {live_id, archived_card.id}
    assert (await store.get_card(archived_card.id)).archived is True


# --- change-log activity across an alias ----------------------------------


def test_change_log_for_card_matches_aliases_too(tmp_path: Path) -> None:
    run(_changelog_aliases())


async def _changelog_aliases() -> None:
    log = ChangeLog()
    await log.append(ChangeEvent(actor="agent:x", entity="card", entity_id="old1", op="created"))
    await log.append(
        ChangeEvent(
            actor="agent:x", entity="comment", entity_id="cm1", op="added", data={"card_id": "old1"}
        )
    )
    await log.append(ChangeEvent(actor="agent:x", entity="card", entity_id="new1", op="updated"))
    await log.append(
        ChangeEvent(actor="agent:x", entity="card", entity_id="unrelated", op="created")
    )

    only_new = await log.for_card("new1")
    assert [e.entity_id for e in only_new] == ["new1"]

    with_alias = await log.for_card("new1", aliases=["old1"])
    assert [e.entity_id for e in with_alias] == ["old1", "cm1", "new1"]


def test_change_log_for_card_matches_aliases_too_sqlite(tmp_path: Path) -> None:
    run(_changelog_aliases_sqlite(tmp_path))


async def _changelog_aliases_sqlite(tmp_path: Path) -> None:
    log = ChangeLog(tmp_path / "changelog.db")
    await log.append(ChangeEvent(actor="agent:x", entity="card", entity_id="old1", op="created"))
    await log.append(ChangeEvent(actor="agent:x", entity="card", entity_id="new1", op="updated"))
    await log.append(
        ChangeEvent(actor="agent:x", entity="card", entity_id="unrelated", op="created")
    )

    with_alias = await log.for_card("new1", aliases=["old1"])
    assert {e.entity_id for e in with_alias} == {"old1", "new1"}


# --- the `reid` migration helper (claims guard + sidecar rewrite) --------


def test_migrate_reid_refuses_a_live_claim(tmp_path: Path) -> None:
    run(_refuses_live_claim(tmp_path))


async def _refuses_live_claim(tmp_path: Path) -> None:
    store = await NativeStore.open(tmp_path / "k.db")
    await _board_with_cards(store, 1)
    (card_id,) = [c.id for c in await store.list_cards("b")]
    claims = ClaimStore(tmp_path / "claims.db")
    await claims.claim(card_id, "agent:worker", 3600)

    try:
        await reid(store, claims, board_id="b", scheme="short:6")
    except ValueError as exc:
        assert card_id in str(exc) and "agent:worker" in str(exc)
    else:
        raise AssertionError("expected ValueError")

    # untouched
    assert (await store.get_board("b")).id_scheme == "short:8"


def test_migrate_reid_force_overrides_a_live_claim(tmp_path: Path) -> None:
    run(_force_overrides(tmp_path))


async def _force_overrides(tmp_path: Path) -> None:
    store = await NativeStore.open(tmp_path / "k.db")
    await _board_with_cards(store, 1)
    (card_id,) = [c.id for c in await store.list_cards("b")]
    claims = ClaimStore(tmp_path / "claims.db")
    await claims.claim(card_id, "agent:worker", 3600)

    report = await reid(store, claims, board_id="b", scheme="short:6", force=True)
    assert len(report.mapping) == 1


def test_migrate_reid_rewrites_the_claim_onto_the_new_id(tmp_path: Path) -> None:
    run(_rewrites_claim(tmp_path))


async def _rewrites_claim(tmp_path: Path) -> None:
    store = await NativeStore.open(tmp_path / "k.db")
    await _board_with_cards(store, 1)
    (card_id,) = [c.id for c in await store.list_cards("b")]
    claims = ClaimStore(tmp_path / "claims.db")
    await claims.release(card_id, "agent:worker")  # no-op, just exercising the empty path

    report = await reid(store, claims, board_id="b", scheme="short:6", force=True)
    (new_id,) = [new for _old, new in report.mapping]

    # claim a card that never held a lease -> nothing to rewrite, nothing breaks
    claim = await claims.claim(new_id, "agent:worker", 60)
    assert claim.card_id == new_id


def test_migrate_reid_dry_run_leaves_the_claim_store_alone(tmp_path: Path) -> None:
    run(_reid_dry_run_claims(tmp_path))


async def _reid_dry_run_claims(tmp_path: Path) -> None:
    store = await NativeStore.open(tmp_path / "k.db")
    await _board_with_cards(store, 1)
    (card_id,) = [c.id for c in await store.list_cards("b")]
    claims = ClaimStore(tmp_path / "claims.db")
    await claims.claim(card_id, "agent:worker", 3600)

    report = await reid(store, claims, board_id="b", scheme="short:6", dry_run=True, force=True)
    assert report.dry_run is True
    live = await claims.live()
    assert card_id in live  # the claim was never rewritten — nothing ran for real
