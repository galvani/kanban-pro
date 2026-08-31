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
"""

from __future__ import annotations

import functools
import inspect
from typing import Any

from kanban_pro.core.actor_policy import _READS
from kanban_pro.core.changelog import ChangeEvent, ChangeLog, WaitResult
from kanban_pro.ports import Conflict

#: Methods that take the board id as a parameter — name of that parameter.
#: `move_card` names it `to_board_id`; a move is checked against BOTH the card's current
#: boards and the destination, so a scoped agent cannot push a card out of its own lane.
_BOARD_PARAM = {
    "get_board": "board_id",
    "update_board": "board_id",
    "delete_board": "board_id",
    "list_columns": "board_id",
    "create_column": "board_id",
    "set_flow": "board_id",
    "list_cards": "board_id",
    "list_relations_for_board": "board_id",
    "move_card": "to_board_id",
    "remove_placement": "board_id",
}

#: Methods addressed by a card id — resolved to boards through the card's placements.
#: Covers the decorator stack above the port (checks, work reports, attention), which is
#: why this is a set of NAMES rather than anything derived from the port protocol.
_CARD_PARAM = {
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
_UNADDRESSED_READS = frozenset({"capabilities"})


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
    """

    def __init__(
        self,
        inner: Any,
        write_boards: frozenset[str] | None,
        read_boards: frozenset[str] | None = None,
    ) -> None:
        self._inner = inner
        self._write = write_boards
        # Writable implies readable — stating it here means no caller has to remember it,
        # and a --board-ro that repeats a --board is harmless rather than contradictory.
        self._read = (
            None if write_boards is None else frozenset(write_boards | (read_boards or frozenset()))
        )
        self.write_boards = self._write
        self.read_boards = self._read
        self.capabilities = inner.capabilities
        self.actor = getattr(inner, "actor", None)
        self.changelog = getattr(inner, "changelog", None)
        self.claims = getattr(inner, "claims", None)
        self.dedupe = getattr(inner, "dedupe", None)

    # ── plumbing ────────────────────────────────────────────────────────────────
    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if self._write is None or name.startswith("_") or not callable(attr):
            return attr
        if name in _UNADDRESSED_READS:
            return attr
        return self._guarded(name, attr)

    def _guarded(self, name: str, attr: Any) -> Any:
        @functools.wraps(attr)  # keep the real signature visible to anything stacked above
        async def call(*args: Any, **kwargs: Any) -> Any:
            if name == "list_boards":
                return [b for b in await attr(*args, **kwargs) if b.id in (self._read or ())]
            if name == "list_work":
                return await self._scoped_work(attr, *args, **kwargs)
            await self._check(name, attr, args, kwargs)
            return await attr(*args, **kwargs)

        return call

    def _needs_write(self, name: str) -> bool:
        """Reads are named; everything else is a write.

        Default-deny again, and it reuses ActorPolicyBackend's own list so the two layers
        cannot drift into disagreeing about what a read is. A method added later counts as a
        write until someone says otherwise, which is the safe direction to be wrong in.
        """
        return name not in _READS

    def _bound(self, attr: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        """Bind the call so a parameter can be read whether it was passed by position
        or by keyword. Reading `kwargs['board_id']` alone would miss `list_cards('default')`
        — the positional form every caller actually uses."""
        try:
            bound = inspect.signature(attr).bind_partial(*args, **kwargs)
        except (TypeError, ValueError):
            return None
        bound.apply_defaults()
        return bound.arguments

    # ── the decision ────────────────────────────────────────────────────────────
    async def _check(
        self, name: str, attr: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> None:
        bound = self._bound(attr, args, kwargs)

        if name in _BOARD_PARAM and bound is not None:
            board = bound.get(_BOARD_PARAM[name])
            if isinstance(board, str):
                # move_card also has to satisfy the card's own placements, or a scoped
                # agent could move a card it may not touch INTO its own board.
                if name == "move_card" and (card_id := bound.get("card_id")):
                    await self._require_card(name, str(card_id))
                self._require(name, {board}, self._needs_write(name))
                return

        if name in _CARD_PARAM and bound is not None:
            card_id = bound.get(_CARD_PARAM[name])
            if isinstance(card_id, str):
                await self._require_card(name, card_id)
                # add_placement carries the destination board in its Placement object.
                if name == "add_placement" and (p := bound.get("placement")) is not None:
                    self._require(name, {str(getattr(p, "board_id", ""))}, True)
                if name == "add_relation" and (r := bound.get("relation")) is not None:
                    for end in ("from_card", "to_card"):
                        if other := getattr(r, end, None):
                            await self._require_card(name, str(other))
                return

        if name == "create_card" and bound is not None:
            card = bound.get("card")
            placements = getattr(card, "placements", None) or []
            if placements:
                self._require(name, {str(p.board_id) for p in placements}, True)
                return

        if name == "add_comment" and bound is not None:
            comment = bound.get("comment")
            if (card_id := getattr(comment, "card_id", None)) is not None:
                await self._require_card(name, str(card_id))
                return

        # Unresolvable — refuse. See the module docstring on default-deny.
        raise ScopeViolation(
            f"refusing {name!r}: this connection is scoped to {sorted(self._read or ())} and this "
            f"call could not be resolved to a board, so allowing it would be allowing an "
            f"unchecked one. If it is legitimate, it needs an entry in core/board_scope.py "
            f"saying which argument names the board — not a widening of the scope."
        )

    async def _require_card(self, name: str, card_id: str, need_write: bool | None = None) -> None:
        """Resolve a card to its boards through placements, and require an overlap.

        A card can sit on several boards at once, so the test is INTERSECTION, not equality:
        a card on both `verde` and `default` is legitimately verde's to touch.
        """
        card = await self._inner.get_card(card_id)
        write = self._needs_write(name) if need_write is None else need_write
        self._require(name, {str(p.board_id) for p in (card.placements or [])}, write)

    def _require(self, name: str, boards: set[str], need_write: bool) -> None:
        allowed = set((self._write if need_write else self._read) or ())
        if boards & allowed:
            return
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
        bound = self._bound(attr, args, kwargs) or {}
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

    def __init__(self, inner: ChangeLog, boards: frozenset[str], get_card: Any) -> None:
        self._inner = inner
        self._boards = boards
        self._get_card = get_card

    def __getattr__(self, name: str) -> Any:
        # append/head/wait_for_change/for_card/report_times pass through: writes are already
        # guarded above, and the card-addressed reads are reached only through scoped tools.
        return getattr(self._inner, name)

    async def since(self, cursor: int = 0, limit: int = 100) -> list[ChangeEvent]:
        return await self._filter(await self._inner.since(cursor, limit))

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
                try:
                    card = await self._get_card(card_id)
                    cache[card_id] = {str(p.board_id) for p in (card.placements or [])}
                except Exception:
                    cache[card_id] = set()  # deleted/unreadable — cannot vouch for it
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
