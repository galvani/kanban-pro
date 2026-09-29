"""Idempotency dedupe + attention flag tests."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import (
    ATTENTION_EXT_KEY,
    ATTENTION_HELD_EXT_KEY,
    AugmentingBackend,
    ChangeLog,
    DedupeStore,
    RecordingBackend,
    attention_blocks,
)
from kanban_pro.core.recording import ATTENTION_HELD_MAX
from kanban_pro.core.work_report import answer_work_report_question
from kanban_pro.domain import Board, BoardPatch, Card, Column, Comment, Placement
from kanban_pro.ports import Conflict


def _stack(dedupe: DedupeStore | None = None) -> tuple[RecordingBackend, ChangeLog]:
    log = ChangeLog()
    backend = RecordingBackend(AugmentingBackend(MemoryBackend()), log, "agent:test", dedupe=dedupe)
    return backend, log


async def _seed(be: RecordingBackend) -> Board:
    return await be.create_board(Board(name="B", columns=[Column(name="todo")]))


def test_create_card_dedupes_on_key() -> None:
    asyncio.run(_create_dedupes())


async def _create_dedupes() -> None:
    be, log = _stack()
    board = await _seed(be)
    placement = Placement(board_id=board.id, column_id=board.columns[0].id)

    first = await be.create_card(Card(title="T", placements=[placement]), idempotency_key="k1")
    retry = await be.create_card(Card(title="T", placements=[placement]), idempotency_key="k1")
    assert retry.id == first.id  # the ORIGINAL result, not a twin

    assert len(await be.list_cards(board.id)) == 1  # no duplicate on the board
    created_events = [e for e in await log.since(0) if e.kind == "card.created"]
    assert len(created_events) == 1  # and no duplicate history

    other = await be.create_card(Card(title="T", placements=[placement]), idempotency_key="k2")
    assert other.id != first.id  # different key = genuinely new card

    # comment dedupe: same key returns the original comment
    c1 = await be.add_comment(
        Comment(card_id=first.id, author="a", body="hi"), idempotency_key="c1"
    )
    c2 = await be.add_comment(
        Comment(card_id=first.id, author="a", body="hi"), idempotency_key="c1"
    )
    assert c1.id == c2.id
    assert len(await be.list_comments(first.id)) == 1


def test_dedupe_kind_namespacing_and_ttl(tmp_path: Path) -> None:
    asyncio.run(_kinds_and_ttl(tmp_path / "dedupe.db"))


async def _kinds_and_ttl(db: Path) -> None:
    store = DedupeStore(db)
    await store.put("card", "k", '{"card": true}')
    assert await store.get("comment", "k") is None  # same key, different kind: no clash
    assert await store.get("card", "k") == '{"card": true}'

    fresh = DedupeStore(db)  # persists across reopen
    assert await fresh.get("card", "k") == '{"card": true}'

    # expired entries are misses (simulate by rewriting expiry into the past)
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE idempotency SET expires_at=?", (datetime(2000, 1, 1, tzinfo=UTC).isoformat(),)
    )
    conn.commit()
    conn.close()
    assert await fresh.get("card", "k") is None


def test_attention_raise_and_clear() -> None:
    asyncio.run(_attention())


async def _attention() -> None:
    be, log = _stack()
    board = await _seed(be)
    card = await be.create_card(
        Card(
            title="T",
            ext={"keep": 1},
            placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
        )
    )

    flagged = await be.raise_attention(card.id, "which auth provider?", for_actor="human:jan")
    flag = dict(flagged.ext[ATTENTION_EXT_KEY])
    raised_at = flag.pop("raised_at")
    assert raised_at.startswith("20") and raised_at.endswith("+00:00")
    assert flag == {
        "reason": "which auth provider?",
        "raised_by": "agent:test",
        "for": "human:jan",
        "severity": "block",  # the default: a real question STOPS the work
        "kind": "work",  # the default: a decision only a person can make
    }
    assert flagged.ext["keep"] == 1  # shallow-merge left the rest alone

    cleared = await be.clear_attention(card.id, resolution="use oauth")
    assert ATTENTION_EXT_KEY not in cleared.ext  # None removed the key (Q17)
    assert cleared.ext["keep"] == 1

    events = [(e.kind, e.data) for e in await log.since(0) if e.entity == "attention"]
    assert events == [
        # severity rides on the EVENT too, so a notifier can filter (DM on block, log a warn)
        # without fetching the card
        (
            "attention.raised",
            {
                "reason": "which auth provider?",
                "for_actor": "human:jan",
                "severity": "block",
                "kind": "work",
            },
        ),
        ("attention.cleared", {"resolution": "use oauth"}),
    ]
    assert all(e.actor == "agent:test" for e in await log.since(0) if e.entity == "attention")


def test_attention_severity_decides_whether_the_work_stops() -> None:
    asyncio.run(_severity())


async def _severity() -> None:
    """Not every attention is a question. `warn`/`info` are visible but non-blocking — a worker
    with something merely worth knowing used to have to HALT the card in order to say it."""
    be, _log = _stack()
    board = await _seed(be)
    card = await be.create_card(
        Card(title="t", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )

    noted = await be.raise_attention(card.id, "skipped a flaky test", severity="warn")
    assert noted.ext[ATTENTION_EXT_KEY]["severity"] == "warn"
    assert not attention_blocks(noted.ext)  # the card keeps flowing

    asked = await be.raise_attention(card.id, "which auth provider?", severity="block")
    assert attention_blocks(asked.ext)  # this one halts the lane

    # a flag raised BEFORE severity existed carries none — it must still block, or a card that
    # was waiting on a human would silently start flowing again on upgrade
    legacy = {ATTENTION_EXT_KEY: {"reason": "old", "raised_by": "agent:x", "for": "human:jan"}}
    assert attention_blocks(legacy)

    try:
        await be.raise_attention(card.id, "typo", severity="urgent")
    except Conflict as e:
        assert "severity must be one of" in str(e)
    else:
        raise AssertionError("an unknown severity must be refused, not silently accepted")


def test_attention_kind_defaults_to_work_and_is_stored() -> None:
    asyncio.run(_kind_default())


async def _kind_default() -> None:
    be, log = _stack()
    board = await _seed(be)
    card = await be.create_card(
        Card(title="t", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )

    flagged = await be.raise_attention(card.id, "which auth provider?")
    assert flagged.ext[ATTENTION_EXT_KEY]["kind"] == "work"

    events = [e for e in await log.since(0) if e.kind == "attention.raised"]
    assert events[-1].data["kind"] == "work"


def test_attention_kind_machinery_is_stored() -> None:
    asyncio.run(_kind_machinery())


async def _kind_machinery() -> None:
    be, log = _stack()
    board = await _seed(be)
    card = await be.create_card(
        Card(title="t", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )

    flagged = await be.raise_attention(card.id, "worktree provisioning failed", kind="machinery")
    assert flagged.ext[ATTENTION_EXT_KEY]["kind"] == "machinery"

    events = [e for e in await log.since(0) if e.kind == "attention.raised"]
    assert events[-1].data["kind"] == "machinery"


def test_attention_invalid_kind_is_refused() -> None:
    asyncio.run(_kind_invalid())


async def _kind_invalid() -> None:
    be, log = _stack()
    board = await _seed(be)
    card = await be.create_card(
        Card(title="t", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )

    try:
        await be.raise_attention(card.id, "typo", kind="urgent")
    except Conflict as e:
        assert "kind must be one of" in str(e)
    else:
        raise AssertionError("an unknown kind must be refused, not silently accepted")

    assert ATTENTION_EXT_KEY not in (await be.get_card(card.id)).ext
    assert not [e for e in await log.since(0) if e.entity == "attention"]


async def _resting_board(be: RecordingBackend) -> Board:
    """A board whose `ready` lane auto-clears attention on arrival (the real default board)."""
    board = await be.create_board(
        Board(name="B", columns=[Column(name="ready"), Column(name="running")])
    )
    return await be.update_board(
        board.id, BoardPatch(ext={"auto_clear_attention_columns": [board.columns[0].id]})
    )


def test_move_into_an_auto_clear_column_clears_the_flag() -> None:
    asyncio.run(_auto_clear_on_arrival())


async def _auto_clear_on_arrival() -> None:
    """A card reaching a resting lane is, by the board's config, waiting on nobody."""
    be, log = _stack()
    board = await _resting_board(be)
    ready, running = board.columns[0].id, board.columns[1].id
    card = await be.create_card(
        Card(title="t", placements=[Placement(board_id=board.id, column_id=running)])
    )
    await be.raise_attention(card.id, "which auth provider?", severity="block")

    moved = await be.move_card(card.id, board.id, ready, 0)
    assert ATTENTION_EXT_KEY not in (await be.get_card(moved.id)).ext

    cleared = [e for e in await log.since(0) if e.kind == "attention.cleared"]
    assert cleared[-1].data == {"resolution": f"moved to {ready}"}


def test_blocking_attention_is_refused_in_a_resting_lane() -> None:
    asyncio.run(_no_block_in_resting_lane())


async def _no_block_in_resting_lane() -> None:
    """The stranding bug (VLM-75, 2026-07-13): auto-clear only runs on ARRIVAL, so a `block`
    raised on a card ALREADY resting in that lane is cleared by nothing and hides the card from
    every queue — parked in a lane the board calls attention-free, freeable only by a human.
    Refuse it; the caller must move the card out first, or use a non-blocking severity."""
    be, log = _stack()
    board = await _resting_board(be)
    ready, running = board.columns[0].id, board.columns[1].id
    card = await be.create_card(
        Card(title="t", placements=[Placement(board_id=board.id, column_id=ready)])
    )

    try:
        await be.raise_attention(card.id, "work_report incomplete", severity="block")
    except Conflict as e:
        assert "resting in" in str(e)
    else:
        raise AssertionError("a blocking flag in an auto-clear lane strands the card")

    # refused writes never reach the card OR the log
    assert ATTENTION_EXT_KEY not in (await be.get_card(card.id)).ext
    assert not [e for e in await log.since(0) if e.entity == "attention"]

    # the signal is not lost — it just may not HALT a lane that nothing will unhalt
    noted = await be.raise_attention(card.id, "work_report incomplete", severity="warn")
    assert noted.ext[ATTENTION_EXT_KEY]["severity"] == "warn"
    assert not attention_blocks(noted.ext)

    # and the same block is fine once the card is out of the resting lane
    await be.move_card(card.id, board.id, running, 0)
    asked = await be.raise_attention(card.id, "work_report incomplete", severity="block")
    assert attention_blocks(asked.ext)


async def _answer_retracts_the_ask() -> None:
    """Answering a question clears the flag that asked it — but only a HUMAN's flag.

    Regression for LETU-361, 2026-08-31: Jan answered a design question on Slack, the
    answer was written onto the card, and the blocking attention demanding that very
    decision kept standing. `blocked` is deliberately not an auto-clear lane, so nothing
    ever retracted it.
    """
    be, log = _stack()
    board = await _seed(be)
    running = (await be.update_board(board.id, BoardPatch())).columns[0].id
    card = await be.create_card(
        Card(
            title="T",
            ext={"work_report": {"_v": 1, "questions": [{"id": "q1", "text": "A or B?"}]}},
            placements=[Placement(board_id=board.id, column_id=running)],
        )
    )

    await be.raise_attention(card.id, "A or B?", for_actor="human:jan")
    answered = await answer_work_report_question(be, card.id, "q1", "A", author="human:jan")

    assert ATTENTION_EXT_KEY not in answered.ext, "the answer must retract its own ask"
    q = answered.ext["work_report"]["questions"][0]
    assert (q["status"], q["answer"], q["answered_by"]) == ("answered", "A", "human:jan")
    assert [e.kind for e in await log.since(0) if e.entity == "attention"] == [
        "attention.raised",
        "attention.cleared",
    ]


def test_answering_a_question_retracts_the_human_flag_that_asked_it() -> None:
    asyncio.run(_answer_retracts_the_ask())


async def _answer_leaves_an_agent_flag_alone() -> None:
    """A flag addressed to another AGENT means something else broke — a stalled run, a
    dead environment. Answering a question does not resolve it, so it must survive."""
    be, _ = _stack()
    board = await _seed(be)
    card = await be.create_card(
        Card(
            title="T",
            ext={"work_report": {"_v": 1, "questions": [{"id": "q1", "text": "A or B?"}]}},
            placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
        )
    )

    await be.raise_attention(card.id, "stalled:timeout — run died", for_actor="agent:verde")
    answered = await answer_work_report_question(be, card.id, "q1", "A", author="human:jan")

    assert answered.ext[ATTENTION_EXT_KEY]["reason"] == "stalled:timeout — run died"


def test_answering_a_question_leaves_another_agents_flag_standing() -> None:
    asyncio.run(_answer_leaves_an_agent_flag_alone())


async def _answer_resolves_the_need_naming_it() -> None:
    be, _ = _stack()
    board = await _seed(be)
    running = (await be.update_board(board.id, BoardPatch())).columns[0].id
    needs = [
        {
            "id": "n1",
            "text": "Jan's answer to q-download-500 (fix here or split)",
            "needed_from": "human:jan",
            "status": "open",
        },
        {
            "id": "n2",
            "text": "Jan's answer to q-download-5000",
            "needed_from": "human:jan",
            "status": "open",
        },
        {
            "id": "n3",
            "text": "verde re-runs after q-download-500",
            "needed_from": "agent:verde",
            "status": "open",
        },
    ]
    card = await be.create_card(
        Card(
            title="T",
            ext={
                "work_report": {
                    "_v": 1,
                    "needs": needs,
                    "questions": [{"id": "q-download-500", "text": "fix here?"}],
                }
            },
            placements=[Placement(board_id=board.id, column_id=running)],
        )
    )

    answered = await answer_work_report_question(
        be, card.id, "q-download-500", "fix it here", author="human:jan"
    )

    by_id = {n["id"]: n for n in answered.ext["work_report"]["needs"]}
    assert by_id["n1"]["status"] == "resolved"
    assert "fix it here" in by_id["n1"]["resolution"]
    assert by_id["n2"]["status"] == "open", "a longer id is another question"
    assert by_id["n3"]["status"] == "open", "a need on an agent is not the person's answer"


def test_answering_a_question_resolves_the_open_need_that_names_it() -> None:
    asyncio.run(_answer_resolves_the_need_naming_it())


def test_a_warn_under_a_standing_block_is_held_not_swapped_in() -> None:
    asyncio.run(_warn_under_block())


async def _warn_under_block() -> None:
    """A block for verde, then a later warn from another sweep: the block stays the card's
    flag, the warn is kept beside it, and the caller is told it worked."""
    be, log = _stack()
    board = await _seed(be)
    card = await be.create_card(
        Card(title="t", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )
    await be.raise_attention(card.id, "all checks passed, close it", for_actor="agent:verde")

    got = await be.raise_attention(card.id, "MR shows evidence for no commit", severity="warn")
    await be.raise_attention(card.id, "MR shows evidence for no commit", severity="warn")
    await be.raise_attention(card.id, "fyi", severity="info")

    assert got.ext[ATTENTION_EXT_KEY]["reason"] == "all checks passed, close it"
    assert attention_blocks(got.ext)
    held = (await be.get_card(card.id)).ext[ATTENTION_HELD_EXT_KEY]
    assert [(h["reason"], h["severity"]) for h in held] == [
        ("MR shows evidence for no commit", "warn"),
        ("fyi", "info"),
    ]
    raised = [e.data for e in await log.since(0) if e.kind == "attention.raised"]
    assert [r.get("held") for r in raised] == [None, True, True, True]

    cleared = await be.clear_attention(card.id, resolution="closed")
    assert cleared.ext[ATTENTION_EXT_KEY]["reason"] == "fyi"
    assert [h["reason"] for h in cleared.ext[ATTENTION_HELD_EXT_KEY]] == [
        "MR shows evidence for no commit"
    ]
    events = [e.data for e in await log.since(0) if e.kind == "attention.cleared"]
    assert events == [{"resolution": "closed", "promoted": "fyi"}]

    cleared = await be.clear_attention(card.id)
    assert cleared.ext[ATTENTION_EXT_KEY]["reason"] == "MR shows evidence for no commit"
    assert ATTENTION_HELD_EXT_KEY not in cleared.ext
    cleared = await be.clear_attention(card.id)
    assert ATTENTION_EXT_KEY not in cleared.ext and ATTENTION_HELD_EXT_KEY not in cleared.ext


def test_a_block_replaces_a_block_and_holds_a_warn_it_lands_on() -> None:
    asyncio.run(_block_over_flags())


async def _block_over_flags() -> None:
    be, _log = _stack()
    board = await _seed(be)
    card = await be.create_card(
        Card(title="t", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )
    await be.raise_attention(card.id, "first question")
    latest = await be.raise_attention(card.id, "second question")
    assert latest.ext[ATTENTION_EXT_KEY]["reason"] == "second question"
    assert ATTENTION_HELD_EXT_KEY not in latest.ext

    await be.clear_attention(card.id)
    await be.raise_attention(card.id, "skipped a flaky test", severity="warn")
    asked = await be.raise_attention(card.id, "which auth provider?")
    assert asked.ext[ATTENTION_EXT_KEY]["reason"] == "which auth provider?"
    assert [h["reason"] for h in asked.ext[ATTENTION_HELD_EXT_KEY]] == ["skipped a flaky test"]


def test_held_flags_keep_only_the_newest() -> None:
    asyncio.run(_held_cap())


async def _held_cap() -> None:
    be, _log = _stack()
    board = await _seed(be)
    card = await be.create_card(
        Card(title="t", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )
    await be.raise_attention(card.id, "a question")
    for n in range(ATTENTION_HELD_MAX + 3):
        await be.raise_attention(card.id, f"warn {n}", severity="warn")
    held = (await be.get_card(card.id)).ext[ATTENTION_HELD_EXT_KEY]
    assert len(held) == ATTENTION_HELD_MAX
    assert held[-1]["reason"] == f"warn {ATTENTION_HELD_MAX + 2}"


def test_a_resting_lane_clears_the_held_flags_too() -> None:
    asyncio.run(_auto_clear_held())


async def _auto_clear_held() -> None:
    be, _log = _stack()
    board = await _resting_board(be)
    ready, running = board.columns[0].id, board.columns[1].id
    card = await be.create_card(
        Card(title="t", placements=[Placement(board_id=board.id, column_id=running)])
    )
    await be.raise_attention(card.id, "which auth provider?")
    await be.raise_attention(card.id, "a warning", severity="warn")

    await be.move_card(card.id, board.id, ready, 0)
    ext = (await be.get_card(card.id)).ext
    assert ATTENTION_EXT_KEY not in ext and ATTENTION_HELD_EXT_KEY not in ext
