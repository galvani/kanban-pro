"""A decision a human records on a card is binding on agents — the dispatch hold.

2026-09-01: Jan answered a card's q3 "drop review, hand me the rest"; the orchestrator recorded
it as a comment. Next morning another agent session set the assignee back to `reviewer` and
re-dispatched — a day of runs and eleven messages to Jan, because the answer existed only as
prose and nothing refused the reassignment. `ext["kanban_pro.hold"]` is that answer as a
mechanism: a held role cannot be assigned, handed off to, or claimed by an agent, and only a
human can lift it.
"""

from __future__ import annotations

import asyncio

import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import AugmentingBackend, ChangeLog, ClaimStore, RecordingBackend
from kanban_pro.core.finish import finish_card
from kanban_pro.core.protected import HOLD_EXT_KEY
from kanban_pro.core.work_report import answer_work_report_question, record_work_report
from kanban_pro.domain import Board, Card, CardPatch, Column, ColumnCategory, Placement
from kanban_pro.ports import Conflict
from tests.asks import ASK

LANES = [
    ("ready", ColumnCategory.UNSTARTED),
    ("running", ColumnCategory.STARTED),
    ("blocked", ColumnCategory.STARTED),
    ("done", ColumnCategory.DONE),
]

HOLD = {
    "roles": ["reviewer"],
    "by": "human:jan",
    "reason": "q3: drop review, hand me the rest",
    "at": "2026-09-01T10:00:00+00:00",
}


def _stack(actor: str) -> RecordingBackend:
    store = MemoryBackend()
    log = ChangeLog()
    return RecordingBackend(AugmentingBackend(store), log, actor, claims=ClaimStore())


def _stacks(*actors: str) -> list[RecordingBackend]:
    """Several connections over ONE store — a human and an agent looking at the same card."""
    store = MemoryBackend()
    log = ChangeLog()
    claims = ClaimStore()
    return [RecordingBackend(AugmentingBackend(store), log, a, claims=claims) for a in actors]


async def _seed(be: RecordingBackend, *, hold: dict[str, object] | None = HOLD) -> Card:
    board = await be.create_board(
        Board(name="B", columns=[Column(name=n, category=c) for n, c in LANES])
    )
    col = next(c for c in board.columns if c.name == "running")
    return await be.create_card(
        Card(
            title="LETU-361 the card Jan answered",
            assignees=["builder"],
            placements=[Placement(board_id=board.id, column_id=col.id)],
            ext={HOLD_EXT_KEY: hold} if hold else {},
        )
    )


# --------------------------------------------------------------------------- #
# (a) update_card: assigning a held role                                       #
# --------------------------------------------------------------------------- #
def test_an_agent_reassigning_a_held_role_is_refused_with_the_reason() -> None:
    async def go() -> None:
        agent = _stack("agent:verde")
        card = await _seed(agent)

        with pytest.raises(Conflict) as e:
            await agent.update_card(card.id, CardPatch(assignees=["reviewer"]))
        msg = str(e.value)
        assert msg.startswith("refused: reviewer is held on this card by human:jan since")
        assert "q3: drop review, hand me the rest" in msg
        assert "only a human" in msg

        after = await agent.get_card(card.id)
        assert after.assignees == ["builder"], "a refused patch changes nothing"

    asyncio.run(go())


def test_the_role_prefix_does_not_dodge_the_hold() -> None:
    async def go() -> None:
        agent = _stack("agent:verde")
        card = await _seed(agent)
        with pytest.raises(Conflict):
            await agent.update_card(card.id, CardPatch(assignees=["agent:Reviewer"]))

    asyncio.run(go())


def test_a_human_may_assign_a_held_role_and_that_lifts_it() -> None:
    async def go() -> None:
        human, agent = _stacks("human:jan", "agent:verde")
        card = await _seed(human)

        after = await human.update_card(card.id, CardPatch(assignees=["reviewer"]))
        assert after.assignees == ["reviewer"]
        # Jan assigning the role IS the decision — a hold that still names it would refuse the
        # reviewer's very next claim on Jan's own instruction.
        assert HOLD_EXT_KEY not in after.ext

        await agent.claim_card(card.id, owner="agent:reviewer")

    asyncio.run(go())


def test_an_unheld_role_is_assignable_by_anyone() -> None:
    async def go() -> None:
        agent = _stack("agent:verde")
        card = await _seed(agent)
        after = await agent.update_card(card.id, CardPatch(assignees=["human:jan"]))
        assert after.assignees == ["human:jan"]
        assert after.ext[HOLD_EXT_KEY] == HOLD, "an unrelated assignment leaves the hold alone"

    asyncio.run(go())


# --------------------------------------------------------------------------- #
# (b) finish_card handoff to a held role                                       #
# --------------------------------------------------------------------------- #
def test_a_handoff_to_a_held_role_is_refused_before_anything_is_written() -> None:
    async def go() -> None:
        agent = _stack("agent:builder")
        card = await _seed(agent)

        with pytest.raises(Conflict) as e:
            await finish_card(
                agent,
                card.id,
                "handoff",
                next_role="reviewer",
                report={"findings": ["the thing I found"]},
            )
        assert "reviewer is held on this card" in str(e.value)

        after = await agent.get_card(card.id)
        assert after.assignees == ["builder"]
        assert "work_report" not in after.ext, "refused BEFORE the report was written"

    asyncio.run(go())


def test_a_handoff_to_an_unheld_role_still_works() -> None:
    async def go() -> None:
        agent = _stack("agent:builder")
        card = await _seed(agent)
        after = await finish_card(agent, card.id, "handoff", next_role="human:jan")
        assert after.assignees == ["human:jan"]

    asyncio.run(go())


# --------------------------------------------------------------------------- #
# (c) claim_card by a held role                                                #
# --------------------------------------------------------------------------- #
def test_a_claim_by_a_held_role_is_refused() -> None:
    async def go() -> None:
        reviewer = _stack("agent:reviewer")
        card = await _seed(reviewer)
        with pytest.raises(Conflict) as e:
            await reviewer.claim_card(card.id)
        assert "reviewer is held on this card" in str(e.value)
        assert await reviewer.claims.get(card.id) is None

        # ...and claiming ON BEHALF of that role is the same claim
        builder = _stack("agent:builder")
        card2 = await _seed(builder)
        with pytest.raises(Conflict):
            await builder.claim_card(card2.id, owner="reviewer")

    asyncio.run(go())


def test_a_hold_placed_mid_run_refuses_the_next_heartbeat() -> None:
    async def go() -> None:
        jan, reviewer = _stacks("human:jan", "agent:reviewer")
        card = await _seed(reviewer, hold=None)
        await reviewer.claim_card(card.id, ttl_seconds=120)
        await reviewer.heartbeat_claim(card.id, ttl_seconds=120)

        await jan.update_card(card.id, CardPatch(ext={HOLD_EXT_KEY: HOLD}))
        with pytest.raises(Conflict) as e:
            await reviewer.heartbeat_claim(card.id, ttl_seconds=120)
        assert "reviewer is held on this card" in str(e.value)

        # the launcher renews on the worker's behalf under the same spelling
        with pytest.raises(Conflict):
            await jan.heartbeat_claim(card.id, ttl_seconds=120, owner="agent:reviewer")

    asyncio.run(go())


# --------------------------------------------------------------------------- #
# lifting: only a human                                                        #
# --------------------------------------------------------------------------- #
def test_an_agent_cannot_remove_or_narrow_a_hold() -> None:
    async def go() -> None:
        agent = _stack("agent:verde")
        card = await _seed(agent)

        with pytest.raises(Conflict) as e:
            await agent.update_card(card.id, CardPatch(ext={HOLD_EXT_KEY: None}))
        assert "only a human" in str(e.value)

        narrowed = {**HOLD, "roles": []}
        with pytest.raises(Conflict):
            await agent.update_card(card.id, CardPatch(ext={HOLD_EXT_KEY: narrowed}))

        # nor by lifting and assigning in the same patch
        with pytest.raises(Conflict):
            await agent.update_card(
                card.id, CardPatch(assignees=["reviewer"], ext={HOLD_EXT_KEY: None})
            )

        assert (await agent.get_card(card.id)).ext[HOLD_EXT_KEY] == HOLD

    asyncio.run(go())


def test_an_agent_may_widen_a_hold() -> None:
    async def go() -> None:
        agent = _stack("agent:verde")
        card = await _seed(agent)
        wider = {**HOLD, "roles": ["reviewer", "builder-coder"]}
        after = await agent.update_card(card.id, CardPatch(ext={HOLD_EXT_KEY: wider}))
        assert after.ext[HOLD_EXT_KEY]["roles"] == ["reviewer", "builder-coder"]

    asyncio.run(go())


def test_a_human_may_lift_a_hold_outright() -> None:
    async def go() -> None:
        human, agent = _stacks("human:jan", "agent:verde")
        card = await _seed(human)
        await human.update_card(card.id, CardPatch(ext={HOLD_EXT_KEY: None}))
        after = await agent.update_card(card.id, CardPatch(assignees=["reviewer"]))
        assert after.assignees == ["reviewer"]

    asyncio.run(go())


def test_a_malformed_hold_is_refused_at_the_write() -> None:
    async def go() -> None:
        agent = _stack("agent:verde")
        card = await _seed(agent, hold=None)
        with pytest.raises(Conflict):
            await agent.update_card(card.id, CardPatch(ext={HOLD_EXT_KEY: "reviewer"}))
        with pytest.raises(Conflict):
            await agent.update_card(card.id, CardPatch(ext={HOLD_EXT_KEY: {"roles": "reviewer"}}))

    asyncio.run(go())


# --------------------------------------------------------------------------- #
# the orchestrator's path: the answer writes the hold                          #
# --------------------------------------------------------------------------- #
def test_answering_with_hold_roles_writes_the_hold() -> None:
    async def go() -> None:
        agent = _stack("agent:verde")
        card = await _seed(agent, hold=None)
        await record_work_report(
            agent, card.id, "questions", {"id": "q3", "text": "keep the review round?", **ASK}
        )

        after = await answer_work_report_question(
            agent,
            card.id,
            "q3",
            "drop review, hand me the rest",
            author="human:jan",
            hold_roles=["reviewer"],
        )
        hold = after.ext[HOLD_EXT_KEY]
        assert hold["roles"] == ["reviewer"]
        assert hold["by"] == "human:jan"
        assert hold["reason"] == "q3: drop review, hand me the rest"
        assert hold["at"]

        # and it binds: the next session's reassignment is refused
        with pytest.raises(Conflict) as e:
            await agent.update_card(card.id, CardPatch(assignees=["reviewer"]))
        assert "q3: drop review, hand me the rest" in str(e.value)

    asyncio.run(go())


def test_answering_without_hold_roles_writes_no_hold() -> None:
    async def go() -> None:
        agent = _stack("agent:verde")
        card = await _seed(agent, hold=None)
        await record_work_report(agent, card.id, "questions", {"id": "q1", "text": "?", **ASK})
        after = await answer_work_report_question(agent, card.id, "q1", "yes")
        assert HOLD_EXT_KEY not in after.ext

    asyncio.run(go())
