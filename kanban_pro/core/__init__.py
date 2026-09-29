"""The core service layer over the port.

Interfaces (mcp/cli/api) call core, never an adapter directly. v0 seeds it with the
archive-first delete guard; the augmenting dispatch (adapter + overlay), idempotency
dedupe, workflow/WIP enforcement, and the event change-log all land here per the SPEC
roadmap (v1/v2).
"""

from __future__ import annotations

from kanban_pro.core.actor_policy import (
    ANONYMOUS_WRITES_EXT_KEY,
    ActorPolicyBackend,
    anonymous_writes_allowed,
    is_anonymous,
    unwrap,
)
from kanban_pro.core.addressing import GRANTABLE_OPERATIONS
from kanban_pro.core.augment import AugmentingBackend, fulfilments
from kanban_pro.core.blobs import BlobStore
from kanban_pro.core.board_scope import BoardScopeBackend, ScopedChangeLog, ScopeViolation
from kanban_pro.core.card_links import URL_EXT_KEY, CardLinks, card_url, ui_base
from kanban_pro.core.changelog import ChangeEvent, ChangeLog, WaitResult
from kanban_pro.core.dedupe import DedupeStore
from kanban_pro.core.ext_store import ExtStore
from kanban_pro.core.finish import OUTCOME_LANES_EXT_KEY, OUTCOMES, finish_card
from kanban_pro.core.flow import (
    DEFAULT_ROUTE,
    FREE_ROAM,
    ROUTE_EXT_KEY,
    SCHEME_EXT_KEY,
    TransitionInfo,
)
from kanban_pro.core.human_gates import HUMAN_GATES_EXT_KEY, HUMAN_GATES_RELAY_EXT_KEY
from kanban_pro.core.operation_policy import DENIED_OPERATIONS_EXT_KEY, OperationPolicyBackend
from kanban_pro.core.polling import poll_once
from kanban_pro.core.prefs import InvalidPrefKey, PrefsStore, PrefValueTooLarge
from kanban_pro.core.recording import (
    ATTENTION_DEFAULT_SEVERITY,
    ATTENTION_EXT_KEY,
    ATTENTION_HELD_EXT_KEY,
    ATTENTION_SEVERITIES,
    RecordingBackend,
    attention_blocks,
    auto_clear_columns,
)
from kanban_pro.core.routing import AmbiguousCardId, Route, RoutingBackend, warn_collisions
from kanban_pro.core.stack import CoreBackend
from kanban_pro.core.work import Claim, ClaimStore, WorkItem, WorkQueue
from kanban_pro.ports import Conflict, KanbanBackend, NotFound

__all__ = [
    "ANONYMOUS_WRITES_EXT_KEY",
    "CoreBackend",
    "ActorPolicyBackend",
    "AmbiguousCardId",
    "URL_EXT_KEY",
    "BoardScopeBackend",
    "CardLinks",
    "DENIED_OPERATIONS_EXT_KEY",
    "GRANTABLE_OPERATIONS",
    "OperationPolicyBackend",
    "Route",
    "RoutingBackend",
    "ScopeViolation",
    "ScopedChangeLog",
    "anonymous_writes_allowed",
    "is_anonymous",
    "poll_once",
    "unwrap",
    "ui_base",
    "warn_collisions",
    "ATTENTION_DEFAULT_SEVERITY",
    "ATTENTION_EXT_KEY",
    "ATTENTION_HELD_EXT_KEY",
    "ATTENTION_SEVERITIES",
    "HUMAN_GATES_EXT_KEY",
    "HUMAN_GATES_RELAY_EXT_KEY",
    "AugmentingBackend",
    "ChangeEvent",
    "BlobStore",
    "ChangeLog",
    "Claim",
    "ClaimStore",
    "DedupeStore",
    "ExtStore",
    "InvalidPrefKey",
    "PrefsStore",
    "PrefValueTooLarge",
    "OUTCOMES",
    "OUTCOME_LANES_EXT_KEY",
    "finish_card",
    "FREE_ROAM",
    "DEFAULT_ROUTE",
    "ROUTE_EXT_KEY",
    "SCHEME_EXT_KEY",
    "RecordingBackend",
    "attention_blocks",
    "auto_clear_columns",
    "TransitionInfo",
    "WaitResult",
    "WorkItem",
    "WorkQueue",
    "card_url",
    "fulfilments",
    "delete_card_guarded",
    "delete_board_guarded",
    "delete_column_guarded",
]

# Adapters purge unconditionally; the guards below are core's, so no interface can
# bypass them (SPEC decision 7 + Q14).


async def delete_card_guarded(backend: KanbanBackend, card_id: str) -> None:
    """Permanent purge, permitted only on an already-archived card (decision 7)."""
    card = await backend.get_card(card_id)
    if not card.archived:
        raise Conflict(f"card {card_id!r} is not archived — archive_card it first, then delete")
    await backend.delete_card(card_id)


async def delete_board_guarded(backend: KanbanBackend, board_id: str) -> None:
    """Empty-only board delete (Q14): refuse while LIVE cards remain.

    Archived leftovers cascade away with the board (their placements are dropped by
    the adapter).
    """
    live = await backend.list_cards(board_id)  # excludes archived by port contract
    if live:
        raise Conflict(
            f"board {board_id!r} still has {len(live)} live card(s) — move or archive them first"
        )
    await backend.delete_board(board_id)


async def delete_column_guarded(backend: KanbanBackend, column_id: str) -> None:
    """Empty-only column delete (Q14): refuse while LIVE cards sit in the column."""
    # the port has no column->board lookup, so find the owning board here.
    for board in await backend.list_boards():
        if not any(c.id == column_id for c in board.columns):
            continue
        live = [
            card
            for card in await backend.list_cards(board.id)
            if any(p.column_id == column_id for p in card.placements)
        ]
        if live:
            raise Conflict(
                f"column {column_id!r} still has {len(live)} live card(s)"
                " — move or archive them first"
            )
        await backend.delete_column(column_id)
        return
    raise NotFound(f"column {column_id!r} not found")
