"""One state per card — core/card_state.py."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from kanban_pro.core.card_state import STATES, Neighbour, card_state
from kanban_pro.domain import (
    Board,
    Card,
    Check,
    CheckStatus,
    Column,
    ColumnCategory,
    Placement,
)
from tests.asks import ASK

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)

LANES = {
    "triage": ColumnCategory.TRIAGE,
    "todo": ColumnCategory.BACKLOG,
    "waiting": ColumnCategory.BACKLOG,
    "estimate": ColumnCategory.STARTED,
    "ready": ColumnCategory.UNSTARTED,
    "queued": ColumnCategory.UNSTARTED,
    "running": ColumnCategory.STARTED,
    "blocked": ColumnCategory.STARTED,
    "parked": ColumnCategory.STARTED,
    "review": ColumnCategory.STARTED,
    "approved": ColumnCategory.STARTED,
    "waiting-for-mr": ColumnCategory.STARTED,
    "staging": ColumnCategory.STARTED,
    "wont-do": ColumnCategory.CANCELED,
    "done": ColumnCategory.DONE,
}
DISPATCH = {"ready", "approved", "new"}


def _board() -> Board:
    return Board(
        id="b",
        name="B",
        columns=[Column(id=f"b:{k}", name=k, category=cat) for k, cat in LANES.items()],
        ext={
            "human_gates": {
                "b:triage": "your call",
                "b:blocked": "your answer",
                "b:waiting-for-mr": "approval on the MR, then your merge",
                "b:estimate": "your approval, then the ticket author's",
                "estimate-approved": "your approval",
                "estimate-agreed": "the ticket author's approval",
            },
            "kanban_pro.waiting_columns": ["b:waiting"],
        },
    )


def _card(lane: str, *, report: dict[str, Any] | None = None, **kw: Any) -> Card:
    ext = dict(kw.pop("ext", {}))
    if report is not None:
        ext["work_report"] = report
    return Card(
        id="c1",
        title="T",
        placements=[Placement(board_id="b", column_id=f"b:{lane}")],
        ext=ext,
        updated_at=kw.pop("updated_at", NOW - timedelta(hours=1)),
        **kw,
    )


def _state(card: Card, **kw: Any) -> dict[str, Any]:
    kw.setdefault("dispatch_lanes", DISPATCH)
    return dict(card_state(card, _board(), now=NOW, **kw))


def _flag(severity: str = "block", **kw: Any) -> dict[str, Any]:
    return {"kanban_pro.attention": {"reason": "Something is off", "severity": severity, **kw}}


# --- one per state ---------------------------------------------------------------------------


def test_done_lane_archived_and_canceled() -> None:
    assert _state(_card("done"))["sentence"] == "Done."
    assert _state(_card("wont-do"))["sentence"] == "Won't do."
    got = _state(_card("running", archived=True))
    assert (got["state"], got["sentence"], got["who"]) == ("done", "Archived.", "nobody")


def test_working_from_a_live_claim() -> None:
    got = _state(_card("running"), claim={"owner": "verde:builder-coder"})
    assert got["state"] == "working"
    assert got["who"] == "builder-coder"
    assert got["sentence"].startswith("builder-coder is working on it")


def test_working_from_a_live_session_without_a_claim() -> None:
    got = _state(_card("running"), live_session={"role": "reviewer", "since": NOW.isoformat()})
    assert (got["state"], got["who"]) == ("working", "reviewer")


def test_needs_you_for_an_open_question_to_jan() -> None:
    report = {"questions": [{"id": "q1", "question": "Which endpoint?", "status": "open"}]}
    got = _state(_card("blocked", report=report))
    assert got["state"] == "needs_you"
    assert got["sentence"] == "Answer: Which endpoint?"
    assert got["who"] == "jan"
    assert got["action"] == {"kind": "question", "id": "q1"}


def test_needs_you_for_a_drafted_reply() -> None:
    report = {"handoff": {"proposed_comment": {"text": "@Adam Novák díky", "target": "AIR-1"}}}
    got = _state(_card("parked", report=report))
    assert got["state"] == "needs_you"
    assert got["sentence"] == "Send the drafted reply to @Adam Novák on AIR-1."


def test_needs_you_for_an_open_need_and_a_flag() -> None:
    report = {"needs": [{"id": "n1", "need": "Prod DB access", "status": "open"}]}
    got = _state(_card("running", report=report))
    assert (got["state"], got["sentence"]) == ("needs_you", "Supply: Prod DB access")
    got = _state(_card("running", ext=_flag(**{"for": "human:jan"})))
    assert (got["state"], got["action"]) == ("needs_you", {"kind": "flag"})


def test_needs_you_in_the_gate_lanes() -> None:
    assert _state(_card("triage"))["sentence"] == "Decide in triage."
    merge = _state(
        _card("waiting-for-mr", report={"handoff": {"mr": "https://g/x/-/merge_requests/1789"}})
    )
    assert (merge["state"], merge["sentence"]) == ("needs_you", "State of MR !1789 unknown.")
    est = _card(
        "estimate",
        report={"estimate": {"effort": {"total_min": 200}}},
        checks=[Check(key="estimate-approved", text="his word")],
    )
    assert _state(est)["sentence"] == "Approve the estimate (3h20m)."


def test_an_estimate_card_without_estimate_checks_is_stuck_on_verde() -> None:
    est = _card("estimate", report={"estimate": {"effort": {"total_min": 182}}})
    got = _state(est)
    assert (got["state"], got["who"]) == ("stuck", "verde")
    assert "no estimate checks declared" in got["sentence"]
    assert "Approve" not in got["sentence"]


def test_waiting_person_in_a_waiting_lane() -> None:
    since = (NOW - timedelta(days=4)).isoformat()
    card = _card(
        "waiting",
        report={"questions": [{"id": "q1", "question": "Is it live?", "for_actor": "human:ivo"}]},
        ext={"kanban_pro.waiting": {"on": "human:ivo", "since": since}},
    )
    got = _state(card)
    assert (got["state"], got["who"]) == ("waiting_person", "ivo")
    assert got["sentence"].startswith("Waiting on ivo since 25 Sep: Is it live?")
    assert got["sentence"].endswith("— chase?")


def test_waiting_person_on_the_ticket_author_after_jans_approval() -> None:
    card = _card(
        "estimate",
        checks=[
            Check(key="estimate-approved", text="his", status=CheckStatus.PASSED),
            Check(key="estimate-agreed", text="theirs"),
        ],
    )
    got = _state(card)
    assert (got["state"], got["who"]) == ("waiting_person", "the ticket author")


def test_waiting_card_held_by_a_blocker() -> None:
    blocker = Neighbour(id="x1", lane="running", lane_key="running", category="started")
    got = _state(_card("todo"), blockers=[blocker])
    assert (got["state"], got["who"]) == ("waiting_card", "x1")
    assert got["sentence"] == "Held until x1 lands (in running now)."


def test_a_blocker_does_not_hold_an_assigned_card_in_a_dispatch_lane() -> None:
    blocker = Neighbour(id="x1", lane="ready", lane_key="ready", category="unstarted")
    got = _state(_card("queued", assignees=["builder-coder"]), blockers=[blocker])
    assert got["state"] == "queued"
    assert got["sentence"].endswith("Merges after x1.")


def test_a_landed_blocker_holds_nothing() -> None:
    blocker = Neighbour(id="x1", lane="staging", lane_key="staging", category="started")
    got = _state(_card("ready", assignees=["builder-coder"]), blockers=[blocker])
    assert got["state"] == "queued"


def test_waiting_card_parked_on_a_child() -> None:
    kid = Neighbour(id="k1", lane="running", lane_key="running", category="started")
    got = _state(_card("parked"), children=[kid])
    assert (got["state"], got["sentence"]) == ("waiting_card", "Parked: k1 carries this work.")


def test_a_parked_card_with_an_open_wait_says_what_it_waits_for() -> None:
    wait = {
        "id": "w-1",
        "state": "open",
        "deadline": "2026-11-07T08:00:00Z",
        "note": "our fix must reach the customer's main",
        "for": [],
        "then": {},
    }
    got = _state(_card("parked", ext={"kanban_pro.waits": [wait]}))
    assert got["state"] == "waiting_person"
    assert got["sentence"] == (
        "Waiting on our fix must reach the customer's main (until 2026-11-07)."
    )


def test_an_approved_estimate_waiting_on_another_persons_comment_is_waiting() -> None:
    """VLM-128's build card sat in `estimate` with Jan's approval in and a wait on the ticket
    author's reply; the board called it stuck because Jan's approval was all it looked at."""
    wait = {
        "id": "w-1",
        "state": "open",
        "deadline": "2026-10-22T10:00:00Z",
        "then": {},
        "for": [{"type": "ticket_commented", "ticket": "VLM-128", "by": "Michal Roth"}],
    }
    approved = {"key": "estimate-approved", "text": "t", "status": "passed"}
    card = _card("estimate", ext={"kanban_pro.waits": [wait]}, checks=[approved])
    plain = _state(_card("estimate", checks=[approved]))
    got = _state(card)
    assert plain["state"] == "stuck", "the case this covers is one the board calls stuck"
    assert (got["state"], got["who"]) == ("waiting_person", "Michal Roth")
    assert got["sentence"] == "Waiting on a comment by Michal Roth on VLM-128 (until 2026-10-22)."


def test_a_tracker_card_with_native_work_under_it_names_that_work() -> None:
    """VLM-126 on the Jira board said "Nothing runs here" while its build waited on Jan's merge."""
    board = Board(
        id="VLM",
        name="VLM (Jira)",
        columns=[Column(id="3", name="In Progress", category="started")],
    )
    jira = Card(
        id="VLM-126",
        title="t",
        placements=[Placement(board_id="VLM", column_id="3")],
        assignees=["Jan Kozák"],
        updated_at=NOW - timedelta(hours=1),
    )
    kid = Neighbour(
        id="pzne3ccm",
        title="VLM-126: worker",
        lane="blocked",
        lane_key="blocked",
        category="started",
    )
    got = card_state(jira, board, children=[kid], now=NOW)
    assert (got["state"], got["who"]) == ("waiting_card", "pzne3ccm")
    assert got["sentence"] == "VLM-126: worker carries this work (in blocked)."
    alone = card_state(jira, board, now=NOW)
    assert alone["sentence"].endswith("Nothing runs here.")


def test_a_parked_card_whose_waits_are_all_resolved_is_still_stuck() -> None:
    wait = {"id": "w-1", "state": "met", "note": "done", "for": [], "then": {}}
    got = _state(_card("parked", ext={"kanban_pro.waits": [wait]}))
    assert got["state"] == "stuck"


def test_a_child_awaiting_merge_still_carries_the_work() -> None:
    kid = Neighbour(id="k1", lane="awaiting merge", lane_key="waiting-for-mr", category="started")
    got = _state(_card("parked"), children=[kid])
    assert (got["state"], got["who"]) == ("waiting_card", "k1")


def test_a_started_card_whose_child_carries_the_work_is_held_not_parked() -> None:
    kid = Neighbour(id="k1", lane="staging", lane_key="staging", category="started")
    got = _state(_card("running"), children=[kid])
    assert (got["state"], got["sentence"]) == ("waiting_card", "k1 carries this work.")


def test_on_test_in_staging() -> None:
    got = _state(_card("staging"))
    assert (got["state"], got["sentence"]) == ("on_test", "Merged; the reporter checks it on test.")


def test_sent_back_on_request_changes() -> None:
    report = {"verdict": {"status": "REQUEST_CHANGES"}, "findings": [{"id": "f1"}, {"id": "f2"}]}
    got = _state(_card("ready", report=report, assignees=["builder-coder"]))
    assert got["state"] == "sent_back"
    assert got["sentence"] == "Review sent it back (2 findings); builder-coder takes it next."


def test_sent_back_on_a_failed_check() -> None:
    card = _card(
        "running",
        assignees=["builder-coder"],
        checks=[Check(key="static", text="lint", status=CheckStatus.FAILED)],
    )
    got = _state(card)
    assert got["state"] == "sent_back"
    assert got["sentence"].startswith("1 check failed: static")


def test_a_fixed_round_handed_to_the_reviewer_is_queued_not_sent_back() -> None:
    card = _card(
        "ready",
        report={"verdict": {"status": "REQUEST_CHANGES"}},
        assignees=["reviewer"],
        checks=[Check(key="mr-review", text="review", status=CheckStatus.FAILED)],
    )
    got = _state(card)
    assert got["state"] == "queued"
    assert got["sentence"].startswith("Queued for reviewer")


def test_a_spent_model_budget_is_stuck_on_jan() -> None:
    why = {"text": "Held: `reviewer`'s model budget is spent.", "who": "jan", "lane": "ready"}
    got = _state(_card("ready", assignees=["reviewer"]), why=why)
    assert (got["state"], got["who"]) == ("stuck", "jan")
    assert "model budget is spent" in got["sentence"]


def test_queued_in_a_dispatch_lane() -> None:
    got = _state(_card("ready", assignees=["builder-coder"]))
    assert got["state"] == "queued"
    assert got["sentence"] == "Queued for builder-coder: starts when a slot is free."


def test_plumbing_on_a_machinery_flag() -> None:
    got = _state(_card("running", ext=_flag(kind="machinery", **{"for": "human:jan"})))
    assert (got["state"], got["who"]) == ("plumbing", "verde")
    assert got["sentence"].endswith("Nothing for you.")


@pytest.mark.parametrize(
    ("lane", "kw", "fix"),
    [
        ("ready", {}, "Assign a role"),
        ("blocked", {}, "Move it to ready"),
        ("running", {}, "re-dispatch"),
        ("parked", {}, "Move it to ready or close it"),
    ],
)
def test_stuck_always_names_the_fix(lane: str, kw: dict[str, Any], fix: str) -> None:
    got = _state(_card(lane, **kw))
    assert got["state"] == "stuck"
    assert got["sentence"].startswith("Stuck: ")
    assert fix in got["sentence"]


def test_stuck_when_the_question_was_answered_and_nothing_acted() -> None:
    report = {"questions": [{"id": "q1", "question": "A or B?", "answer": "A"}]}
    got = _state(_card("blocked", report=report))
    assert got["state"] == "stuck"
    assert "q1 was answered" in got["sentence"]


def test_stuck_on_the_facts_only_verde_knows() -> None:
    down = {"text": "... has not polled the board since 10:00 ...", "who": "maintainer"}
    got = _state(_card("ready", assignees=["builder-coder"]), why={**down, "lane": "ready"})
    assert (got["state"], got["who"]) == ("stuck", "verde")
    assert "Restart verde-wake" in got["sentence"]
    spent = {"text": "`builder-coder` has used its 3 attempts on this card", "who": "jan"}
    got = _state(_card("ready", assignees=["builder-coder"]), why={**spent, "lane": "ready"})
    assert (got["state"], got["who"]) == ("stuck", "jan")


def test_a_why_file_from_another_lane_is_ignored() -> None:
    down = {"text": "has not polled", "who": "maintainer", "lane": "running"}
    got = _state(_card("ready", assignees=["builder-coder"]), why=down)
    assert got["state"] == "queued"


def test_not_started_in_the_backlog() -> None:
    got = _state(_card("todo"))
    assert (got["state"], got["sentence"], got["who"]) == ("not_started", "Not started.", "nobody")


def test_every_state_is_reachable_and_labelled_once() -> None:
    assert len(STATES) == 11
    assert len(set(STATES)) == 11


# --- precedence conflicts ---------------------------------------------------------------------


@pytest.mark.parametrize("severity", ["warn", "info"])
def test_a_warn_or_info_flag_is_never_blocked_only_a_note(severity: str) -> None:
    got = _state(_card("ready", assignees=["builder-coder"], ext=_flag(severity)))
    assert got["state"] == "queued"
    assert got["note"].lower().startswith(severity)
    assert "blocked" not in got["sentence"].lower()


def test_a_machinery_warn_is_not_plumbing_and_carries_no_note() -> None:
    got = _state(_card("todo", ext=_flag("warn", kind="machinery")))
    assert got["state"] == "not_started"
    assert got["note"] == ""


def _held(*reasons: str) -> list[dict[str, Any]]:
    return [{"reason": r, "severity": "warn", "kind": "work", "for": None} for r in reasons]


@pytest.mark.parametrize(
    ("lane", "flag_for", "kind", "state"),
    [
        ("blocked", "agent:verde", "work", "waiting_person"),
        ("running", "human:jan", "work", "needs_you"),
        ("running", "human:ivo", "work", "waiting_person"),
        ("todo", "agent:verde", "machinery", "plumbing"),
    ],
)
def test_a_block_keeps_its_state_and_shows_the_newest_held_warn_as_its_note(
    lane: str, flag_for: str, kind: str, state: str
) -> None:
    ext = _flag("block", kind=kind, **{"for": flag_for})
    ext["kanban_pro.attention_held"] = _held("an older warning", "MR !1731 shows no commit")
    got = _state(_card(lane, ext=ext))
    assert got["state"] == state
    assert got["note"] == "Warn: MR !1731 shows no commit"


def test_a_block_with_nothing_held_has_no_note() -> None:
    got = _state(_card("blocked", ext=_flag("block", **{"for": "agent:verde"})))
    assert got["note"] == ""


def test_request_changes_is_sent_back_not_unverified() -> None:
    card = _card(
        "ready",
        assignees=["builder-coder"],
        report={"verdict": "REQUEST_CHANGES"},
        checks=[Check(key="static", text="lint")],
    )
    assert _state(card)["state"] == "sent_back"


def test_parked_card_with_an_old_posted_ask_is_held_on_its_child() -> None:
    report = {
        "handoff": {"proposed_comment": {"text": "@Ivo hi", "state": "posted", "target": "L-1"}}
    }
    kid = Neighbour(id="k1", lane="running", lane_key="running", category="started")
    got = _state(_card("parked", report=report), children=[kid])
    assert got["state"] == "waiting_card"
    assert "awaiting" not in got["sentence"]


def test_a_posted_ask_counts_only_in_a_waiting_lane() -> None:
    report = {
        "handoff": {"proposed_comment": {"text": "@Ivo hi", "state": "posted", "target": "L-1"}}
    }
    assert _state(_card("done", report=report))["state"] == "done"
    got = _state(_card("waiting", report=report))
    assert got["state"] == "waiting_person"
    assert "@Ivo" in got["sentence"]


def test_queued_card_with_pending_checks_is_queued() -> None:
    card = _card("ready", assignees=["builder-coder"], checks=[Check(key="static", text="lint")])
    assert _state(card)["state"] == "queued"


def test_a_question_for_another_person_waits_on_them_not_jan() -> None:
    report = {"questions": [{"id": "q1", "question": "Deploy?", "for_actor": "human:michal"}]}
    got = _state(_card("blocked", report=report))
    assert (got["state"], got["who"]) == ("waiting_person", "michal")


def test_a_flag_for_another_person_waits_on_them() -> None:
    got = _state(_card("running", ext=_flag(**{"for": "human:adam"})))
    assert (got["state"], got["who"]) == ("waiting_person", "adam")


def test_a_machinery_block_flag_is_plumbing_whoever_it_names() -> None:
    got = _state(_card("blocked", ext=_flag(kind="machinery")))
    assert got["state"] == "plumbing"


def test_a_claim_outranks_an_open_question() -> None:
    report = {"questions": [{"id": "q1", "question": "Which?"}]}
    got = _state(_card("running", report=report), claim={"owner": "verde:prepare"})
    assert got["state"] == "working"


def test_a_question_on_jan_outranks_a_blocker() -> None:
    report = {"questions": [{"id": "q1", "question": "Which?"}]}
    blocker = Neighbour(id="x1", lane_key="running", category="started")
    got = _state(_card("blocked", report=report), blockers=[blocker])
    assert got["state"] == "needs_you"


def test_the_gate_is_found_by_lane_name_too() -> None:
    board = _board()
    board.ext["human_gates"] = {"triage": "your call"}
    got = card_state(_card("triage"), board, now=NOW)
    assert got["state"] == "needs_you"


def test_a_closed_placeholder_need_is_not_an_ask() -> None:
    report = {"needs": [{"id": "n1", "need": "none — all checks passed"}]}
    assert _state(_card("todo", report=report))["state"] == "not_started"


# --- the payloads the UI reads ----------------------------------------------------------------


def test_every_card_payload_carries_the_state() -> None:
    import asyncio

    import httpx

    from kanban_pro.adapters.memory import MemoryBackend
    from kanban_pro.api import create_app
    from kanban_pro.core import AugmentingBackend, ChangeLog, RecordingBackend
    from kanban_pro.core.work_report import record_work_report
    from kanban_pro.domain import Relation, RelationKind

    async def run() -> None:
        be = RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "human:test")
        board = await be.create_board(
            Board(name="B", columns=[Column(name="todo", category=ColumnCategory.BACKLOG)])
        )
        lane = board.columns[0].id

        async def card(title: str) -> Card:
            return await be.create_card(
                Card(title=title, placements=[Placement(board_id=board.id, column_id=lane)])
            )

        asked, other, plumbing, idle = [await card(t) for t in ("asked", "other", "pl", "idle")]
        await record_work_report(
            be, asked.id, "questions", {"id": "q1", "text": "Which db?", **ASK}
        )
        await be.raise_attention(other.id, "Deploy?", for_actor="human:adam")
        await be.raise_attention(plumbing.id, "runner died", kind="machinery")
        await be.add_relation(
            Relation(from_card=asked.id, to_card=idle.id, kind=RelationKind.PARENT)
        )

        app = create_app(backend=be, profile="memory", actor="human:test")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            snap = (await client.get(f"/api/boards/{board.id}")).json()
            states = {c["title"]: c["ext"]["_state"]["state"] for c in snap["cards"]}
            assert states == {
                "asked": "needs_you",
                "other": "waiting_person",
                "pl": "plumbing",
                "idle": "not_started",
            }
            detail = (await client.get(f"/api/cards/{asked.id}")).json()
            assert detail["card"]["ext"]["_state"]["sentence"] == "Answer: Which db?"
            tree = (await client.get(f"/api/cards/{asked.id}/tree")).json()
            assert {n["card"]["ext"]["_state"]["state"] for n in tree["nodes"]} == {
                "needs_you",
                "not_started",
            }
            dash = (await client.get("/api/dashboard")).json()
            assert [c["id"] for c in dash["attention"]] == [asked.id]

    asyncio.run(run())


def test_a_triage_card_whose_last_move_is_jans_posted_ask_waits_on_the_people_asked():
    posted = {
        "proposed_comment": {
            "state": "posted",
            "target": "AIR-3206",
            "posted_at": "2026-09-29T13:23:43+00:00",
            "text": "@Adam Kosinar\nberu to tak, ze velke pruchody pojedou proti stagingu",
        }
    }
    got = _state(_card("triage", report={"handoff": posted}))
    assert got["state"] == "waiting_person"
    assert got["who"] == "Adam Kosinar"
    assert "Jan's ask on AIR-3206" in got["sentence"]


def test_a_triage_card_with_only_a_draft_still_needs_jan():
    draft = {"proposed_comment": {"state": "draft", "text": "@Adam Kosinar hi"}}
    assert _state(_card("triage", report={"handoff": draft}))["state"] == "needs_you"


def test_a_block_flag_verde_raised_for_itself_waits_on_verde_not_stuck() -> None:
    got = _state(_card("blocked", ext=_flag(**{"for": "agent:verde"})))
    assert got["state"] == "waiting_person"
    assert got["who"] == "verde"
    assert "Something is off" in got["sentence"]


def _answered(at: datetime | None, qid: str = "q1") -> dict[str, Any]:
    row: dict[str, Any] = {"id": qid, "question": "A or B?", "answer": "A"}
    if at is not None:
        row["answered_at"] = at.isoformat()
    return {"questions": [row]}


def test_a_fresh_answer_is_queued_not_stuck() -> None:
    got = _state(_card("blocked", report=_answered(NOW - timedelta(minutes=1))))
    assert (got["state"], got["who"]) == ("queued", "verde")
    assert got["sentence"] == "Your answer to q1 is in; verde acts on it on its next pass."


def test_an_answer_older_than_the_grace_is_stuck() -> None:
    got = _state(_card("blocked", report=_answered(NOW - timedelta(minutes=6))))
    assert got["state"] == "stuck"
    assert "q1 was answered" in got["sentence"]


def test_an_answer_verde_acted_on_is_not_stuck_on_that_answer() -> None:
    card = _card(
        "blocked",
        report=_answered(NOW - timedelta(hours=1)),
        ext={"verde.answer_actions": {"q1": {"action": "closed"}}},
    )
    assert "was answered" not in _state(card)["sentence"]


def test_a_budget_stall_flag_in_a_dispatch_lane_is_stuck_and_names_the_fix() -> None:
    flag = _flag(
        "warn",
        reason="stalled:budget — builder-architect was REFUSED before it started.",
        kind="machinery",
    )
    got = _state(_card("queued", assignees=["builder-architect"], ext=flag))
    assert (got["state"], got["who"]) == ("stuck", "jan")
    assert "builder-architect hit its run limit" in got["sentence"]
    assert "verde budget reset builder-architect c1" in got["sentence"]


def test_a_live_claim_outranks_a_budget_stall_flag() -> None:
    flag = _flag("warn", reason="stalled:budget — refused", kind="machinery")
    card = _card("queued", assignees=["builder-architect"], ext=flag)
    got = _state(card, claim={"owner": "builder-architect"})
    assert got["state"] == "working"


def test_verdes_own_flags_leave_no_note() -> None:
    assert _state(_card("running", ext=_flag("warn", kind="machinery")))["note"] == ""
    assert _state(_card("running", ext=_flag("warn", **{"for": "agent:verde"})))["note"] == ""
    assert _state(_card("running", ext=_flag("warn", **{"for": "verde:builder"})))["note"] == ""


def test_a_warn_flag_for_jan_keeps_its_note() -> None:
    got = _state(_card("running", ext=_flag("warn", **{"for": "human:jan"})))
    assert got["note"] == "Warn: Something is off"


def _mr_card(**mr: Any) -> Card:
    return _card(
        "waiting-for-mr",
        report={"handoff": {"mr": "https://g/x/-/merge_requests/1841"}},
        ext={"kanban_pro.mr": mr},
    )


def test_a_draft_mr_with_no_reviewer_is_not_a_merge() -> None:
    got = _state(_mr_card(draft=True, reviewers=[], approved_by=[], pipeline="success"))
    assert (got["state"], got["who"]) == ("needs_you", "jan")
    assert got["sentence"] == "Take MR !1841 out of Draft and set a reviewer."
    assert got["action"] == {"kind": "mr-draft", "id": "1841"}


def test_a_reviewed_mr_waits_on_the_reviewer_by_name() -> None:
    got = _state(_mr_card(draft=False, reviewers=["Adam Košinar"], approved_by=[]))
    assert (got["state"], got["who"]) == ("waiting_person", "Adam Košinar")
    assert got["sentence"] == "Waiting on Adam Košinar's review of MR !1841."


def test_unresolved_threads_are_counted_for_jan() -> None:
    got = _state(_mr_card(draft=False, reviewers=["Adam Košinar"], unresolved_threads=2))
    assert (got["state"], got["sentence"]) == (
        "needs_you",
        "Answer the 2 unresolved threads on MR !1841.",
    )


def test_a_red_pipeline_is_jans() -> None:
    got = _state(_mr_card(draft=False, reviewers=["Adam Košinar"], pipeline="failed"))
    assert (got["state"], got["sentence"]) == ("needs_you", "The pipeline on MR !1841 is red.")


def test_an_approved_mergeable_mr_is_jans_to_merge() -> None:
    got = _state(_mr_card(draft=False, reviewers=["Adam Košinar"], approved_by=["Adam Košinar"]))
    assert (got["state"], got["sentence"]) == ("needs_you", "Merge MR !1841.")
    assert got["action"] == {"kind": "merge", "id": "1841"}


def test_an_mr_with_no_reviewer_asks_jan_to_set_one() -> None:
    got = _state(_mr_card(draft=False, reviewers=[], approved_by=[]))
    assert got["sentence"] == "Set a reviewer on MR !1841."


def test_missing_mr_data_says_unknown() -> None:
    got = _state(_card("waiting-for-mr", report={"handoff": {"mr": "MR !1841"}}))
    assert got["sentence"] == "State of MR !1841 unknown."
