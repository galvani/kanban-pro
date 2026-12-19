"""The card's Jira numbers: estimate, logged by everyone, and Jan's share by day."""

from __future__ import annotations

import asyncio

from kanban_pro.adapters.jira.client import JiraSite
from kanban_pro.core import worklog_jira
from kanban_pro.domain import Card, Placement
from kanban_pro.ports import KanbanError
from tests.test_api import _client, _seed, _stack

SITE = JiraSite(base_url="https://example.atlassian.net", project_keys=["VLM"])


def _worklog(account: str, started: str, minutes: int) -> dict[str, object]:
    return {"author": {"accountId": account}, "started": started, "timeSpentSeconds": minutes * 60}


class _FakeClient:
    def __init__(self) -> None:
        self.worklog_reads = 0

    async def issue(self, key: str, *, fields: str) -> dict[str, object]:
        return {
            "fields": {
                "summary": "mail template",
                "status": {"statusCategory": {"key": "done"}},
                "timetracking": {
                    "originalEstimateSeconds": 195 * 60,
                    "remainingEstimateSeconds": 48 * 60,
                    "timeSpentSeconds": 177 * 60,
                },
            }
        }

    async def myself(self) -> str:
        return "jan"

    async def worklogs(self, key: str) -> list[dict[str, object]]:
        self.worklog_reads += 1
        return [
            _worklog("jan", "2026-09-15T09:00:00.000+0200", 100),
            _worklog("jan", "2026-09-15T14:00:00.000+0200", 47),
            _worklog("michal", "2026-09-16T10:00:00.000+0200", 30),
        ]


def _install(monkeypatch, client) -> None:  # type: ignore[no-untyped-def]
    worklog_jira.invalidate()
    monkeypatch.setattr(worklog_jira, "_site_for_key", lambda key: SITE)
    monkeypatch.setattr(worklog_jira, "_client_for", lambda s: client)


def test_jans_share_is_split_from_everyone_elses_and_grouped_by_day(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    fake = _FakeClient()
    _install(monkeypatch, fake)
    try:
        got = asyncio.run(worklog_jira.cached_ticket_time("VLM-120"))
        assert got is not None
        assert got["estimate_minutes"] == 195 and got["logged_minutes"] == 177
        assert got["remaining_minutes"] == 48
        assert got["jan_logged_minutes"] == 147
        assert got["jan_days"] == [{"date": "2026-09-15", "minutes": 147}]
        asyncio.run(worklog_jira.cached_ticket_time("VLM-120"))
        assert fake.worklog_reads == 1
    finally:
        worklog_jira.invalidate()


def test_endpoint_reads_the_ticket_named_in_the_card_title(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_endpoint(monkeypatch))


async def _endpoint(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _install(monkeypatch, _FakeClient())
    backend = _stack()
    board, bare = await _seed(backend)
    card = await backend.create_card(
        Card(
            title="VLM-120 [FIX]: DESIGNDEV-41 API half",
            placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
        )
    )
    try:
        async with _client(backend) as client:
            got = (await client.get(f"/api/cards/{card.id}/jira-time")).json()
            assert got["key"] == "VLM-120" and got["jan_logged_minutes"] == 147
            assert (await client.get(f"/api/cards/{bare.id}/jira-time")).json() == {"key": None}
            assert (await client.get("/api/cards/nope/jira-time")).status_code == 404
    finally:
        worklog_jira.invalidate()


def test_a_failed_read_is_reported_not_raised(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_failed(monkeypatch))


async def _failed(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    class _Down(_FakeClient):
        async def issue(self, key: str, *, fields: str) -> dict[str, object]:
            raise KanbanError("401 from Jira")

    _install(monkeypatch, _Down())
    backend = _stack()
    board, _ = await _seed(backend)
    card = await backend.create_card(
        Card(
            title="VLM-120 x",
            placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
        )
    )
    try:
        async with _client(backend) as client:
            got = (await client.get(f"/api/cards/{card.id}/jira-time")).json()
            assert got == {"key": "VLM-120", "error": "401 from Jira"}
    finally:
        worklog_jira.invalidate()


def test_a_key_off_the_whitelist_is_unreadable(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    worklog_jira.invalidate()
    monkeypatch.setattr(worklog_jira, "_site_for_key", lambda key: None)
    try:
        assert asyncio.run(worklog_jira.cached_ticket_time("ZZZ-1")) is None
    finally:
        worklog_jira.invalidate()
