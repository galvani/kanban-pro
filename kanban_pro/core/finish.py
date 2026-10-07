"""`finish_card` — one call that ends a worker's turn, or changes nothing.

A worker finishing a card used to make eight-plus independent writes: one `record_work_report`
per section, one `record_check_result` per check, `update_card` for the assignee, `move_card` for
the lane, `release_claim`. None of them atomic, so **a partial handoff was a legal board state** —
and every combination of "some landed, some didn't" is a distinct way for a card to look finished
while being stuck.

That is not hypothetical. Card bcf69f40 (2026-07-28) burned five dispatches on it: `prepare` wrote
all five report sections and cleared attention but never changed the assignee, so the dispatcher
handed the card straight back to `prepare` — twice — before a loop-guard parked it. The consuming
dispatcher had grown ten backstops to detect subsets of those writes disagreeing, all of them
running *after* a paid model had already done the work.

So this call inverts the order: **validate everything, then apply everything.** A worker that
forgets a step gets a refusal it can act on while it is still running, instead of a card that
looks done to it and broken to everyone else.

Two properties do most of the work:

- **The lane is DERIVED from the outcome, never chosen.** `handoff`→ready, `done`→done,
  `blocked`/`question`→blocked. "Moved the lane but not the assignee" stops being expressible.
- **`handoff` requires a `next_role` that is not the current assignee.** A self-loop — the shape
  that cost bcf69f40 three dispatches — becomes unrepresentable rather than detected. The one
  legitimate same-role continuation, a card planned as several sequential runs of one role,
  says so with `continue`: assignee unchanged, back to the dispatch lane, and it must carry a
  `reason` (posted as a comment) and a report entry from this run — a run that came back with
  nothing written down is the silent loop under another name.

**On atomicity, honestly.** This is validate-then-apply, not a database transaction. The port has
no cross-operation transaction and inventing one here would mean bypassing the very protocols
(`record_work_report`, `record_check_result`) whose per-write audit events are the point. What is
guaranteed is that *no write happens until every precondition has passed*, so the only way to land
half-applied is an infrastructure failure mid-sequence — not a worker mistake, which is the entire
class this exists to kill. The order below is chosen so that a crash leaves the RECOVERABLE half
done first: report and checks (the expensive knowledge) before assignee and lane (cheap to redo).

Deliberately NOT a new change-log event kind. Every constituent write already emits its own
(`work_report.updated`, `check.resolved`, `card.updated`, `card.moved`, `attention.raised`,
`card.released`), so the audit trail is unchanged and consumers need no new vocabulary.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from kanban_pro.core.checks import (
    SATISFIED,
    record_check_result,
    require_declared,
    validate_result_status,
)
from kanban_pro.core.protected import bare_role, refuse_held_role
from kanban_pro.core.recording import RecordingBackend
from kanban_pro.core.work_report import (
    SINGLETON_SECTIONS,
    VALID_SECTIONS,
    WORK_REPORT_EXT_KEY,
    normalise_section,
    record_work_report,
)
from kanban_pro.domain import Card, CardPatch, Column, Comment
from kanban_pro.ports import Conflict, KanbanBackend, NotFound

from .actor_policy import unwrap

__all__ = ["OUTCOMES", "OUTCOME_LANES_EXT_KEY", "ROLE_LANES_EXT_KEY", "finish_card"]

#: What a worker may say happened. There is no "I moved it somewhere" — the lane is derived.
OUTCOMES = ("handoff", "continue", "done", "blocked", "question")

#: Board-level override of the outcome→lane map, for a board whose lanes are not named the
#: conventional way. Lives in `board.ext` beside the other policy keys (check gate, auto-clear).
OUTCOME_LANES_EXT_KEY = "kanban_pro.outcome_lanes"

#: Board-level `{role: column_name}`: the lane a `handoff` to that role lands in, for a board that
#: dispatches a role from somewhere other than the handoff lane. A role not listed lands where
#: the outcome map says (`ready` by default).
ROLE_LANES_EXT_KEY = "kanban_pro.role_lanes"

#: The conventional mapping. `question` shares `blocked` on purpose: to the board they are the same
#: state (work stopped, a human owes an answer); what differs is the reason text on the flag.
DEFAULT_OUTCOME_LANES: dict[str, str] = {
    "handoff": "ready",
    "continue": "ready",
    "done": "done",
    "blocked": "blocked",
    "question": "blocked",
}

#: Where the dispatcher stamps this card's report contract at dispatch time. `report_required`
#: lives in the dispatcher's agent manifest, which this process does not read — so the party that
#: specifies the contract writes it onto the card, where the gate can see it. Absent ⇒ no contract
#: is enforced, which keeps every non-dispatcher caller working exactly as before.
WORK_EXT_KEY = "work"
REPORT_REQUIRED_KEY = "report_required"


def _required_sections(card: Card) -> list[str]:
    """The card's report contract, refusing one that cannot be satisfied.

    A required section that `record_work_report` does not accept is an UNSATISFIABLE
    contract, and left unchecked it reads as the worker's failure: the gate says "missing:
    reproduction", the worker files it, the write is refused as an unknown section, and the
    card blocks forever on something nobody could have supplied. That happened twice —
    `estimate` (2026-08-17) and `reproduction` (2026-08-19, six airstop cards) — so the
    mismatch is named here, pointing at whoever stamped the contract rather than at whoever
    is trying to finish. `blocked`/`question` do not consult the contract, so a card with a
    bad one can still be flagged rather than becoming unfinishable.
    """
    work = card.ext.get(WORK_EXT_KEY)
    raw = work.get(REPORT_REQUIRED_KEY) if isinstance(work, Mapping) else None
    required = [s for s in raw if isinstance(s, str)] if isinstance(raw, list) else []
    if impossible := [s for s in required if s not in VALID_SECTIONS]:
        raise Conflict(
            f"this card's report contract demands {', '.join(sorted(impossible))}, which "
            f"record_work_report does not accept — nobody can satisfy it. Known sections: "
            f"{sorted(VALID_SECTIONS)}. Fix ext.{WORK_EXT_KEY}.{REPORT_REQUIRED_KEY} where it "
            "is stamped (the dispatcher's role config), or add the section to kanban-pro."
        )
    return required


def _outcome_lane(board_ext: Mapping[str, Any] | None, outcome: str) -> str:
    override = (board_ext or {}).get(OUTCOME_LANES_EXT_KEY)
    if isinstance(override, Mapping):
        lane = override.get(outcome)
        if isinstance(lane, str) and lane.strip():
            return lane.strip()
    return DEFAULT_OUTCOME_LANES[outcome]


def _handoff_lane(board_ext: Mapping[str, Any] | None, next_role: str) -> str:
    declared = (board_ext or {}).get(ROLE_LANES_EXT_KEY)
    if isinstance(declared, Mapping):
        for key in (next_role.strip(), bare_role(next_role)):
            lane = declared.get(key)
            if isinstance(lane, str) and lane.strip():
                return lane.strip()
    return _outcome_lane(board_ext, "handoff")


def _column_by_name(columns: Sequence[Column], name: str) -> Column:
    match = next((c for c in columns if c.name == name), None)
    if match is None:
        available = ", ".join(sorted(c.name for c in columns)) or "none"
        raise NotFound(
            f"this board has no column named {name!r}, so the outcome has nowhere to land. "
            f"Columns here: {available}. Either rename the lane or map it with "
            f"board.ext[{OUTCOME_LANES_EXT_KEY!r}]."
        )
    return match


def _sections_after(card: Card, report: Mapping[str, Any]) -> dict[str, Any]:
    """The report as it WILL be once `report` is applied — computed, not written.

    Needed because the contract is checked before anything is saved: "is `verdict` present?" must
    account for a `verdict` arriving in this very call, not just one already on the card.
    """
    current = card.ext.get(WORK_REPORT_EXT_KEY)
    merged: dict[str, Any] = dict(current) if isinstance(current, Mapping) else {}
    merged.update(report)
    return merged


def _validate_report(report: Mapping[str, Any]) -> None:
    for section, value in report.items():
        if section.startswith("_"):
            raise Conflict(f"work_report section {section!r} is reserved (underscore = metadata)")
        if section not in VALID_SECTIONS:
            raise Conflict(
                f"unknown work_report section {section!r}; expected one of {sorted(VALID_SECTIONS)}"
            )
        # `str` is allowed because WORK_REPORT_SCHEMA has always advertised the singletons as
        # "object|string" and the dashboard renders both — this validator was the only thing
        # that disagreed, and a refusal contradicting the published shape is unactionable.
        if section in SINGLETON_SECTIONS:
            if not isinstance(value, Mapping | str):
                raise Conflict(
                    f"work_report section {section!r} is a singleton — pass an object or a string"
                )
        elif not isinstance(value, list):
            raise Conflict(f"work_report section {section!r} is a list — pass a list of items")


async def finish_card(
    backend: KanbanBackend,
    card_id: str,
    outcome: str,
    *,
    board_id: str | None = None,
    report: Mapping[str, Any] | None = None,
    checks: Sequence[Mapping[str, Any]] = (),
    next_role: str | None = None,
    reason: str | None = None,
    kind: str | None = None,
    for_actor: str | None = None,
    idempotency_key: str | None = None,
) -> Card:
    """End a worker's turn on a card: report + check results + routing, validated as one unit."""
    if outcome not in OUTCOMES:
        raise Conflict(f"unknown outcome {outcome!r}; expected one of {sorted(OUTCOMES)}")
    # Keys first, before anything validates or applies them — see `normalise_section`. Done
    # here rather than only in `_merge_section` because `_validate_report` below would
    # otherwise refuse the report a few lines before the merge ever got to clean it.
    report = {normalise_section(k): v for k, v in dict(report or {}).items()}
    results = [dict(c) for c in checks]

    rec = unwrap(backend, RecordingBackend)
    if rec and idempotency_key:
        if hit := await rec.dedupe.get("card", idempotency_key):
            return Card.model_validate_json(hit)

    card = await backend.get_card(card_id)

    # ── resolve where this card lives, before deciding where it goes ──────────────
    if board_id is None:
        boards = {p.board_id for p in card.placements}
        if len(boards) != 1:
            raise Conflict(
                f"card {card_id!r} is on {len(boards)} boards — name the one you are finishing on "
                "with board_id."
            )
        board_id = next(iter(boards))
    placement = next((p for p in card.placements if p.board_id == board_id), None)
    if placement is None:
        raise NotFound(f"card {card_id!r} has no placement on board {board_id!r}")

    # ── every precondition, before any write ─────────────────────────────────────
    if outcome == "handoff":
        if not (next_role or "").strip():
            raise Conflict(
                "outcome 'handoff' needs next_role — a handoff to nobody is how a card ends up "
                "assigned to the role that just finished it, which the dispatcher then runs again."
            )
        if any(bare_role(a) == bare_role(next_role or "") for a in card.assignees):
            raise Conflict(
                f"outcome 'handoff' to {next_role!r} would hand the card back to its current "
                "assignee — the dispatcher would re-run the same role forever. A terminal role "
                "uses outcome 'done'; anything else names the role that takes it next. A card "
                "planned as several runs of YOUR role continues with outcome 'continue' and a "
                "reason saying what this run did and what the next one picks up."
            )
        # A held role is refused HERE, not at the assignee write further down — by then the
        # report has landed and the refusal would leave the half-applied state this exists to kill.
        refuse_held_role(card, next_role or "", rec.actor if rec else None)
    elif next_role:
        raise Conflict(
            f"next_role is meaningless for outcome {outcome!r} — the card is not moving on"
        )

    if outcome == "continue":
        if not (reason or "").strip():
            raise Conflict(
                "outcome 'continue' needs a reason — the next run of your role starts from this "
                "comment, and so does whoever wonders why one card keeps re-running one role."
            )
        if not report:
            raise Conflict(
                "outcome 'continue' needs a report entry passed in THIS call's `report` argument "
                "(e.g. report={\"findings\": [{\"id\": \"run-N\", \"text\": \"...\"}]}). Entries "
                "recorded earlier with record_work_report do not count here: a run that ends with "
                "nothing in its finish call is indistinguishable from the self-loop this refuses."
            )

    if kind is not None and outcome not in ("blocked", "question"):
        raise Conflict(
            f"kind is meaningless for outcome {outcome!r} — it labels the flag that 'blocked' and "
            "'question' raise"
        )

    if for_actor is not None and outcome not in ("blocked", "question"):
        raise Conflict(
            f"for_actor is meaningless for outcome {outcome!r} — it addresses the flag that "
            "'blocked' and 'question' raise"
        )

    if outcome in ("blocked", "question") and not (reason or "").strip():
        raise Conflict(
            f"outcome {outcome!r} needs a reason — it raises a blocking flag, and a flag whose "
            "text does not say what is needed leaves a human guessing what to decide."
        )

    _validate_report(report)

    # Check results: validate the WHOLE batch (status, evidence, and that the key was declared)
    # before recording any of it. Half-recorded results are the partial state we exist to abolish.
    for result in results:
        key = str(result.get("key", "")).strip()
        if not key:
            raise Conflict("each check result needs a `key`")
        validate_result_status(key, result.get("status", ""), str(result.get("evidence", "")))
        require_declared(card, card_id, key)

    if outcome in ("handoff", "continue", "done"):
        prospective = _sections_after(card, report)
        missing = [
            s
            for s in _required_sections(card)
            if not prospective.get(s) and prospective.get(s) != 0
        ]
        if missing:
            raise Conflict(
                "this card's report contract is not satisfied — missing or empty: "
                + ", ".join(missing)
                + ". The next reader cannot see what you found, so the handoff does not stand. "
                "Supply them in `report`, or say on the record why you cannot (outcome "
                "'blocked'/'question')."
            )
        # "checks" in the contract means this role owes a VERIFICATION, and a card nobody declared
        # checks for is not verified — it is unspecified, and after the fact the two are
        # indistinguishable. Mirrors the dispatcher's pre-dispatch gate.
        if "checks" in _required_sections(card) and not card.checks:
            raise Conflict(
                "this card has NO checks declared, so there is nothing to verify against — a pass "
                "here would mean 'nobody ever said what proving this means'. Ask whoever "
                "specified the work to declare_checks, or record a `required: false` check to say "
                "on the record that this card needs no verification."
            )

    if outcome == "done":
        resolved = {r["key"].strip(): str(r.get("status", "")) for r in results if r.get("key")}
        unsatisfied = [
            c.key
            for c in card.checks
            if c.required
            and (resolved.get(c.key, c.status.value if c.status else "") != SATISFIED.value)
        ]
        if unsatisfied:
            raise Conflict(
                f"outcome 'done' on a card with {len(unsatisfied)} required check(s) not passed: "
                + ", ".join(unsatisfied)
                + ". Only `passed` finishes a card — `skipped` ('chose not to') and `blocked` "
                "('could not') are not passes. Run them, or hand the card on instead of closing it."
            )

    # ── apply: knowledge first (expensive to redo), routing last (cheap to redo) ──
    updated = card
    for section, value in report.items():
        items = [value] if section in SINGLETON_SECTIONS else list(value)
        for item in items:
            updated = await record_work_report(backend, card_id, section, item)

    for result in results:
        updated = await record_check_result(
            backend,
            card_id,
            str(result["key"]).strip(),
            str(result.get("status", "")),
            str(result.get("evidence", "")),
        )

    if outcome == "handoff" and next_role:
        updated = await backend.update_card(card_id, CardPatch(assignees=[next_role.strip()]))

    columns = await backend.list_columns(board_id)
    board = await backend.get_board(board_id)
    lane = (
        _handoff_lane(board.ext, next_role or "")
        if outcome == "handoff"
        else _outcome_lane(board.ext, outcome)
    )
    target = _column_by_name(columns, lane)
    if placement.column_id != target.id:
        # `blocked`/`question` are the escape hatch — a worker that cannot finish must always be
        # able to park and ask, so the parking move is forced (and, per invariant 6, recorded as
        # forced forever). A handoff or a completion is ordinary work and must obey the board's
        # state machine like anything else.
        # `force` is not on the port — only the core stack can override the state machine, so the
        # forced call goes through `rec` (a RecordingBackend) rather than the port-typed `backend`.
        if outcome in ("blocked", "question") and rec is not None:
            updated = await rec.move_card(
                card_id, board_id, target.id, 0, force=True, forced_by="finish_card"
            )
        else:
            updated = await backend.move_card(card_id, board_id, target.id, 0)

    if outcome == "continue" and rec:
        await rec.add_comment(
            Comment(card_id=card_id, author=rec.actor, body=(reason or "").strip())
        )

    if outcome in ("blocked", "question") and rec:
        # Raised AFTER the move: the board refuses a blocking flag on a card resting in an
        # auto-clear lane, so flagging first would either fail or strand the card behind a flag
        # nothing clears.
        updated = await rec.raise_attention(
            card_id,
            (reason or "").strip(),
            for_actor=for_actor,
            severity="block",
            kind=kind or "work",
        )

    if rec and rec.claims is not None:
        await rec.release_claim(card_id)
        updated = await backend.get_card(card_id)

    if rec and idempotency_key:
        await rec.dedupe.put("card", idempotency_key, updated.model_dump_json())
    return updated
