"""Per-card durable waits: stored and validated here, evaluated and acted on by the dispatcher.

A wait is data on `card.ext["kanban_pro.waits"]`: conditions that must all hold, one action to
take when they do, and a mandatory deadline with an optional fallback action. kanban-pro never
evaluates a condition and never performs an action; it validates what is written, stamps who and
when, and records each change in the change log (`entity="wait"`).
"""

from __future__ import annotations

import re
import secrets
import string
from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from kanban_pro.core.changelog import ChangeEvent
from kanban_pro.core.protected import WAITS_EXT_KEY, internal_write
from kanban_pro.domain import Card, CardPatch, ColumnCategory
from kanban_pro.ports import Conflict, KanbanBackend, NotFound

from .actor_policy import unwrap
from .recording import RecordingBackend

MAX_CONDITIONS = 8
MAX_OPEN_WAITS = 20
MAX_NOTE_CHARS = 300
MAX_ASK_CHARS = 500
MAX_COMMENT_CHARS = 2000
MAX_DEADLINE_DAYS = 90
MAX_NESTING = 3

STATES = ("open", "fired", "expired", "cancelled")
RESOLVED_STATES = ("fired", "expired")

BOARD_STATE_CONDITIONS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "card_in_lane": (frozenset({"card", "lane"}), frozenset()),
    "check_passed": (frozenset({"card", "key"}), frozenset()),
    "question_answered": (frozenset({"card", "question"}), frozenset()),
    "card_archived": (frozenset({"card"}), frozenset()),
}
EXTERNAL_CONDITIONS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "ticket_commented": (frozenset({"ticket"}), frozenset({"by"})),
    "ticket_status": (frozenset({"ticket", "category"}), frozenset()),
    "mr_merged": (frozenset({"project", "iid"}), frozenset()),
    "commit_landed": (frozenset({"card"}), frozenset()),
    "jay_note": (frozenset({"card"}), frozenset()),
}
CONDITION_FIELDS = {**BOARD_STATE_CONDITIONS, **EXTERNAL_CONDITIONS}

ACTION_FIELDS: dict[str, frozenset[str]] = {
    "move": frozenset({"lane"}),
    "assign": frozenset({"role"}),
    "dispatch": frozenset({"role"}),
    "ask_jan": frozenset({"text"}),
    "comment": frozenset({"text"}),
    "wait": frozenset({"for", "then", "deadline", "on_deadline", "note"}),
}

TICKET_STATUS_CATEGORIES = frozenset({"new", "indeterminate", "done"})
_TICKET_RE = re.compile(r"^[A-Z]+-\d+$")
_ID_ALPHABET = string.digits + string.ascii_lowercase
_WAIT_FIELDS = frozenset({"for", "then", "deadline", "on_deadline", "note"})


def is_board_state(condition: Mapping[str, Any]) -> bool:
    return condition.get("type") in BOARD_STATE_CONDITIONS


def new_wait_id(taken: set[str] | frozenset[str] = frozenset()) -> str:
    while True:
        wid = "w-" + "".join(secrets.choice(_ID_ALPHABET) for _ in range(6))
        if wid not in taken:
            return wid


def format_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_deadline(raw: object, now: datetime) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise Conflict(
            "a wait needs a `deadline` (ISO 8601 UTC, e.g. 2026-10-10T09:00:00Z): a wait that can "
            "never expire is a card nobody will ever look at again"
        )
    text = raw.strip()
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise Conflict(f"`deadline` {raw!r} is not an ISO 8601 timestamp") from None
    if moment.tzinfo is None:
        raise Conflict(f"`deadline` {raw!r} has no timezone; give it in UTC, ending in Z")
    if moment <= now:
        raise Conflict(f"`deadline` {raw!r} is in the past; it must be in the future")
    if moment > now + timedelta(days=MAX_DEADLINE_DAYS):
        raise Conflict(
            f"`deadline` {raw!r} is more than {MAX_DEADLINE_DAYS} days ahead; "
            f"the limit is {MAX_DEADLINE_DAYS} days"
        )
    return format_utc(moment)


def _need_str(obj: Mapping[str, Any], field: str, where: str, *, limit: int | None = None) -> str:
    value = obj.get(field)
    if not isinstance(value, str) or not value.strip():
        raise Conflict(f"{where} needs a non-empty string `{field}`")
    value = value.strip()
    if limit is not None and len(value) > limit:
        raise Conflict(f"{where} `{field}` is {len(value)} characters; the limit is {limit}")
    return value


def validate_condition(raw: object, index: int = 0) -> dict[str, Any]:
    where = f"condition {index}"
    if not isinstance(raw, Mapping):
        raise Conflict(f"{where} must be an object with a `type`")
    ctype = raw.get("type")
    if ctype not in CONDITION_FIELDS:
        raise Conflict(
            f"{where}: unknown condition type {ctype!r}; use one of {sorted(CONDITION_FIELDS)}"
        )
    required, optional = CONDITION_FIELDS[ctype]
    unknown = set(raw) - required - optional - {"type"}
    if unknown:
        raise Conflict(
            f"{where} ({ctype}): unknown field(s) {sorted(unknown)}; "
            f"allowed: {sorted(required | optional)}"
        )
    out: dict[str, Any] = {"type": ctype}
    for field in sorted(required | optional):
        if field not in raw:
            if field in required:
                raise Conflict(f"{where} ({ctype}) needs `{field}`")
            continue
        if field == "iid":
            iid = raw[field]
            if isinstance(iid, bool) or not isinstance(iid, int) or iid <= 0:
                raise Conflict(f"{where} ({ctype}): `iid` must be a positive integer")
            out[field] = iid
        else:
            out[field] = _need_str(raw, field, f"{where} ({ctype})")
    if "ticket" in out and not _TICKET_RE.match(out["ticket"]):
        raise Conflict(f"{where} ({ctype}): `ticket` {out['ticket']!r} must look like AIR-3161")
    if ctype == "ticket_status" and out["category"] not in TICKET_STATUS_CATEGORIES:
        raise Conflict(
            f"{where} (ticket_status): `category` must be one of {sorted(TICKET_STATUS_CATEGORIES)}"
        )
    return out


def validate_action(raw: object, now: datetime, *, depth: int, where: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise Conflict(f"{where} must be an object with a `kind`")
    kind = raw.get("kind")
    if kind not in ACTION_FIELDS:
        raise Conflict(f"{where}: unknown action kind {kind!r}; use one of {sorted(ACTION_FIELDS)}")
    unknown = set(raw) - ACTION_FIELDS[kind] - {"kind"}
    if unknown:
        raise Conflict(
            f"{where} ({kind}): unknown field(s) {sorted(unknown)}; "
            f"allowed: {sorted(ACTION_FIELDS[kind])}"
        )
    out: dict[str, Any] = {"kind": kind}
    if kind == "move":
        out["lane"] = _need_str(raw, "lane", f"{where} (move)")
    elif kind in ("assign", "dispatch"):
        out["role"] = _need_str(raw, "role", f"{where} ({kind})")
    elif kind == "ask_jan":
        out["text"] = _need_str(raw, "text", f"{where} (ask_jan)", limit=MAX_ASK_CHARS)
    elif kind == "comment":
        out["text"] = _need_str(raw, "text", f"{where} (comment)", limit=MAX_COMMENT_CHARS)
    else:
        if depth >= MAX_NESTING:
            raise Conflict(
                f"{where}: waits nest at most {MAX_NESTING} deep (a wait whose action is a wait "
                f"whose action is a wait …)"
            )
        nested = {k: v for k, v in raw.items() if k != "kind"}
        out.update(validate_wait_shape(nested, now, depth=depth + 1))
        out = {"kind": "wait", **{k: v for k, v in out.items() if k != "kind"}}
    return out


def validate_wait_shape(raw: object, now: datetime, *, depth: int = 0) -> dict[str, Any]:
    """Validate everything that needs no lookup; return the normalised wait (no stamps)."""
    if not isinstance(raw, Mapping):
        raise Conflict("a wait must be an object {for, then, deadline, on_deadline?, note?}")
    unknown = set(raw) - _WAIT_FIELDS
    if unknown:
        raise Conflict(
            f"wait: unknown field(s) {sorted(unknown)}; allowed: {sorted(_WAIT_FIELDS)} "
            "(id, by, at, state, met and resolved_* are stamped by the server)"
        )
    conditions = raw.get("for")
    if not isinstance(conditions, list) or not conditions:
        raise Conflict("wait `for` must be a list of 1 to 8 conditions")
    if len(conditions) > MAX_CONDITIONS:
        raise Conflict(
            f"wait `for` has {len(conditions)} conditions; the limit is {MAX_CONDITIONS}"
        )
    out: dict[str, Any] = {
        "for": [validate_condition(c, i) for i, c in enumerate(conditions)],
        "then": validate_action(raw.get("then"), now, depth=depth, where="`then`"),
        "deadline": parse_deadline(raw.get("deadline"), now),
    }
    if raw.get("on_deadline") is not None:
        out["on_deadline"] = validate_action(
            raw["on_deadline"], now, depth=depth, where="`on_deadline`"
        )
    else:
        out["on_deadline"] = None
    note = raw.get("note")
    if note is not None:
        if not isinstance(note, str):
            raise Conflict("wait `note` must be a string")
        if len(note.strip()) > MAX_NOTE_CHARS:
            raise Conflict(
                f"wait `note` is {len(note.strip())} characters; the limit is {MAX_NOTE_CHARS}"
            )
        out["note"] = note.strip() or None
    else:
        out["note"] = None
    return out


def _actions(wait: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [a for a in (wait.get("then"), wait.get("on_deadline")) if isinstance(a, Mapping)]


def collect_references(wait: Mapping[str, Any]) -> tuple[set[str], set[tuple[str, str]], set[str]]:
    """What a validated wait points at: cards, (card, lane) pairs, own-board lanes."""
    cards: set[str] = set()
    card_lanes: set[tuple[str, str]] = set()
    own_lanes: set[str] = set()
    for cond in wait["for"]:
        if "card" in cond:
            cards.add(cond["card"])
        if cond["type"] == "card_in_lane":
            card_lanes.add((cond["card"], cond["lane"]))
    for action in _actions(wait):
        if action["kind"] == "move":
            own_lanes.add(action["lane"])
        elif action["kind"] == "wait":
            c, cl, ol = collect_references(action)
            cards |= c
            card_lanes |= cl
            own_lanes |= ol
    return cards, card_lanes, own_lanes


def lane_exists(lane: str, columns: list[Any]) -> bool:
    if lane.startswith("category:"):
        wanted = lane.split(":", 1)[1].strip().lower()
        return wanted in {ColumnCategory(c.category).value for c in columns} and wanted in {
            m.value for m in ColumnCategory
        }
    return lane.strip().lower() in {c.name.strip().lower() for c in columns}


async def _card_columns(backend: KanbanBackend, card: Card) -> list[Any]:
    columns: list[Any] = []
    for placement in card.placements:
        columns.extend(await backend.list_columns(str(placement.board_id)))
    return columns


async def check_references(backend: KanbanBackend, card: Card, wait: Mapping[str, Any]) -> None:
    cards, card_lanes, own_lanes = collect_references(wait)
    fetched: dict[str, Card] = {card.id: card}
    for cid in sorted(cards):
        if cid not in fetched:
            try:
                fetched[cid] = await backend.get_card(cid)
            except NotFound:
                raise Conflict(f"a condition names card {cid!r}, which does not exist") from None
    for cid, lane in sorted(card_lanes):
        if not lane_exists(lane, await _card_columns(backend, fetched[cid])):
            raise Conflict(
                f"card_in_lane: {lane!r} is not a lane on the board of card {cid!r} "
                "(use a lane name, or category:<category> such as category:done)"
            )
    if own_lanes:
        columns = await _card_columns(backend, card)
        for lane in sorted(own_lanes):
            if lane.startswith("category:") or not lane_exists(lane, columns):
                raise Conflict(
                    f"a `move` action names lane {lane!r}, which is not a lane on this card's board"
                )


def stored_waits(card: Card) -> list[dict[str, Any]]:
    rows = card.ext.get(WAITS_EXT_KEY)
    return [w for w in rows if isinstance(w, dict)] if isinstance(rows, list) else []


def open_waits(card: Card) -> list[dict[str, Any]]:
    return [w for w in stored_waits(card) if w.get("state") == "open"]


def stamp_wait(
    wait: Mapping[str, Any], wait_id: str, actor: str | None, now: datetime
) -> dict[str, Any]:
    return {
        "id": wait_id,
        "for": wait["for"],
        "then": wait["then"],
        "deadline": wait["deadline"],
        "on_deadline": wait.get("on_deadline"),
        "note": wait.get("note"),
        "by": actor or "unknown",
        "at": format_utc(now),
        "state": "open",
        "met": [],
        "resolved_at": None,
        "resolution": None,
    }


async def _save(
    backend: KanbanBackend,
    card: Card,
    waits: list[dict[str, Any]],
    op: str,
    wait: dict[str, Any],
    extra: Mapping[str, Any] | None = None,
) -> Card:
    with internal_write():
        updated = await backend.update_card(card.id, CardPatch(ext={WAITS_EXT_KEY: waits}))
    rec = unwrap(backend, RecordingBackend)
    if rec:
        board_id = str(card.placements[0].board_id) if card.placements else None
        await rec.changelog.append(
            ChangeEvent(
                actor=rec.actor,
                entity="wait",
                entity_id=card.id,
                op=op,
                board_id=board_id,
                data={"card_id": card.id, "wait_id": wait["id"], "wait": wait, **(extra or {})},
            )
        )
    return updated


async def _dedupe_hit(backend: KanbanBackend, key: str | None) -> dict[str, Any] | None:
    rec = unwrap(backend, RecordingBackend)
    if rec and key and (hit := await rec.dedupe.get("wait", key)):
        import json

        return cast("dict[str, Any]", json.loads(hit))
    return None


async def _dedupe_put(backend: KanbanBackend, key: str | None, wait: dict[str, Any]) -> None:
    rec = unwrap(backend, RecordingBackend)
    if rec and key:
        import json

        await rec.dedupe.put("wait", key, json.dumps(wait))


def _find(card: Card, wait_id: str) -> tuple[list[dict[str, Any]], int]:
    waits = deepcopy(stored_waits(card))
    for i, w in enumerate(waits):
        if w.get("id") == wait_id:
            return waits, i
    raise Conflict(f"card {card.id} has no wait {wait_id!r}")


async def add_wait(
    backend: KanbanBackend,
    card_id: str,
    wait: Mapping[str, Any],
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if hit := await _dedupe_hit(backend, idempotency_key):
        return hit
    now = datetime.now(UTC)
    shape = validate_wait_shape(wait, now)
    card = await backend.get_card(card_id)
    if len(open_waits(card)) >= MAX_OPEN_WAITS:
        raise Conflict(
            f"card {card_id} already has {MAX_OPEN_WAITS} open waits (the limit). "
            "Cancel or let some resolve first."
        )
    await check_references(backend, card, shape)
    rec = unwrap(backend, RecordingBackend)
    waits = deepcopy(stored_waits(card))
    stamped = stamp_wait(
        shape, new_wait_id({w.get("id", "") for w in waits}), rec.actor if rec else None, now
    )
    waits.append(stamped)
    await _save(backend, card, waits, "added", stamped)
    await _dedupe_put(backend, idempotency_key, stamped)
    return stamped


async def cancel_wait(
    backend: KanbanBackend,
    card_id: str,
    wait_id: str,
    reason: str,
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if hit := await _dedupe_hit(backend, idempotency_key):
        return hit
    if not isinstance(reason, str) or not reason.strip():
        raise Conflict("cancel_wait needs a `reason`")
    card = await backend.get_card(card_id)
    waits, i = _find(card, wait_id)
    current = waits[i]
    if current["state"] == "cancelled":
        return current
    if current["state"] != "open":
        raise Conflict(
            f"wait {wait_id} is already {current['state']}; only an open wait can be cancelled"
        )
    current.update(
        state="cancelled",
        resolved_at=format_utc(datetime.now(UTC)),
        resolution=reason.strip()[:300],
    )
    await _save(backend, card, waits, "cancelled", current)
    await _dedupe_put(backend, idempotency_key, current)
    return current


async def mark_wait_met(
    backend: KanbanBackend,
    card_id: str,
    wait_id: str,
    condition_index: int,
    event_id: str | None = None,
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if hit := await _dedupe_hit(backend, idempotency_key):
        return hit
    card = await backend.get_card(card_id)
    waits, i = _find(card, wait_id)
    current = waits[i]
    if current["state"] != "open":
        raise Conflict(
            f"wait {wait_id} is {current['state']}; conditions can only be latched on an open wait"
        )
    conditions = current["for"]
    if (
        isinstance(condition_index, bool)
        or not isinstance(condition_index, int)
        or not 0 <= condition_index < len(conditions)
    ):
        raise Conflict(
            f"wait {wait_id} has {len(conditions)} conditions; index {condition_index!r} is invalid"
        )
    condition = conditions[condition_index]
    if is_board_state(condition):
        raise Conflict(
            f"condition {condition_index} ({condition['type']}) is a board-state condition: it is "
            "evaluated against the board's current state and is never latched"
        )
    if condition_index in current["met"]:
        return current
    current["met"] = sorted([*current["met"], condition_index])
    await _save(
        backend,
        card,
        waits,
        "met",
        current,
        {"condition_index": condition_index, "event_id": event_id},
    )
    await _dedupe_put(backend, idempotency_key, current)
    return current


async def resolve_wait(
    backend: KanbanBackend,
    card_id: str,
    wait_id: str,
    state: str,
    resolution: str,
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if hit := await _dedupe_hit(backend, idempotency_key):
        return hit
    if state not in RESOLVED_STATES:
        raise Conflict(
            f"resolve_wait `state` must be one of {list(RESOLVED_STATES)}, not {state!r}"
        )
    if not isinstance(resolution, str) or not resolution.strip():
        raise Conflict("resolve_wait needs a short `resolution` text")
    card = await backend.get_card(card_id)
    waits, i = _find(card, wait_id)
    current = waits[i]
    if current["state"] == state:
        return current
    if current["state"] != "open":
        raise Conflict(f"wait {wait_id} is already {current['state']}; it cannot become {state}")
    current.update(
        state=state, resolved_at=format_utc(datetime.now(UTC)), resolution=resolution.strip()[:300]
    )
    await _save(backend, card, waits, state, current)
    await _dedupe_put(backend, idempotency_key, current)
    return current


async def list_open_waits(
    backend: KanbanBackend, board_id: str | None = None
) -> list[dict[str, Any]]:
    boards = [board_id] if board_id else [str(b.id) for b in await backend.list_boards()]
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    for bid in boards:
        for card in await backend.list_cards(bid, include_archived=True):
            if card.id in seen:
                continue
            seen.add(card.id)
            rows.extend({"card_id": card.id, "board_id": bid, "wait": w} for w in open_waits(card))
    return rows
