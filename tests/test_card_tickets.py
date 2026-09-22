"""The outline names a card's tickets in plain words, ours apart from the customer's."""

from __future__ import annotations

from kanban_pro.core.outline import card_outline
from kanban_pro.domain import Card, Placement


def _card(ext: dict) -> Card:
    return Card(
        id="c1",
        title="VLM-119: x",
        placements=[Placement(board_id="vlm", column_id="vlm:triage")],
        ext=ext,
    )


def test_a_card_with_both_stamps_says_which_ticket_is_ours_and_which_is_read_only():
    out = card_outline(
        _card(
            {
                "jira_ticket": {
                    "card": "VLM-119",
                    "owner": "ours",
                    "site": "ourshop",
                    "reporter": "Jan Kozák",
                    "status": "Backlog",
                    "url": "https://ourshop.atlassian.net/browse/VLM-119",
                },
                "jira_origin": {
                    "card": "SHOP-39",
                    "owner": "customer",
                    "site": "theirshop",
                    "status": "In Progress",
                    "assignee": "Jan Kozák",
                    "url": "https://theirshop.atlassian.net/browse/SHOP-39",
                },
            }
        )
    )
    tickets = out["tickets"]
    assert [(r["key"], r["writable"]) for r in tickets["rows"]] == [
        ("VLM-119", True),
        ("SHOP-39", False),
    ]
    note = tickets["note"]
    assert "VLM-119 on ourshop is OURS, reported by Jan Kozák" in note
    assert "SHOP-39 on theirshop is the CUSTOMER'S (In Progress): read-only" in note


def test_an_origin_stamp_without_owner_is_read_as_the_customers():
    out = card_outline(_card({"jira_origin": {"card": "SHOP-41", "status": "To Do"}}))
    [row] = out["tickets"]["rows"]
    assert row["owner"] == "customer" and row["writable"] is False


def test_a_card_without_stamps_has_no_tickets_section():
    assert "tickets" not in card_outline(_card({}))
