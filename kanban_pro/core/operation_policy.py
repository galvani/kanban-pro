"""OperationPolicyBackend — a board's own kill switch on writes, that no key can bypass.

WHY THIS CANNOT LIVE IN BoardScopeBackend. Scope answers "may THIS CALLER reach this
board?", bound host-side by a key or a flag — it says nothing about what the board itself
permits. This answers a different question: "does this board, regardless of who is asking,
forbid this operation right now?" The two must never merge: the day they do, an unconfined
connection (every board, no scope at all) stops being checked by either.

Board ext key `kanban_pro.denied_operations` (a list of operation names) is set with
`update_board` like any other board setting. Setting or clearing it is itself a write and
goes through this same guard: a board cannot exempt the call that would disable it, because
that call is `update_board`, resolved and checked exactly like every other write.

NEVER A PASS-THROUGH — that is the whole point. BoardScopeBackend and ActorPolicyBackend
both go transparent for the case that does not need them (unconfined, anonymous-friendly);
this one binds an unconfined key too, because the board's own refusal must outrank any key.

Placed INSIDE BoardScopeBackend in `config.BackendStack.for_principal`: a caller outside a
board's scope must be refused for being out of scope, not told the board it cannot even see
forbids some operation on it.

THE PROJECTS REGISTRY CLOSES A BOARD TO AGENTS. A board is open to a non-human actor only
while an active project in the registry names it (its `name` or `jira_key`). A suspended,
retired or unregistered board refuses every write from an agent, and drops out of its
`list_work`, so a dispatcher finds no work there and a worker that reached it anyway cannot
claim, move or comment. `verde project suspend` is the switch; no dispatcher needs code of its
own for it. A `human:*` actor is exempt: a person still tidies a closed board. The registry is
read on every call, so a suspend takes effect without a restart.

Reads pass through untouched, `list_work` aside. An
unresolvable call also passes through: BoardScopeBackend above already refuses it when the
connection is confined, and refusing it here too would break every unconfined connection's
calls this layer cannot name a board for (`create_board`, and anything not yet given an
entry in `core/addressing.py`).
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from kanban_pro.core import addressing
from kanban_pro.core.projects import board_state
from kanban_pro.core.protected import is_human
from kanban_pro.ports import Conflict, NotFound

#: Board ext key holding the list of operation names this board refuses outright.
DENIED_OPERATIONS_EXT_KEY = "kanban_pro.denied_operations"


Registry = Callable[[], Iterable[Mapping[str, Any]]]


class OperationPolicyBackend:
    """KanbanBackend decorator: refuse a write a board has named in its own denylist, and
    every agent write to a board no active project names."""

    def __init__(self, inner: Any, registry: Registry) -> None:
        self._inner = inner
        self._registry = registry
        self.capabilities = inner.capabilities
        self.actor = getattr(inner, "actor", None)
        self.changelog = getattr(inner, "changelog", None)
        self.claims = getattr(inner, "claims", None)
        self.dedupe = getattr(inner, "dedupe", None)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if name.startswith("_") or not callable(attr):
            return attr
        if name == "list_work":
            return attr if is_human(self.actor) else self._open_work(attr)
        if not addressing.is_write(name):
            return attr
        return self._guarded(name, attr)

    def _guarded(self, name: str, attr: Any) -> Any:
        @functools.wraps(attr)
        async def call(*args: Any, **kwargs: Any) -> Any:
            reqs = await addressing.requirements(name, attr, args, kwargs, self._inner.get_card)
            rows = None if is_human(self.actor) else list(self._registry())
            for req in reqs or ():
                if not req.need_write:
                    continue
                for board_id in req.boards:
                    await self._refuse_if_denied(name, board_id, rows)
            return await attr(*args, **kwargs)

        return call

    def _open_work(self, attr: Any) -> Any:
        @functools.wraps(attr)
        async def call(*args: Any, **kwargs: Any) -> Any:
            queue = await attr(*args, **kwargs)
            rows = list(self._registry())
            kept = [i for i in queue.items if board_state(rows, str(i.board_id)) == "active"]
            return queue.model_copy(update={"items": kept})

        return call

    async def _refuse_if_denied(
        self, name: str, board_id: str, rows: list[Mapping[str, Any]] | None
    ) -> None:
        try:
            board = await self._inner.get_board(board_id)
        except NotFound:
            return  # a missing board is not this layer's refusal to make
        denied = (board.ext or {}).get(DENIED_OPERATIONS_EXT_KEY)
        if isinstance(denied, list) and name in denied:
            raise Conflict(
                f"refusing {name!r}: board {board_id!r} denies this operation "
                f"(board.ext[{DENIED_OPERATIONS_EXT_KEY!r}]), regardless of the caller's key."
            )
        if rows is not None and (state := board_state(rows, board_id)) != "active":
            raise Conflict(
                f"refusing {name!r} by {self.actor!r}: board {board_id!r} is closed to agents "
                f"because no active project in the projects registry names it (project "
                f"{state}). Stop working this board. A human may still write here; it reopens "
                f"when a project naming it is active again (`verde project unsuspend <name>`, "
                f"or a registry row whose name or jira_key is {board_id!r})."
            )


__all__ = ["DENIED_OPERATIONS_EXT_KEY", "OperationPolicyBackend"]
