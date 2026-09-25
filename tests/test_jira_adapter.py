"""Jira adapter tests — no network, ever.

`JiraClient` is driven through `httpx.MockTransport` with recorded-shape Jira JSON;
`JiraAdapter` is driven through a fake client object that records every call it
receives.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any, cast

import httpx
import pytest

from kanban_pro.adapters.jira import (
    AcceptsComments,
    ContributesComments,
    JiraAdapter,
    PollsChanges,
    mapping,
)
from kanban_pro.adapters.jira.client import (
    LIST_FIELDS,
    JiraClient,
    JiraSite,
    build_delta_jql,
    text_to_adf,
)
from kanban_pro.adapters.jira.mentions import people_on_issue, resolve_mentions
from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.config import _build_jira_route
from kanban_pro.core import ExtStore
from kanban_pro.domain import (
    Board,
    BoardFlow,
    BoardPatch,
    Card,
    CardPatch,
    Column,
    ColumnCategory,
    ColumnPatch,
    Comment,
    Placement,
    Relation,
)
from kanban_pro.domain import RelationKind as RK
from kanban_pro.ports import (
    BackendUnavailable,
    KanbanBackend,
    NotFound,
    NotSupported,
    Unauthorized,
)

# --- raw Jira-shaped fixtures ---


def _status(id_: str, name: str, category_key: str) -> dict[str, Any]:
    return {"id": id_, "name": name, "statusCategory": {"key": category_key, "name": category_key}}


def _adf(text: str) -> dict[str, Any]:
    return {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
    }


def _issue(
    key: str,
    *,
    status: dict[str, Any],
    priority_name: str = "Medium",
    labels: list[str] | None = None,
    assignee: str | None = None,
    description: dict[str, Any] | None = None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "summary": f"summary {key}",
        "status": status,
        "priority": {"name": priority_name},
        "issuetype": {"name": "Task"},
        "updated": "2026-09-01T10:00:00.000+0200",
        "created": "2026-08-01T10:00:00.000+0200",
        "labels": labels or [],
    }
    if assignee:
        fields["assignee"] = {"displayName": assignee, "accountId": f"acc-{assignee.lower()}"}
    if description is not None:
        fields["description"] = description
    return {"key": key, "fields": fields}


class FakeJiraClient:
    """Stands in for `JiraClient`; records every call the adapter makes."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.statuses: dict[str, list[dict[str, Any]]] = {}
        self.issues: dict[str, dict[str, Any]] = {}
        self.search_results: list[dict[str, Any]] = []
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.posted: list[tuple[str, dict[str, Any]]] = []
        # project key -> the users Jira's assignable search would return
        self.project_people: dict[str, list[tuple[str, str]]] = {}

    async def project_statuses(self, key: str) -> list[dict[str, Any]]:
        self.calls.append(("project_statuses", (key,)))
        return self.statuses.get(key, [])

    async def search(
        self, jql: str, limit: int | None = None, *, fields: str = ""
    ) -> list[dict[str, Any]]:
        self.calls.append(("search", (jql,)))
        return self.search_results

    async def issue(self, key: str, *, fields: str = "") -> dict[str, Any] | None:
        self.calls.append(("issue", (key, fields)))
        return self.issues.get(key)

    async def create_issue(self, project_key: str, fields: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("create_issue", (project_key,)))
        self.posted.append((project_key, fields))
        return {"id": "10009", "key": f"{project_key}-9", "self": "https://x/10009"}

    async def assignable_users(self, project_key: str, query: str) -> list[tuple[str, str]]:
        self.calls.append(("assignable_users", (project_key, query)))
        q = query.casefold()
        return [
            (account_id, name)
            for account_id, name in self.project_people.get(project_key, [])
            if name.casefold().startswith(q)
        ]

    async def add_comment(self, key: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("add_comment", (key,)))
        self.posted.append((key, body))
        return {
            "id": "777",
            "author": {"displayName": "Bot", "accountId": "acc-1"},
            "body": body,
            "created": "2026-09-15T10:00:00.000+0200",
        }

    async def list_comments(self, key: str) -> list[dict[str, Any]]:
        self.calls.append(("list_comments", (key,)))
        return self.comments.get(key, [])

    async def myself(self) -> str:
        self.calls.append(("myself", ()))
        return "acc-1"

    async def fetch_issues(self, keys: list[str]) -> list[dict[str, Any]]:
        self.calls.append(("fetch_issues", tuple(keys)))
        return []

    async def aclose(self) -> None:
        self.calls.append(("aclose", ()))


@pytest.fixture
def client() -> FakeJiraClient:
    return FakeJiraClient()


@pytest.fixture
def site() -> JiraSite:
    return JiraSite(base_url="https://example.atlassian.net", project_keys=["AIR"])


@pytest.fixture
def adapter(site: JiraSite, client: FakeJiraClient) -> JiraAdapter:
    return JiraAdapter(site, cast(JiraClient, client))


def test_conforms_to_port(adapter: JiraAdapter) -> None:
    assert isinstance(adapter, KanbanBackend)
    assert adapter.capabilities  # declared, honest subset


def test_protocols_are_implemented(adapter: JiraAdapter) -> None:
    assert isinstance(adapter, ContributesComments)
    assert isinstance(adapter, AcceptsComments)
    assert isinstance(adapter, PollsChanges)


# --- whitelist enforcement ---


def test_empty_whitelist_refuses_everything(client: FakeJiraClient) -> None:
    asyncio.run(_empty_whitelist(client))


async def _empty_whitelist(client: FakeJiraClient) -> None:
    site = JiraSite(base_url="https://example.atlassian.net", project_keys=[])
    adapter = JiraAdapter(site, cast(JiraClient, client))
    assert await adapter.list_boards() == []
    for call in (
        adapter.get_board("AIR"),
        adapter.list_cards("AIR"),
        adapter.get_card("AIR-1"),
    ):
        with pytest.raises(NotFound):
            await call
    assert client.calls == []


def test_unwhitelisted_project_is_not_found(adapter: JiraAdapter) -> None:
    asyncio.run(_unwhitelisted(adapter))


async def _unwhitelisted(adapter: JiraAdapter) -> None:
    with pytest.raises(NotFound) as exc_info:
        await adapter.get_board("OTHER")
    message = str(exc_info.value).lower()
    assert "no such board" in message
    assert "refus" not in message
    assert "permission" not in message
    assert "denied" not in message


# --- status -> column category ---


def test_status_category_mapping(adapter: JiraAdapter, client: FakeJiraClient) -> None:
    asyncio.run(_status_category_mapping(adapter, client))


async def _status_category_mapping(adapter: JiraAdapter, client: FakeJiraClient) -> None:
    client.statuses["AIR"] = [
        _status("1", "To Do", "new"),
        _status("2", "In Progress", "indeterminate"),
        _status("3", "Done", "done"),
        _status("4", "Weird", "something-jira-invented-later"),
    ]
    board = await adapter.get_board("AIR")
    by_name = {c.name: c for c in board.columns}
    assert by_name["To Do"].category is ColumnCategory.UNSTARTED
    assert by_name["In Progress"].category is ColumnCategory.STARTED
    assert by_name["Done"].category is ColumnCategory.DONE
    assert (
        by_name["Weird"].category is ColumnCategory.UNSTARTED
    )  # unrecognised -> UNSTARTED, no raise


# --- field projection: list vs single-issue ---


def test_board_lanes_run_unstarted_started_done_whatever_order_jira_returns(
    adapter: JiraAdapter, client: FakeJiraClient
) -> None:
    asyncio.run(_lanes_ordered(adapter, client))


async def _lanes_ordered(adapter: JiraAdapter, client: FakeJiraClient) -> None:
    client.statuses["AIR"] = [
        _status("10002", "Done", "done"),
        _status("3", "In Progress", "indeterminate"),
        _status("10009", "Backlog", "new"),
        _status("10001", "To Do", "new"),
    ]
    board = await adapter.get_board("AIR")
    assert [(c.name, c.order) for c in board.columns] == [
        ("Backlog", 0),
        ("To Do", 1),
        ("In Progress", 2),
        ("Done", 3),
    ]


def test_list_cards_omits_description_get_card_carries_it(
    adapter: JiraAdapter, client: FakeJiraClient
) -> None:
    asyncio.run(_list_vs_get(adapter, client))


async def _list_vs_get(adapter: JiraAdapter, client: FakeJiraClient) -> None:
    status = _status("1", "To Do", "new")
    client.statuses["AIR"] = [status]
    client.search_results = [_issue("AIR-1", status=status)]  # no description field at all
    client.issues["AIR-1"] = _issue("AIR-1", status=status, description=_adf("details"))

    cards = await adapter.list_cards("AIR")
    assert cards[0].description is None
    assert cards[0].placements == [Placement(board_id="AIR", column_id="1")]

    full = await adapter.get_card("AIR-1")
    assert full.description == "details"


def test_a_listing_is_served_from_cache_within_the_poll_interval_until_a_poll_sees_a_change(
    adapter: JiraAdapter, client: FakeJiraClient
) -> None:
    asyncio.run(_listing_cached(adapter, client))


async def _listing_cached(adapter: JiraAdapter, client: FakeJiraClient) -> None:
    status = _status("1", "To Do", "new")
    client.statuses["AIR"] = [status]
    client.search_results = [_issue("AIR-1", status=status)]
    first = await adapter.list_cards("AIR")
    second = await adapter.list_cards("AIR")
    assert [c.id for c in first] == [c.id for c in second] == ["AIR-1"]
    assert len([c for c in client.calls if c[0] == "search"]) == 1

    client.search_results = []
    await adapter.changed_since("AIR", 1)  # a quiet poll keeps the cache
    assert [c.id for c in await adapter.list_cards("AIR")] == ["AIR-1"]

    client.search_results = [_issue("AIR-2", status=status)]
    await adapter.changed_since("AIR", 1)  # a poll that saw a change drops it
    assert [c.id for c in await adapter.list_cards("AIR")] == ["AIR-2"]
    assert len([c for c in client.calls if c[0] == "search"]) == 4


def test_comments_ride_on_the_card_search(adapter: JiraAdapter, client: FakeJiraClient) -> None:
    asyncio.run(_comments_ride_on_search(adapter, client))


async def _comments_ride_on_search(adapter: JiraAdapter, client: FakeJiraClient) -> None:
    status = _status("1", "To Do", "new")
    client.statuses["AIR"] = [status]
    raw_comment = {
        "id": "77",
        "author": {"displayName": "Eva", "accountId": "acc-eva"},
        "body": _adf("looks fine"),
        "created": "2026-09-02T10:00:00.000+0200",
    }
    complete = _issue("AIR-1", status=status)
    complete["fields"]["comment"] = {"comments": [raw_comment], "total": 1}
    truncated = _issue("AIR-2", status=status)
    truncated["fields"]["comment"] = {"comments": [raw_comment], "total": 2}
    bare = _issue("AIR-3", status=status)
    client.search_results = [complete, truncated, bare]
    client.comments["AIR-2"] = [raw_comment, {**raw_comment, "id": "78"}]
    client.comments["AIR-3"] = []
    await adapter.list_cards("AIR")

    got = await adapter.contributed_comments("AIR-1")
    assert [c.body for c in got] == ["looks fine"]
    assert [c for c in client.calls if c[0] == "list_comments"] == []

    assert len(await adapter.contributed_comments("AIR-2")) == 2
    assert await adapter.contributed_comments("AIR-3") == []
    await adapter.contributed_comments("AIR-2")
    fetched = [c[1][0] for c in client.calls if c[0] == "list_comments"]
    assert fetched == ["AIR-2", "AIR-3"]  # once each; the second AIR-2 read came from the cache

    client.search_results = [_issue("AIR-1", status=status)]
    await adapter.changed_since("AIR", 1)  # a change on AIR-1 drops its comments
    await adapter.contributed_comments("AIR-1")
    assert [c[1][0] for c in client.calls if c[0] == "list_comments"][-1] == "AIR-1"


def test_ext_jira_survives_and_holds_no_credential(
    adapter: JiraAdapter, client: FakeJiraClient
) -> None:
    asyncio.run(_ext_jira(adapter, client))


async def _ext_jira(adapter: JiraAdapter, client: FakeJiraClient) -> None:
    status = _status("1", "To Do", "new")
    client.statuses["AIR"] = [status]
    client.issues["AIR-1"] = _issue("AIR-1", status=status, assignee="Alice", labels=["urgent"])

    card = await adapter.get_card("AIR-1")
    jira_ext = card.ext["jira"]
    assert jira_ext["issue_type"] == "Task"
    assert jira_ext["status_name"] == "To Do"
    assert jira_ext["status_category"] == "new"
    assert jira_ext["priority_name"] == "Medium"
    assert jira_ext["url"] == "https://example.atlassian.net/browse/AIR-1"
    assert jira_ext["assignee_account_id"] == "acc-alice"
    assert jira_ext["reporter_account_id"] == ""
    assert card.labels == ["urgent"]
    assert card.assignees == ["Alice"]
    dumped = json.dumps(card.model_dump(mode="json"))
    assert "secret" not in dumped.lower()
    assert "token" not in dumped.lower()


def test_priority_maps_by_name_in_the_right_direction() -> None:
    status = _status("1", "To Do", "new")
    highest = mapping.card(
        _issue("AIR-1", status=status, priority_name="Highest"), "AIR", "https://x"
    )
    medium = mapping.card(
        _issue("AIR-2", status=status, priority_name="Medium"), "AIR", "https://x"
    )
    lowest = mapping.card(
        _issue("AIR-3", status=status, priority_name="Lowest"), "AIR", "https://x"
    )
    unknown = mapping.card(_issue("AIR-4", status=status, priority_name="???"), "AIR", "https://x")
    assert highest.priority > medium.priority > lowest.priority > unknown.priority == 0


# --- writes: none reach Jira ---


def test_every_writing_method_is_not_supported_and_touches_nothing(
    adapter: JiraAdapter, client: FakeJiraClient
) -> None:
    asyncio.run(_no_writes(adapter, client))


async def _no_writes(adapter: JiraAdapter, client: FakeJiraClient) -> None:
    ops = (
        lambda: adapter.create_board(Board(name="X")),
        lambda: adapter.update_board("AIR", BoardPatch(name="Y")),
        lambda: adapter.delete_board("AIR"),
        lambda: adapter.create_column("AIR", Column(name="c")),
        lambda: adapter.update_column("1", ColumnPatch(name="c")),
        lambda: adapter.delete_column("1"),
        lambda: adapter.set_flow("AIR", BoardFlow()),
        lambda: adapter.create_card(
            Card(title="x", placements=[Placement(board_id="AIR", column_id="1")])
        ),
        lambda: adapter.update_card("AIR-1", CardPatch(title="y")),
        lambda: adapter.archive_card("AIR-1"),
        lambda: adapter.unarchive_card("AIR-1"),
        lambda: adapter.delete_card("AIR-1"),
        lambda: adapter.move_card("AIR-1", "AIR", "1", 0),
        lambda: adapter.add_placement("AIR-1", Placement(board_id="AIR", column_id="1")),
        lambda: adapter.remove_placement("AIR-1", "AIR"),
        lambda: adapter.add_comment(Comment(card_id="AIR-1", author="x", body="hi")),
        lambda: adapter.delete_comment("c1"),
        lambda: adapter.list_relations("AIR-1"),
        lambda: adapter.list_relations_for_board("AIR"),
        lambda: adapter.add_relation(Relation(kind=RK.RELATES, from_card="AIR-1", to_card="AIR-2")),
        lambda: adapter.delete_relation("r1"),
    )
    for op in ops:
        with pytest.raises(NotSupported):
            await op()
    assert client.calls == []


def test_card_carries_reporter_and_assignee_account_ids() -> None:
    raw = _issue("AIR-1", status=_status("1", "To Do", "new"), assignee="Alice")
    raw["fields"]["reporter"] = {"displayName": "Ivo Polášek", "accountId": "acc-ivo"}
    card = mapping.card(raw, "AIR", "https://x")
    assert card.ext["jira"]["reporter"] == "Ivo Polášek"
    assert card.ext["jira"]["reporter_account_id"] == "acc-ivo"
    assert card.ext["jira"]["assignee_account_id"] == "acc-alice"


# --- mentions: @Name -> accountId, bounded to the people on the issue ---

PEOPLE = [("acc-ivo", "Ivo Polášek"), ("acc-adam", "Adam Novák"), ("acc-jan", "Jan Kozák")]


def test_resolve_mentions_turns_a_first_name_into_the_token_ignoring_diacritics() -> None:
    text, mentioned, unresolved = resolve_mentions("@ivo, prošel jsem body.\n@Adam ok", PEOPLE)
    assert text == "[~accountid:acc-ivo], prošel jsem body.\n[~accountid:acc-adam] ok"
    assert mentioned == ["Ivo Polášek", "Adam Novák"] and unresolved == []


def test_resolve_mentions_takes_a_full_name_and_keeps_a_following_word() -> None:
    text, _, _ = resolve_mentions("@Ivo Polasek koukni", PEOPLE)
    assert text == "[~accountid:acc-ivo] koukni"
    text, _, _ = resolve_mentions("@Ivo Prosím koukni", PEOPLE)
    assert text == "[~accountid:acc-ivo] Prosím koukni"


def test_resolve_mentions_leaves_unknown_and_ambiguous_names_literal_and_reports_them() -> None:
    two_ivos = PEOPLE + [("acc-ivo2", "Ivo Svoboda")]
    text, mentioned, unresolved = resolve_mentions("@Petr a @Ivo", two_ivos)
    assert text == "@Petr a @Ivo" and mentioned == []
    assert unresolved == ["@Petr", "@Ivo"]


def test_resolve_mentions_skips_email_addresses_and_existing_tokens() -> None:
    src = "pište na jan@firma.cz nebo [~accountid:acc-jan]"
    assert resolve_mentions(src, PEOPLE) == (src, [], [])


def test_people_on_issue_lists_reporter_assignee_and_commenters_once() -> None:
    raw = {
        "fields": {
            "reporter": {"accountId": "acc-ivo", "displayName": "Ivo Polášek"},
            "assignee": {"accountId": "acc-jan", "displayName": "Jan Kozák"},
            "comment": {
                "comments": [
                    {"author": {"accountId": "acc-ivo", "displayName": "Ivo Polášek"}},
                    {"author": {"accountId": "acc-adam", "displayName": "Adam Novák"}},
                    {"author": {"displayName": "no id"}},
                ]
            },
        }
    }
    assert people_on_issue(raw) == [
        ("acc-ivo", "Ivo Polášek"),
        ("acc-jan", "Jan Kozák"),
        ("acc-adam", "Adam Novák"),
    ]


def test_text_to_adf_renders_a_mention_token_as_a_real_mention_node() -> None:
    doc = text_to_adf("Ahoj [~accountid:5f5a-abc:123], podívej se.\ndruhý řádek")
    first = doc["content"][0]["content"]
    assert first[0] == {"type": "text", "text": "Ahoj "}
    assert first[1] == {"type": "mention", "attrs": {"id": "5f5a-abc:123"}}
    assert first[2]["text"] == ", podívej se."
    assert doc["content"][1]["content"] == [{"type": "text", "text": "druhý řádek"}]


def test_text_to_adf_refuses_an_empty_body() -> None:
    with pytest.raises(ValueError, match="empty"):
        text_to_adf(" \n\r\n ")


# --- accepting a comment onto the ticket ---


def _issue_with_people(key: str) -> dict[str, Any]:
    raw = _issue(key, status=_status("1", "To Do", "new"))
    raw["fields"]["reporter"] = {"displayName": "Ivo Polášek", "accountId": "acc-ivo"}
    raw["fields"]["assignee"] = {"displayName": "Jan Kozák", "accountId": "acc-jan"}
    raw["fields"]["comment"] = {
        "comments": [{"author": {"displayName": "Adam Novák", "accountId": "acc-adam"}}]
    }
    return raw


def test_accepts_comments_only_on_a_jira_route_and_a_whitelisted_key(
    client: FakeJiraClient,
) -> None:
    asyncio.run(_accepts_comments(client))


async def _accepts_comments(client: FakeJiraClient) -> None:
    local = JiraAdapter(
        JiraSite(base_url="https://x", project_keys=["AIR"]), cast(JiraClient, client)
    )
    assert await local.accepts_comments("AIR-1") is False
    posting = JiraAdapter(
        JiraSite(base_url="https://x", project_keys=["AIR"], writes=["comments"]),
        cast(JiraClient, client),
    )
    assert await posting.accepts_comments("AIR-1") is True
    assert await posting.accepts_comments("OTHER-1") is False
    assert await posting.accepts_comments("not a key") is False
    assert client.calls == []


def test_accept_comment_resolves_names_posts_adf_and_drops_the_listing_cache(
    client: FakeJiraClient,
) -> None:
    asyncio.run(_accept_comment(client))


async def _accept_comment(client: FakeJiraClient) -> None:
    site = JiraSite(
        base_url="https://example.atlassian.net/", project_keys=["AIR"], writes=["comments"]
    )
    adapter = JiraAdapter(site, cast(JiraClient, client))
    status = _status("1", "To Do", "new")
    client.statuses["AIR"] = [status]
    client.search_results = [_issue("AIR-1", status=status)]
    client.issues["AIR-1"] = _issue_with_people("AIR-1")
    await adapter.list_cards("AIR")

    posted = await adapter.accept_comment(
        Comment(card_id="AIR-1", author="agent:jay", body="@Ivo díky, @Adam koukni\n\n@Pavel?")
    )
    assert ("issue", ("AIR-1", "reporter,assignee,comment")) in client.calls
    (key, body) = client.posted[0]
    assert key == "AIR-1"
    assert body["content"][0]["content"][0] == {"type": "mention", "attrs": {"id": "acc-ivo"}}
    assert body["content"][0]["content"][2] == {"type": "mention", "attrs": {"id": "acc-adam"}}
    assert body["content"][1]["content"] == [{"type": "text", "text": "@Pavel?"}]
    assert posted.id == "jira:AIR-1:777"
    assert posted.ext["origin"] == "jira"
    assert posted.ext["mentioned"] == ["Ivo Polášek", "Adam Novák"]
    assert posted.ext["unresolved_mentions"] == ["@Pavel"]
    assert posted.ext["url"] == "https://example.atlassian.net/browse/AIR-1?focusedCommentId=777"

    await adapter.list_cards("AIR")
    assert len([c for c in client.calls if c[0] == "search"]) == 2


def test_accept_comment_reports_an_ambiguous_name_unresolved(client: FakeJiraClient) -> None:
    asyncio.run(_ambiguous(client))


async def _ambiguous(client: FakeJiraClient) -> None:
    site = JiraSite(base_url="https://x", project_keys=["AIR"], writes=["comments"])
    adapter = JiraAdapter(site, cast(JiraClient, client))
    raw = _issue_with_people("AIR-1")
    raw["fields"]["comment"]["comments"].append(
        {"author": {"displayName": "Ivo Svoboda", "accountId": "acc-ivo2"}}
    )
    client.issues["AIR-1"] = raw
    posted = await adapter.accept_comment(Comment(card_id="AIR-1", author="a", body="@Ivo ahoj"))
    assert client.posted[0][1]["content"][0]["content"] == [{"type": "text", "text": "@Ivo ahoj"}]
    assert posted.ext["mentioned"] == [] and posted.ext["unresolved_mentions"] == ["@Ivo"]
    assert posted.ext["ambiguous_mentions"] == {"@Ivo": ["Ivo Polášek", "Ivo Svoboda"]}


def test_accept_comment_resolves_a_name_the_ticket_lacks_against_the_project(
    client: FakeJiraClient,
) -> None:
    asyncio.run(_project_pool(client))


async def _project_pool(client: FakeJiraClient) -> None:
    """Everyone on the ticket is Jan; the customer's contact who must confirm the
    estimate has never touched it. The project's people are the second pool, a first
    name two of them share resolves to nobody — named — and the full name resolves."""
    site = JiraSite(base_url="https://x", project_keys=["AIR"], writes=["comments"])
    adapter = JiraAdapter(site, cast(JiraClient, client))
    raw = _issue("AIR-1", status=_status("1", "To Do", "new"))
    raw["fields"]["reporter"] = {"displayName": "Jan Kozák", "accountId": "acc-jan"}
    raw["fields"]["assignee"] = {"displayName": "Jan Kozák", "accountId": "acc-jan"}
    raw["fields"]["comment"] = {"comments": []}
    client.issues["AIR-1"] = raw
    client.project_people["AIR"] = [
        ("acc-ivo-ghost", "ivo"),
        ("acc-ivo", "Ivo Polášek"),
        ("acc-adela", "Adéla Kopřivová"),
    ]

    posted = await adapter.accept_comment(Comment(card_id="AIR-1", author="a", body="@Ivo, odhad"))
    assert ("assignable_users", ("AIR", "Ivo")) in client.calls
    assert client.posted[0][1]["content"][0]["content"] == [{"type": "text", "text": "@Ivo, odhad"}]
    assert posted.ext["unresolved_mentions"] == ["@Ivo"]
    assert posted.ext["ambiguous_mentions"] == {"@Ivo": ["ivo", "Ivo Polášek"]}

    posted = await adapter.accept_comment(
        Comment(card_id="AIR-1", author="a", body="@Ivo Polasek, odhad")
    )
    nodes = client.posted[1][1]["content"][0]["content"]
    assert nodes[0] == {"type": "mention", "attrs": {"id": "acc-ivo"}}
    assert nodes[1] == {"type": "text", "text": ", odhad"}
    assert posted.ext["mentioned"] == ["Ivo Polášek"]
    assert posted.ext["unresolved_mentions"] == [] and posted.ext["ambiguous_mentions"] == {}


def test_accept_comment_prefers_the_person_on_the_ticket_over_the_project(
    client: FakeJiraClient,
) -> None:
    asyncio.run(_ticket_first(client))


async def _ticket_first(client: FakeJiraClient) -> None:
    site = JiraSite(base_url="https://x", project_keys=["AIR"], writes=["comments"])
    adapter = JiraAdapter(site, cast(JiraClient, client))
    client.issues["AIR-1"] = _issue_with_people("AIR-1")
    client.project_people["AIR"] = [("acc-ivo-ghost", "ivo"), ("acc-ivo", "Ivo Polášek")]
    posted = await adapter.accept_comment(Comment(card_id="AIR-1", author="a", body="@Ivo ok"))
    assert posted.ext["mentioned"] == ["Ivo Polášek"]
    assert not [c for c in client.calls if c[0] == "assignable_users"]


def test_accept_comment_refuses_an_empty_body_before_any_call(client: FakeJiraClient) -> None:
    asyncio.run(_empty_body(client))


async def _empty_body(client: FakeJiraClient) -> None:
    site = JiraSite(base_url="https://x", project_keys=["AIR"], writes=["comments"])
    adapter = JiraAdapter(site, cast(JiraClient, client))
    with pytest.raises(ValueError, match="empty"):
        await adapter.accept_comment(Comment(card_id="AIR-1", author="a", body="  \n "))
    assert client.calls == []


# --- optional protocols ---


def test_contributed_comments_tags_origin(adapter: JiraAdapter, client: FakeJiraClient) -> None:
    asyncio.run(_contributed_comments(adapter, client))


async def _contributed_comments(adapter: JiraAdapter, client: FakeJiraClient) -> None:
    client.comments["AIR-1"] = [
        {
            "id": "100",
            "author": {"displayName": "Alice", "accountId": "acc-a"},
            "body": _adf("hi"),
            "created": "2026-09-01T10:00:00.000+0200",
        }
    ]
    (comment,) = await adapter.contributed_comments("AIR-1")
    assert comment.ext["origin"] == "jira"
    assert comment.ext["jira_comment_id"] == "100"
    assert comment.ext["jira_author_account_id"] == "acc-a"
    assert comment.body == "hi"


def test_comment_ids_are_stable_across_two_identical_polls() -> None:
    raw = {
        "id": "42",
        "author": {"displayName": "Bob", "accountId": "acc-b"},
        "body": _adf("note"),
        "created": "2026-09-01T10:00:00.000+0000",
    }
    first = mapping.comment(raw, "AIR-1")
    second = mapping.comment(raw, "AIR-1")
    assert first.id == second.id


def test_jira_comment_is_offset_aware_local_comment_may_be_naive() -> None:
    raw = {
        "id": "9",
        "author": {"displayName": "Reporter", "accountId": "acc-r"},
        "body": _adf("customer reply"),
        "created": "2026-09-01T10:00:00.000+0200",
    }
    jira_comment = mapping.comment(raw, "AIR-1")
    local_comment = Comment(
        card_id="AIR-1",
        author="agent:builder",
        body="agent note",
        created_at=datetime(2026, 9, 5, 8, 0, 0),
    )

    assert jira_comment.created_at is not None
    assert jira_comment.created_at.tzinfo is not None
    assert local_comment.created_at is not None
    assert local_comment.created_at.tzinfo is None

    with pytest.raises(TypeError):
        sorted([jira_comment, local_comment], key=lambda c: c.created_at)  # type: ignore[arg-type,return-value]


def test_changed_since_builds_delta_jql(adapter: JiraAdapter, client: FakeJiraClient) -> None:
    asyncio.run(_changed_since(adapter, client))


async def _changed_since(adapter: JiraAdapter, client: FakeJiraClient) -> None:
    client.statuses["AIR"] = [_status("1", "To Do", "new")]
    result = await adapter.changed_since("AIR", 15)
    assert result == []
    search_call = next(c for c in client.calls if c[0] == "search")
    assert search_call[1][0] == build_delta_jql("AIR", 15)


# --- JiraClient: httpx.MockTransport, error translation ---


@pytest.fixture
def jira_site(monkeypatch: pytest.MonkeyPatch) -> JiraSite:
    monkeypatch.setenv("GITLAB_PRO_JIRA_EMAIL", "bot@example.com")
    monkeypatch.setenv("GITLAB_PRO_JIRA_TOKEN", "secret-token-xyz")
    return JiraSite(base_url="https://example.atlassian.net", project_keys=["AIR"])


def _mocked_client(site: JiraSite, handler: Any) -> JiraClient:
    client = JiraClient(site)
    client._client = httpx.AsyncClient(  # noqa: SLF001
        base_url=site.base_url, transport=httpx.MockTransport(handler)
    )
    return client


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, Unauthorized), (404, NotFound), (429, BackendUnavailable), (500, BackendUnavailable)],
)
def test_error_translation(jira_site: JiraSite, status: int, expected: type) -> None:
    asyncio.run(_error_translation(jira_site, status, expected))


async def _error_translation(site: JiraSite, status: int, expected: type) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"Retry-After": "17"} if status == 429 else {}
        return httpx.Response(status, headers=headers, json={"errorMessages": ["nope"]})

    client = _mocked_client(site, handler)
    with pytest.raises(expected) as exc_info:
        await client.myself()
    assert "secret-token-xyz" not in str(exc_info.value)
    await client.aclose()


def test_search_requests_list_fields(jira_site: JiraSite) -> None:
    asyncio.run(_search_list_fields(jira_site))


async def _search_list_fields(site: JiraSite) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"issues": []})

    client = _mocked_client(site, handler)
    await client.search("project = AIR")
    assert captured["body"]["fields"] == LIST_FIELDS.split(",")
    await client.aclose()


def test_add_comment_posts_the_adf_document(jira_site: JiraSite) -> None:
    asyncio.run(_add_comment_posts(jira_site))


async def _add_comment_posts(site: JiraSite) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "5", "author": {}, "body": captured["body"]})

    client = _mocked_client(site, handler)
    doc = text_to_adf("hi [~accountid:acc-a]")
    raw = await client.add_comment("AIR-1", doc)
    assert (captured["method"], captured["path"]) == ("POST", "/rest/api/3/issue/AIR-1/comment")
    assert captured["body"] == {"body": doc}
    assert raw["id"] == "5"
    await client.aclose()


# --- creating an issue ---


def _creating_adapter(client: FakeJiraClient) -> JiraAdapter:
    site = JiraSite(base_url="https://x/", project_keys=["AIR"], writes=["issues"])
    return JiraAdapter(site, cast(JiraClient, client))


def _new_card(**kw: Any) -> Card:
    return Card(
        title=kw.pop("title", "Dashboard shows zeros"),
        placements=[Placement(board_id="AIR", column_id="whatever")],
        **kw,
    )


def test_create_card_refuses_a_route_whose_writes_lack_issues(client: FakeJiraClient) -> None:
    asyncio.run(_create_refused_without_issues(client))


async def _create_refused_without_issues(client: FakeJiraClient) -> None:
    site = JiraSite(base_url="https://x", project_keys=["AIR"], writes=["comments"])
    adapter = JiraAdapter(site, cast(JiraClient, client))
    with pytest.raises(NotSupported, match="writes"):
        await adapter.create_card(_new_card())
    assert client.calls == []


def test_create_card_refuses_overwrite_and_a_foreign_board(client: FakeJiraClient) -> None:
    asyncio.run(_create_refused_shapes(client))


async def _create_refused_shapes(client: FakeJiraClient) -> None:
    adapter = _creating_adapter(client)
    with pytest.raises(NotSupported, match="overwrite"):
        await adapter.create_card(_new_card(), overwrite=True)
    with pytest.raises(NotFound, match="OTHER"):
        await adapter.create_card(
            Card(title="x", placements=[Placement(board_id="OTHER", column_id="1")])
        )
    with pytest.raises(ValueError, match="one placement"):
        await adapter.create_card(Card(title="x"))
    with pytest.raises(ValueError, match="title"):
        await adapter.create_card(_new_card(title="  "))
    assert client.calls == []


def test_create_card_posts_the_fields_returns_the_new_key_and_drops_the_cache(
    client: FakeJiraClient,
) -> None:
    asyncio.run(_create_card(client))


async def _create_card(client: FakeJiraClient) -> None:
    adapter = _creating_adapter(client)
    todo = _status("1", "To Do", "new")
    client.statuses["AIR"] = [todo]
    client.search_results = [_issue("AIR-1", status=todo)]
    client.issues["AIR-9"] = _issue("AIR-9", status=todo, labels=["vlm"], description=_adf("x"))
    await adapter.list_cards("AIR")

    created = await adapter.create_card(
        _new_card(description="first line\n\nsecond", labels=["vlm"]),
    )
    (project_key, fields) = client.posted[0]
    assert project_key == "AIR"
    assert fields == {
        "summary": "Dashboard shows zeros",
        "issuetype": {"name": "Task"},
        "description": text_to_adf("first line\n\nsecond"),
        "labels": ["vlm"],
    }
    assert [c[0] for c in client.calls][-2:] == ["create_issue", "issue"]
    assert created.id == "AIR-9"
    assert created.placements == [Placement(board_id="AIR", column_id="1")]
    assert created.ext["jira"]["url"] == "https://x/browse/AIR-9"

    await adapter.list_cards("AIR")
    assert len([c for c in client.calls if c[0] == "search"]) == 2


def test_create_card_takes_issue_type_and_assignee_from_ext_jira_only(
    client: FakeJiraClient,
) -> None:
    asyncio.run(_create_from_ext(client))


async def _create_from_ext(client: FakeJiraClient) -> None:
    adapter = _creating_adapter(client)
    client.issues["AIR-9"] = _issue("AIR-9", status=_status("1", "To Do", "new"))
    await adapter.create_card(
        _new_card(
            assignees=["Jan Kozák"],
            ext={"jira": {"issue_type": "Bug", "assignee_account_id": "acc-jan"}},
        )
    )
    await adapter.create_card(_new_card(assignees=["Jan Kozák"]))
    typed, named_only = (fields for _, fields in client.posted)
    assert typed["issuetype"] == {"name": "Bug"}
    assert typed["assignee"] == {"accountId": "acc-jan"}
    assert named_only["issuetype"] == {"name": "Task"}
    assert "assignee" not in named_only and "description" not in named_only


def test_create_issue_posts_the_fields_under_the_project(jira_site: JiraSite) -> None:
    asyncio.run(_create_issue_posts(jira_site))


async def _create_issue_posts(site: JiraSite) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "10009", "key": "AIR-9", "self": "https://x"})

    client = _mocked_client(site, handler)
    doc = text_to_adf("body")
    raw = await client.create_issue(
        "AIR", {"summary": "s", "issuetype": {"name": "Bug"}, "description": doc}
    )
    assert (captured["method"], captured["path"]) == ("POST", "/rest/api/3/issue")
    assert captured["body"] == {
        "fields": {
            "project": {"key": "AIR"},
            "summary": "s",
            "issuetype": {"name": "Bug"},
            "description": doc,
        }
    }
    assert raw["key"] == "AIR-9"
    await client.aclose()


# --- routes.toml: the writes list ---


def _route_site(spec: dict[str, Any]) -> JiraSite:
    route = _build_jira_route("VLM", spec, MemoryBackend(), ExtStore())
    adapter = route.backend._adapter  # noqa: SLF001
    assert isinstance(adapter, JiraAdapter)
    return adapter._site  # noqa: SLF001


def test_route_reads_the_writes_list_and_defaults_to_none(jira_site: JiraSite) -> None:
    spec = {"base_url": jira_site.base_url, "project_keys": ["vlm"]}
    assert _route_site(spec).writes == []
    assert _route_site({**spec, "writes": ["comments", "issues"]}).writes == [
        "comments",
        "issues",
    ]


def test_route_refuses_an_unknown_write_by_name(jira_site: JiraSite) -> None:
    spec = {"base_url": jira_site.base_url, "project_keys": ["vlm"], "writes": ["maybe"]}
    with pytest.raises(ValueError, match="VLM.*'maybe'"):
        _build_jira_route("VLM", spec, MemoryBackend(), ExtStore())


def test_route_refuses_the_comments_key_and_names_writes(jira_site: JiraSite) -> None:
    spec = {"base_url": jira_site.base_url, "project_keys": ["vlm"], "comments": "jira"}
    with pytest.raises(ValueError, match="VLM.*writes"):
        _build_jira_route("VLM", spec, MemoryBackend(), ExtStore())


def test_a_jira_board_says_it_is_jira_in_its_name() -> None:
    """`vlm` (native) and `VLM` (the Jira project) both read "VLM" in the board picker."""
    from kanban_pro.adapters.jira import mapping

    board = mapping.board("VLM", [])
    assert (board.id, board.name) == ("VLM", "VLM (Jira)")
