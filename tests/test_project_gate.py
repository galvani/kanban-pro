"""The projects registry closes a board to agents: a board no active project names refuses
every agent write and drops out of the agent's `list_work`, while a human may still write.

Built through `config.open_stack(...).for_principal(...)`, the wiring the servers use, so a
layer left out of the real stack fails here.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from kanban_pro.config import open_stack, registry_rows
from kanban_pro.domain import Board, Card, Column, Comment, Placement
from kanban_pro.ports import Conflict

AGENT = "agent:builder"
JAN = "human:jan"


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "projects.json"
    monkeypatch.setenv("KANBAN_PROJECTS_REGISTRY", str(path))
    return path


def _write(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text(json.dumps({"projects": rows}))


async def _world() -> tuple[Any, Any, dict[str, str]]:
    """Agent and human connections over one store, one ready card on each board."""
    stack = await open_stack("memory")
    jan, agent = stack.for_principal(JAN), stack.for_principal(AGENT)
    columns: dict[str, str] = {}
    for board_id in ("open", "paused", "byjira", "gone", "stray"):
        board = await stack.adapter.create_board(
            Board(id=board_id, name=board_id, columns=[Column(name="todo"), Column(name="doing")])
        )
        columns[board_id] = board.columns[0].id
        await stack.adapter.create_card(
            Card(
                id=f"{board_id}-1",
                title=board_id,
                placements=[Placement(board_id=board_id, column_id=columns[board_id])],
            )
        )
    return jan, agent, columns


ROWS = [
    {"name": "open"},
    {"name": "paused", "suspended": True},
    {"name": "elsewhere", "jira_key": "byjira"},
    {"name": "gone", "retired": True},
]


def test_agent_writes_to_a_closed_board_are_refused(registry: Path) -> None:
    _write(registry, ROWS)
    asyncio.run(_agent_refused())


async def _agent_refused() -> None:
    jan, agent, columns = await _world()
    for board_id, state in (
        ("paused", "suspended"),
        ("gone", "retired"),
        ("stray", "unregistered"),
    ):
        card_id = f"{board_id}-1"
        new = Card(
            title="n", placements=[Placement(board_id=board_id, column_id=columns[board_id])]
        )
        for call in (
            agent.claim_card(card_id, 60),
            agent.add_comment(Comment(card_id=card_id, author=AGENT, body="x")),
            agent.create_card(new),
        ):
            with pytest.raises(Conflict) as refused:
                await call
            assert f"board {board_id!r} is closed to agents" in str(refused.value)
            assert f"project {state}" in str(refused.value)


def test_agent_writes_to_an_open_board_pass_by_name_or_jira_key(registry: Path) -> None:
    _write(registry, ROWS)
    asyncio.run(_agent_allowed())


async def _agent_allowed() -> None:
    _, agent, _ = await _world()
    for board_id in ("open", "byjira"):
        claim = await agent.claim_card(f"{board_id}-1", 60)
        assert claim.owner == AGENT
        posted = await agent.add_comment(Comment(card_id=f"{board_id}-1", author=AGENT, body="x"))
        assert posted.card_id == f"{board_id}-1"


def test_a_human_still_writes_to_a_closed_board(registry: Path) -> None:
    _write(registry, ROWS)
    asyncio.run(_human_allowed())


async def _human_allowed() -> None:
    jan, _, _ = await _world()
    for board_id in ("paused", "gone", "stray"):
        posted = await jan.add_comment(Comment(card_id=f"{board_id}-1", author=JAN, body="x"))
        assert posted.card_id == f"{board_id}-1"


def test_list_work_hides_closed_boards_from_agents_only(registry: Path) -> None:
    _write(registry, ROWS)
    asyncio.run(_work_filtered())


async def _work_filtered() -> None:
    jan, agent, _ = await _world()
    assert {i.board_id for i in (await agent.list_work()).items} == {"open", "byjira"}
    assert {i.board_id for i in (await agent.list_work(board_id="paused")).items} == set()
    assert {i.board_id for i in (await jan.list_work()).items} == {
        "open",
        "paused",
        "byjira",
        "gone",
        "stray",
    }


def test_a_suspend_takes_effect_on_a_live_connection(registry: Path) -> None:
    _write(registry, ROWS)
    asyncio.run(_suspend_live(registry))


async def _suspend_live(registry: Path) -> None:
    _, agent, _ = await _world()
    await agent.add_comment(Comment(card_id="open-1", author=AGENT, body="before"))
    _write(registry, [{"name": "open", "suspended": True}])
    with pytest.raises(Conflict):
        await agent.add_comment(Comment(card_id="open-1", author=AGENT, body="after"))
    assert (await agent.list_work()).items == []


def test_an_unreadable_registry_closes_every_board(registry: Path) -> None:
    registry.write_text("{not json")
    assert registry_rows() == []
    asyncio.run(_unreadable())


async def _unreadable() -> None:
    _, agent, _ = await _world()
    with pytest.raises(Conflict):
        await agent.claim_card("open-1", 60)
    assert (await agent.list_work()).items == []
