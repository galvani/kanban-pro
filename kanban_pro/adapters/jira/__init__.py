"""JiraAdapter — a read-only, whitelist-bounded KanbanBackend over Jira Cloud.

Reads only: everything that writes to Jira (create/update/move/archive/delete a card,
comments, flow) stays `BaseAdapter`'s `NotSupported`. `list_relations`/
`list_relations_for_board` do too — Jira issue links are a different vocabulary this
package does not attempt to translate.

The whitelist (`site.project_keys`) is enforced in exactly one place, `_project`: every
public method routes through it, and an empty whitelist therefore refuses everything,
which is the required default. A project that fails the syntax check or is absent from
the whitelist is `NotFound`, worded as "no such board" — it is ABSENT, not refused, so a
caller has no permission error to retry past.

Beyond the port, this module exports two optional protocols the core probes for
(docs/adapter-structure.md: "bulk never joins KanbanBackend itself" — the same pattern
applies to anything else that must not become part of every backend's contract):
`ContributesComments` and `PollsChanges`. `JiraAdapter` implements both; wiring the
core to actually probe for and use them is a later change, owned elsewhere.
"""

from __future__ import annotations

from time import monotonic
from typing import Any, Protocol, runtime_checkable

from kanban_pro.adapters._base import BaseAdapter
from kanban_pro.adapters.jira import mapping
from kanban_pro.adapters.jira.capabilities import CAPABILITIES
from kanban_pro.adapters.jira.client import (
    _ISSUE_KEY_RE,
    _PROJECT_KEY_RE,
    JiraClient,
    JiraSite,
    build_backlog_jql,
    build_delta_jql,
)
from kanban_pro.domain import Board, Card, Column, Comment
from kanban_pro.ports import NotFound

#: Jira status schemes change about never; a per-project TTL avoids a
#: `project/{key}/statuses` round trip on every board/card read without risking a
#: stale board for more than five minutes after an admin edits one.
_STATUS_TTL_SECONDS = 300


class JiraAdapter(BaseAdapter):
    capabilities = CAPABILITIES

    def __init__(self, site: JiraSite, client: JiraClient | None = None) -> None:
        self._site = site
        self._client = client or JiraClient(site)
        self._status_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    def _project(self, board_id_or_key: str) -> str:
        key = board_id_or_key.strip().upper()
        if not _PROJECT_KEY_RE.match(key) or key not in self._site.project_keys:
            raise NotFound(f"no such board {board_id_or_key!r}")
        return key

    def _project_of_card(self, card_id: str) -> str:
        if not _ISSUE_KEY_RE.match(card_id):
            raise NotFound(f"no such card {card_id!r}")
        return self._project(card_id.split("-", 1)[0])

    async def _statuses(self, project_key: str) -> list[dict[str, Any]]:
        cached = self._status_cache.get(project_key)
        now = monotonic()
        if cached and now - cached[0] < _STATUS_TTL_SECONDS:
            return cached[1]
        statuses = await self._client.project_statuses(project_key)
        self._status_cache[project_key] = (now, statuses)
        return statuses

    # --- boards / columns ---

    async def list_boards(self) -> list[Board]:
        return [await self.get_board(key) for key in self._site.project_keys]

    async def get_board(self, board_id: str) -> Board:
        project_key = self._project(board_id)
        return mapping.board(project_key, await self._statuses(project_key))

    async def list_columns(self, board_id: str) -> list[Column]:
        return (await self.get_board(board_id)).columns

    # --- cards ---

    async def list_cards(self, board_id: str, include_archived: bool = False) -> list[Card]:
        """Jira has no archive: `include_archived` changes nothing here, and that is
        honest rather than a silent lie — a card once created stays visible through
        every status forever, so there is no separate archived set to include."""
        project_key = self._project(board_id)
        raw = await self._client.search(build_backlog_jql(project_key, status="any"))
        return [mapping.card(r, project_key, self._site.base_url) for r in raw]

    async def get_card(self, card_id: str) -> Card:
        project_key = self._project_of_card(card_id)
        raw = await self._client.issue(card_id)
        if raw is None:
            raise NotFound(f"no such card {card_id!r}")
        return mapping.card(raw, project_key, self._site.base_url)

    # --- optional protocols (see module docstring) ---

    async def contributed_comments(self, card_id: str) -> list[Comment]:
        self._project_of_card(card_id)
        raw = await self._client.list_comments(card_id)
        return [mapping.comment(c, card_id) for c in raw]

    async def changed_since(self, board_id: str, minutes: int) -> list[Card]:
        project_key = self._project(board_id)
        raw = await self._client.search(build_delta_jql(project_key, minutes))
        return [mapping.card(r, project_key, self._site.base_url) for r in raw]


@runtime_checkable
class ContributesComments(Protocol):
    """A backend that has comments of its own but is NOT their system of record.

    `contributed_comments` feeds a MERGE the core's augmenting layer performs (not this
    package): the Jira-origin comments returned here and kanban-pro's own polyfilled
    comments are combined in TIME ORDER, interleaved by `created_at` — never Jira's
    comments segregated under or after the local ones. A ticket reply has to sit where
    it happened relative to the agents' own notes, or a nine-day-old question and
    today's answer read in the wrong order.

    Trap for whoever implements that merge: Jira's `created_at` values are offset-aware
    (parsed from an ISO timestamp with a timezone), while a locally authored Comment's
    `created_at` may be naive. Comparing an aware and a naive `datetime` raises
    `TypeError` in Python — so a sort keyed directly on `created_at` works in every test
    that only exercises one stream, and crashes `list_comments` the first time a
    Jira-backed card actually has both kinds of comment, which is exactly when the
    feature is doing its job. Normalise every timestamp to UTC before comparing. A
    comment whose `created_at` is `None` must sort last, deterministically, rather than
    entering the comparison at all.
    """

    async def contributed_comments(self, card_id: str) -> list[Comment]: ...


@runtime_checkable
class PollsChanges(Protocol):
    """A backend with no webhooks, polled on the core's behalf.

    The cursor and the change-feed append are the CORE's job, not the adapter's:
    `changed_since` returns the list for one window and holds no state of its own.
    """

    async def changed_since(self, board_id: str, minutes: int) -> list[Card]: ...


__all__ = ["ContributesComments", "JiraAdapter", "PollsChanges"]
