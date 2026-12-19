"""The projects registry (`~/.agents/data/projects.json`): the projects page, one row per
entry, and which boards agents may work, by the state of the project that names each board.

Pure: callers hand in the registry rows, the boards with their cards, and codehost-pro's
subscription rows; nothing here reads a file or a network.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Any

from ..domain import Board, Card, ColumnCategory

_CLOSED = (ColumnCategory.DONE, ColumnCategory.CANCELED)

#: A key's board scope may name this instead of boards: every board an active project names.
PROJECTS = "@projects"

Registry = Callable[[], Iterable[Mapping[str, Any]]]


def state_of(row: Mapping[str, Any]) -> str:
    if row.get("retired"):
        return "retired"
    if row.get("suspended"):
        return "suspended"
    return "active"


def paused_boards(registry: Iterable[Mapping[str, Any]]) -> set[str]:
    """Board ids of suspended and retired projects: the project name and its Jira key."""
    return {
        str(r.get(k))
        for r in registry
        if state_of(r) != "active"
        for k in ("name", "jira_key")
        if r.get(k)
    }


def open_boards(registry: Iterable[Mapping[str, Any]]) -> set[str]:
    """Board ids of active projects: the project name and its Jira key."""
    return {
        str(r.get(k))
        for r in registry
        if state_of(r) == "active"
        for k in ("name", "jira_key")
        if r.get(k)
    }


def expand_boards(boards: frozenset[str] | None, registry: Registry) -> frozenset[str] | None:
    """`boards` with `@projects` replaced by the boards active projects name right now."""
    if boards is None or PROJECTS not in boards:
        return boards
    return (boards - {PROJECTS}) | frozenset(open_boards(registry()))


def expand_grants(
    allow: frozenset[tuple[str, str]], registry: Registry
) -> frozenset[tuple[str, str]]:
    """`allow` with each `(@projects, op)` granted on every board active projects name."""
    ops = {op for board, op in allow if board == PROJECTS}
    if not ops:
        return allow
    kept = {(board, op) for board, op in allow if board != PROJECTS}
    return frozenset(kept | {(b, op) for b in open_boards(registry()) for op in ops})


def board_state(registry: Iterable[Mapping[str, Any]], board_id: str) -> str:
    """`active` while any active project names this board by its name or Jira key; otherwise
    the state of a project that names it, or `unregistered` when none does."""
    states = [state_of(r) for r in registry if board_id in (r.get("name"), r.get("jira_key"))]
    if "active" in states:
        return "active"
    return states[0] if states else "unregistered"


def _card_counts(board: Board, cards: Iterable[Card]) -> dict[str, Any]:
    closed = {c.id for c in board.columns if c.category in _CLOSED}
    open_, done, last = 0, 0, None
    for card in cards:
        if card.archived:
            continue
        if any(p.board_id == board.id and p.column_id in closed for p in card.placements):
            done += 1
        else:
            open_ += 1
        at = card.updated_at
        if isinstance(at, datetime) and (last is None or at > last):
            last = at
    return {"open": open_, "done": done, "last_activity": last.isoformat() if last else None}


def _watches(gitlab: str, jira_key: str, subs: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"mrs": 0, "gitlab": None, "jira": None}
    for s in subs:
        kind, proj, state = s.get("kind"), str(s.get("project") or ""), s.get("state")
        if kind == "mr" and gitlab and proj == gitlab:
            out["mrs"] += 1
        elif kind == "mr_project" and gitlab and proj == gitlab:
            out["gitlab"] = state
        elif kind == "ticket_project" and jira_key and proj.upper() == jira_key.upper():
            out["jira"] = state
    return out


def project_rows(
    registry: Iterable[Mapping[str, Any]],
    boards: Mapping[str, tuple[Board, list[Card]]],
    subs: Iterable[Mapping[str, Any]] | None,
    gitlab_of: Mapping[str, str],
) -> list[dict[str, Any]]:
    """`boards` is board id → (board, its cards); `subs` is None when codehost-pro could not
    be read, which the page shows as "unknown" rather than as "not watched"."""
    sub_rows = list(subs) if subs is not None else None
    rows: list[dict[str, Any]] = []
    for r in registry:
        name = str(r.get("name") or "")
        if not name:
            continue
        jira = str(r.get("jira_key") or "")
        gitlab = gitlab_of.get(name, "")
        own = [bid for bid in (name, jira) if bid and bid in boards]
        row: dict[str, Any] = {
            "name": name,
            "state": state_of(r),
            "client": r.get("client") or None,
            "end_customer": r.get("end_customer") or None,
            "jira_key": jira or None,
            "jira_real": r.get("jira_real") is not False,
            "gitlab": gitlab or None,
            "target_branch": r.get("target_branch") or None,
            "path": r.get("path") or None,
            "contacts": [str(c) for c in r.get("contacts") or []],
            "board_wanted": r.get("board", True) is not False,
            "boards": [],
            "watches": _watches(gitlab, jira, sub_rows) if sub_rows is not None else None,
        }
        for bid in dict.fromkeys(own):
            board, cards = boards[bid]
            row["boards"].append({"id": bid, "name": board.name, **_card_counts(board, cards)})
        rows.append(row)
    return rows
