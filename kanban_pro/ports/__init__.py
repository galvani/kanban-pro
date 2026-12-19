"""The port: the contract every backend adapter implements.

This module defines *what a kanban backend must do*, backend-neutrally. It is the
single source of truth for the adapter contract — change it only when the canonical
model genuinely needs it, and update every adapter in the same change.

The Protocol enumerates the canonical operations over the domain models. Method bodies
are `...` — adapters implement them. Not yet covered (next expansion): label registry,
assignee, checklist, and attachment operations.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum, auto
from typing import Protocol, runtime_checkable

from kanban_pro.domain import (
    Board,
    BoardFlow,
    BoardPatch,
    Card,
    CardPatch,
    Column,
    ColumnPatch,
    Comment,
    Placement,
    Relation,
)


class Capability(Enum):
    """Operations a backend may or may not support.

    Adapters declare their supported set; the core checks before dispatch and returns
    a canonical `not_supported` instead of leaking an opaque backend error. Set grounded
    in docs/research/kanban-backends.md (15-product survey).
    """

    COMMENTS = auto()
    LABELS = auto()
    ASSIGNEES = auto()
    MULTI_ASSIGNEE = auto()  # Wekan/Asana/ClickUp yes; Kanboard single-owner
    CUSTOM_FIELDS = auto()  # pervasive & tenant-specific -> surfaced via entity `ext`
    REORDER_COLUMNS = auto()
    REORDER_CARDS = auto()
    RELATIONS = auto()  # typed card<->card links (see RelationKind)
    SUBTASKS = auto()  # child CARDS via PARENT/CHILD relations (sometimes a field)
    CHECKLISTS = auto()  # lightweight {text, done} items nested on a card (not cards)
    CHECKS = auto()  # declared+resolved verifications on a card; the only card state that gates
    ATTACHMENTS = auto()  # link attachments {url, title} on a card
    ATTACHMENTS_FILES = auto()  # stored-file attachments (bytes in kanban-pro's blob store)
    ARCHIVE = auto()  # soft archive/unarchive; polyfilled as a flag where absent
    WIP_LIMITS = auto()  # server-enforced only in Vikunja (+ kanban-pro native)
    WORKFLOW = auto()  # allowed column->column transitions; only Jira enforces it
    MULTI_BOARD_MEMBERSHIP = auto()  # a card in several boards/lists at once
    WEBHOOKS = auto()  # backend can push events (else kanban-pro polls on clients' behalf)


class Fulfilment(Enum):
    """How a Capability is satisfied for the active provider (SPEC decision 2).

    Reported per-capability by the `capabilities` resource so clients know the
    guarantees. NATIVE: the backend is authoritative. POLYFILLED: kanban-pro fulfils
    it — written through into a backend container (comment/field/description) where
    one exists so the backend stays authoritative, else held in the overlay store
    (only that fallback is a partial system of record).
    """

    NATIVE = auto()  # adapter delegates to the backend
    POLYFILLED = auto()  # kanban-pro fulfils it (write-through preferred, overlay fallback)
    UNAVAILABLE = auto()  # neither possible -> canonical not_supported


# RelationKind (the typed-relation vocabulary) is a DATA type — it lives in
# kanban_pro.domain. Capability.RELATIONS gates its use.


class KanbanError(Exception):
    """Base of the canonical error taxonomy adapters translate backend errors into.

    `code` is the stable machine-readable taxonomy id every interface layer reports
    (MCP tool errors, HTTP bodies, CLI exit messages).
    """

    code = "error"


class NotFound(KanbanError):
    code = "not_found"


class Conflict(KanbanError):
    code = "conflict"


class Unauthorized(KanbanError):
    code = "unauthorized"


class NotSupported(KanbanError):
    code = "not_supported"


def refuse_malformed_ext(ext: object, *, where: str) -> None:
    """Raise unless `ext` is a real mapping. Applies to EVERY write, internal ones included.

    `CardPatch.ext` is typed `dict[str, Any] | None`, so a patch arriving through an interface is
    already rejected by pydantic. This guard exists for the paths that never build a patch:
    `model_copy(update={"ext": ...})` does NOT re-validate, so any code that hands it a string
    stores a string, `_save_card` serialises it happily, and nothing complains until some OTHER
    process reads the card back.

    That is not hypothetical. On 2026-07-28 card bcf69f40 was persisted with its whole `ext`
    double-encoded — a JSON *string* holding the object. Nothing failed at write time. Seven
    minutes later the UI died: `list_cards` validates every card, so ONE bad row 500'd
    `/api/boards/default` and took the entire board down, with a Pydantic traceback naming a card
    the reader had never touched. The write was cheap to refuse and expensive to discover.

    `where` names the operation, because the useful question afterwards is which write did it.
    """
    if ext is None or isinstance(ext, Mapping):
        return
    raise Conflict(
        f"{where}: `ext` must be an object, got {type(ext).__name__}. A serialized ext (a JSON "
        "string holding the object) persists without complaint and then fails validation on READ "
        "— in another process, on an unrelated card, minutes later. Pass the mapping itself, not "
        "json.dumps of it."
    )


class BackendUnavailable(KanbanError):
    code = "backend_unavailable"


@runtime_checkable
class KanbanBackend(Protocol):
    """The port. Every adapter in `kanban_pro.adapters` implements this.

    All inputs/outputs are canonical domain models — no raw backend types cross this
    boundary. Partial updates take a *Patch model (exclude_unset semantics).
    """

    #: Operations this backend supports. Honest declaration — see Capability.
    capabilities: frozenset[Capability]

    # --- boards ---
    async def list_boards(self) -> list[Board]: ...
    async def get_board(self, board_id: str) -> Board: ...
    async def create_board(self, board: Board) -> Board: ...
    async def update_board(self, board_id: str, patch: BoardPatch) -> Board: ...
    async def delete_board(self, board_id: str) -> None: ...

    # --- columns ---
    async def list_columns(self, board_id: str) -> list[Column]: ...
    async def create_column(self, board_id: str, column: Column) -> Column: ...
    async def update_column(self, column_id: str, patch: ColumnPatch) -> Column: ...
    async def delete_column(self, column_id: str) -> None: ...

    # --- flow (Capability.WORKFLOW; per-board transition rules, keyed by column id) ---
    # Replaces the whole board flow. Backends that own their workflow natively (e.g. a
    # hermes/Jira scheme) leave this NotSupported — kanban-pro doesn't administer theirs.
    async def set_flow(self, board_id: str, flow: BoardFlow) -> Board: ...
    # Declares, replaces or (flow=None) drops ONE named route beside the board flow.
    async def set_route(self, board_id: str, name: str, flow: BoardFlow | None) -> Board: ...

    # --- cards ---
    # archived cards are hidden by default (decision 7); include_archived=True lists
    # them too (recovery/purge targets, migration).
    async def list_cards(self, board_id: str, include_archived: bool = False) -> list[Card]: ...
    # `board_id` disambiguates a card id that more than one backend could have minted (a
    # routed board's ids colliding with a native `seq:`/`prefix:` scheme) — authoritative
    # when passed, ignored by an adapter that has no ambiguity to resolve. Same shape as
    # `transitions(card_id, board_id=None)`.
    async def get_card(self, card_id: str, board_id: str | None = None) -> Card: ...
    # card.placements must have >=1 entry (where to create it). An id already in the store
    # is a Conflict unless overwrite=True (migration re-runs: an import IS a re-import) —
    # so a card can never be clobbered by accident, e.g. by a colliding short random id.
    # An EMPTY card.id means "store, assign one" (the seq: id scheme; see domain.ids).
    async def create_card(self, card: Card, *, overwrite: bool = False) -> Card: ...
    async def update_card(self, card_id: str, patch: CardPatch) -> Card: ...
    async def archive_card(self, card_id: str) -> Card: ...  # soft, recoverable (default)
    async def unarchive_card(self, card_id: str) -> Card: ...
    # permanent purge; the core guards this to archived cards only (SPEC decision 7).
    async def delete_card(self, card_id: str) -> None: ...
    # move is STRICT within-board (Q16): re-columns/re-positions the placement on
    # to_board_id, raises NotFound if the card has no placement there. Never creates
    # a placement — membership changes go through add/remove_placement.
    async def move_card(
        self, card_id: str, to_board_id: str, to_column_id: str, position: int
    ) -> Card: ...
    # placement-set ops (Q15): a card holds at most ONE placement per board.
    # add_placement raises Conflict if already on that board (move_card instead);
    # remove_placement raises Conflict when removing the LAST placement (a card must
    # live somewhere — archive_card instead) and NotFound if not on that board.
    async def add_placement(self, card_id: str, placement: Placement) -> Card: ...
    async def remove_placement(self, card_id: str, board_id: str) -> Card: ...

    # --- comments (Capability.COMMENTS) ---
    async def list_comments(self, card_id: str) -> list[Comment]: ...
    async def add_comment(self, comment: Comment) -> Comment: ...
    async def delete_comment(self, comment_id: str) -> None: ...

    # --- relations (Capability.RELATIONS) ---
    async def list_relations(self, card_id: str) -> list[Relation]: ...
    #: Every relation touching any card on `board_id`, in ONE call. The board UI needs kinship
    #: for the whole board at once, and asking per card is 385x slower on a 450-card board
    #: (measured) because each call opens its own connection. Backends that cannot do it in one
    #: query raise NotSupported and the caller falls back to the per-card loop.
    async def list_relations_for_board(self, board_id: str) -> list[Relation]: ...
    async def add_relation(self, relation: Relation) -> Relation: ...
    async def delete_relation(self, relation_id: str) -> None: ...


@runtime_checkable
class ContributesComments(Protocol):
    """A backend that has comments of its own but is NOT their system of record.

    Lives on the PORT, not in an adapter package, even though Jira is its only
    implementer today: `AugmentingBackend.list_comments` (core) probes for this, and core
    must not import a specific adapter to do it — the port is the one place both sides
    are already allowed to depend on.

    `contributed_comments` feeds a MERGE the augmenting layer performs: the contributed
    comments returned here and kanban-pro's own polyfilled comments are combined in TIME
    ORDER, interleaved by `created_at` — never one stream segregated under or after the
    other. A ticket reply has to sit where it happened relative to the agents' own notes,
    or a nine-day-old question and today's answer read in the wrong order.

    Trap for whoever implements that merge: a contributed comment's `created_at` may be
    offset-aware (parsed from an ISO timestamp with a timezone) while a locally authored
    Comment's may be naive. Comparing an aware and a naive `datetime` raises `TypeError`
    in Python — so a sort keyed directly on `created_at` works in every test that only
    exercises one stream, and crashes `list_comments` the first time a card actually has
    both kinds of comment, which is exactly when the feature is doing its job. Normalise
    every timestamp to UTC before comparing. A comment whose `created_at` is `None` must
    sort last, deterministically, rather than entering the comparison at all.
    """

    async def contributed_comments(self, card_id: str) -> list[Comment]: ...


@runtime_checkable
class AcceptsComments(Protocol):
    """A backend that takes a comment onto its own record when it says so, per card.

    Probed by `AugmentingBackend.add_comment` (core), beside `ContributesComments`: when
    `accepts_comments` answers True the comment goes to `accept_comment` and nothing is
    stored locally — it comes back through `contributed_comments` on the next read.
    """

    async def accepts_comments(self, card_id: str) -> bool: ...

    async def accept_comment(self, comment: Comment) -> Comment: ...


@runtime_checkable
class PollsChanges(Protocol):
    """A backend with no webhooks, polled on the core's behalf.

    The cursor and the change-feed append are the CORE's job, not the adapter's:
    `changed_since` returns the list for one window and holds no state of its own.
    """

    async def changed_since(self, board_id: str, minutes: int) -> list[Card]: ...


__all__ = [
    "AcceptsComments",
    "BackendUnavailable",
    "Capability",
    "Conflict",
    "ContributesComments",
    "Fulfilment",
    "KanbanBackend",
    "KanbanError",
    "NotFound",
    "NotSupported",
    "PollsChanges",
    "Unauthorized",
    "refuse_malformed_ext",
]
