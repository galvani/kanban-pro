"""Call -> board resolution: shared by BoardScopeBackend and OperationPolicyBackend.

Both layers need the same answer to "which boards does this call touch, and does it need
to WRITE to them?" for different reasons: BoardScopeBackend confines a caller to boards it
may reach at all; OperationPolicyBackend enforces what a board itself forbids, regardless
of who is calling. Two copies of that resolution table would drift the moment a tool
arrives that one has learned about and the other has not, so it is exactly one function,
walked by both.

The table (`BOARD_PARAM` / `CARD_PARAM`) is a set of NAMES rather than anything derived
from the port protocol, because it has to cover the decorator stack above the port too —
checks, work reports, attention — not just the adapter's own methods.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from kanban_pro.core.actor_policy import _READS
from kanban_pro.core.stack import CoreBackend

#: Methods that take the board id as a parameter — name of that parameter.
#: `move_card` names it `to_board_id`; a move is checked against BOTH the card's current
#: boards and the destination, so a scoped agent cannot push a card out of its own lane.
BOARD_PARAM = {
    "get_board": "board_id",
    "update_board": "board_id",
    "delete_board": "board_id",
    "list_columns": "board_id",
    "create_column": "board_id",
    "set_flow": "board_id",
    "set_route": "board_id",
    "list_cards": "board_id",
    "list_relations_for_board": "board_id",
    "move_card": "to_board_id",
    "remove_placement": "board_id",
    "capabilities_for": "board_id",
}

#: Methods addressed by a card id — resolved to boards through the card's placements.
CARD_PARAM = {
    "get_card": "card_id",
    "update_card": "card_id",
    "archive_card": "card_id",
    "unarchive_card": "card_id",
    "delete_card": "card_id",
    "add_placement": "card_id",
    "list_comments": "card_id",
    "list_relations": "card_id",
    "claim_card": "card_id",
    "release_claim": "card_id",
    "heartbeat_claim": "card_id",
    "finish_card": "card_id",
    "declare_checks": "card_id",
    "retract_check": "card_id",
    "record_check_result": "card_id",
    "record_work_report": "card_id",
    "answer_work_report_question": "card_id",
    "add_wait": "card_id",
    "cancel_wait": "card_id",
    "mark_wait_met": "card_id",
    "resolve_wait": "card_id",
    "raise_attention": "card_id",
    "clear_attention": "card_id",
    "set_check_gate": "card_id",
    "transitions": "card_id",
    "list_transitions": "card_id",
    "fulfilments": "card_id",
    "copy_card": "card_id",
    "add_relation": "card_id",
}

#: Reads that name nothing and leak nothing — safe to pass through untouched.
UNADDRESSED_READS = frozenset({"capabilities"})


def is_write(name: str) -> bool:
    """Reads are named; everything else is a write.

    Reuses `ActorPolicyBackend`'s own list so the layers built on this table cannot drift
    into disagreeing about what a read is. A method added later counts as a write until
    someone says otherwise, which is the safe direction to be wrong in.
    """
    return name not in _READS


def bind(attr: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any] | None:
    """Bind a call so a parameter can be read whether it was passed by position or by
    keyword. Reading `kwargs['board_id']` alone would miss `list_cards('default')` — the
    positional form every caller actually uses."""
    try:
        bound = inspect.signature(attr).bind_partial(*args, **kwargs)
    except (TypeError, ValueError):
        return None
    bound.apply_defaults()
    return bound.arguments


@dataclass(frozen=True)
class Requirement:
    """One board-set a call must satisfy. `boards` is tested by INTERSECTION with what a
    connection may reach — a card on two boards is legitimately reachable from either."""

    boards: frozenset[str]
    need_write: bool


async def _card_boards(get_card: Callable[[str], Awaitable[Any]], card_id: str) -> frozenset[str]:
    card = await get_card(card_id)
    return frozenset(str(p.board_id) for p in (card.placements or []))


async def requirements(
    name: str,
    attr: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    get_card: Callable[[str], Awaitable[Any]],
) -> list[Requirement] | None:
    """Every board-set `name` touches, or None when the call cannot be resolved to a board
    at all — the caller must then REFUSE (BoardScopeBackend) or pass it through untouched
    (OperationPolicyBackend, which has nothing to check without a board).
    """
    bound = bind(attr, args, kwargs)
    if bound is None:
        return None

    if name in BOARD_PARAM:
        board = bound.get(BOARD_PARAM[name])
        if not isinstance(board, str):
            return None
        reqs = []
        # move_card also has to satisfy the card's own placements, or a scoped agent
        # could move a card it may not touch INTO its own board.
        if name == "move_card" and (card_id := bound.get("card_id")):
            reqs.append(Requirement(await _card_boards(get_card, str(card_id)), is_write(name)))
        reqs.append(Requirement(frozenset({board}), is_write(name)))
        return reqs

    if name in CARD_PARAM:
        card_id = bound.get(CARD_PARAM[name])
        # add_relation has no `card_id` parameter at all — it names a Relation, whose
        # `from_card` is the nearest thing to one. Without this, `bound.get("card_id")`
        # is always None for this method and the whole call was UNRESOLVABLE: every
        # scoped connection's add_relation was refused outright, and the from_card/
        # to_card loop two lines below — the actual point of listing this method here —
        # never ran.
        if card_id is None and name == "add_relation" and (r := bound.get("relation")) is not None:
            card_id = getattr(r, "from_card", None)
        if not isinstance(card_id, str):
            return None
        reqs = [Requirement(await _card_boards(get_card, card_id), is_write(name))]
        # add_placement carries the destination board in its Placement object.
        if name == "add_placement" and (p := bound.get("placement")) is not None:
            reqs.append(Requirement(frozenset({str(getattr(p, "board_id", ""))}), True))
        if name == "add_relation" and (r := bound.get("relation")) is not None:
            for end in ("from_card", "to_card"):
                if other := getattr(r, end, None):
                    reqs.append(
                        Requirement(await _card_boards(get_card, str(other)), is_write(name))
                    )
        return reqs

    if name == "create_card":
        card = bound.get("card")
        placements = getattr(card, "placements", None) or []
        if not placements:
            return None
        return [Requirement(frozenset(str(p.board_id) for p in placements), True)]

    if name == "add_comment":
        comment = bound.get("comment")
        if (card_id := getattr(comment, "card_id", None)) is None:
            return None
        return [Requirement(await _card_boards(get_card, str(card_id)), is_write(name))]

    return None


#: Every write this module can resolve to a board. Not all of them are grantable — see below.
_ADDRESSABLE_WRITES = frozenset(
    op
    for op in (set(BOARD_PARAM) | set(CARD_PARAM) | {"create_card", "add_comment"})
    if is_write(op)
)

#: Methods the assembled stack actually exposes. `CoreBackend` is the port widened by what the
#: core decorators guarantee, so membership here is the same question as "will the guard
#: intercept a call by this name" — the guards are `__getattr__` decorators, and they can only
#: see an attribute that exists.
_STACK_METHODS = frozenset(name for name in dir(CoreBackend) if not name.startswith("_"))

#: Operations a keyfile `allow` / `--allow` grant may name. Derived twice over, never
#: hand-written: an operation this layer cannot resolve to a board is refused anyway
#: (default-deny in BoardScopeBackend), and one that is not a method ON the stack is never
#: seen by the guard at all.
#:
#: The second test is the one that is easy to miss and expensive to get wrong. `finish_card`,
#: `record_check_result` and the rest of `_COMPOSITE_OPERATIONS` are module-level functions
#: TAKING a backend, not methods on it. The scope guard still holds for them — they reach the
#: board through `get_card` / `update_card` / `move_card`, each of which is intercepted — but
#: no `__getattr__` ever sees the name `finish_card`. So a keyfile granting it would load
#: cleanly, read as a grant, and enforce nothing. A grant that silently grants nothing is the
#: same class of failure as a scope that silently grants everything, and this module refuses
#: both rather than storing them.
GRANTABLE_OPERATIONS = _ADDRESSABLE_WRITES & _STACK_METHODS

#: Addressable writes that are NOT methods on the stack: composed of several gated calls.
#: Named so a refusal can say which operations to grant instead of the one that was asked for.
COMPOSITE_OPERATIONS = _ADDRESSABLE_WRITES - _STACK_METHODS


__all__ = [
    "BOARD_PARAM",
    "CARD_PARAM",
    "COMPOSITE_OPERATIONS",
    "GRANTABLE_OPERATIONS",
    "Requirement",
    "UNADDRESSED_READS",
    "bind",
    "is_write",
    "requirements",
]
