"""Canonical <-> Jira Cloud REST v3 translation (pure functions — no I/O).

Statuses map to `ColumnCategory` by `statusCategory.key` (`new`/`indeterminate`/
`done`), never by name — Jira sites localise status names ("Hotovo" on a Czech site)
but the category key is fixed vocabulary. An unrecognised key falls back to
`UNSTARTED` rather than raising: a Jira admin adding a new category should not take a
whole board offline.

Priority maps by NAME through an explicit table, not by id or ordinal position. Jira's
own priority ids run the opposite direction from kanban-pro's 0-10 (higher = more
urgent), and different sites ship different default schemes (Highest/Blocker vs.
High/Major are two separate defaults), so id or position would silently swap ends on
some site somewhere.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from kanban_pro.adapters.jira.client import adf_to_text
from kanban_pro.domain import Board, Card, Column, ColumnCategory, Comment, Placement

_CATEGORY_BY_KEY: dict[str, ColumnCategory] = {
    "new": ColumnCategory.UNSTARTED,
    "indeterminate": ColumnCategory.STARTED,
    "done": ColumnCategory.DONE,
}

_PRIORITY_BY_NAME: dict[str, int] = {
    "highest": 9,
    "blocker": 9,
    "high": 7,
    "major": 7,
    "medium": 5,
    "low": 3,
    "minor": 3,
    "lowest": 1,
    "trivial": 1,
}


def _priority(name: str | None) -> int:
    return _PRIORITY_BY_NAME.get((name or "").strip().lower(), 0)


def _parse_dt(value: Any) -> datetime | None:
    return datetime.fromisoformat(str(value)) if value else None


def column(raw_status: dict[str, Any], order: int = 0) -> Column:
    category_key = str((raw_status.get("statusCategory") or {}).get("key") or "")
    return Column(
        id=str(raw_status["id"]),
        name=str(raw_status.get("name") or raw_status["id"]),
        order=order,
        category=_CATEGORY_BY_KEY.get(category_key, ColumnCategory.UNSTARTED),
    )


#: Lanes read left to right as work flows: Jira hands statuses back in its own order,
#: which put Done first on a real project — where a kanban reader expects triage.
_CATEGORY_ORDER = {"new": 0, "indeterminate": 1, "done": 2}


def board(project_key: str, statuses: list[dict[str, Any]]) -> Board:
    ordered = sorted(
        enumerate(statuses),
        key=lambda pair: (
            _CATEGORY_ORDER.get(str((pair[1].get("statusCategory") or {}).get("key") or ""), 0),
            pair[0],
        ),
    )
    return Board(
        id=project_key,
        # the tracker says so in the name: a native board may carry the same key (`vlm`
        # beside the VLM Jira project), and two boards both reading "VLM" were taken for one
        name=f"{project_key} (Jira)",
        columns=[column(s, i) for i, (_, s) in enumerate(ordered)],
    )


def card(raw_issue: dict[str, Any], project_key: str, base_url: str) -> Card:
    """A fetched issue always carries its own live status, so the board's column set is
    not needed here — and asking for it would cost a status round trip per listing."""
    fields = raw_issue.get("fields") or {}
    status = fields.get("status") or {}
    category = status.get("statusCategory") or {}
    assignee = fields.get("assignee")
    reporter = fields.get("reporter")
    priority = fields.get("priority") or {}
    issue_type = fields.get("issuetype") or {}
    key = str(raw_issue["key"])
    return Card(
        id=key,
        title=str(fields.get("summary") or ""),
        description=(
            adf_to_text(fields["description"]).strip() if "description" in fields else None
        ),
        priority=_priority(priority.get("name")),
        labels=list(fields.get("labels") or []),
        assignees=(
            [str(assignee["displayName"])]
            if isinstance(assignee, dict) and assignee.get("displayName")
            else []
        ),
        created_at=_parse_dt(fields.get("created")),
        updated_at=_parse_dt(fields.get("updated")),
        placements=[Placement(board_id=project_key, column_id=str(status.get("id") or ""))],
        ext={
            "jira": {
                "issue_type": str(issue_type.get("name") or ""),
                "reporter": (
                    str(reporter.get("displayName") or "") if isinstance(reporter, dict) else ""
                ),
                "reporter_account_id": (
                    str(reporter.get("accountId") or "") if isinstance(reporter, dict) else ""
                ),
                "assignee_account_id": (
                    str(assignee.get("accountId") or "") if isinstance(assignee, dict) else ""
                ),
                "status_name": str(status.get("name") or ""),
                "status_category": str(category.get("key") or ""),
                "priority_name": str(priority.get("name") or ""),
                "url": f"{base_url.rstrip('/')}/browse/{key}",
            }
        },
    )


def _comment_id(card_id: str, jira_comment_id: str) -> str:
    """Deterministic across polls: repeated fetches of an unchanged Jira comment
    produce the SAME kanban-pro Comment id, so a poll never duplicates it."""
    return f"jira:{card_id}:{jira_comment_id}"


def comment(raw_comment: dict[str, Any], card_id: str) -> Comment:
    jira_comment_id = str(raw_comment.get("id") or "")
    author = raw_comment.get("author") or {}
    return Comment(
        id=_comment_id(card_id, jira_comment_id),
        card_id=card_id,
        author=str(author.get("displayName") or ""),
        body=adf_to_text(raw_comment.get("body")).strip(),
        created_at=_parse_dt(raw_comment.get("created")),
        ext={
            "origin": "jira",
            "jira_comment_id": jira_comment_id,
            "jira_author_account_id": str(author.get("accountId") or ""),
        },
    )


__all__ = ["board", "card", "column", "comment"]
