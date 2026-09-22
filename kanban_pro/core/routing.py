"""RoutingBackend — per-board adapter routing under one shared change-log.

Replaces `BackendStack.inner` (`config.open_stack`): where that used to be a single
`AugmentingBackend(adapter)`, it is now `RoutingBackend(default, routes)` — a `default`
backend plus zero or more `Route`s, each an `AugmentingBackend` over its own remote
adapter (Jira today). Everything above this layer (Recording, ActorPolicy,
OperationPolicy, BoardScope) is unaware routing exists: it still sees one `KanbanBackend`
with one change-log, so a Jira board's moves and comments show up in the same feed as a
native board's, in one cursor.

RESOLUTION, using `core.addressing`'s own `BOARD_PARAM`/`CARD_PARAM` tables — the single
place a method name maps to the parameter that names its board or its card. This module
does not keep a second table: a board-addressed call (`get_board`, `move_card`'s
`to_board_id`, ...) goes to whichever backend serves that board id; a card-addressed call
(`get_card`, `update_card`, ...) goes to whichever backend's id-shape claims that card id.
Unresolvable calls (`create_board`, anything this table does not name) go to `default` —
this layer never refuses; `BoardScopeBackend`, above, already refuses what IT cannot
resolve, and refusing here too would break every unconfined caller's `create_board`.

AMBIGUITY is resolved by SHAPE, not existence: a card id is never looked up to settle
which backend owns it (that would defeat the point — the id has to be self-describing for
this to be O(1)). `Route.owns_card_id` is the route's own shape predicate (a Jira route
recognises `PROJECT-123`); the native side is checked the same way, against every board's
own `id_scheme` (`seq:`/`prefix:` mint ids shaped `PREFIX-something`, same shape a Jira
key has). More than one side claiming the same id — including the default, when a native
board's scheme could have minted it — is `AmbiguousCardId`, never arbitrated silently
(Jan: `seq:DRILL` mints `DRILL-7`, a Jira project DRILL has `DRILL-7`, and guessing which
one a caller meant is exactly the bug this module exists to not have).

`AmbiguousCardId` carries every candidate board UNRESOLVED — this layer sits below every
identity/scope layer and has no idea who is asking, so it cannot decide which boards are
safe to NAME to the caller. `BoardScopeBackend` narrows that before it reaches a scoped
connection (see `readable_scope` below); an unconfined connection sees the raw set. A
caller that already knows which board it means passes `board_id` — `get_card` and
`transitions` accept it explicitly, and it is authoritative: this layer resolves through
`Route.boards` instead of guessing from shape, and no ambiguity is even computed.
"""

from __future__ import annotations

import contextvars
import functools
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from time import monotonic
from typing import Any

from kanban_pro.core import addressing
from kanban_pro.core.augment import fulfilments as _fulfilments
from kanban_pro.domain import Board
from kanban_pro.domain.ids import parse_scheme
from kanban_pro.ports import Capability, Conflict, Fulfilment, KanbanBackend, NotFound, NotSupported

logger = logging.getLogger(__name__)

#: How long a computed native id_scheme prefix map is trusted before re-reading
#: `default.list_boards()`. Boards rarely change `id_scheme` (SPEC: "applies to cards
#: created from now on"), so this mirrors the Jira adapter's own status-cache TTL rather
#: than paying a store round trip on every card-addressed call.
_PREFIX_TTL_SECONDS = 300


@dataclass(frozen=True)
class Route:
    """One remote adapter, wired into the shared stack.

    `backend` is a full `AugmentingBackend` over the remote adapter — routing dispatches
    to it exactly as it would to `default`, so polyfill/capability behaviour (comments,
    WIP, flow) is identical whichever side served the call. `boards` is every board id
    this route answers for (a Jira route's is its whitelisted project keys). `owns_card_id`
    is a pure SHAPE predicate — no I/O, no existence check (see module docstring).
    """

    backend: Any
    boards: frozenset[str]
    owns_card_id: Callable[[str], bool]
    #: how often `core.polling` asks this route what changed; 0 = never polled
    poll_minutes: int = 5
    #: the adapter kind and what it may write there — stamped on every board the route
    #: lists as `ext["_route"]`, so a picker can tell a remote read-only board from a native one
    adapter: str = "remote"
    writes: frozenset[str] = frozenset()
    #: whose board it is — `customer` (ours to work), `client` (the end client's own tracker,
    #: never to be touched casually) or anything the route names; the picker groups by it
    kind: str = "external"
    site: str = ""


def _relations_store(backend: Any) -> Any:
    """Where `backend` keeps relations: its adapter when native, its overlay when polyfilled,
    itself when it is a bare store. None when it keeps none."""
    route = getattr(backend, "_route", None)
    if route is None:
        return backend
    try:
        return route(Capability.RELATIONS)
    except NotSupported:
        return None


def _share_relations(a: Any, b: Any) -> bool:
    """Two backends whose relations land in ONE store may be joined by a relation: a routed
    Jira board keeps its comments and relations in the default store as its overlay, so a
    native card duplicating an issue is one row there, readable from either side."""
    store_a, store_b = _relations_store(a), _relations_store(b)
    return store_a is not None and store_a is store_b


class AmbiguousCardId(Conflict):
    """A card id could have been minted by more than one backend this router knows about.

    Raised with every candidate `RoutingBackend` itself could name — this layer sits below
    every identity/scope layer, so narrowing to what THIS caller may see is not its call to
    make (see `readable_scope`). Resolve by passing `board_id` to the call, when it accepts
    one (`get_card`, `transitions`).
    """

    def __init__(self, card_id: str, candidates: frozenset[str]) -> None:
        self.card_id = card_id
        self.candidates = candidates
        super().__init__(
            f"card id {card_id!r} could belong to more than one board: {sorted(candidates)} — "
            "pass board_id to say which one you mean"
        )


#: The readable-board set for the call currently in flight, set by `BoardScopeBackend`
#: around one guarded call (see `board_scope.py`). `None` (the default, and the whole of
#: an unconfined connection's life) means "no scope to narrow against" — an ambiguity is
#: raised with its full candidate set, exactly as it always was before routing existed.
#: A contextvar, not a constructor argument, because `RoutingBackend` is built ONCE per
#: process (SPEC: "what must NOT become per-request") while the readable set is bound
#: per-principal, several layers above — this is the one crack through which a fact about
#: WHO is asking has to reach a layer that otherwise never sees an actor or a scope.
_READABLE: contextvars.ContextVar[frozenset[str] | None] = contextvars.ContextVar(
    "kanban_pro_routing_readable_boards", default=None
)


def readable_scope(boards: frozenset[str] | None) -> contextvars.Token[frozenset[str] | None]:
    """Bind the readable-board set for the duration of one call. Reset with the returned
    token (`reset_readable_scope`) when that call returns, success or error."""
    return _READABLE.set(boards)


def reset_readable_scope(token: contextvars.Token[frozenset[str] | None]) -> None:
    _READABLE.reset(token)


def _shape_prefix(card_id: str) -> str | None:
    """The `PREFIX` half of a `PREFIX-rest` shaped id, or None for anything else (a uuid,
    a bare `short:` id — neither has a prefix to collide on)."""
    prefix, sep, rest = card_id.partition("-")
    return prefix if sep and rest else None


class RoutingBackend:
    """KanbanBackend decorator: dispatch each call to the backend that serves its board.

    Sits at the BOTTOM of the core stack (`self` is what `RecordingBackend` wraps as its
    `inner`) — one shared instance, one change-log spanning every board, exactly the
    invariant `config.BackendStack` already holds for everything else stateful.
    """

    def __init__(self, default: KanbanBackend, routes: Sequence[Route] = ()) -> None:
        self._default = default
        self._routes = list(routes)
        self.capabilities: frozenset[Capability] = default.capabilities
        self._prefix_cache: dict[str, str] | None = None
        self._prefix_cache_at: float = 0.0

    # --- board/route lookups (no I/O — pure structure) -------------------------------

    def _board_backend(self, board_id: str) -> Any:
        for route in self._routes:
            if board_id in route.boards:
                return route.backend
        return self._default

    async def transitions(self, card_id: str, board_id: str | None = None) -> Any:
        """The legal moves of ONE card, answered by the backend that serves it: the board
        when named, else the card's own by shape."""
        backend = self._board_backend(board_id) if board_id else await self._card_backend(card_id)
        return await backend.transitions(card_id, board_id)

    async def capabilities_for(self, board_id: str) -> frozenset[Capability]:
        """The HONEST per-board answer. `self.capabilities` alone is the default's —
        an unresolved call goes there, so it is the right thing to advertise as THE
        capability set, but it is not what a routed board actually offers."""
        capabilities: frozenset[Capability] = self._board_backend(board_id).capabilities
        return capabilities

    def fulfilments(self) -> dict[Capability, Fulfilment]:
        return _fulfilments(self._default)

    async def list_boards(self) -> list[Board]:
        """The default's boards, then every route's — one list, default first, which is
        what lets an unconfined connection see a native and a routed board side by side."""
        out = list(await self._default.list_boards())
        for route in self._routes:
            for board in await route.backend.list_boards():
                board.ext["_route"] = {
                    "adapter": route.adapter,
                    "writes": sorted(route.writes),
                    "readonly": not route.writes,
                    "kind": route.kind,
                    "site": route.site,
                }
                out.append(board)
        return out

    # --- native id_scheme prefixes, TTL-cached (see module docstring) ----------------

    async def _native_prefixes(self) -> dict[str, str]:
        now = monotonic()
        if self._prefix_cache is not None and now - self._prefix_cache_at < _PREFIX_TTL_SECONDS:
            return self._prefix_cache
        prefixes: dict[str, str] = {}
        for board in await self._default.list_boards():
            scheme = parse_scheme(board.id_scheme)
            if scheme.kind in ("seq", "prefix"):
                prefixes[board.id] = scheme.prefix
        self._prefix_cache = prefixes
        self._prefix_cache_at = now
        return prefixes

    # --- card id -> backend, by shape, narrowed against the caller's readable scope --

    async def _card_backend(self, card_id: str) -> Any:
        """The ONE backend `card_id` belongs to, resolved by SHAPE alone.

        Never by existence: an id that does not exist yet still has to route somewhere
        sensible (a `NotFound` from the right backend is the honest answer), and existence
        checks would cost every card-addressed call a lookup on every candidate.
        """
        route_matches = [r for r in self._routes if r.owns_card_id(card_id)]
        prefix = _shape_prefix(card_id)
        native_boards: frozenset[str] = frozenset()
        if prefix is not None:
            prefixes = await self._native_prefixes()
            native_boards = frozenset(b for b, p in prefixes.items() if p == prefix)
        if len(route_matches) + (1 if native_boards else 0) <= 1:
            return route_matches[0].backend if route_matches else self._default

        candidates: set[str] = set(native_boards)
        for route in route_matches:
            candidates |= {prefix} if prefix in route.boards else set(route.boards)

        readable = _READABLE.get()
        if readable is None:  # unconfined — see every candidate, as always
            raise AmbiguousCardId(card_id, frozenset(candidates))
        narrowed = candidates & readable
        if not narrowed:
            # As far as THIS connection is concerned the card does not exist — never "there
            # is something here you may not see" (Jan: the same rule OperationPolicyBackend
            # already follows by living inside BoardScopeBackend).
            raise NotFound(f"card {card_id!r} not found")
        if len(narrowed) > 1:
            raise AmbiguousCardId(card_id, frozenset(narrowed))
        return self._board_backend(next(iter(narrowed)))

    # --- generic dispatch, via addressing's own tables --------------------------------

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._default, name)
        if name.startswith("_") or not callable(attr):
            return attr
        return self._routed(name, attr)

    def _routed(self, name: str, attr: Any) -> Any:
        @functools.wraps(attr)
        async def call(*args: Any, **kwargs: Any) -> Any:
            backend = await self._resolve(name, attr, args, kwargs)
            return await getattr(backend, name)(*args, **kwargs)

        return call

    async def _resolve(
        self, name: str, attr: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        bound = addressing.bind(attr, args, kwargs)
        if bound is None:
            return self._default

        if name in addressing.BOARD_PARAM:
            board = bound.get(addressing.BOARD_PARAM[name])
            if not isinstance(board, str):
                return self._default
            dest = self._board_backend(board)
            if name == "move_card" and isinstance(card_id := bound.get("card_id"), str):
                origin = await self._card_backend(card_id)
                if origin is not dest:
                    raise Conflict(
                        f"move_card: card {card_id!r} is served by a different backend than "
                        f"to_board_id {board!r} — routing cannot join a move across backends"
                    )
            return dest

        if name in addressing.CARD_PARAM:
            card_id = bound.get(addressing.CARD_PARAM[name])
            # add_relation has no `card_id` parameter — see the same fix in
            # addressing.requirements() for why this fallback exists at all.
            if card_id is None and name == "add_relation" and (r := bound.get("relation")):
                card_id = getattr(r, "from_card", None)
            if not isinstance(card_id, str):
                return self._default
            # authoritative when passed (get_card, transitions) — resolves through
            # Route.boards directly, no shape guessing and no ambiguity to raise.
            board_id = bound.get("board_id")
            if isinstance(board_id, str):
                return self._board_backend(board_id)
            backend = await self._card_backend(card_id)
            if name == "add_relation" and (relation := bound.get("relation")) is not None:
                for end in ("from_card", "to_card"):
                    other = getattr(relation, end, None)
                    if other and str(other) != card_id:
                        other_backend = await self._card_backend(str(other))
                        if other_backend is not backend and not _share_relations(
                            backend, other_backend
                        ):
                            raise Conflict(
                                f"add_relation: {end} {other!r} is served by a different "
                                f"backend than {card_id!r} — routing cannot join a relation "
                                "across backends"
                            )
            if name == "add_placement" and (placement := bound.get("placement")) is not None:
                dest = self._board_backend(str(getattr(placement, "board_id", "")))
                if dest is not backend:
                    raise Conflict(
                        f"add_placement: card {card_id!r} is served by a different backend "
                        f"than placement.board_id {placement.board_id!r} — routing cannot "
                        "join a placement across backends"
                    )
            return backend

        if name == "create_card":
            card = bound.get("card")
            boards = {str(p.board_id) for p in getattr(card, "placements", None) or []}
            backends = {self._board_backend(b) for b in boards} or {self._default}
            if len(backends) > 1:
                raise Conflict(
                    f"create_card: placements span more than one backend ({sorted(boards)}) — "
                    "routing cannot create one card across backends"
                )
            return next(iter(backends))

        if name == "add_comment":
            comment = bound.get("comment")
            card_id = getattr(comment, "card_id", None)
            if card_id is None:
                return self._default
            return await self._card_backend(str(card_id))

        return self._default


async def warn_collisions(default: KanbanBackend, routes: Sequence[Route]) -> None:
    """Operator-facing WARNING (never a refusal — `_card_backend` already makes a wrong
    answer impossible) for a native board whose `seq:`/`prefix:` scheme could mint the
    same shape of id a routed board already uses for its own."""
    routed_ids = {b for route in routes for b in route.boards}
    if not routed_ids:
        return
    for board in await default.list_boards():
        scheme = parse_scheme(board.id_scheme)
        if scheme.kind in ("seq", "prefix") and scheme.prefix in routed_ids:
            logger.warning(
                "board %r (id_scheme=%s) mints ids prefixed %r, the same prefix routed board "
                "%r mints its own ids with — address the native card as board_id=%r, the "
                "routed one as board_id=%r, or a bare card id naming one of them will refuse "
                "as ambiguous",
                board.id,
                board.id_scheme,
                scheme.prefix,
                scheme.prefix,
                board.id,
                scheme.prefix,
            )


__all__ = [
    "AmbiguousCardId",
    "Route",
    "RoutingBackend",
    "readable_scope",
    "reset_readable_scope",
    "warn_collisions",
]
