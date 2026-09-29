"""The core change-log (SPEC decision 9): one append-only, cursored event stream.

Every write that succeeds against the active backend is recorded here with the ACTOR
who did it. All push/audit surfaces are projections of this log: the pull feed (now),
WS/SSE for the UI and MCP notifications (with the UI build), the card activity
timeline, and the audit trail Jan asked for ("log transitions … who moved what").

Storage: SQLite (cursor = autoincrement seq) or in-memory (memory profile / tests).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import Any

import aiosqlite
from pydantic import BaseModel, Field

_SCHEMA = """
CREATE TABLE IF NOT EXISTS changes (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    entity TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    op TEXT NOT NULL,
    board_id TEXT,
    data TEXT NOT NULL DEFAULT '{}'
);
"""

_CARD_REF_KEYS = ("card_id", "from_card", "to_card")


class ChangeEvent(BaseModel):
    """One recorded write. `seq` is the feed cursor (assigned on append)."""

    seq: int = 0
    ts: datetime = Field(default_factory=lambda: datetime.now(UTC))
    actor: str  # convention: "kind:name", e.g. "agent:hermes-engineer", "human:jan"
    entity: str  # board | column | card | comment | relation
    entity_id: str
    op: str  # created | updated | moved | archived | unarchived | deleted | added | removed
    board_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)

    @property
    def kind(self) -> str:
        return f"{self.entity}.{self.op}"


class WaitResult(BaseModel):
    """Long-poll answer: new events (empty on timeout) + the cursor to resume from."""

    cursor: int
    events: list[ChangeEvent]


class ChangeLog:
    """Append-only event store. `db_path=None` -> in-memory (ephemeral profiles/tests).

    In-process consumers (the SSE stream) can `wait_for_change()` instead of polling:
    same-process appends wake them instantly; the timeout doubles as the re-check
    cadence for appends made by OTHER processes sharing the SQLite file.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._path = str(db_path) if db_path else None
        self._mem: list[ChangeEvent] = []
        self._waiters: set[asyncio.Event] = set()

    def _wake(self) -> None:
        for waiter in self._waiters:
            waiter.set()

    async def wait_for_change(self, timeout: float) -> None:
        """Return when an append happens in this process, or after `timeout` seconds."""
        waiter = asyncio.Event()
        self._waiters.add(waiter)
        try:
            async with asyncio.timeout(timeout):
                await waiter.wait()
        except TimeoutError:
            pass
        finally:
            self._waiters.discard(waiter)

    async def append(self, event: ChangeEvent) -> ChangeEvent:
        if self._path is None:
            stamped = event.model_copy(update={"seq": len(self._mem) + 1})
            self._mem.append(stamped)
            self._wake()
            return stamped
        async with aiosqlite.connect(self._path) as db:
            await db.executescript(_SCHEMA)
            cur = await db.execute(
                "INSERT INTO changes (ts, actor, entity, entity_id, op, board_id, data)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    event.ts.isoformat(),
                    event.actor,
                    event.entity,
                    event.entity_id,
                    event.op,
                    event.board_id,
                    json.dumps(event.data),
                ),
            )
            await db.commit()
            assert cur.lastrowid is not None
            self._wake()
            return event.model_copy(update={"seq": cur.lastrowid})

    async def wait_since(self, cursor: int, timeout: float, limit: int = 100) -> WaitResult:
        """Long-poll: return as soon as events exist past `cursor`, else after `timeout`.

        `cursor < 0` is a PROBE: returns the current head immediately with no events —
        how a consumer joins at the tail without replaying history. Same-process
        appends wake instantly; foreign-process writes surface within the ~2s re-check.
        """
        if cursor < 0:
            head = await self.head()
            return WaitResult(cursor=head, events=[])
        deadline = asyncio.get_running_loop().time() + max(timeout, 0.0)
        while True:
            events = await self.since(cursor, limit)
            if events:
                return WaitResult(cursor=events[-1].seq, events=events)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return WaitResult(cursor=cursor, events=[])
            await self.wait_for_change(min(2.0, remaining))

    async def for_card(
        self, card_id: str, limit: int = 200, aliases: Sequence[str] | None = None
    ) -> list[ChangeEvent]:
        """A card's activity timeline: events about the card itself PLUS events whose
        payload references it (comment.added carries card_id in data). Oldest first.

        `aliases` covers a `reid`-retired id: its history was recorded under the OLD id
        forever (events keep their historical entity_id), so a card's activity would go
        missing at the seam unless every one of its retired ids is matched too.
        """
        ids = {card_id, *(aliases or ())}
        if self._path is None:
            hits = [e for e in self._mem if e.entity_id in ids or e.data.get("card_id") in ids]
            return hits[-limit:]
        placeholders = ",".join("?" * len(ids))
        async with aiosqlite.connect(self._path) as db:
            await db.executescript(_SCHEMA)
            async with db.execute(
                "SELECT seq, ts, actor, entity, entity_id, op, board_id, data FROM changes"
                f" WHERE entity_id IN ({placeholders})"
                f" OR json_extract(data, '$.card_id') IN ({placeholders})"
                " ORDER BY seq DESC LIMIT ?",
                (*ids, *ids, limit),
            ) as rows:
                fetched = await rows.fetchall()
        events = [
            ChangeEvent(
                seq=seq,
                ts=datetime.fromisoformat(ts),
                actor=actor,
                entity=entity,
                entity_id=entity_id,
                op=op,
                board_id=board_id,
                data=json.loads(data) if data else {},
            )
            for seq, ts, actor, entity, entity_id, op, board_id, data in fetched
        ]
        return list(reversed(events))

    async def report_times(self, card_id: str) -> dict[str, dict[str, Any]]:
        """When each work_report item was first and last written, and by whom.

        Keyed ``"section:item_id"`` — or ``"section:"`` for a singleton section (about/verdict/
        handoff are written whole and carry no item_id).

        Deliberately NOT built from `for_card`: that returns the newest N events, so on a busy
        card the OLDEST items — exactly the ones whose age you want to know — silently come back
        undated, and a stamp that disappears with age is worse than no stamp. This reads every
        work_report event for the card and returns a compact map, so no caller has to reconstruct
        the audit trail from a truncated feed (the UI did, and got it wrong).
        """
        times: dict[str, dict[str, Any]] = {}

        def record(ts: datetime, actor: str, data: dict[str, Any]) -> None:
            section = data.get("section")
            if not section:
                return
            key = f"{section}:{data.get('item_id') or ''}"
            stamp = ts.isoformat()
            if key in times:
                times[key]["last"] = stamp
                times[key]["actor"] = actor
            else:
                times[key] = {"first": stamp, "last": stamp, "actor": actor}

        if self._path is None:
            for e in self._mem:
                if e.entity == "work_report" and e.data.get("card_id") == card_id:
                    record(e.ts, e.actor, e.data)
            return times
        async with aiosqlite.connect(self._path) as db:
            await db.executescript(_SCHEMA)
            async with db.execute(
                "SELECT ts, actor, data FROM changes WHERE entity = 'work_report'"
                " AND (entity_id = ? OR json_extract(data, '$.card_id') = ?) ORDER BY seq",
                (card_id, card_id),
            ) as rows:
                for ts, actor, data in await rows.fetchall():
                    record(datetime.fromisoformat(ts), actor, json.loads(data) if data else {})
        return times

    async def head(self) -> int:
        """The newest seq (0 when empty) — snapshot consumers resume SSE from here."""
        if self._path is None:
            return self._mem[-1].seq if self._mem else 0
        async with aiosqlite.connect(self._path) as db:
            await db.executescript(_SCHEMA)
            async with db.execute("SELECT COALESCE(MAX(seq), 0) FROM changes") as cur:
                row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def since(
        self, cursor: int = 0, limit: int = 100, card_id: str | None = None
    ) -> list[ChangeEvent]:
        """Events with seq > cursor, oldest first. Next cursor = last event's seq.

        With `card_id`, only events about that card: its own `entity_id`, or a payload
        naming it in `card_id` / `from_card` / `to_card`. Filtered in the query, so a page
        is `limit` matching events rather than a filtered slice of `limit` rows.
        """
        if self._path is None:
            hits = (
                e
                for e in self._mem
                if e.seq > cursor
                and (
                    card_id is None
                    or e.entity_id == card_id
                    or any(e.data.get(k) == card_id for k in _CARD_REF_KEYS)
                )
            )
            return list(islice(hits, limit))
        where = "seq > ?"
        params: list[Any] = [cursor]
        if card_id is not None:
            refs = " OR ".join(f"json_extract(data, '$.{k}') = ?" for k in _CARD_REF_KEYS)
            where += f" AND (entity_id = ? OR {refs})"
            params += [card_id] * (1 + len(_CARD_REF_KEYS))
        async with aiosqlite.connect(self._path) as db:
            await db.executescript(_SCHEMA)
            async with db.execute(
                "SELECT seq, ts, actor, entity, entity_id, op, board_id, data"
                f" FROM changes WHERE {where} ORDER BY seq LIMIT ?",
                (*params, limit),
            ) as rows:
                fetched = await rows.fetchall()
        out: list[ChangeEvent] = []
        for seq, ts, actor, entity, entity_id, op, board_id, data in fetched:
            payload = json.loads(data) if data else {}
            out.append(
                ChangeEvent(
                    seq=seq,
                    ts=datetime.fromisoformat(ts),
                    actor=actor,
                    entity=entity,
                    entity_id=entity_id,
                    op=op,
                    board_id=board_id,
                    data=payload,
                )
            )
        return out
