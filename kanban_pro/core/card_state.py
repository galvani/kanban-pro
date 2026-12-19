"""One answer per card: its state, the sentence that says it, and whom it waits on.

Pure — no I/O. The HTTP layer gathers the facts (board, live claim, live session, the cards
that block it or carry its work, verde's why file) and every UI widget renders what this
returns instead of deriving its own. First match wins, in the order of `STATES`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, TypedDict

from kanban_pro.core.human_gates import gates_of
from kanban_pro.core.verification import WAITING_STAMP_KEY, waiting_columns
from kanban_pro.core.waits import open_waits
from kanban_pro.core.work_report import _NOTHING_NEEDED
from kanban_pro.domain import Board, Card, CheckStatus, Column, ColumnCategory

ATTENTION_KEY = "kanban_pro.attention"
ATTENTION_HELD_KEY = "kanban_pro.attention_held"

STATES: tuple[str, ...] = (
    "done",
    "working",
    "needs_you",
    "waiting_person",
    "waiting_card",
    "on_test",
    "sent_back",
    "queued",
    "plumbing",
    "stuck",
    "not_started",
)

LABELS: dict[str, str] = {
    "done": "done",
    "working": "working",
    "needs_you": "needs you",
    "waiting_person": "waiting",
    "waiting_card": "held",
    "on_test": "on test",
    "sent_back": "sent back",
    "queued": "queued",
    "plumbing": "plumbing",
    "stuck": "stuck",
    "not_started": "not started",
}

ANSWER_GRACE = timedelta(minutes=5)

#: Lanes whose card has landed as far as a card holding on it cares.
_LANDED_LANES = frozenset({"waiting-for-mr", "staging", "done", "wont-do"})
_CLOSED = frozenset({"none", "answered", "canceled", "cancelled", "resolved"})
_NEED_CLOSED = _CLOSED | {"done", "closed", "satisfied", "known"}
_MACHINE = re.compile(r"^(agent|verde|jira|slack|system|codehost|kanban)[-\w]*:", re.I)
_SENT_BACK = re.compile(
    r"request[_ -]?changes|changes[_ -]?requested|reject|fail|needs[_ -]?fix", re.I
)
_MR = re.compile(r"/merge_requests/(\d+)|\bMR !(\d+)")
_ADDRESSEE = re.compile(r"^[ \t]*@([A-ZÀ-Ž][\wÀ-ž'-]*(?:[ \t]+[A-ZÀ-Ž][\wÀ-ž'-]*){0,2})", re.M)
_CHASE_AFTER_DAYS = 3


class CardState(TypedDict):
    state: str
    label: str
    sentence: str
    who: str
    note: str
    action: dict[str, str] | None


@dataclass(frozen=True)
class Neighbour:
    """A card related to this one: one that blocks it, or a child that carries its work."""

    id: str
    title: str = ""
    lane: str = ""
    lane_key: str = ""
    category: str = ""
    archived: bool = False
    asks_jan: str = ""

    @property
    def closed(self) -> bool:
        return self.archived or self.category in ("done", "canceled")

    @property
    def finished(self) -> bool:
        return (
            self.archived or self.category in ("done", "canceled") or self.lane_key in _LANDED_LANES
        )


def lane_key(column: Column | None, column_id: str = "") -> str:
    cid = column.id if column else column_id
    if ":" in cid:
        return cid.split(":")[-1]
    return (column.name if column else cid).strip().lower()


def placement_on(card: Card, board: Board | None) -> tuple[Column | None, str]:
    if board is None:
        return None, card.placements[0].column_id if card.placements else ""
    cid = next((p.column_id for p in card.placements if p.board_id == board.id), "")
    if not cid and card.placements:
        cid = card.placements[0].column_id
    return next((c for c in board.columns if c.id == cid), None), cid


def _name(actor: object) -> str:
    return str(actor or "").split(":")[-1].strip()


def _on_jan(actor: object) -> bool:
    a = str(actor or "").strip()
    return not a or "jan" in a.lower() or a.lower() in ("human", "human:")


def _on_machine(actor: object) -> bool:
    return bool(_MACHINE.match(str(actor or "")))


def _on_other(actor: object) -> bool:
    a = str(actor or "").strip()
    return bool(a) and not _on_jan(a) and not _on_machine(a)


def _text(row: Mapping[str, Any], *keys: str) -> str:
    for k in keys:
        if v := row.get(k):
            return " ".join(str(v).split())
    return ""


def _clip(text: str, limit: int = 160) -> str:
    text = re.sub(r"[*`_]{1,3}", "", " ".join(text.split()))
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _open_questions(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        q
        for q in report.get("questions") or []
        if isinstance(q, dict)
        and not q.get("answer")
        and str(q.get("status") or "").lower() not in _CLOSED
        and _text(q, "question", "text")
    ]


def _open_needs(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    out = []
    for n in report.get("needs") or []:
        if not isinstance(n, dict) or n.get("answer"):
            continue
        text = _text(n, "need", "text")
        if (
            text
            and str(n.get("status") or "").lower() not in _NEED_CLOSED
            and not _NOTHING_NEEDED.match(text)
        ):
            out.append(n)
    return out


def _asker(row: Mapping[str, Any]) -> str:
    return str(row.get("for_actor") or row.get("needed_from") or "")


def _pending_draft(report: Mapping[str, Any]) -> dict[str, Any] | None:
    handoff = report.get("handoff")
    pc = handoff.get("proposed_comment") if isinstance(handoff, dict) else None
    if (
        isinstance(pc, dict)
        and pc.get("text")
        and str(pc.get("state") or "draft").lower() == ("draft")
    ):
        return pc
    return None


def _posted_ask(report: Mapping[str, Any]) -> dict[str, Any] | None:
    handoff = report.get("handoff")
    pc = handoff.get("proposed_comment") if isinstance(handoff, dict) else None
    if isinstance(pc, dict) and pc.get("text") and str(pc.get("state") or "").lower() == "posted":
        return pc
    return None


def _verdict_status(report: Mapping[str, Any]) -> str:
    v = report.get("verdict")
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        return str(v.get("status") or v.get("verdict") or v.get("value") or "")
    return ""


def _findings_open(report: Mapping[str, Any]) -> int:
    rows = report.get("findings")
    if not isinstance(rows, list):
        return 0
    return sum(
        1
        for f in rows
        if isinstance(f, dict)
        and str(f.get("status") or "open").lower() not in ("fixed", "resolved", "withdrawn", "done")
    )


def _mr_iid(card: Card, report: Mapping[str, Any]) -> str:
    handoff = report.get("handoff")
    texts = [str(v) for v in (handoff or {}).values()] if isinstance(handoff, dict) else []
    texts += [str(a.url or "") for a in card.attachments]
    for t in texts:
        if m := _MR.search(t):
            return m.group(1) or m.group(2)
    return ""


def _estimate_total(report: Mapping[str, Any]) -> str:
    est = report.get("estimate")
    if not isinstance(est, dict):
        return ""
    effort = est.get("effort")
    minutes = effort.get("total_min") if isinstance(effort, dict) else None
    minutes = minutes or est.get("effort_total_minutes") or est.get("total_min")
    if isinstance(minutes, int | float) and minutes > 0:
        h, m = divmod(int(minutes), 60)
        return f"{h}h{m:02d}m" if h and m else f"{h}h" if h else f"{m}m"
    size = str(est.get("size") or "").strip()
    return size.split()[0].rstrip(" —-:") if size else ""


def _check_status(card: Card, key: str) -> CheckStatus | None:
    return next((c.status for c in card.checks if c.key == key), None)


def _parse(ts: object) -> datetime | None:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=UTC)
    try:
        got = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    return got if got.tzinfo else got.replace(tzinfo=UTC)


def _hhmm(ts: object) -> str:
    got = _parse(ts)
    return got.astimezone().strftime("%H:%M") if got else ""


def _since(ts: object, now: datetime) -> tuple[str, int]:
    got = _parse(ts)
    if got is None:
        return "", 0
    days = max(0, (now - got).days)
    return got.astimezone().strftime("%-d %b"), days


def _out(
    state: str,
    sentence: str,
    who: str,
    note: str,
    action: dict[str, str] | None = None,
) -> CardState:
    return {
        "state": state,
        "label": LABELS[state],
        "sentence": sentence,
        "who": who,
        "note": note,
        "action": action,
    }


def is_verdes_own(att: Mapping[str, Any]) -> bool:
    target = str(att.get("for") or "")
    return (
        att.get("kind") == "machinery"
        or target.startswith("agent:")
        or target.split(":")[0] == "verde"
    )


def _note(att: Mapping[str, Any] | None, held: object = None) -> str:
    if att and str(att.get("severity") or "block") == "block":
        rows = [h for h in held if isinstance(h, dict)] if isinstance(held, list) else []
        att = rows[-1] if rows else None
    if not att or str(att.get("severity") or "block") == "block" or is_verdes_own(att):
        return ""
    reason = _clip(str(att.get("reason") or ""), 200)
    return f"{str(att.get('severity')).capitalize()}: {reason}" if reason else ""


def _gate_for(gates: Mapping[str, str], column: Column | None, key: str) -> str:
    if column is not None and column.id in gates:
        return gates[column.id]
    if key in gates:
        return gates[key]
    if column is not None and column.name in gates:
        return gates[column.name]
    return ""


def _waiting_sentence(on: str, since: tuple[str, int], what: str) -> str:
    date, days = since
    head = f"Waiting on {on}" + (f" since {date}" if date else "")
    tail = f": {what}" if what else "."
    chase = " — chase?" if date and days >= _CHASE_AFTER_DAYS else ""
    return f"{head}{tail}{chase}"


def tracker_key(card: Card) -> str:
    """The ticket key of a card that mirrors a tracker issue (its column carries no board
    prefix), else ''. The issue's key is its `ext.jira.key`, or the card id itself."""
    place = card.placements[0] if card.placements else None
    if place is None or not place.column_id or place.column_id.startswith(f"{place.board_id}:"):
        return ""
    jira = card.ext.get("jira") if isinstance(card.ext, dict) else None
    return str((jira.get("key") if isinstance(jira, dict) else None) or card.id)


def _awaited(cond: Mapping[str, Any]) -> tuple[str, str]:
    """(what a wait condition waits for, in words; who it waits on)."""
    kind = str(cond.get("type") or "")
    if kind == "ticket_commented":
        by = str(cond.get("by") or "")
        return (f"a comment{' by ' + by if by else ''} on {cond.get('ticket')}", by or "nobody")
    if kind == "ticket_status":
        return (f"{cond.get('ticket')} to reach {cond.get('category')}", "nobody")
    if kind == "mr_merged":
        return (f"MR !{cond.get('iid')} in {cond.get('project')} to merge", "nobody")
    if kind == "card_in_lane":
        card = str(cond.get("card") or "nobody")
        return (f"{card} to reach {cond.get('lane')}", card)
    if kind == "check_passed":
        return (f"check {cond.get('key')} on {cond.get('card')}", str(cond.get("card") or "nobody"))
    if kind == "question_answered":
        return (f"an answer to {cond.get('question')} on {cond.get('card')}", "nobody")
    if kind == "commit_landed":
        return (f"{cond.get('card')}'s commit to land", "nobody")
    return (kind.replace("_", " ") or "an outside event", "nobody")


def card_state(card: Card, board: Board | None, **kw: Any) -> CardState:
    """The card's one state; see `_card_state`. Stuck yields to an open wait."""
    got = _card_state(card, board, **kw)
    return _waiting_instead(card, got) if got["state"] == "stuck" else got


def _waiting_instead(card: Card, stuck: CardState) -> CardState:
    """A card the board would call stuck is waiting while it carries an open wait: the wait
    is what carries it, and its note (or its conditions, in words) says on what."""
    waiting = open_waits(card)
    if not waiting:
        return stuck
    first = waiting[0]
    conds = [c for c in first.get("for") or [] if isinstance(c, Mapping)]
    pairs = [_awaited(c) for c in conds]
    said = (
        str(first.get("note") or "").strip()
        or " and ".join(p[0] for p in pairs)
        or ("an open wait carries this card")
    )
    who = next((p[1] for p in pairs if p[1] != "nobody"), "nobody")
    until = str(first.get("deadline") or "")[:10]
    sentence = said if said.lower().startswith("waiting") else f"Waiting on {said}"
    return _out(
        "waiting_person", sentence + (f" (until {until})." if until else "."), who, stuck["note"]
    )


MR_KEY = "kanban_pro.mr"


def _people(value: Any) -> list[str]:
    rows = value if isinstance(value, list) else []
    names = [
        _name(r.get("name") or r.get("username")) if isinstance(r, dict) else _name(r) for r in rows
    ]
    return [n for n in dict.fromkeys(names) if n]


def _mr_state(iid: str, raw: Any, note: str) -> CardState:
    bang = f"MR !{iid}" if iid else "the MR"
    mr: Mapping[str, Any] = raw if isinstance(raw, dict) else {}
    if not mr:
        return _out(
            "needs_you", f"State of {bang} unknown.", "jan", note, {"kind": "mr-unknown", "id": iid}
        )
    reviewers = [r for r in _people(mr.get("reviewers")) if not _on_jan(r)]
    approved = bool(mr.get("approved")) or bool(_people(mr.get("approved_by")))
    threads = int(mr.get("unresolved_threads") or 0)
    pipeline = str(mr.get("pipeline") or "").lower()
    if mr.get("draft"):
        return _out(
            "needs_you",
            f"Take {bang} out of Draft and set a reviewer.",
            "jan",
            note,
            {"kind": "mr-draft", "id": iid},
        )
    if pipeline in ("failed", "failure"):
        return _out(
            "needs_you",
            f"The pipeline on {bang} is red.",
            "jan",
            note,
            {"kind": "mr-pipeline", "id": iid},
        )
    if threads:
        return _out(
            "needs_you",
            f"Answer the {threads} unresolved thread{'s' if threads != 1 else ''} on {bang}.",
            "jan",
            note,
            {"kind": "mr-threads", "id": iid},
        )
    if approved:
        if mr.get("mergeable") is False:
            return _out(
                "needs_you",
                f"{bang} is approved but cannot merge.",
                "jan",
                note,
                {"kind": "mr-unmergeable", "id": iid},
            )
        return _out("needs_you", f"Merge {bang}.", "jan", note, {"kind": "merge", "id": iid})
    if reviewers:
        on = ", ".join(reviewers)
        return _out("waiting_person", f"Waiting on {on}'s review of {bang}.", on, note)
    return _out(
        "needs_you",
        f"Set a reviewer on {bang}.",
        "jan",
        note,
        {"kind": "mr-no-reviewer", "id": iid},
    )


def _card_state(
    card: Card,
    board: Board | None,
    *,
    claim: Mapping[str, Any] | None = None,
    live_session: Mapping[str, Any] | None = None,
    blockers: Iterable[Neighbour] = (),
    children: Iterable[Neighbour] = (),
    why: Mapping[str, Any] | None = None,
    dispatch_lanes: Iterable[str] = (),
    now: datetime | None = None,
) -> CardState:
    """The card's one state. `claim` is a live lease ({owner, since?}); `live_session` a run
    whose log is still being written ({role, since}); `why` verde's why file, trusted only for
    the lane it was written in."""
    now = now or datetime.now(UTC)
    ext = card.ext if isinstance(card.ext, dict) else {}
    raw_report = ext.get("work_report")
    report: Mapping[str, Any] = raw_report if isinstance(raw_report, dict) else {}
    raw_att = ext.get(ATTENTION_KEY)
    att: Mapping[str, Any] | None = raw_att if isinstance(raw_att, dict) else None
    blocking_flag = att is not None and str(att.get("severity") or "block") == "block"
    note = _note(att, ext.get(ATTENTION_HELD_KEY))
    column, column_id = placement_on(card, board)
    key = lane_key(column, column_id)
    lane = column.name if column else key
    category = column.category.value if column else ""
    gates = gates_of(board) if board else {}
    dispatch = set(dispatch_lanes)
    why_here = why if why and str(why.get("lane") or "") == key else None

    # 1 done
    if card.archived:
        return _out("done", "Archived.", "nobody", "")
    if category == ColumnCategory.DONE.value:
        return _out("done", "Done.", "nobody", "")
    if category == ColumnCategory.CANCELED.value:
        return _out("done", "Won't do.", "nobody", "")

    # 2 working
    if claim:
        role = _name(claim.get("owner")) or "an agent"
        at = _hhmm(claim.get("since") or (live_session or {}).get("since"))
        return _out(
            "working",
            f"{role} is working on it" + (f" (since {at})." if at else "."),
            role,
            note,
        )
    if live_session:
        role = str(live_session.get("role") or "an agent")
        at = _hhmm(live_session.get("since"))
        return _out(
            "working",
            f"{role} is working on it" + (f" (since {at})." if at else "."),
            role,
            note,
        )

    tracker = board is not None and bool(column_id) and not column_id.startswith(f"{board.id}:")
    questions = _open_questions(report)
    needs = _open_needs(report)

    flag_for = str(att.get("for") or "") if att else ""

    def asked(row: Mapping[str, Any]) -> str:
        return _asker(row) or flag_for

    # 3 needs you
    if q := next((q for q in questions if _on_jan(asked(q))), None):
        return _out(
            "needs_you",
            f"Answer: {_clip(_text(q, 'question', 'text'))}",
            "jan",
            note,
            {"kind": "question", "id": str(q.get("id") or "")},
        )
    if att and blocking_flag and att.get("kind") != "machinery" and _on_jan(att.get("for")):
        return _out(
            "needs_you",
            f"Resolve: {_clip(str(att.get('reason') or 'the flag on this card'))}",
            "jan",
            note,
            {"kind": "flag"},
        )
    if draft := _pending_draft(report):
        m = _ADDRESSEE.search(str(draft.get("text") or ""))
        to = f"@{m.group(1).strip()}" if m else "them"
        on = str(draft.get("target") or "the ticket")
        return _out(
            "needs_you",
            f"Send the drafted reply to {to} on {on}.",
            "jan",
            note,
            {"kind": "draft"},
        )
    if n := next((n for n in needs if _on_jan(_asker(n))), None):
        return _out(
            "needs_you",
            f"Supply: {_clip(_text(n, 'need', 'text'))}",
            "jan",
            note,
            {"kind": "need", "id": str(n.get("id") or "")},
        )
    gate = _gate_for(gates, column, key)
    estimate_ok = _check_status(card, "estimate-approved")
    agreed = _check_status(card, "estimate-agreed")
    if key in ("estimate", "blocked") and estimate_ok not in (None, CheckStatus.PASSED):
        total = _estimate_total(report)
        return _out(
            "needs_you",
            "Approve the estimate" + (f" ({total})." if total else "."),
            "jan",
            note,
            {"kind": "estimate"},
        )
    if key == "estimate" and gate and estimate_ok is None:
        return _out(
            "stuck",
            "Stuck: in estimate with no estimate checks declared, so no approval can release "
            "it. verde declares estimate-approved and estimate-agreed and records the words "
            "already given.",
            "verde",
            note,
        )
    elif key == "waiting-for-mr" and gate:
        return _mr_state(_mr_iid(card, report), ext.get(MR_KEY), note)
    elif (category == ColumnCategory.TRIAGE.value or key == "triage") and gate:
        triage_ask = _posted_ask(report) or {}
        asked_of = _ADDRESSEE.findall(str(triage_ask.get("text") or ""))
        if not asked_of:
            return _out("needs_you", "Decide in triage.", "jan", note, {"kind": "triage"})
        on = ", ".join(dict.fromkeys(a.strip() for a in asked_of))
        since = _since(triage_ask.get("posted_at") or card.updated_at, now)
        what = f"the reply to Jan's ask on {triage_ask.get('target') or 'the ticket'}"
        return _out("waiting_person", _waiting_sentence(on, since, what), on, note)
    elif (
        gate
        and key not in ("blocked", "estimate")
        and not tracker
        and gate.lower().startswith("your")
    ):
        return _out("needs_you", f"Your step: {gate}.", "jan", note, {"kind": "gate"})

    # 4 waiting on a person
    raw_stamp = ext.get(WAITING_STAMP_KEY)
    stamp: Mapping[str, Any] | None = raw_stamp if isinstance(raw_stamp, dict) else None
    if board and column_id in waiting_columns(board):
        ask = next(iter(questions + needs), None)
        on = _name((stamp or {}).get("on") or (asked(ask) if ask else "")) or "someone"
        what = _clip(_text(ask, "question", "need", "text")) if ask else ""
        if not what and (posted := _posted_ask(report)):
            m = _ADDRESSEE.search(str(posted.get("text") or ""))
            what = f"the reply to {'@' + m.group(1).strip() if m else 'the ask'} on " + str(
                posted.get("target") or "the ticket"
            )
        since = _since((stamp or {}).get("since") or card.updated_at, now)
        return _out("waiting_person", _waiting_sentence(on, since, what), on, note)
    if ask := next((r for r in questions + needs if _on_other(asked(r))), None):
        on = _name(asked(ask))
        what = _clip(_text(ask, "question", "need", "text"))
        since = _since(ask.get("asked_at") or ask.get("at") or card.updated_at, now)
        return _out("waiting_person", _waiting_sentence(on, since, what), on, note)
    if att and blocking_flag and att.get("kind") != "machinery" and _on_other(att.get("for")):
        on = _name(att.get("for"))
        since = _since(att.get("raised_at") or att.get("at") or card.updated_at, now)
        return _out(
            "waiting_person",
            _waiting_sentence(on, since, _clip(str(att.get("reason") or ""))),
            on,
            note,
        )
    if (
        key == "estimate"
        and estimate_ok is CheckStatus.PASSED
        and agreed is not None
        and (agreed is not CheckStatus.PASSED)
    ):
        jira = ext.get("jira")
        on = _name(jira.get("reporter") if isinstance(jira, dict) else "") or "the ticket author"
        return _out(
            "waiting_person",
            _waiting_sentence(on, _since(card.updated_at, now), "their approval of the estimate"),
            on,
            note,
        )
    tracked_work = [c for c in children if not c.closed] if tracker else []
    if tracked_work:
        first = tracked_work[0]
        return _out(
            "waiting_card",
            f"{first.title or first.id} carries this work (in {first.lane or 'its lane'}).",
            first.id,
            note,
        )
    if tracker and category == ColumnCategory.STARTED.value:
        on = _name(card.assignees[0]) if card.assignees else "the ticket's assignee"
        return _out(
            "waiting_person",
            f"In {lane} in Jira; {on} has it. Nothing runs here.",
            on,
            note,
        )

    # 5 waiting on a card
    held = [b for b in blockers if not b.finished]
    runs_anyway = (key in dispatch or key == "queued") and bool(card.assignees)
    if held and not runs_anyway:
        first = held[0]
        if first.asks_jan:
            sentence = f"Held until {first.id} lands; it waits for your answer there."
        else:
            sentence = f"Held until {first.id} lands (in {first.lane or 'its lane'} now)."
        return _out("waiting_card", sentence, first.id, note)
    open_kids = [c for c in children if not c.closed]
    idle_started = category == ColumnCategory.STARTED.value and not tracker
    if open_kids and (key == "parked" or (idle_started and key not in ("staging", "blocked"))):
        return _out(
            "waiting_card",
            ("Parked: " if key == "parked" else "") + f"{open_kids[0].id} carries this work.",
            open_kids[0].id,
            note,
        )

    # 6 on test
    if key == "staging":
        reporter = ""
        if isinstance(ext.get("jira"), dict):
            reporter = _name(ext["jira"].get("reporter"))
        return _out(
            "on_test",
            "Merged; the reporter checks it on test.",
            reporter or "reporter",
            note,
        )

    # 7 sent back
    failed = [c.key for c in card.checks if c.status is CheckStatus.FAILED]
    verdict = _verdict_status(report)
    builder = _name(card.assignees[0]) if card.assignees else "the builder"
    back_to_review = "review" in builder
    if verdict and _SENT_BACK.search(verdict) and key != "review" and not back_to_review:
        count = _findings_open(report)
        found = f" ({count} finding{'s' if count != 1 else ''})" if count else ""
        return _out(
            "sent_back", f"Review sent it back{found}; {builder} takes it next.", builder, note
        )
    if failed and not back_to_review:
        return _out(
            "sent_back",
            f"{len(failed)} check{'s' if len(failed) != 1 else ''} failed: {', '.join(failed)}; "
            f"{builder} takes it next.",
            builder,
            note,
        )

    # 8 queued — unless verde knows the run cannot start
    in_dispatch = key in dispatch or key == "queued"
    why_text = str((why_here or {}).get("text") or "")
    why_who = str((why_here or {}).get("who") or "")
    dispatcher_down = why_who == "maintainer" and "has not polled" in why_text
    budget_flag = att is not None and str(att.get("reason") or "").startswith("stalled:budget")
    spent = budget_flag or (
        why_who == "jan"
        and any(w in why_text for w in ("attempts", "daily cap", "model budget is spent"))
    )
    if in_dispatch and card.assignees and not dispatcher_down and not spent:
        role = _name(card.assignees[0])
        after = f" Merges after {held[0].id}." if held else ""
        return _out("queued", f"Queued for {role}: starts when a slot is free.{after}", role, note)

    if budget_flag and card.assignees:
        role = _name(card.assignees[0])
        return _out(
            "stuck",
            f"Stuck: {role} hit its run limit on this card, so it will not start. "
            "Answer the re-arm question, or re-arm it on the host "
            f"(verde budget reset {role} {card.id}).",
            "jan",
            note,
        )

    # 9 plumbing
    if att and blocking_flag and att.get("kind") == "machinery":
        return _out(
            "plumbing",
            f"Stopped on verde's own plumbing: {_clip(str(att.get('reason') or ''))}. "
            "Nothing for you.",
            "verde",
            note,
        )

    # 10 stuck — always names the fix
    if dispatcher_down:
        return _out(
            "stuck",
            "Stuck: the dispatcher has not polled the board, so nothing starts. "
            "Restart verde-wake.",
            "verde",
            note,
        )
    if spent:
        return _out("stuck", f"Stuck: {_clip(why_text, 220)}", "jan", note)
    if in_dispatch and not card.assignees:
        return _out(
            "stuck",
            f"Stuck: in {lane} with no role assigned, so nothing picks it up. "
            "Assign a role and it starts.",
            "jan",
            note,
        )
    if att and blocking_flag:
        on = _name(att.get("for")) or "verde"
        since = _since(att.get("raised_at") or card.updated_at, now)
        return _out(
            "waiting_person",
            _waiting_sentence(on, since, _clip(str(att.get("reason") or ""))),
            on,
            note,
        )
    if key == "estimate" and estimate_ok is CheckStatus.PASSED:
        return _out(
            "stuck",
            "Stuck: the estimate is approved and nothing moved the card on. Move it to ready.",
            "verde",
            note,
        )
    if key == "blocked":
        acted = ext.get("verde.answer_actions")
        acted = acted if isinstance(acted, dict) else {}
        answered = [
            q
            for q in report.get("questions") or []
            if isinstance(q, dict)
            and (q.get("answer") or str(q.get("status") or "").lower() == "answered")
            and str(q.get("id") or "") not in acted
        ]
        if answered:
            qid = str(answered[-1].get("id") or "the question")
            answered_at = _parse(answered[-1].get("answered_at"))
            if answered_at is not None and timedelta(0) <= now - answered_at < ANSWER_GRACE:
                return _out(
                    "queued",
                    f"Your answer to {qid} is in; verde acts on it on its next pass.",
                    "verde",
                    note,
                )
            return _out(
                "stuck",
                f"Stuck: {qid} was answered and nothing acted on it. "
                "verde acts on the answer, or move it to ready.",
                "verde",
                note,
            )
        if questions:
            return _out(
                "stuck",
                f"Stuck: blocked on a question for {_name(asked(questions[0]))}. "
                "verde routes it to that agent.",
                "verde",
                note,
            )
        return _out(
            "stuck",
            "Stuck: blocked with no open question and no flag. "
            "Move it to ready, or ask what it waits for.",
            "verde",
            note,
        )
    if key == "parked":
        return _out(
            "stuck",
            "Stuck: parked and nothing carries the work. Move it to ready or close it.",
            "jan",
            note,
        )
    if idle_started:
        return _out(
            "stuck",
            f"Stuck: in {lane} and nothing is working it. Move it to ready to re-dispatch it.",
            "verde" if dispatch else "jan",
            note,
        )

    # 11 not started
    return _out("not_started", "Not started.", "nobody", note)
