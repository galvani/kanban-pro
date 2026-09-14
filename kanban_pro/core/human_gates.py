"""A human gate is closed by the human it names.

`board.ext["human_gates"]` maps a column id, or a check key, to a plain-words label of whose
step it is ("your approval"). A card resting in such a column waits on a person, so the writes
that take an ask down — `clear_attention`, `answer_work_report_question` — are refused for any
actor that is not `human:*`, and a gate-named check is recorded by nobody else either. The one
exception is an actor the board names in `ext["human_gates_relay"]`: the orchestrator that files
a person's word for them.
"""

from __future__ import annotations

from kanban_pro.domain import Board, Card
from kanban_pro.ports import Conflict, KanbanBackend

#: column id or check key -> whose step it is, in plain words
HUMAN_GATES_EXT_KEY = "human_gates"
#: actors that may close a human gate on a person's behalf
HUMAN_GATES_RELAY_EXT_KEY = "human_gates_relay"


def gates_of(board: Board) -> dict[str, str]:
    raw = (board.ext or {}).get(HUMAN_GATES_EXT_KEY)
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def relay_of(board: Board) -> set[str]:
    raw = (board.ext or {}).get(HUMAN_GATES_RELAY_EXT_KEY)
    return {str(a) for a in raw} if isinstance(raw, list) else set()


def is_human(actor: str | None) -> bool:
    return bool(actor) and str(actor).strip().lower().startswith("human:")


async def refuse_agent_closing(
    backend: KanbanBackend,
    card: Card,
    actor: str | None,
    *,
    what: str,
    keys: set[str] | None = None,
) -> None:
    """Refuse `what` on `card` for a non-human actor while a human gate is open on it.

    `keys` names the checks a write records; the write is refused when any of them is a
    gate-named check, wherever the card rests. Without `keys` the write closes the ask as a
    whole and is refused when the card rests in a gate column.
    """
    if is_human(actor):
        return
    who = actor or "an anonymous actor"
    for placement in card.placements:
        board = await backend.get_board(placement.board_id)
        gates = gates_of(board)
        if not gates or who in relay_of(board):
            continue
        if keys is not None:
            named = sorted(k for k in keys if k in gates)
            if named:
                raise Conflict(
                    f"{what} on {card.id} is refused for {who}: {', '.join(named)} is a human "
                    f"gate on {placement.board_id} ({gates[named[0]]}) and is recorded by that "
                    f"person, or by an actor the board names in ext[{HUMAN_GATES_RELAY_EXT_KEY!r}] "
                    f"filing their word."
                )
            continue
        if placement.column_id in gates:
            raise Conflict(
                f"{what} on {card.id} is refused for {who}: the card rests in "
                f"{placement.board_id}/{placement.column_id} ({gates[placement.column_id]}), so "
                f"the ask on it is closed by that person — or by an actor the board names in "
                f"ext[{HUMAN_GATES_RELAY_EXT_KEY!r}] filing their word. Leave the ask standing."
            )
