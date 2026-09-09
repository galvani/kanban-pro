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

from collections.abc import MutableMapping, Sequence
from datetime import UTC, datetime

from kanban_pro.core.changelog import ChangeEvent, ChangeLog
from kanban_pro.core.routing import Route
from kanban_pro.ports import PollsChanges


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
            changed = await contributor.changed_since(board_id, minutes)
            newest = watermark
            for card in changed:
                if card.updated_at is None:
                    continue
                if watermark is not None and card.updated_at <= watermark:
                    continue  # already recorded on a previous pass
                await changelog.append(
                    ChangeEvent(
                        actor="poller:routing",
                        entity="card",
                        entity_id=card.id,
                        op="updated",
                        board_id=board_id,
                        data={"fields": ["polled"]},
                    )
                )
                appended += 1
                if newest is None or card.updated_at > newest:
                    newest = card.updated_at
            if newest is not None:
                state[board_id] = newest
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


__all__ = ["poll_once"]
