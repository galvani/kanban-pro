"""Gather what `core.card_state` needs for a batch of cards and stamp `ext["_state"]` on each.

Reserved `_`-prefixed ext, like `_claim`: computed per request, never persisted.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from kanban_pro import core
from kanban_pro.core.card_state import (
    Neighbour,
    card_state,
    lane_key,
    placement_on,
    tracker_key,
)
from kanban_pro.core.work import Claim
from kanban_pro.domain import Board, Card, Relation, RelationKind
from kanban_pro.ports import KanbanError, NotFound

STATE_EXT_KEY = "_state"
#: A run whose state says running and whose log moved this recently is still going.
_SESSION_RUNNING_S = 900.0


def manifest_path() -> Path:
    return Path(
        os.environ.get(
            "KANBAN_PRO_AGENT_MANIFEST", str(Path.home() / "verde" / "out" / "manifest.json")
        )
    )


def dispatch_lanes(path: Path | None = None) -> list[str]:
    """The lanes the dispatcher drains, from its manifest; empty when there is none."""
    try:
        raw = json.loads((path or manifest_path()).read_text()) or {}
    except (OSError, ValueError):
        return []
    return [str(x) for x in raw.get("dispatch_lanes") or []]


def read_why(card: Card) -> dict[str, Any] | None:
    """verde's `<card>.why.json`, beside the card's session logs or in `KANBAN_PRO_WHY_DIR`."""
    from kanban_pro.api import _session_path, _session_sources

    ext = card.ext if isinstance(card.ext, dict) else {}
    dirs: list[Path] = []
    for src in _session_sources(ext):
        try:
            dirs.append(_session_path(src["log"]).parent)
        except NotFound:
            continue
    if env := os.environ.get("KANBAN_PRO_WHY_DIR"):
        dirs.append(_session_path(str(Path(env) / "x.log")).parent)
    for d in dict.fromkeys(dirs):
        try:
            got = json.loads((d / f"{card.id}.why.json").read_text())
        except (OSError, ValueError):
            continue
        if isinstance(got, dict):
            return got
    return None


def live_session(card: Card) -> dict[str, Any] | None:
    """A bound session that says it is running and whose log is still being written."""
    from kanban_pro.api import _session_path, _session_sources

    ext = card.ext if isinstance(card.ext, dict) else {}
    now = time.time()
    for src in _session_sources(ext):
        if src.get("state") != "running":
            continue
        try:
            moved = _session_path(src["log"]).stat().st_mtime
        except (NotFound, OSError):
            continue
        if now - moved < _SESSION_RUNNING_S:
            return {"role": src["role"], "since": src.get("started_at")}
    return None


def _open_question_to_jan(card: Card) -> str:
    report = (card.ext or {}).get("work_report")
    for q in (report.get("questions") if isinstance(report, dict) else None) or []:
        if not isinstance(q, dict) or q.get("answer"):
            continue
        if str(q.get("status") or "open") != "open":
            continue
        who = str(q.get("for_actor") or "")
        if not who or "jan" in who.lower() or who.lower() in ("human", "human:"):
            return str(q.get("question") or q.get("text") or "")
    return ""


_NEXT_STEP_RANK = {
    s: i
    for i, s in enumerate(
        (
            "needs_you",
            "working",
            "queued",
            "sent_back",
            "plumbing",
            "on_test",
            "waiting_person",
            "waiting_card",
            "stuck",
            "not_started",
        )
    )
}


class StateContext:
    """Caches boards and cards across one request, so a board of cards costs one pass."""

    def __init__(self, be: core.CoreBackend, live: Mapping[str, Claim]) -> None:
        self._be = be
        self._live = live
        self._boards: dict[str, Board | None] = {}
        self._cards: dict[str, Card | None] = {}
        self._dispatch = dispatch_lanes()
        self._by_ticket: dict[str, list[str]] | None = None

    def know(self, cards: list[Card], board: Board | None = None) -> None:
        for c in cards:
            self._cards.setdefault(c.id, c)
        if board is not None:
            self._boards.setdefault(board.id, board)

    async def board(self, board_id: str) -> Board | None:
        if board_id not in self._boards:
            try:
                self._boards[board_id] = await self._be.get_board(board_id)
            except KanbanError:
                self._boards[board_id] = None
        return self._boards[board_id]

    async def card(self, card_id: str) -> Card | None:
        if card_id not in self._cards:
            try:
                self._cards[card_id] = await self._be.get_card(card_id)
            except KanbanError:
                self._cards[card_id] = None
        return self._cards[card_id]

    async def neighbour(self, card_id: str) -> Neighbour | None:
        other = await self.card(card_id)
        if other is None:
            return None
        board = await self.board(other.placements[0].board_id) if other.placements else None
        column, column_id = placement_on(other, board)
        return Neighbour(
            id=other.id,
            title=other.title,
            lane=column.name if column else lane_key(column, column_id),
            lane_key=lane_key(column, column_id),
            category=column.category.value if column else "",
            archived=other.archived,
            asks_jan=_open_question_to_jan(other),
        )

    async def ticket_work(self, key: str) -> list[str]:
        """Ids of the native cards carrying `ext.jira.key == key`, indexed once per request."""
        if self._by_ticket is None:
            self._by_ticket = {}
            for board in await self._be.list_boards():
                if not board.columns or any(
                    not c.id.startswith(f"{board.id}:") for c in board.columns
                ):
                    continue
                try:
                    cards = await self._be.list_cards(board.id)
                except KanbanError:
                    continue
                for c in cards:
                    jira = c.ext.get("jira") if isinstance(c.ext, dict) else None
                    if isinstance(jira, dict) and jira.get("key"):
                        self._by_ticket.setdefault(str(jira["key"]), []).append(c.id)
                        self._cards.setdefault(c.id, c)
        return self._by_ticket.get(key, [])

    async def relations(self, card: Card, bulk: list[Relation] | None) -> list[Relation]:
        if bulk is not None:
            return [r for r in bulk if card.id in (r.from_card, r.to_card)]
        try:
            return await self._be.list_relations(card.id)
        except KanbanError:
            return []

    async def stamp(
        self, card: Card, board: Board | None = None, bulk: list[Relation] | None = None
    ) -> dict[str, Any]:
        if board is None and card.placements:
            board = await self.board(card.placements[0].board_id)
        blockers: list[Neighbour] = []
        children: list[Neighbour] = []
        for rel in await self.relations(card, bulk):
            mine = rel.from_card == card.id
            other = rel.to_card if mine else rel.from_card
            if (rel.kind == RelationKind.BLOCKED_BY and mine) or (
                rel.kind == RelationKind.BLOCKS and not mine
            ):
                target = blockers
            elif (rel.kind == RelationKind.PARENT and mine) or (
                rel.kind == RelationKind.CHILD and not mine
            ):
                target = children
            else:
                continue
            if any(n.id == other for n in target):
                continue
            if (n := await self.neighbour(other)) is not None:
                target.append(n)
        twins: list[str] = []
        if key := tracker_key(card):
            twins = [o for o in await self.ticket_work(key) if o != card.id]
            for other in twins:
                if not any(n.id == other for n in children):
                    if (n := await self.neighbour(other)) is not None:
                        children.append(n)
        claim = self._live.get(card.id)
        state: dict[str, Any] = dict(
            card_state(
                card,
                board,
                claim={"owner": claim.owner} if claim is not None and not claim.expired else None,
                live_session=live_session(card),
                blockers=blockers,
                children=children,
                why=read_why(card),
                dispatch_lanes=self._dispatch,
            )
        )
        if twins and (lead := await self._next_step(twins)) is not None:
            lead_card, said = lead
            # No `action`: the page resolves it against THIS card's questions and drafts, and an
            # answer given here would land on the wrong card.
            state = {
                **said,
                "sentence": f"On {lead_card.title or lead_card.id}: {said['sentence']}",
                "note": state["note"],
                "action": None,
            }
        card.ext[STATE_EXT_KEY] = state
        return dict(state)

    async def _next_step(self, ids: list[str]) -> tuple[Card, dict[str, Any]] | None:
        """The native card for a tracker ticket that holds its next step — one that needs Jan
        first, then one working, then queued; a finished card never."""
        best: tuple[int, Card, dict[str, Any]] | None = None
        for cid in ids:
            other = await self.card(cid)
            if other is None or other.archived:
                continue
            said = other.ext.get(STATE_EXT_KEY) if isinstance(other.ext, dict) else None
            if not isinstance(said, dict):
                said = await self.stamp(other)
            rank = _NEXT_STEP_RANK.get(str(said.get("state")), len(_NEXT_STEP_RANK))
            if said.get("state") != "done" and (best is None or rank < best[0]):
                best = (rank, other, said)
        return (best[1], best[2]) if best else None

    async def stamp_board(self, board: Board, cards: list[Card]) -> None:
        self.know(cards, board)
        try:
            bulk: list[Relation] | None = await self._be.list_relations_for_board(board.id)
        except Exception:  # noqa: BLE001 — a backend without the bulk read falls back per card
            bulk = None
        for card in cards:
            await self.stamp(card, board, bulk)
