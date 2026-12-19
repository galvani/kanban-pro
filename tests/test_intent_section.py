"""The `intent` work-report section and the check route the board's confirm button uses."""

from __future__ import annotations

import asyncio
import hashlib

import httpx
import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.api import create_app
from kanban_pro.core import AugmentingBackend, ChangeLog, ClaimStore, RecordingBackend
from kanban_pro.core.checks import declare_checks
from kanban_pro.core.work_report import record_work_report
from kanban_pro.domain import Board, Card, Column, Placement
from kanban_pro.ports import Conflict


def _stack(actor: str) -> RecordingBackend:
    return RecordingBackend(
        AugmentingBackend(MemoryBackend()), ChangeLog(), actor, claims=ClaimStore()
    )


async def _card(be: RecordingBackend, description: str | None = "spec text") -> Card:
    board = await be.create_board(Board(name="B", columns=[Column(name="todo")]))
    return await be.create_card(
        Card(
            title="T",
            description=description,
            placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
        )
    )


@pytest.mark.parametrize(
    "item, message",
    [
        ({"text": ""}, "non-empty"),
        ({"text": "x" * 1201}, "1200"),
        ({"text": "one\n\ntwo\n\nthree"}, "3 paragraphs"),
        ({"text": "fine", "kind": "poem"}, "kind"),
    ],
)
def test_intent_refuses_bad_input(item: dict[str, object], message: str) -> None:
    async def run() -> None:
        be = _stack("agent:worker")
        card = await _card(be)
        with pytest.raises(Conflict, match=message):
            await record_work_report(be, card.id, "intent", item)

    asyncio.run(run())


def test_intent_is_stamped_by_the_server() -> None:
    async def run() -> None:
        be = _stack("agent:worker")
        card = await _card(be)
        updated = await record_work_report(
            be,
            card.id,
            "intent",
            {
                "text": "Jan wants X.\n\nDone is Y.",
                "kind": "bug",
                "changed_since_confirmed": True,
                "by": "forged",
                "at": "1999-01-01",
                "description_sha": "forged",
            },
        )
        got = updated.ext["work_report"]["intent"]
        assert got["by"] == "agent:worker"
        assert got["at"] != "1999-01-01" and got["at"].startswith("20")
        assert got["description_sha"] == hashlib.sha256(b"spec text").hexdigest()
        assert got["kind"] == "bug" and got["changed_since_confirmed"] is True

    asyncio.run(run())


def test_check_route_records_on_declared_key_and_refuses_undeclared() -> None:
    async def run() -> None:
        be = _stack("human:test")
        card = await _card(be)
        await declare_checks(be, card.id, [{"key": "intent-confirmed", "text": "Jan confirmed"}])
        app = create_app(backend=be, profile="memory", actor="human:test")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as c:
            body = {"status": "passed", "evidence": "Jan confirmed the intent read in the board UI"}
            r = await c.post(f"/api/cards/{card.id}/checks/intent-confirmed", json=body)
            assert r.status_code == 200, r.text
            checks = {k["key"]: k for k in r.json()["checks"]}
            assert checks["intent-confirmed"]["status"] == "passed"
            r = await c.post(f"/api/cards/{card.id}/checks/never-declared", json=body)
            assert r.status_code >= 400

    asyncio.run(run())
