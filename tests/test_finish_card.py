"""`finish_card` — one call that ends a turn, or changes nothing.

Every test is a way card bcf69f40 (2026-07-28) went wrong across five dispatches, restated as
something the board now refuses. The refusals matter more than the happy path: the whole point is
that a partial handoff stops being a legal state, so what is asserted is mostly what does NOT
happen — no lane move, no assignee change, no half-written report.
"""

from __future__ import annotations

import asyncio

import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import AugmentingBackend, ChangeLog, ClaimStore, RecordingBackend
from kanban_pro.core.checks import declare_checks
from kanban_pro.core.finish import OUTCOME_LANES_EXT_KEY, ROLE_LANES_EXT_KEY, finish_card
from kanban_pro.domain import (
    Board,
    Card,
    CheckStatus,
    Column,
    ColumnCategory,
    Placement,
)
from kanban_pro.ports import Conflict, NotFound

LANES = [
    ("ready", ColumnCategory.UNSTARTED),
    ("running", ColumnCategory.STARTED),
    ("blocked", ColumnCategory.STARTED),
    ("done", ColumnCategory.DONE),
]


def _stack(actor: str = "agent:reviewer") -> tuple[RecordingBackend, ChangeLog]:
    log = ChangeLog()
    return RecordingBackend(
        AugmentingBackend(MemoryBackend()), log, actor, claims=ClaimStore()
    ), log


async def _seed(
    be: RecordingBackend,
    *,
    assignees: list[str] | None = None,
    required: list[str] | None = None,
    lane: str = "running",
) -> tuple[Board, Card]:
    board = await be.create_board(
        Board(name="B", columns=[Column(name=n, category=c) for n, c in LANES])
    )
    col = next(c for c in board.columns if c.name == lane)
    ext: dict[str, object] = {}
    if required is not None:
        ext["work"] = {"report_required": required}
    card = await be.create_card(
        Card(
            title="VLM-84 Part B: shorten Varnish cache tags",
            assignees=assignees or ["reviewer"],
            placements=[Placement(board_id=board.id, column_id=col.id)],
            ext=ext,
        )
    )
    return board, card


def _lane(board: Board, card: Card) -> str:
    col = card.placements[0].column_id
    return next(c.name for c in board.columns if c.id == col)


# --------------------------------------------------------------------------- #
# the self-loop: three of bcf69f40's five dispatches                           #
# --------------------------------------------------------------------------- #
def test_handing_a_card_back_to_yourself_is_refused() -> None:
    async def go() -> None:
        be, _ = _stack()
        board, card = await _seed(be, assignees=["prepare"])

        with pytest.raises(Conflict) as e:
            await finish_card(be, card.id, "handoff", next_role="prepare")
        assert "current assignee" in str(e.value)

        after = await be.get_card(card.id)
        assert _lane(board, after) == "running", "a refused finish must not move the card"
        assert after.assignees == ["prepare"]

    asyncio.run(go())


def test_the_role_prefix_does_not_launder_a_self_loop() -> None:
    """`agent:prepare` and `prepare` are the same role. Comparing raw strings would let the
    exact loop through under a different spelling."""

    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be, assignees=["prepare"])
        with pytest.raises(Conflict):
            await finish_card(be, card.id, "handoff", next_role="agent:prepare")

    asyncio.run(go())


def test_a_self_handoff_refusal_names_the_way_to_continue() -> None:
    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be, assignees=["builder-architect"])
        with pytest.raises(Conflict) as e:
            await finish_card(be, card.id, "handoff", next_role="builder-architect")
        assert "'continue'" in str(e.value)

    asyncio.run(go())


# --------------------------------------------------------------------------- #
# continue: one card, several runs of one role                                 #
# --------------------------------------------------------------------------- #
def test_continue_requeues_the_same_role_and_says_why() -> None:
    async def go() -> None:
        be, log = _stack("agent:builder-architect")
        board, card = await _seed(be, assignees=["builder-architect"])
        await be.claim_card(card.id, ttl_seconds=300)

        out = await finish_card(
            be,
            card.id,
            "continue",
            reason="run 1 of 8: strapi restored; run 2 restores airstop",
            report={"findings": ["restore took 32 s"]},
        )

        assert out.assignees == ["builder-architect"]
        assert _lane(board, out) == "ready"
        bodies = [c.body for c in await be.list_comments(card.id)]
        assert bodies == ["run 1 of 8: strapi restored; run 2 restores airstop"]
        assert be.claims is not None
        claim = await be.claims.get(card.id)
        assert claim is None or claim.expired
        kinds = [e.kind for e in await log.since(0)]
        assert "comment.added" in kinds and "card.moved" in kinds

    asyncio.run(go())


def test_continue_without_a_reason_is_refused() -> None:
    async def go() -> None:
        be, _ = _stack()
        board, card = await _seed(be)
        with pytest.raises(Conflict) as e:
            await finish_card(be, card.id, "continue", report={"findings": ["x"]})
        assert "reason" in str(e.value)
        assert _lane(board, await be.get_card(card.id)) == "running"

    asyncio.run(go())


def test_continue_without_a_report_entry_is_refused() -> None:
    async def go() -> None:
        be, _ = _stack()
        board, card = await _seed(be)
        with pytest.raises(Conflict) as e:
            await finish_card(be, card.id, "continue", reason="next run")
        assert "report" in str(e.value)
        assert _lane(board, await be.get_card(card.id)) == "running"
        assert await be.list_comments(card.id) == []

    asyncio.run(go())


def test_continue_with_a_next_role_is_refused() -> None:
    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be)
        with pytest.raises(Conflict) as e:
            await finish_card(
                be, card.id, "continue", next_role="other", reason="r", report={"findings": ["x"]}
            )
        assert "next_role" in str(e.value)

    asyncio.run(go())


def test_continue_honours_the_report_contract() -> None:
    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be, required=["findings", "verdict"])
        with pytest.raises(Conflict) as e:
            await finish_card(be, card.id, "continue", reason="r", report={"findings": ["x"]})
        assert "verdict" in str(e.value)

    asyncio.run(go())


def test_handoff_without_a_next_role_is_refused() -> None:
    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be)
        with pytest.raises(Conflict) as e:
            await finish_card(be, card.id, "handoff")
        assert "next_role" in str(e.value)

    asyncio.run(go())


# --------------------------------------------------------------------------- #
# the lane is derived, never chosen                                            #
# --------------------------------------------------------------------------- #
def test_handoff_sets_assignee_and_lane_together() -> None:
    """The bcf69f40 failure was report-written / assignee-stale. They are now one operation."""

    async def go() -> None:
        be, log = _stack()
        board, card = await _seed(be, assignees=["builder-coder"])

        out = await finish_card(
            be,
            card.id,
            "handoff",
            next_role="reviewer",
            report={"handoff": {"verify": "branch vlm-84-b, 3 commits"}},
        )

        assert out.assignees == ["reviewer"]
        assert _lane(board, out) == "ready"
        assert out.ext["work_report"]["handoff"]["verify"].startswith("branch")
        kinds = [e.kind for e in await log.since(0)]
        assert "work_report.updated" in kinds and "card.moved" in kinds

    asyncio.run(go())


def test_blocked_parks_the_card_and_raises_a_blocking_flag() -> None:
    async def go() -> None:
        be, _ = _stack()
        board, card = await _seed(be)

        out = await finish_card(be, card.id, "blocked", reason="no dev server on this host")

        assert _lane(board, out) == "blocked"
        flag = out.ext["kanban_pro.attention"]
        assert flag["severity"] == "block"
        assert "dev server" in flag["reason"]

    asyncio.run(go())


def test_the_park_a_finish_forces_carries_its_origin() -> None:
    async def go() -> None:
        be, log = _stack()
        _, card = await _seed(be)

        await finish_card(be, card.id, "blocked", reason="no dev server on this host")

        moves = [e for e in await log.since(0) if e.kind == "card.moved"]
        assert moves[-1].data["forced"] is True
        assert moves[-1].data["forced_by"] == "finish_card"

    asyncio.run(go())


def test_a_callers_own_forced_move_carries_no_origin() -> None:
    async def go() -> None:
        be, log = _stack()
        board, card = await _seed(be, lane="done")

        await be.move_card(card.id, board.id, board.columns[0].id, 0, force=True)

        moves = [e for e in await log.since(0) if e.kind == "card.moved"]
        assert moves[-1].data["forced"] is True
        assert "forced_by" not in moves[-1].data

    asyncio.run(go())


def test_a_board_may_rename_its_outcome_lanes() -> None:
    """kanban-pro is backend-agnostic; `ready`/`done`/`blocked` are a convention, not a law."""

    async def go() -> None:
        be, _ = _stack()
        board = await be.create_board(
            Board(
                name="B",
                columns=[
                    Column(name="queue", category=ColumnCategory.UNSTARTED),
                    Column(name="wip", category=ColumnCategory.STARTED),
                ],
                ext={OUTCOME_LANES_EXT_KEY: {"handoff": "queue"}},
            )
        )
        card = await be.create_card(
            Card(
                title="t",
                assignees=["a"],
                placements=[Placement(board_id=board.id, column_id=board.columns[1].id)],
            )
        )
        out = await finish_card(be, card.id, "handoff", next_role="b")
        assert out.placements[0].column_id == board.columns[0].id

    asyncio.run(go())


def test_a_handoff_lands_in_the_lane_the_board_declares_for_the_role() -> None:
    async def go() -> None:
        be, _ = _stack()
        board = await be.create_board(
            Board(
                name="B",
                columns=[
                    Column(name="ready", category=ColumnCategory.UNSTARTED),
                    Column(name="review", category=ColumnCategory.STARTED),
                ],
                ext={ROLE_LANES_EXT_KEY: {"lab-reviewer": "review"}},
            )
        )
        placement = [Placement(board_id=board.id, column_id=board.columns[0].id)]
        a = await be.create_card(Card(title="a", assignees=["lab"], placements=placement))
        b = await be.create_card(Card(title="b", assignees=["lab"], placements=placement))
        out = await finish_card(be, a.id, "handoff", next_role="lab-reviewer")
        assert out.placements[0].column_id == board.columns[1].id
        out = await finish_card(be, b.id, "handoff", next_role="other")
        assert out.placements[0].column_id == board.columns[0].id

    asyncio.run(go())


def test_kind_reaches_the_attention_on_blocked_and_question() -> None:
    async def go() -> None:
        for outcome in ("blocked", "question"):
            be, _ = _stack()
            _, card = await _seed(be)
            out = await finish_card(be, card.id, outcome, reason="worktree gone", kind="machinery")
            assert out.ext["kanban_pro.attention"]["kind"] == "machinery"
        be, _ = _stack()
        _, card = await _seed(be)
        out = await finish_card(be, card.id, "blocked", reason="need a call")
        assert out.ext["kanban_pro.attention"]["kind"] == "work"

    asyncio.run(go())


def test_kind_on_any_other_outcome_is_refused() -> None:
    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be)
        with pytest.raises(Conflict, match="kind is meaningless"):
            await finish_card(be, card.id, "done", kind="machinery")

    asyncio.run(go())


def test_for_actor_reaches_the_attention_on_blocked_and_question() -> None:
    async def go() -> None:
        for outcome in ("blocked", "question"):
            be, _ = _stack()
            _, card = await _seed(be)
            out = await finish_card(
                be, card.id, outcome, reason="verde's call", for_actor="agent:verde"
            )
            assert out.ext["kanban_pro.attention"]["for"] == "agent:verde"
        be, _ = _stack()
        _, card = await _seed(be)
        out = await finish_card(be, card.id, "blocked", reason="need a call")
        assert out.ext["kanban_pro.attention"].get("for") is None

    asyncio.run(go())


@pytest.mark.parametrize("outcome", ["done", "handoff", "continue"])
def test_for_actor_on_any_other_outcome_is_refused(outcome: str) -> None:
    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be)
        extra: dict[str, object] = {"handoff": {"next_role": "other"}}.get(outcome, {})
        if outcome == "continue":
            extra = {"reason": "run 1 done", "report": {"findings": [{"id": "r1", "text": "t"}]}}
        with pytest.raises(Conflict, match="for_actor is meaningless"):
            await finish_card(be, card.id, outcome, for_actor="agent:verde", **extra)  # type: ignore[arg-type]

    asyncio.run(go())


def test_a_missing_outcome_lane_is_a_clear_refusal_not_a_crash() -> None:
    async def go() -> None:
        be, _ = _stack()
        board = await be.create_board(
            Board(name="B", columns=[Column(name="wip", category=ColumnCategory.STARTED)])
        )
        card = await be.create_card(
            Card(
                title="t",
                assignees=["a"],
                placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
            )
        )
        with pytest.raises(NotFound) as e:
            await finish_card(be, card.id, "handoff", next_role="b")
        assert "no column named 'ready'" in str(e.value)

    asyncio.run(go())


# --------------------------------------------------------------------------- #
# the report contract                                                          #
# --------------------------------------------------------------------------- #
def test_an_incomplete_report_refuses_the_whole_finish() -> None:
    """The 2026-07-22 narrated-handoff shape: sections absent, handoff performed anyway."""

    async def go() -> None:
        be, _ = _stack()
        board, card = await _seed(be, required=["findings", "verdict", "handoff"])

        with pytest.raises(Conflict) as e:
            await finish_card(
                be, card.id, "handoff", next_role="rebaser", report={"findings": [{"id": "f1"}]}
            )
        assert "verdict" in str(e.value) and "handoff" in str(e.value)

        after = await be.get_card(card.id)
        assert _lane(board, after) == "running"
        assert "work_report" not in after.ext, "a refused finish must write NOTHING"

    asyncio.run(go())


def test_the_contract_counts_sections_arriving_in_this_very_call() -> None:
    async def go() -> None:
        be, _ = _stack()
        board, card = await _seed(be, required=["findings", "verdict"])
        out = await finish_card(
            be,
            card.id,
            "handoff",
            next_role="rebaser",
            report={"findings": [{"id": "f1", "text": "ok"}], "verdict": {"status": "pass"}},
        )
        assert _lane(board, out) == "ready"

    asyncio.run(go())


def test_a_card_with_no_contract_is_unaffected() -> None:
    """Every caller that is not the dispatcher stamps no `report_required` and must keep working."""

    async def go() -> None:
        be, _ = _stack()
        board, card = await _seed(be)  # no ext.work
        out = await finish_card(be, card.id, "handoff", next_role="next")
        assert _lane(board, out) == "ready"

    asyncio.run(go())


def test_a_contract_demanding_an_unknown_section_is_named_as_the_bug() -> None:
    """Twice a role was gated on a section record_work_report refuses — `estimate`, then
    `reproduction` (six airstop cards blocked on "missing: reproduction", which no worker
    could ever have filed). The refusal must point at the contract, not read as the
    worker's failure to report."""

    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be, required=["findings", "teleportation"])
        with pytest.raises(Conflict) as e:
            await finish_card(
                be,
                card.id,
                "handoff",
                next_role="rebaser",
                report={"findings": [{"id": "f1", "text": "ok"}]},
            )
        assert "teleportation" in str(e.value)
        assert "nobody can satisfy it" in str(e.value)

    asyncio.run(go())


def test_reproduction_is_a_section_a_bugfix_run_can_actually_file() -> None:
    async def go() -> None:
        be, _ = _stack()
        board, card = await _seed(be, required=["reproduction"])
        out = await finish_card(
            be,
            card.id,
            "handoff",
            next_role="builder-coder",
            report={"reproduction": {"steps": "open /hotel/x with no dates", "actual": "404"}},
        )
        assert _lane(board, out) == "ready"

    asyncio.run(go())


def test_a_contract_owing_checks_refuses_a_card_nobody_specified() -> None:
    """bcf69f40's reviewer rendered a PASS on a card with no checks — 17 minutes of frontier
    model for a verdict the board could never accept."""

    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be, required=["checks", "verdict"])
        with pytest.raises(Conflict) as e:
            await finish_card(
                be,
                card.id,
                "handoff",
                next_role="rebaser",
                report={"checks": [{"id": "c", "outcome": "PASS"}], "verdict": {"status": "pass"}},
            )
        assert "NO checks declared" in str(e.value)

    asyncio.run(go())


def test_a_required_false_check_is_a_specified_card() -> None:
    """Saying "this needs no verification" ON THE RECORD is a contract. Silence is not."""

    async def go() -> None:
        be, _ = _stack(actor="agent:prepare")
        board, card = await _seed(be, required=["checks", "verdict"])
        await declare_checks(be, card.id, [{"key": "n/a", "text": "docs only", "required": False}])

        out = await finish_card(
            be,
            card.id,
            "handoff",
            next_role="rebaser",
            report={"checks": [{"id": "c", "outcome": "n/a"}], "verdict": {"status": "pass"}},
        )
        assert _lane(board, out) == "ready"

    asyncio.run(go())


# --------------------------------------------------------------------------- #
# check results: validated as a batch, never half-written                      #
# --------------------------------------------------------------------------- #
def test_one_bad_result_writes_none_of_them() -> None:
    """The batch is the unit. Recording the good ones and then refusing would leave exactly the
    partial state this call exists to abolish."""

    async def go() -> None:
        be, _ = _stack(actor="agent:prepare")
        _, card = await _seed(be)
        await declare_checks(
            be, card.id, [{"key": "static", "text": "lint"}, {"key": "e2e", "text": "browser"}]
        )

        with pytest.raises(Conflict):
            await finish_card(
                be,
                card.id,
                "handoff",
                next_role="rebaser",
                checks=[
                    {"key": "static", "status": "passed", "evidence": "exit 0"},
                    {"key": "e2e", "status": "passed", "evidence": ""},  # no evidence
                ],
            )

        after = await be.get_card(card.id)
        assert all(c.status is CheckStatus.PENDING for c in after.checks), "nothing was recorded"

    asyncio.run(go())


def test_a_result_against_an_undeclared_key_is_refused() -> None:
    async def go() -> None:
        be, _ = _stack(actor="agent:prepare")
        _, card = await _seed(be)
        await declare_checks(be, card.id, [{"key": "browser-verify", "text": "render"}])

        with pytest.raises(NotFound):
            await finish_card(
                be,
                card.id,
                "handoff",
                next_role="rebaser",
                checks=[{"key": "ssr-render", "status": "passed", "evidence": "curl -> 200"}],
            )

    asyncio.run(go())


def test_done_requires_every_required_check_to_have_passed() -> None:
    async def go() -> None:
        be, _ = _stack(actor="agent:prepare")
        board, card = await _seed(be)
        await declare_checks(
            be, card.id, [{"key": "static", "text": "lint"}, {"key": "e2e", "text": "browser"}]
        )

        with pytest.raises(Conflict) as e:
            await finish_card(
                be,
                card.id,
                "done",
                checks=[{"key": "static", "status": "passed", "evidence": "exit 0"}],
            )
        assert "e2e" in str(e.value)
        assert _lane(board, await be.get_card(card.id)) == "running"

    asyncio.run(go())


def test_done_accepts_results_supplied_in_the_same_call() -> None:
    async def go() -> None:
        be, _ = _stack(actor="agent:prepare")
        board, card = await _seed(be)
        await declare_checks(be, card.id, [{"key": "static", "text": "lint"}])

        out = await finish_card(
            be,
            card.id,
            "done",
            checks=[{"key": "static", "status": "passed", "evidence": "exit 0"}],
        )
        assert _lane(board, out) == "done"

    asyncio.run(go())


def test_a_blocked_result_without_an_attempt_takes_the_whole_batch_down() -> None:
    """LETU-332: the batch is validated before anything is written, attempt rule included.

    A finish that recorded the green check and then choked on the shrugging `blocked` one would
    leave exactly the half-written state this call exists to abolish.
    """

    async def go() -> None:
        be, _ = _stack(actor="agent:builder-coder")
        _, card = await _seed(be)
        await declare_checks(
            be,
            card.id,
            [{"key": "static", "text": "lint"}, {"key": "e2e", "text": "browser"}],
        )

        with pytest.raises(Conflict, match="ATTEMPT"):
            await finish_card(
                be,
                card.id,
                "handoff",
                next_role="agent:rebaser",
                checks=[
                    {"key": "static", "status": "passed", "evidence": "$ npm run lint\nclean"},
                    {"key": "e2e", "status": "blocked", "evidence": "no compose stack running"},
                ],
            )

        assert [c.status for c in (await be.get_card(card.id)).checks] == [
            CheckStatus.PENDING,
            CheckStatus.PENDING,
        ]

    asyncio.run(go())


def test_skipped_is_not_a_pass() -> None:
    """`skipped` means "chose not to" and `blocked` means "could not" — neither finishes a card."""

    async def go() -> None:
        be, _ = _stack(actor="agent:prepare")
        _, card = await _seed(be)
        await declare_checks(be, card.id, [{"key": "e2e", "text": "browser"}])

        with pytest.raises(Conflict):
            await finish_card(
                be,
                card.id,
                "done",
                checks=[{"key": "e2e", "status": "skipped", "evidence": "no time"}],
            )

    asyncio.run(go())


# --------------------------------------------------------------------------- #
# argument hygiene                                                             #
# --------------------------------------------------------------------------- #
def test_blocked_without_a_reason_is_refused() -> None:
    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be)
        with pytest.raises(Conflict) as e:
            await finish_card(be, card.id, "blocked")
        assert "reason" in str(e.value)

    asyncio.run(go())


def test_an_unknown_outcome_is_refused() -> None:
    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be)
        with pytest.raises(Conflict) as e:
            await finish_card(be, card.id, "moved-it-to-review")
        assert "unknown outcome" in str(e.value)

    asyncio.run(go())


def test_an_unknown_report_section_is_refused_before_anything_is_written() -> None:
    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be)
        with pytest.raises(Conflict):
            await finish_card(
                be, card.id, "handoff", next_role="x", report={"notes": [{"id": "n"}]}
            )
        assert "work_report" not in (await be.get_card(card.id)).ext

    asyncio.run(go())


def test_the_claim_is_released_on_success() -> None:
    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be)
        await be.claim_card(card.id, ttl_seconds=300)

        await finish_card(be, card.id, "handoff", next_role="next")

        assert be.claims is not None
        claim = await be.claims.get(card.id)
        assert claim is None or claim.expired

    asyncio.run(go())


def test_a_retried_finish_is_deduped() -> None:
    async def go() -> None:
        be, log = _stack()
        _, card = await _seed(be)

        first = await finish_card(be, card.id, "handoff", next_role="next", idempotency_key="k1")
        moves_after_first = len([e for e in await log.since(0) if e.kind == "card.moved"])
        second = await finish_card(be, card.id, "handoff", next_role="next", idempotency_key="k1")

        assert second.id == first.id
        moves = len([e for e in await log.since(0) if e.kind == "card.moved"])
        assert moves == moves_after_first, "a dedupe hit must emit no second event"

    asyncio.run(go())


# --------------------------------------------------------------------------- #
# the shapes a small model can actually emit                                   #
# --------------------------------------------------------------------------- #
def test_report_takes_bare_strings_and_derives_missing_item_ids() -> None:
    """An on-box model asked for `findings: [{id, text}]` emitted JSON whose keys were
    re-quoted inside their own values, was refused with "list items require a non-empty
    string id", and retried the identical broken call 210 times before it was killed —
    a malformed argument is indistinguishable, from inside, from a rejected one. So the
    shallowest shape has to work: a list of sentences, and ids derived when absent."""

    async def go() -> None:
        be, _ = _stack()
        board, card = await _seed(be)

        done = await finish_card(
            be,
            card.id,
            "done",
            report={
                "findings": [
                    "the signal is an update to an existing ticket",
                    {"text": "no action"},
                ],
                "verdict": "already handled elsewhere",
            },
        )
        assert _lane(board, done) == "done"

        report = done.ext["work_report"]
        rows = report["findings"]
        assert [r["text"] for r in rows] == [
            "the signal is an update to an existing ticket",
            "no action",
        ]
        assert all(r["id"].startswith("auto-") for r in rows)
        assert rows[0]["id"] != rows[1]["id"]
        # A string singleton is what WORK_REPORT_SCHEMA has always advertised.
        assert report["verdict"] == {"text": "already handled elsewhere"}

    asyncio.run(go())


def test_a_derived_id_is_content_addressed_so_the_same_item_upserts() -> None:
    """Derived, not random: a worker that re-sends its findings must update its rows,
    not append a second copy of each."""

    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be)

        await finish_card(be, card.id, "done", report={"findings": ["same sentence"]})
        first = (await be.get_card(card.id)).ext["work_report"]["findings"]

        await finish_card(be, card.id, "done", report={"findings": ["same sentence"]})
        second = (await be.get_card(card.id)).ext["work_report"]["findings"]

        assert len(second) == 1 and second[0]["id"] == first[0]["id"]

    asyncio.run(go())


def test_an_explicit_id_still_wins_and_still_upserts_by_it() -> None:
    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be)

        await finish_card(be, card.id, "done", report={"findings": [{"id": "f1", "text": "first"}]})
        await finish_card(
            be, card.id, "done", report={"findings": [{"id": "f1", "text": "revised"}]}
        )

        rows = (await be.get_card(card.id)).ext["work_report"]["findings"]
        assert rows == [{"id": "f1", "text": "revised"}]

    asyncio.run(go())


def test_an_empty_string_item_is_still_refused() -> None:
    """Shallower shapes are accepted; content-free ones are not — an empty finding reads
    as a report that was filed, which is worse than one that visibly was not."""

    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be)
        with pytest.raises(Conflict, match="nothing to record"):
            await finish_card(be, card.id, "done", report={"findings": ["   "]})

    asyncio.run(go())


def test_a_section_name_carrying_its_own_quotes_is_understood() -> None:
    """A model that cannot emit clean nested JSON puts the quotes inside the key, so the
    section arrives as '"findings"' and the refusal names the right answer in its own
    expected-list while the caller cannot see what differs. One signals run read that
    message 189 times across 53m44s and re-sent the identical key every time."""

    async def go() -> None:
        be, _ = _stack()
        board, card = await _seed(be)

        done = await finish_card(
            be,
            card.id,
            "done",
            report={
                '"findings"': ["the wizard consent check is still incomplete"],
                "'verdict'": "needs a second pass",
            },
        )
        assert _lane(board, done) == "done"
        report = done.ext["work_report"]
        assert [r["text"] for r in report["findings"]] == [
            "the wizard consent check is still incomplete"
        ]
        assert report["verdict"] == {"text": "needs a second pass"}

    asyncio.run(go())


def test_a_genuinely_unknown_section_is_still_refused() -> None:
    """Stripping quotes must not turn the vocabulary into a suggestion."""

    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be)
        with pytest.raises(Conflict, match="unknown work_report section"):
            await finish_card(be, card.id, "done", report={'"discoveries"': ["x"]})

    asyncio.run(go())


def test_an_underscore_section_stays_reserved_through_the_quotes() -> None:
    """The reserved-metadata rule is checked AFTER stripping, so '"_v"' cannot smuggle
    a write into the version key."""

    async def go() -> None:
        be, _ = _stack()
        _, card = await _seed(be)
        with pytest.raises(Conflict, match="reserved"):
            await finish_card(be, card.id, "done", report={'"_v"': {"text": "9"}})

    asyncio.run(go())
