"""Polling a `PollsChanges` route into the shared change-log — the write side of
`core.routing`'s read side.

A Jira board pushes nothing (no `Capability.WEBHOOKS`), so `wait_changes` would never
fire for it unless something else feeds the log on its behalf. This module is that feed:
`poll_once` asks each route's adapter what changed since it last looked, and appends a
`card.updated` event for every card whose `updated_at` moved — the same shape
`RecordingBackend` already writes for a native update, so a consumer of the feed cannot
tell the difference between a card someone edited and a card this poll noticed changed.

ONE EVENT PER CARD COVERS COMMENTS TOO, deliberately, and that is the whole reason there
is no separate comment poll here: Jira bumps an issue's `updated` field when a comment
lands on it, same as any other field edit. A caller watching the feed for "did anything
happen to this ticket" gets a true answer from the card event alone; fetching comments
per changed card on every poll would multiply the request count by however many cards
moved, for information the event already implies.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import MutableMapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

from kanban_pro.core.changelog import ChangeEvent, ChangeLog
from kanban_pro.core.routing import Route
from kanban_pro.ports import PollsChanges

logger = logging.getLogger(__name__)


async def poll_once(
    routes: Sequence[Route], changelog: ChangeLog, state: MutableMapping[str, datetime]
) -> int:
    """One pass over every pollable route. `state` is `board_id -> the newest updated_at
    already seen` — the caller owns its lifetime (in-process dict, or something it
    persists); this function only reads and updates it, never resets it.

    Returns how many events were appended, so a caller (a cron job, a test) can tell a
    quiet poll from a broken one without re-reading the log itself.
    """
    appended = 0
    for route in routes:
        contributor = getattr(route.backend, "adapter", route.backend)  # unwrap AugmentingBackend
        if not isinstance(contributor, PollsChanges):
            continue
        for board_id in sorted(route.boards):
            watermark = state.get(board_id)
            minutes = _minutes_since(watermark)
            started = datetime.now(UTC)
            changed = await contributor.changed_since(board_id, minutes)
            newest = watermark
            for card in changed:
                if card.updated_at is None:
                    continue
                if watermark is not None and card.updated_at <= watermark:
                    continue  # already recorded on a previous pass
                # A card born since the last pass is `created`, the shape every consumer
                # of a native board already reads for "new work"; a first pass has no
                # watermark to be born after, so it reports history as `updated`.
                born = (
                    watermark is not None
                    and card.created_at is not None
                    and card.created_at > watermark
                )
                placement = next(iter(card.placements), None)
                await changelog.append(
                    ChangeEvent(
                        actor="poller:routing",
                        entity="card",
                        entity_id=card.id,
                        op="created" if born else "updated",
                        board_id=board_id,
                        data={
                            "fields": ["polled"],
                            "column_id": placement.column_id if placement else None,
                            "assignees": list(card.assignees),
                        },
                    )
                )
                appended += 1
                if newest is None or card.updated_at > newest:
                    newest = card.updated_at
            # A quiet first pass still leaves a watermark: without one every later pass
            # asks for one minute again, and a five-minute interval would look at one
            # minute in five until the first change happened to fall inside a window.
            state[board_id] = newest if newest is not None else started
    return appended


def _minutes_since(watermark: datetime | None) -> int:
    """The poll window in minutes — the unit `PollsChanges.changed_since` takes (Jira's
    own JQL relative-time granularity; see `adapters.jira.client.build_delta_jql`).

    No watermark yet (first poll for this board) asks for one minute: wide enough to
    survive normal poll-interval jitter, narrow enough that a first poll on a busy board
    does not read its entire history."""
    if watermark is None:
        return 1
    now = datetime.now(UTC)
    elapsed = now - (watermark if watermark.tzinfo else watermark.replace(tzinfo=UTC))
    return max(1, int(elapsed.total_seconds() // 60) + 1)


def load_state(path: Path | None) -> dict[str, datetime]:
    """The persisted watermarks, or an empty dict for none/unreadable — a lost file costs
    one one-minute window on the next pass, never a crash."""
    if path is None or not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
        return {str(k): datetime.fromisoformat(str(v)) for k, v in raw.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        logger.warning("poller: watermarks at %s unreadable — starting from now", path)
        return {}


def save_state(path: Path | None, state: MutableMapping[str, datetime]) -> None:
    if path is None:
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({k: v.isoformat() for k, v in state.items()}, indent=1))
    tmp.replace(path)


async def run_poller(
    routes: Sequence[Route], changelog: ChangeLog, state_path: Path | None
) -> None:
    """Poll every pollable route on its own interval, forever, persisting the watermarks
    after each pass. One process runs this — the keyed daemon — so the change-log carries
    each remote change once. A pass that raises is logged and the next one runs on time.
    """
    pollable = [
        r
        for r in routes
        if r.poll_minutes > 0 and isinstance(getattr(r.backend, "adapter", r.backend), PollsChanges)
    ]
    if not pollable:
        return
    state = load_state(state_path)
    due: dict[int, float] = {id(r): 0.0 for r in pollable}
    loop = asyncio.get_running_loop()
    while True:
        now = loop.time()
        ready = [r for r in pollable if due[id(r)] <= now]
        if ready:
            try:
                appended = await poll_once(ready, changelog, state)
                save_state(state_path, state)
                logger.info(
                    "poller: %d event(s) from %s",
                    appended,
                    ", ".join(sorted(b for r in ready for b in r.boards)),
                )
            except Exception:  # noqa: BLE001 — the next pass is the retry
                logger.exception("poller: pass failed")
            for r in ready:
                due[id(r)] = now + r.poll_minutes * 60
        await asyncio.sleep(max(1.0, min(due.values()) - loop.time()))


__all__ = ["load_state", "poll_once", "run_poller", "save_state"]
