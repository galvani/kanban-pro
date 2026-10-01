from datetime import UTC, datetime

from kanban_pro.core.projects import project_rows, state_of
from kanban_pro.domain import Board, Card, Column, ColumnCategory, Placement


def _board(bid):
    return Board(
        id=bid,
        name=bid,
        columns=[
            Column(id=f"{bid}:ready", name="ready", category=ColumnCategory.UNSTARTED),
            Column(id=f"{bid}:done", name="done", category=ColumnCategory.DONE),
            Column(id=f"{bid}:wont-do", name="wont-do", category=ColumnCategory.CANCELED),
        ],
    )


def _card(cid, bid, lane, archived=False, at=None):
    return Card(
        id=cid,
        title=cid,
        archived=archived,
        updated_at=at,
        placements=[Placement(board_id=bid, column_id=f"{bid}:{lane}")],
    )


REG = [
    {
        "name": "air",
        "jira_key": "AIR",
        "client": "dd",
        "end_customer": "Airstop",
        "contacts": ["a", "b"],
        "path": "/r/air",
    },
    {"name": "old", "jira_key": "OLD", "retired": True, "board": False},
    {"name": "nap", "suspended": True},
]
SUBS = [
    {"kind": "mr", "project": "g/air", "state": "active"},
    {"kind": "mr", "project": "g/air", "state": "active"},
    {"kind": "mr_project", "project": "g/air", "state": "active"},
    {"kind": "ticket_project", "project": "AIR", "state": "error"},
]


def test_state_reads_retired_before_suspended():
    assert state_of({"retired": True, "suspended": True}) == "retired"
    assert state_of({"suspended": True}) == "suspended"
    assert state_of({}) == "active"


def test_a_row_carries_customer_watches_and_the_boards_card_counts():
    t1, t2 = datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 9, 3, tzinfo=UTC)
    cards = [
        _card("1", "air", "ready", at=t1),
        _card("2", "air", "done", at=t2),
        _card("3", "air", "wont-do"),
        _card("4", "air", "ready", archived=True),
    ]
    rows = project_rows(REG, {"air": (_board("air"), cards)}, SUBS, {"air": "g/air"})
    air = rows[0]
    assert (air["state"], air["client"], air["end_customer"]) == ("active", "dd", "Airstop")
    assert air["watches"] == {"mrs": 2, "gitlab": "active", "jira": "error"}
    assert air["boards"] == [
        {"id": "air", "name": "air", "open": 1, "done": 2, "last_activity": t2.isoformat()}
    ]
    assert [r["state"] for r in rows] == ["active", "retired", "suspended"]
    assert rows[1]["board_wanted"] is False and rows[1]["boards"] == []


def test_unreadable_codehost_reads_as_unknown_not_as_unwatched():
    rows = project_rows(REG, {}, None, {})
    assert all(r["watches"] is None for r in rows)
