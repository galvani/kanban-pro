"""JiraAdapter — a whitelist-bounded KanbanBackend over Jira Cloud, read-only by default.

Every port write (update/move/archive/delete a card, flow) stays `BaseAdapter`'s
`NotSupported`. `list_relations`/`list_relations_for_board` do too — Jira issue links are
a different vocabulary this package does not attempt to translate. Two writes reach the
site, each only where `site.writes` names it: a comment on a ticket (`"comments"`, see
`AcceptsComments` below) and a new issue from `create_card` (`"issues"`).

The whitelist (`site.project_keys`) is enforced in exactly one place, `_project`: every
public method routes through it, and an empty whitelist therefore refuses everything,
which is the required default. A project that fails the syntax check or is absent from
the whitelist is `NotFound`, worded as "no such board" — it is ABSENT, not refused, so a
caller has no permission error to retry past.

Beyond the port, this adapter implements three optional protocols — `ContributesComments`,
`AcceptsComments` and `PollsChanges`, defined on `kanban_pro.ports` (not here: core's
augmenting layer and its poller probe for them, and core must not import a specific
adapter package to do it). Re-exported below so a caller of this package sees the whole
picture in one import.
"""

from __future__ import annotations

from time import monotonic
from typing import Any

from kanban_pro.adapters._base import BaseAdapter
from kanban_pro.adapters.jira import mapping
from kanban_pro.adapters.jira.capabilities import CAPABILITIES
from kanban_pro.adapters.jira.client import (
    _ISSUE_KEY_RE,
    _PROJECT_KEY_RE,
    LIST_FIELDS,
    JiraClient,
    JiraSite,
    build_backlog_jql,
    build_delta_jql,
    text_to_adf,
)
from kanban_pro.adapters.jira.mentions import (
    ambiguous_mentions,
    people_on_issue,
    resolve_mentions,
)
from kanban_pro.domain import Board, Card, Column, Comment
from kanban_pro.ports import (
    AcceptsComments,
    ContributesComments,
    NotFound,
    NotSupported,
    PollsChanges,
)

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
        #: `list_cards` per project, kept for the site's poll interval: every consumer
        #: that lists boards would otherwise run one Jira search per pass, and the poll is
        #: what defines how fresh a routed board is anyway. Dropped the moment a poll sees
        #: a change, so a listing after the feed's own event is never older than the feed.
        self._cards_cache: dict[str, tuple[float, list[Card]]] = {}
        #: comments per issue, filled from the same search that lists the cards: a board
        #: snapshot reads every card's comments, and one request per card is the whole
        #: page load on a project of a hundred issues. Only an issue whose search result
        #: carried ALL its comments is cached; a truncated one is fetched on demand.
        self._comments_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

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
        cached = self._cards_cache.get(project_key)
        now = monotonic()
        if cached and now - cached[0] < self._site.poll_minutes * 60:
            return list(cached[1])
        raw = await self._client.search(
            build_backlog_jql(project_key, status="any"), fields=LIST_FIELDS + ",comment"
        )
        cards = [mapping.card(r, project_key, self._site.base_url) for r in raw]
        self._cards_cache[project_key] = (now, cards)
        for issue in raw:
            key = str(issue.get("key") or "")
            embedded = (issue.get("fields") or {}).get("comment")
            if not key or not isinstance(embedded, dict):
                continue
            comments = list(embedded.get("comments") or [])
            if int(embedded.get("total") or 0) <= len(comments):
                self._comments_cache[key] = (now, comments)
        return list(cards)

    async def get_card(self, card_id: str, board_id: str | None = None) -> Card:
        # board_id: unused. The issue key alone names the project (_project_of_card), so
        # there is no ambiguity for this adapter to resolve — only RoutingBackend has one.
        project_key = self._project_of_card(card_id)
        raw = await self._client.issue(card_id)
        if raw is None:
            raise NotFound(f"no such card {card_id!r}")
        return mapping.card(raw, project_key, self._site.base_url)

    async def create_card(self, card: Card, *, overwrite: bool = False) -> Card:
        """Create an issue in the placement's project: summary = title, description as
        ADF, labels; issue type from `ext.jira.issue_type` (default Task); assignee only
        by `ext.jira.assignee_account_id` — a display name in `assignees` cannot be
        resolved here and is ignored. The issue lands in the project's initial status
        whatever column the placement names, and the returned card's placement is that
        status; its id is the issue key."""
        if "issues" not in self._site.writes:
            raise NotSupported(
                f"the route for {self._site.base_url} does not create issues"
                f' (writes = {self._site.writes!r}); add "issues" to its writes'
            )
        if overwrite:
            raise NotSupported("Jira assigns issue keys itself; overwrite is not possible")
        if len(card.placements) != 1:
            raise ValueError("create_card on a Jira board takes exactly one placement")
        project_key = self._project(card.placements[0].board_id)
        summary = card.title.strip()
        if not summary:
            raise ValueError("title is empty")
        jira_ext = card.ext.get("jira")
        jira_ext = jira_ext if isinstance(jira_ext, dict) else {}
        fields: dict[str, Any] = {
            "summary": summary,
            "issuetype": {"name": str(jira_ext.get("issue_type") or "Task")},
        }
        if card.description and card.description.strip():
            fields["description"] = text_to_adf(card.description)
        if card.labels:
            fields["labels"] = list(card.labels)
        if account_id := jira_ext.get("assignee_account_id"):
            fields["assignee"] = {"accountId": str(account_id)}
        created = await self._client.create_issue(project_key, fields)
        key = str(created["key"])
        raw = await self._client.issue(key)
        self._cards_cache.pop(project_key, None)
        if raw is None:
            raise NotFound(f"no such card {key!r}")
        return mapping.card(raw, project_key, self._site.base_url)

    # --- optional protocols (see module docstring) ---

    async def contributed_comments(self, card_id: str) -> list[Comment]:
        self._project_of_card(card_id)
        cached = self._comments_cache.get(card_id)
        now = monotonic()
        if cached and now - cached[0] < self._site.poll_minutes * 60:
            raw = cached[1]
        else:
            raw = await self._client.list_comments(card_id)
            self._comments_cache[card_id] = (now, raw)
        return [mapping.comment(c, card_id) for c in raw]

    async def accepts_comments(self, card_id: str) -> bool:
        return "comments" in self._site.writes and bool(
            _ISSUE_KEY_RE.match(card_id) and card_id.split("-", 1)[0] in self._site.project_keys
        )

    async def accept_comment(self, comment: Comment) -> Comment:
        """Post the comment to the ticket, `@Name` resolved in two pools: the people on
        the ticket, and for a token none of them carries, the project's assignable
        users — the ticket a reply belongs on is not always one its addressee has
        touched. Exactly one match in the pool consulted, or the token stays literal;
        a name two people share is reported in `ext.ambiguous_mentions` with both."""
        key = comment.card_id
        project_key = self._project_of_card(key)
        if not comment.body.strip():
            raise ValueError("comment body is empty")
        raw_issue = await self._client.issue(key, fields="reporter,assignee,comment")
        if raw_issue is None:
            raise NotFound(f"no such card {key!r}")
        people = people_on_issue(raw_issue)
        text, mentioned, unresolved = resolve_mentions(comment.body, people)
        if unresolved:
            known = {account_id for account_id, _ in people}
            for token in unresolved:
                for account_id, name in await self._client.assignable_users(
                    project_key, token.lstrip("@").split()[0]
                ):
                    if account_id not in known:
                        known.add(account_id)
                        people.append((account_id, name))
            text, more, unresolved = resolve_mentions(text, people)
            mentioned.extend(more)
        raw = await self._client.add_comment(key, text_to_adf(text))
        self._cards_cache.pop(project_key, None)
        self._comments_cache.pop(key, None)
        posted = mapping.comment(raw, key)
        return posted.model_copy(
            update={
                "ext": {
                    **posted.ext,
                    "mentioned": mentioned,
                    "unresolved_mentions": unresolved,
                    "ambiguous_mentions": ambiguous_mentions(unresolved, people),
                    "url": f"{self._site.base_url.rstrip('/')}/browse/{key}"
                    f"?focusedCommentId={posted.ext['jira_comment_id']}",
                }
            }
        )

    async def changed_since(self, board_id: str, minutes: int) -> list[Card]:
        project_key = self._project(board_id)
        raw = await self._client.search(build_delta_jql(project_key, minutes))
        if raw:
            self._cards_cache.pop(project_key, None)
            for issue in raw:
                self._comments_cache.pop(str(issue.get("key") or ""), None)
        return [mapping.card(r, project_key, self._site.base_url) for r in raw]


__all__ = ["AcceptsComments", "ContributesComments", "JiraAdapter", "PollsChanges"]
