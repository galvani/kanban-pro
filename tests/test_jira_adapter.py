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

from kanban_pro.adapters.jira import ContributesComments, JiraAdapter, PollsChanges, mapping
from kanban_pro.adapters.jira.client import LIST_FIELDS, JiraClient, JiraSite, build_delta_jql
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
        fields["assignee"] = {"displayName": assignee}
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

    async def project_statuses(self, key: str) -> list[dict[str, Any]]:
        self.calls.append(("project_statuses", (key,)))
        return self.statuses.get(key, [])

    async def search(
        self, jql: str, limit: int | None = None, *, fields: str = ""
    ) -> list[dict[str, Any]]:
        self.calls.append(("search", (jql,)))
        return self.search_results

    async def issue(self, key: str, *, fields: str = "") -> dict[str, Any] | None:
        self.calls.append(("issue", (key,)))
        return self.issues.get(key)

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
        ("Backlog", 0), ("To Do", 1), ("In Progress", 2), ("Done", 3)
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
