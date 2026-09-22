"""Archiving cards nobody has touched — which cards, and never which others.

WHY THIS EXISTS. A board only ever grows. A finished card keeps its work report, its
findings, its session records and its check evidence, and none of that shrinks; on a real
21-card board the finished cards were 420 KB of 486 KB. That is a slow, invisible cost until
it is suddenly a hard one: an MCP response travels as ONE server-sent event and the SSE
client refuses an event over 1 MiB, so a board simply stops being listable once it crosses
that. Projection (`project_cards`) fixes the callers; this keeps the board itself from
growing without bound.

ARCHIVING IS SOFT AND RECOVERABLE (`unarchive_card`), and every archive lands in the change
log under the actor that did it. That is what makes an automatic sweep acceptable at all —
nothing here destroys anything, and a wrong archive is one call to undo.

WHAT IT MAY TOUCH, and this is the whole safety argument:

- `DONE` and `CANCELED` — terminal. The work is over.
- `TRIAGE` — nobody has looked at it in a fortnight, so nobody was going to.

WHAT IT MUST NEVER TOUCH: anything `UNSTARTED` or `STARTED`. A card in `ready`, `running`,
`review` or `blocked` is live work, and a card BLOCKED for three weeks is precisely the one
that must stay visible — archiving it would hide the problem rather than solve it, which is
the opposite of what a board is for.

`BACKLOG` IS DELIBERATELY NOT IN THE DEFAULT SET, and it is the trap here. It reads like
"untriaged", but the agent-lifecycle preset also maps `staging` to it — a card that has
MERGED and is waiting to be deployed. Sweeping the category wholesale would quietly archive
shipped work awaiting release. A caller that wants backlog lanes swept must name the
categories itself, having decided what its own board means by them.

AGE IS `updated_at`, not "time in the lane". It is the honest question — has anyone touched
this card — and it is the one the model can answer. A comment on a finished card two days
ago resets the clock, which is right: somebody was still using it. A card with NO
`updated_at` is never archived; unknown age is not the same as old.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from kanban_pro.domain import Card, CheckStatus, ColumnCategory

#: The categories a sweep may archive from unless a caller says otherwise. See the module
#: docstring for why `BACKLOG` is not here.
DEFAULT_CATEGORIES: frozenset[ColumnCategory] = frozenset(
    {ColumnCategory.DONE, ColumnCategory.CANCELED, ColumnCategory.TRIAGE}
)

#: Categories that may NEVER be swept, whatever a caller passes. A guard rather than a
#: default: "archive everything older than 14 days" is a plausible thing for somebody to
#: write, and it would hide live work — including the blocked card that most needs seeing.
PROTECTED_CATEGORIES: frozenset[ColumnCategory] = frozenset(
    {ColumnCategory.UNSTARTED, ColumnCategory.STARTED}
)


#: Status names a tracker uses for a finished ticket. Matched lowercase; anything else keeps
#: the card, which is the harmless direction — a spelling this set does not know delays an
#: archive rather than disposing of a live ticket's card.
_TICKET_CLOSED = frozenset(
    {
        "done",
        "closed",
        "hotovo",
        "ready for release",
        "resolved",
        "cancelled",
        "canceled",
        "won't do",
        "wont do",
        "won't fix",
        "wont fix",
        "released",
    }
)


def _has_unfinished_business(card: Card) -> str | None:
    """Why this card must not be archived, or None. THE GUARD THAT WAS MISSING.

    Age plus a lane is not enough, and 2026-08-27 proved it within an hour of shipping: the
    first sweep archived a card titled "Client-IP trust boundary — BLOCKED on two decisions",
    sitting in `triage`, untouched since July because it was waiting on a decision NOBODY HAD
    MADE. It carried six required checks, all pending, and an open `needs` naming the two
    questions. Another in the same sweep read "IMPLEMENTED, uncommitted".

    That is the whole failure mode, and it is not an edge case: the cards that look most
    abandoned are exactly the ones blocked on somebody. A card nobody has touched for a
    fortnight is EVIDENCE OF A STALLED DECISION at least as often as it is evidence of
    abandoned work, and archiving it does not tidy the board — it disposes of the question.

    So a card is spared whenever it is visibly still owed something, whatever its lane or age:
    an attention flag, an unanswered question, an open `needs`, or a required check that has
    not been resolved. All four mean a human or an agent is expected to come back to it.
    """
    ext = card.ext or {}
    if isinstance(ext.get("kanban_pro.attention"), dict):
        return "it has an attention flag raised"
    ticket = ext.get("jira")
    if isinstance(ticket, dict) and ticket.get("status"):
        status = str(ticket["status"]).strip().lower()
        if status not in _TICKET_CLOSED:
            return f"its ticket {ticket.get('key', '?')} is still {ticket['status']!r}"
    for check in card.checks:
        if check.required and check.status in (None, CheckStatus.PENDING):
            return f"required check {check.key!r} is still pending"
    report = ext.get("work_report")
    if isinstance(report, dict):
        for q in report.get("questions") or []:
            if isinstance(q, dict) and str(q.get("status") or "open") == "open":
                return f"question {q.get('id', '?')!r} is unanswered"
        for need in report.get("needs") or []:
            if isinstance(need, dict) and str(need.get("status") or "open") == "open":
                return f"need {need.get('id', '?')!r} is still open"
    return None


def stale_cards(
    cards: list[Card],
    categories_by_column: dict[str, ColumnCategory],
    *,
    days: int = 14,
    categories: frozenset[ColumnCategory] | None = None,
    now: datetime | None = None,
) -> list[Card]:
    """The cards a sweep should archive, oldest first.

    `categories_by_column` maps column id -> category, because a card carries its column id
    and only the board knows what that column MEANS. Matching on column NAME instead is the
    bug waiting to happen: boards disagree (`wont-do` against `won't do`, `todo` against
    `triage`) and every one of them agrees on the category.

    A column this mapping does not know is skipped. An unknown column is not evidence the
    card is finished, and guessing from its name is the thing the mapping exists to avoid.
    """
    if days < 1:
        raise ValueError(f"days must be at least 1, got {days}")
    wanted = (DEFAULT_CATEGORIES if categories is None else frozenset(categories)) - (
        PROTECTED_CATEGORIES
    )
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    out: list[Card] = []
    for card in cards:
        if card.archived or card.updated_at is None:
            continue
        seen = card.updated_at
        if seen.tzinfo is None:
            # A naive stamp is read as UTC rather than local: the alternative is a card whose
            # age changes with the reader's timezone, and erring toward "younger" only ever
            # delays an archive, which is the harmless direction.
            seen = seen.replace(tzinfo=UTC)
        if seen > cutoff:
            continue
        if not any(categories_by_column.get(str(p.column_id)) in wanted for p in card.placements):
            continue
        # LAST, and deliberately after the cheap tests: a card that is still owed something
        # is spared whatever its lane and however old it is. See `_has_unfinished_business`.
        if _has_unfinished_business(card):
            continue
        out.append(card)
    out.sort(key=lambda c: c.updated_at or datetime.min.replace(tzinfo=UTC))
    return out
