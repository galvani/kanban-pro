"""`CoreBackend` — the surface an INTERFACE talks to, as opposed to the port an adapter implements.

Two different things were being called `KanbanBackend`.

`kanban_pro.ports.KanbanBackend` is the **port**: the seam between core and adapters, and it
stops where an adapter's obligations stop. Claims, attention, work reports, checks, the work
queue, idempotency and `force` are not on it *on purpose* — a Jira or Trello adapter has no
business implementing them, and core is what fulfils them (SPEC decision 2).

But no interface talks to an adapter. The MCP tools and the HTTP routes talk to the
**assembled stack** that `config.build_backend()` returns, which is the port plus everything
those decorators add. Typing those call sites as the port was a lie in the other direction: it
made `transitions`, `clear_attention`, `force=` and `idempotency_key=` type errors at every
site that legitimately uses them — 12 of them — and a checker that reports 12 false positives
is a checker whose output people stop reading. That is the actual cost, and it is why this is
a type and not a `# type: ignore` per call site.

So: `CoreBackend` is the port, widened by what the core stack guarantees on top of it. It
declares only METHODS. The stores (`changelog`, `claims`, `dedupe`) stay off it deliberately —
their concrete types vary by how the stack was built (a scoped connection carries a
`ScopedChangeLog`), and the code that wants them already asks structurally via `unwrap`.
"""

from __future__ import annotations

from typing import Protocol

from kanban_pro.core.flow import TransitionInfo
from kanban_pro.core.work import Claim, WorkQueue
from kanban_pro.domain import Board, Card, Column, Comment, Relation
from kanban_pro.ports import Capability, KanbanBackend


class CoreBackend(KanbanBackend, Protocol):
    """The port + what the core stack adds. What `build_backend()` hands back.

    Every override below widens its port signature with keyword-only extras, so anything
    satisfying this also satisfies the port — an adapter is still free to know nothing about
    any of it.
    """

    # --- idempotency (SPEC decision 8): the proxy owns dedupe, no backend offers it ---
    async def create_board(self, board: Board, *, idempotency_key: str | None = None) -> Board: ...
    async def create_column(
        self, board_id: str, column: Column, *, idempotency_key: str | None = None
    ) -> Column: ...
    async def create_card(
        self, card: Card, *, idempotency_key: str | None = None, overwrite: bool = False
    ) -> Card: ...
    async def add_comment(
        self, comment: Comment, *, idempotency_key: str | None = None
    ) -> Comment: ...
    async def add_relation(
        self, relation: Relation, *, idempotency_key: str | None = None
    ) -> Relation: ...

    # --- the state machine: `force` overrides the board's flow, and is stamped on the event ---
    async def move_card(
        self,
        card_id: str,
        to_board_id: str,
        to_column_id: str,
        position: int,
        *,
        force: bool = False,
    ) -> Card: ...
    async def transitions(self, card_id: str, board_id: str | None = None) -> TransitionInfo: ...

    # --- routing: the honest per-board answer `capabilities` (the attribute) can't give ---
    async def capabilities_for(self, board_id: str) -> frozenset[Capability]: ...

    # --- attention: the routable "a human has to decide this" flag ---
    async def raise_attention(
        self,
        card_id: str,
        reason: str,
        for_actor: str | None = None,
        severity: str = "block",
        kind: str = "work",
    ) -> Card: ...
    async def clear_attention(self, card_id: str, resolution: str | None = None) -> Card: ...

    # --- work distribution: leases, and the queue that reads them ---
    async def claim_card(
        self, card_id: str, ttl_seconds: int = 3600, owner: str | None = None
    ) -> Claim: ...
    async def heartbeat_claim(
        self, card_id: str, ttl_seconds: int = 3600, owner: str | None = None
    ) -> Claim: ...
    async def release_claim(self, card_id: str, owner: str | None = None) -> None: ...
    async def list_work(
        self,
        assignee: str | None = None,
        include_unassigned: bool = True,
        board_id: str | None = None,
    ) -> WorkQueue: ...


__all__ = ["CoreBackend"]
