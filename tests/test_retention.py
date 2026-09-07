"""Auto-archiving stale cards — and above all, which cards it must never touch.

A board only grows. A finished card keeps its work report, findings, session records and
check evidence, none of which shrink; on a real 21-card board the finished cards were 420 KB
of 486 KB, and that board crossed the 1 MiB SSE ceiling and stopped being listable at all.

So a sweep is worth having. What makes it SAFE is that it is narrow: terminal and untriaged
work only, matched by category rather than by column name, with live lanes refused whatever
the caller passes. The tests that matter here are the refusals — an over-eager sweep hides
work, and hidden work is worse than a big board.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from kanban_pro.core.retention import DEFAULT_CATEGORIES, stale_cards
from kanban_pro.domain import Card, Placement
from kanban_pro.domain import ColumnCategory as C

NOW = datetime(2026, 8, 27, 12, 0, tzinfo=UTC)

COLUMNS = {
    "b:triage": C.TRIAGE,
    "b:todo": C.BACKLOG,
    "b:staging": C.BACKLOG,  # merged, awaiting deploy — the trap
    "b:ready": C.UNSTARTED,
    "b:running": C.STARTED,
    "b:blocked": C.STARTED,
    "b:review": C.STARTED,
    "b:done": C.DONE,
    "b:wont-do": C.CANCELED,
}


def _card(
    cid: str,
    column: str,
    *,
    age_days: float = 30.0,
    archived: bool = False,
    updated: datetime | None = ...,
) -> Card:  # type: ignore[assignment]
    stamp = NOW - timedelta(days=age_days) if updated is ... else updated
    return Card(
        id=cid,
        title=f"card {cid}",
        archived=archived,
        updated_at=stamp,
        placements=[Placement(board_id="b", column_id=column, position=0)],
    )


def _swept(cards, **kw):
    return [c.id for c in stale_cards(cards, COLUMNS, now=NOW, **kw)]


# ── what it takes ─────────────────────────────────────────────────────────────────────


def test_finished_and_untriaged_work_is_swept():
    cards = [
        _card("done", "b:done"),
        _card("cancelled", "b:wont-do"),
        _card("untriaged", "b:triage"),
    ]
    assert set(_swept(cards)) == {"done", "cancelled", "untriaged"}


def test_the_default_categories_are_exactly_terminal_plus_triage():
    assert DEFAULT_CATEGORIES == frozenset({C.DONE, C.CANCELED, C.TRIAGE})


# ── what it must never take ───────────────────────────────────────────────────────────


def test_live_work_is_never_swept_however_old():
    """A card in ready, running, review or blocked is live. Age is not evidence otherwise."""
    cards = [_card(n, f"b:{n}", age_days=400) for n in ("ready", "running", "blocked", "review")]
    assert _swept(cards) == []


def test_a_caller_cannot_opt_into_sweeping_live_lanes():
    """ "Archive everything older than 14 days" is a plausible thing to write and it would
    hide the blocked card that most needs seeing. The guard is not a default."""
    cards = [_card("blocked", "b:blocked", age_days=400), _card("done", "b:done", age_days=400)]
    got = _swept(cards, categories=frozenset({C.STARTED, C.UNSTARTED, C.DONE}))
    assert got == ["done"], "STARTED/UNSTARTED must be stripped from any request"


def test_staging_is_not_swept_by_default_even_though_it_is_backlog():
    """THE TRAP. The agent-lifecycle preset maps `staging` to BACKLOG, but a card in staging
    has MERGED and is waiting to be deployed. Sweeping the category wholesale would quietly
    archive shipped work."""
    assert _swept([_card("shipped", "b:staging", age_days=400)]) == []


def test_backlog_can_still_be_swept_when_a_caller_asks_for_it_explicitly():
    """Not forbidden — just never implicit. A board that means "untriaged" by backlog says so."""
    assert _swept([_card("old", "b:todo", age_days=400)], categories=frozenset({C.BACKLOG})) == [
        "old"
    ]


# ── the clock ─────────────────────────────────────────────────────────────────────────


def test_a_card_touched_inside_the_window_stays():
    assert _swept([_card("fresh", "b:done", age_days=13.9)]) == []
    assert _swept([_card("stale", "b:done", age_days=14.1)]) == ["stale"]


def test_a_card_with_no_timestamp_is_never_swept():
    """Unknown age is not the same as old."""
    assert _swept([_card("nodate", "b:done", updated=None)]) == []


def test_a_naive_timestamp_is_read_as_utc_rather_than_guessed():
    """Otherwise a card's age changes with the reader's timezone. Erring toward "younger"
    only ever delays an archive, which is the harmless direction."""
    naive = (NOW - timedelta(days=20)).replace(tzinfo=None)
    assert _swept([_card("legacy", "b:done", updated=naive)]) == ["legacy"]


def test_an_already_archived_card_is_not_swept_again():
    assert _swept([_card("gone", "b:done", archived=True)]) == []


def test_the_oldest_go_first():
    cards = [
        _card("mid", "b:done", age_days=30),
        _card("oldest", "b:done", age_days=99),
        _card("newest", "b:done", age_days=15),
    ]
    assert _swept(cards) == ["oldest", "mid", "newest"]


# ── columns it does not understand ────────────────────────────────────────────────────


def test_an_unknown_column_is_left_alone():
    """An unknown column is not evidence the card is finished, and guessing from its name is
    the thing matching-by-category exists to avoid."""
    assert _swept([_card("elsewhere", "b:some-new-lane", age_days=400)]) == []


def test_days_must_be_a_real_window():
    with pytest.raises(ValueError):
        stale_cards([], COLUMNS, days=0, now=NOW)


# ── a card tracking a ticket that is still open is not "never triaged" ──────────────────


def _tracking(cid, status):
    card = _card(cid, "b:triage", age_days=400)
    return card.model_copy(update={"ext": {"jira": {"key": "AIR-1", "status": status}}})


def test_a_triage_card_whose_ticket_is_still_open_is_spared():
    """2026-09-03: the sweep archived the AIR-2609 tracking card out of `triage` while the
    ticket was In Progress and its MR open. An untouched card in `triage` is only "never
    triaged" when nothing outside the board says it is live."""
    assert _swept([_tracking("live", "In Progress"), _tracking("todo", "To Do")]) == []


def test_a_triage_card_whose_ticket_is_finished_still_goes():
    assert _swept(
        [_tracking("done", "Done"), _tracking("cz", "Hotovo"), _tracking("wontfix", "Won't fix")]
    ) == ["done", "cz", "wontfix"]


def test_a_ticket_status_the_set_does_not_know_keeps_the_card():
    assert _swept([_tracking("odd", "Čeká na zákazníka")]) == []
