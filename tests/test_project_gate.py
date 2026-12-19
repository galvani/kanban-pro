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


def _projects_key(stack: Any) -> Any:
    from kanban_pro.auth import KeyRing

    ring = KeyRing.loads(
        "[keys.builder]\n"
        f'token = "kp_{"x" * 30}"\n'
        f'actor = "{AGENT}"\n'
        "write = []\n"
        'read = ["@projects"]\n'
        'allow = { "@projects" = ["add_comment", "claim_card"] }\n',
        "test",
    )
    p = ring.resolve(f"kp_{'x' * 30}")
    assert p is not None
    return stack.for_principal(p.actor, p.write_boards, p.read_boards, p.allow, p.label)


def test_a_projects_key_reaches_exactly_the_active_projects_boards(registry: Path) -> None:
    _write(registry, ROWS)
    asyncio.run(_projects_scope())


async def _projects_scope() -> None:
    stack = await open_stack("memory")
    for board_id in ("open", "byjira", "paused", "stray"):
        board = await stack.adapter.create_board(
            Board(id=board_id, name=board_id, columns=[Column(name="todo")])
        )
        await stack.adapter.create_card(
            Card(
                id=f"{board_id}-1",
                title=board_id,
                placements=[Placement(board_id=board_id, column_id=board.columns[0].id)],
            )
        )
    agent = _projects_key(stack)
    assert {b.id for b in await agent.list_boards()} == {"open", "byjira"}
    assert (await agent.get_card("open-1")).title == "open"
    await agent.add_comment(Comment(card_id="byjira-1", author=AGENT, body="x"))
    for card_id in ("paused-1", "stray-1"):
        with pytest.raises(Conflict, match="this connection can see"):
            await agent.get_card(card_id)
    with pytest.raises(Conflict):
        await agent.move_card("open-1", "open", "open:todo")


def test_registering_a_project_opens_its_board_to_a_live_projects_key(registry: Path) -> None:
    _write(registry, [{"name": "open"}])
    asyncio.run(_projects_live(registry))


async def _projects_live(registry: Path) -> None:
    stack = await open_stack("memory")
    board = await stack.adapter.create_board(
        Board(id="later", name="later", columns=[Column(name="todo")])
    )
    await stack.adapter.create_card(
        Card(
            id="later-1",
            title="later",
            placements=[Placement(board_id="later", column_id=board.columns[0].id)],
        )
    )
    agent = _projects_key(stack)
    with pytest.raises(Conflict):
        await agent.get_card("later-1")
    _write(registry, [{"name": "open"}, {"name": "later"}])
    assert (await agent.get_card("later-1")).title == "later"
    await agent.claim_card("later-1", 60)
    changes = await agent.changelog.since(0)
    assert any(e.entity_id == "later-1" for e in changes)
    _write(registry, [{"name": "open"}, {"name": "later", "suspended": True}])
    with pytest.raises(Conflict):
        await agent.get_card("later-1")
