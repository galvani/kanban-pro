"""The verification rules — pure predicates over a Card/Board. No I/O, no backend, no layers.

A leaf, deliberately: the ENFORCEMENT lives in `AugmentingBackend.move_card` (beside flow and WIP),
while the WRITE path (`core/checks.py`) needs `RecordingBackend`, which wraps augment. Importing
one from the other would close a cycle. These rules need only the domain models, so they sit below
both — and "does this card block?" gets exactly ONE definition. It previously had three, two of
which contradicted the gate (JOURNAL 2026-07-14).
"""

from __future__ import annotations

from typing import Any

from kanban_pro.domain import Board, Card, Check, CheckStatus

#: The only status that supports an advance.
SATISFIED = CheckStatus.PASSED

#: Board policy: which columns refuse a card whose required checks have not passed. Lives in
#: `board.ext` (as `auto_clear_attention_columns` does), NOT on the flow — the flow says which
#: moves EXIST, this says which of them must be earned.
CHECK_GATE_EXT_KEY = "kanban_pro.check_gated_columns"
#: Lanes whose cards wait on someone outside the board; entry needs a named ask.
WAITING_EXT_KEY = "kanban_pro.waiting_columns"
#: The stamp a waiting card carries: {from: column id, since: iso, on: actor}.
WAITING_STAMP_KEY = "kanban_pro.waiting"


def blocking_checks(card: Card) -> list[Check]:
    """Required checks that do not support an advance.

    A check blocks unless it is `passed` — `pending`, `skipped` ("chose not to"), `blocked`
    ("could not") and `failed` alike, because none of them is evidence the thing works.

    NOTE: an empty list does NOT mean verified — a card with no checks has nothing failing and
    nothing proven. Callers that mean "is this card proven?" must also require `card.checks`;
    the gate (`augment._refuse_unverified`) does, and says so with a different error.
    """
    return [c for c in card.checks if c.required and c.status is not SATISFIED]


def check_gated_columns(board: Board) -> list[str]:
    """Column ids that enforce the contract on entry. Empty ⇒ the gate is OFF (the default).

    Off by default so that adopting kanban-pro does not silently lock the lanes of a board whose
    cards declare no checks. Turn it on with `set_check_gate`.
    """
    raw = (board.ext or {}).get(CHECK_GATE_EXT_KEY)
    if not isinstance(raw, list):
        return []
    return [c for c in raw if isinstance(c, str)]


def waiting_columns(board: Board) -> list[str]:
    """Column ids whose cards wait on someone outside the board. Empty ⇒ none."""
    raw = (board.ext or {}).get(WAITING_EXT_KEY)
    return [str(c) for c in raw] if isinstance(raw, list) else []


def waiting_ask(card: Card) -> tuple[str, str | None] | None:
    """The open ask that names someone outside the board: `(who, url)`. `who` is a question's
    `for_actor` or a need's `needed_from`; `url` is the row's own `url` — the message that
    person was actually sent — or None when the row carries none."""
    report = (card.ext or {}).get("work_report") or {}
    for q in report.get("questions") or []:
        if not isinstance(q, dict) or q.get("answer"):
            continue
        if str(q.get("status") or "open") == "open" and q.get("for_actor"):
            return str(q["for_actor"]), _url_of(q)
    for n in report.get("needs") or []:
        if not isinstance(n, dict):
            continue
        if str(n.get("status") or "open") == "open" and n.get("needed_from"):
            return str(n["needed_from"]), _url_of(n)
    return None


def _url_of(row: dict[str, Any]) -> str | None:
    url = row.get("url")
    return str(url) if isinstance(url, str) and url.startswith(("http://", "https://")) else None


def waiting_on(card: Card) -> str | None:
    """Whom an open ask on the card names, or None."""
    ask = waiting_ask(card)
    return ask[0] if ask else None
