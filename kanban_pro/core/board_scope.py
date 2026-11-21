"""BoardScopeBackend — confine a connection to a named set of boards.

WHY THIS IS NOT A BOARD SETTING. The obvious design is an allowlist on the board
(`ext["writers"]`), and it is the wrong one: the board is data the governed party can
reach, so a scope stored there is a scope the scoped agent can widen. This binds the
scope where `--actor` is already bound — host-side, on the server process the client
connects to — so from the client's side it is not a claim it makes about itself but a
fact about which port it dialled. One server per agent already exists for exactly that
reason (see the kanban-pro-mcp-verde unit); this rides the same rail.

READS ARE SCOPED TOO, unlike ActorPolicyBackend. That decorator guards writes because an
unattributable READ harms nobody. Here the point is confinement: an agent given its own
board should not be enumerating someone else's, so `list_boards` and `list_work` are
FILTERED and every board- or card-addressed call is checked.

DEFAULT-DENY, and it is the whole design. A method this module cannot resolve to a board
is REFUSED while a scope is set, never passed through. That is deliberately the annoying
choice: the alternative fails open, so a method added later — or one addressed by an id
this layer cannot map, like `delete_comment(comment_id)` — would silently escape the
scope. A refusal is loud and fixable in a minute; a silent escape is neither.

Outermost layer in the core stack, outside ActorPolicyBackend:

    BoardScopeBackend(ActorPolicyBackend(RecordingBackend(...), actor), boards)

Unscoped (`boards=None`) it is a transparent pass-through, which is what every existing
client gets — Jan's own connection included, so his UI, his moves and his copies between
boards are untouched.

THE SAME RULE APPLIES TO ROUTING. `core.routing.RoutingBackend` sits BELOW this layer and
raises `AmbiguousCardId` naming every board that could own a colliding id — it has no way
to know who is asking, so it cannot decide which of those names are safe to say out loud.
Binding `readable_scope(self._read)` around every guarded call (`_guarded`, below) is what
narrows that before it reaches a scoped caller: exactly one readable candidate resolves
silently, none is `NotFound` (the card does not exist AS FAR AS THIS CONNECTION CAN TELL —
never "there is something here you may not see"), and two or more readable candidates is
the same ambiguity refusal, naming only the boards this connection could have read anyway.
An unconfined connection never sets the scope at all (see `__getattr__`'s early return),
so it keeps seeing the raw, unnarrowed candidate set — today's behaviour, unchanged.
"""

from __future__ import annotations

import functools
from typing import Any

from kanban_pro.core import addressing
from kanban_pro.core.changelog import ChangeEvent, ChangeLog, WaitResult
from kanban_pro.core.projects import Registry, expand_boards, expand_grants
from kanban_pro.core.routing import readable_scope, reset_readable_scope
from kanban_pro.ports import Conflict


class ScopeViolation(Conflict):
    """Raised when a scoped connection reaches for a board outside its scope."""


class BoardScopeBackend:
    """KanbanBackend decorator: confine a connection to boards it may WRITE and boards it
    may only READ.

    Two levels, because one is not enough for the case this was built for: an agent with its
    own board that must still SEE the shared one to do its job — read a ticket, follow a
    hand-off, find the card it is being asked about — without being able to change it. A
    single set forces a choice between blind and dangerous.

    `write_boards=None` means unconfined (every existing client, including Jan's own).
    `read_boards` defaults to the writable set and is always a SUPERSET of it: a board you
    may write is a board you may read.

    `allow` narrows the OTHER direction: `(board_id, operation)` pairs this connection may
    perform on a board it can otherwise only READ — see `kanban_pro.auth` for how a keyfile
    or `--allow` populates it. It never widens a read; only `_require`'s write path consults
    it. `label` names the key in a refusal, when known, so "may only X on Y" points at the
    key to fix rather than at "this connection".
    """

    def __init__(
        self,
        inner: Any,
        write_boards: frozenset[str] | None,
        read_boards: frozenset[str] | None = None,
        allow: frozenset[tuple[str, str]] = frozenset(),
        label: str | None = None,
        registry: Registry = tuple,
    ) -> None:
        self._inner = inner
        self._write_named = write_boards
        # Writable implies readable — stating it here means no caller has to remember it,
        # and a --board-ro that repeats a --board is harmless rather than contradictory.
        self._read_named = (
            None if write_boards is None else frozenset(write_boards | (read_boards or frozenset()))
        )
        self._allow_named = allow
        self._registry = registry
        self._label = label
        self.capabilities = inner.capabilities
        self.actor = getattr(inner, "actor", None)
        self.changelog = getattr(inner, "changelog", None)
        self.claims = getattr(inner, "claims", None)
        self.dedupe = getattr(inner, "dedupe", None)

    @property
    def _write(self) -> frozenset[str] | None:
        return expand_boards(self._write_named, self._registry)

    @property
    def _read(self) -> frozenset[str] | None:
        return expand_boards(self._read_named, self._registry)

    @property
    def _allow(self) -> frozenset[tuple[str, str]]:
        return expand_grants(self._allow_named, self._registry)

    @property
    def write_boards(self) -> frozenset[str] | None:
        return self._write

    @property
    def read_boards(self) -> frozenset[str] | None:
        return self._read

    # ── plumbing ────────────────────────────────────────────────────────────────
    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if self._write is None or name.startswith("_") or not callable(attr):
            return attr
        if name in addressing.UNADDRESSED_READS:
            return attr
        return self._guarded(name, attr)

    def _guarded(self, name: str, attr: Any) -> Any:
        @functools.wraps(attr)  # keep the real signature visible to anything stacked above
        async def call(*args: Any, **kwargs: Any) -> Any:
            # Bound for the WHOLE call, not just the final dispatch: `self._check` below
            # resolves boards through `get_card` too (addressing._card_boards), and that
            # reaches RoutingBackend exactly the same way the call itself does. Without
            # this, a scoped connection's own permission check could raise an unnarrowed
            # AmbiguousCardId before the call it was checking ever ran.
            token = readable_scope(self._read)
            try:
                if name == "list_boards":
                    return [b for b in await attr(*args, **kwargs) if b.id in (self._read or ())]
                if name == "list_work":
                    return await self._scoped_work(attr, *args, **kwargs)
                await self._check(name, attr, args, kwargs)
                return await attr(*args, **kwargs)
            finally:
                reset_readable_scope(token)

        return call

    # ── the decision ────────────────────────────────────────────────────────────
    async def _check(
        self, name: str, attr: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> None:
        reqs = await addressing.requirements(name, attr, args, kwargs, self._inner.get_card)
        if reqs is None:
            # Unresolvable — refuse. See the module docstring on default-deny.
            raise ScopeViolation(
                f"refusing {name!r}: this connection is scoped to {sorted(self._read or ())} and "
                f"this call could not be resolved to a board, so allowing it would be allowing an "
                f"unchecked one. If it is legitimate, it needs an entry in core/addressing.py "
                f"saying which argument names the board — not a widening of the scope."
            )
        for req in reqs:
            self._require(name, set(req.boards), req.need_write)

    def _require(self, name: str, boards: set[str], need_write: bool) -> None:
        allowed = set((self._write if need_write else self._read) or ())
        if boards & allowed:
            return
        if need_write:
            granted_here = {b for b, op in self._allow if op == name} & boards
            if granted_here:
                return
            # A grant exists for this board, just not for THIS operation — say precisely
            # what the key may do instead of the generic "out of scope" refusal below.
            grants_elsewhere = sorted({op for b, op in self._allow if b in boards})
            if grants_elsewhere:
                who = f"key {self._label!r}" if self._label else "this connection"
                ops = " or ".join(repr(op) for op in grants_elsewhere)
                raise ScopeViolation(
                    f"refusing {name!r}: {who} may only {ops} on {sorted(boards)}."
                )
        reached = sorted(boards) or "no board this layer could name"
        # Say WHICH of the two limits bit. "not writable" and "not visible at all" are
        # different problems with different fixes, and a caller told only "out of scope"
        # cannot tell whether it asked for too much or for the wrong thing.
        if need_write and boards & set(self._read or ()):
            detail = f"{reached} is READ-ONLY for this connection"
        else:
            visible = sorted(self._read or ())
            detail = f"this connection can see {visible} and that call reaches {reached}"
        empty = (
            ""
            if (self._read or self._write)
            else (
                " This connection was granted NO board at all, which usually means its API key "
                "has no `write`/`read` — an unwritten scope grants nothing, never everything."
            )
        )
        raise ScopeViolation(
            f"refusing {name!r}: {detail}.{empty} The scope is bound host-side — by this "
            f"connection's API key, or by the server's --board / --board-ro — so it is not "
            f"something this connection can widen. Ask the operator."
        )

    async def _scoped_work(self, attr: Any, *args: Any, **kwargs: Any) -> Any:
        """Filter `list_work` rather than refuse it, so a scoped agent asking "what should I
        work on?" gets its own queue instead of an error it cannot act on.

        An EXPLICIT `board_id` is different, and is checked rather than filtered: asking for a
        board this connection cannot read is a mistake worth hearing about. Filtering it to an
        empty queue would answer "nothing to do" — indistinguishable from a quiet board, and
        the poller would idle forever believing it.

        It returns a WorkQueue (`.actor`, `.items`), NOT a list — and getting that wrong is
        not a type nit. A pydantic model iterates as `(field_name, value)` pairs, so treating
        it as a sequence yields tuples, `getattr(tuple, "board_id")` finds nothing, and a
        "skip what has no board" rule keeps every one of them: the filter passes everything
        while looking like it filtered. Rebuild the queue, and refuse anything whose board
        cannot be read rather than letting it through.
        """
        bound = addressing.bind(attr, args, kwargs) or {}
        if isinstance(asked := bound.get("board_id"), str):
            self._require("list_work", {asked}, need_write=False)
        queue = await attr(*args, **kwargs)
        items = getattr(queue, "items", None)
        if items is None:  # not the shape this was written against — fail closed
            raise ScopeViolation(
                "refusing 'list_work': its result is not the WorkQueue this scope layer knows "
                "how to filter, so it cannot be shown to a scoped connection without risking "
                "leaking another board's work. core/board_scope.py needs updating."
            )
        kept = [i for i in items if str(getattr(i, "board_id", "")) in (self._read or ())]
        return queue.model_copy(update={"items": kept})


class ScopedChangeLog:
    """Read-side board filter over a ChangeLog, for a scoped connection.

    WHY THIS EXISTS AS A SEPARATE THING. `list_changes` / `wait_changes` do not go through
    the backend at all — they reach `unwrap(backend, RecordingBackend).changelog` and read it
    directly, so BoardScopeBackend never sees them and a scoped agent was reading the whole
    change feed, other boards included. Filtering in those two tools would have worked and
    would have been the wrong place: the next tool to touch the log would have to remember.
    Wrapping the log itself makes the guard structural.

    WHY IT CANNOT JUST TEST `event.board_id`. Most events do not have one. On a real board
    80% carried `board_id=None` — comment.added above all, plus relation.added — because a
    comment belongs to a CARD and the log records it that way. Dropping those would hide the
    scoped agent's own comment history; keeping them would publish every comment BODY on the
    shared board, which is the most sensitive thing in the feed. So board-less events are
    resolved through the card ids in their payload, and anything still unresolvable is
    dropped rather than shown.

    A filtered page can be shorter than `limit`, and that is correct: `seq` remains the
    cursor, so a caller that pages on the returned seq never misses or repeats an event.
    """

    def __init__(
        self, inner: ChangeLog, boards: frozenset[str], get_card: Any, registry: Registry = tuple
    ) -> None:
        self._inner = inner
        self._named = boards
        self._registry = registry
        self._get_card = get_card

    @property
    def _boards(self) -> frozenset[str]:
        return expand_boards(self._named, self._registry) or frozenset()

    def __getattr__(self, name: str) -> Any:
        # append/head/wait_for_change/for_card/report_times pass through: writes are already
        # guarded above, and the card-addressed reads are reached only through scoped tools.
        return getattr(self._inner, name)

    async def since(
        self, cursor: int = 0, limit: int = 100, card_id: str | None = None
    ) -> list[ChangeEvent]:
        return await self._filter(await self._inner.since(cursor, limit, card_id))

    async def wait_since(self, cursor: int, timeout: float, limit: int = 100) -> WaitResult:
        result = await self._inner.wait_since(cursor, timeout, limit)
        return result.model_copy(update={"events": await self._filter(result.events)})

    async def _filter(self, events: list[ChangeEvent]) -> list[ChangeEvent]:
        cache: dict[str, set[str]] = {}
        kept = []
        for event in events:
            if await self._in_scope(event, cache):
                kept.append(event)
        return kept

    async def _in_scope(self, event: ChangeEvent, cache: dict[str, set[str]]) -> bool:
        if event.board_id is not None:
            return str(event.board_id) in self._boards
        for card_id in self._card_ids(event):
            if card_id not in cache:
                # Bound around the lookup, same as BoardScopeBackend's own guarded calls
                # (see its module docstring): this reader reaches RoutingBackend too, and
                # an id it cannot resolve unambiguously must never widen to "drop the
                # event" over a board this connection could not see anyway when it WAS
                # resolvable — narrow first, exactly like every other read.
                token = readable_scope(self._boards)
                try:
                    card = await self._get_card(card_id)
                    cache[card_id] = {str(p.board_id) for p in (card.placements or [])}
                except Exception:
                    cache[card_id] = set()  # deleted/unreadable — cannot vouch for it
                finally:
                    reset_readable_scope(token)
            if cache[card_id] & self._boards:
                return True
        return False  # nothing named a board we could check: drop it

    @staticmethod
    def _card_ids(event: ChangeEvent) -> list[str]:
        data = event.data or {}
        ids = [data.get(k) for k in ("card_id", "from_card", "to_card")]
        if event.entity == "card":
            ids.append(event.entity_id)
        return [str(i) for i in ids if i]
