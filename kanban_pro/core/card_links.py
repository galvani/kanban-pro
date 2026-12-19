"""The board link a card carries, so nobody has to compose one.

An agent asked for "the link to this card" has to build a URL, and a URL it has never been
shown is a URL it invents. `/boards/<board>?card=<id>` is the shape that invention takes —
a plausible REST path the UI does not serve, so the page 404s and the human who was handed
it has nothing to click. The board UI keeps its whole state in the HASH
(`#board=…&card=…`, `api/board.html`'s `applyRoute`), which is exactly the kind of fact
prose cannot carry: a prompt naming a host goes stale the day the host moves, and a model
misremembers a string it was merely told.

So the server hands it over instead. `KANBAN_PRO_UI_URL` names where the board UI answers,
and every card leaving the stack carries `ext["kanban_pro.url"]` built from it. Unset, this
layer is a pass-through and every response is what it was.

DERIVED, never stored. It is a function of the deployment, not of the card, so it is stamped
on the way out and stripped on the way in — `copy_card` reads a card and creates another one
from it, which is the path that would otherwise persist one server's host into a card forever.
"""

from __future__ import annotations

import functools
import inspect
import os
from typing import Any
from urllib.parse import quote

from kanban_pro.core.work import WorkQueue
from kanban_pro.domain import Card, CardPatch

#: Where the board UI answers, scheme and port included, e.g. `https://board.example:8747`.
#: Unset = stamp nothing.
UI_URL_ENV = "KANBAN_PRO_UI_URL"

#: ext key the link lives under. Namespaced like `kanban_pro.hold`: server-owned, not the
#: card's own data.
URL_EXT_KEY = "kanban_pro.url"


def ui_base(env: dict[str, str] | None = None) -> str:
    return (env if env is not None else os.environ).get(UI_URL_ENV, "").strip().rstrip("/")


def card_url(base: str, card_id: str, board_id: str | None = None) -> str:
    """The UI's own route for one card.

    `board_id` is optional because the route is: `applyRoute` opens the named card with or
    without one. Naming it still matters — it lands the reader on the board that card sits on,
    rather than on whichever one was last open.
    """
    q = f"card={quote(card_id, safe='')}"
    if board_id:
        q = f"board={quote(board_id, safe='')}&{q}"
    return f"{base}/#{q}"


class CardLinks:
    """KanbanBackend decorator: stamp every card that leaves with its board-UI link.

    Sits directly under `BoardScopeBackend` (see `config.BackendStack.for_principal`) — below
    every interface, so no consumer can forget it, and above nothing that writes: a card is
    stamped after the last layer that might have refused it and before the first that only
    serializes it.
    """

    def __init__(self, inner: Any, base: str) -> None:
        self._inner = inner
        self._base = base

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if not self._base or name.startswith("_") or not inspect.iscoroutinefunction(attr):
            return attr

        @functools.wraps(attr)  # keep the real signature visible to anything stacked above
        async def call(*args: Any, **kwargs: Any) -> Any:
            args = tuple(_unstamped(a) for a in args)
            kwargs = {k: _unstamped(v) for k, v in kwargs.items()}
            return self._stamp(await attr(*args, **kwargs))

        return call

    def _stamp(self, result: Any) -> Any:
        if isinstance(result, Card):
            return self._card(result)
        if isinstance(result, list):
            return [self._card(c) if isinstance(c, Card) else c for c in result]
        if isinstance(result, WorkQueue):
            # The item already resolved which board this card is being offered from; that is a
            # better answer than `placements[0]` for a card that sits on two.
            return result.model_copy(
                update={
                    "items": [
                        i.model_copy(update={"card": self._card(i.card, i.board_id)})
                        for i in result.items
                    ]
                }
            )
        return result

    def _card(self, card: Card, board_id: str | None = None) -> Card:
        board = board_id or (card.placements[0].board_id if card.placements else None)
        return card.model_copy(
            update={"ext": {**card.ext, URL_EXT_KEY: card_url(self._base, card.id, board)}}
        )


def _unstamped(value: Any) -> Any:
    """A card — or a patch built from one — on its way IN, without the stamp a read put on it."""
    if isinstance(value, Card | CardPatch) and value.ext and URL_EXT_KEY in value.ext:
        return value.model_copy(
            update={"ext": {k: v for k, v in value.ext.items() if k != URL_EXT_KEY}}
        )
    return value
