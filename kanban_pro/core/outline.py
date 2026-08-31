"""Reading a card that does not fit in an agent's context.

WHY THIS EXISTS. On 2026-08-24 a reviewer on a 52KB card could not read it: the agent bridge
persists a result that size to a file and shows the agent a 2KB preview, and that file sits on a
path the worker's permission set denies and which does not exist inside its container. The
reviewer said so plainly — "I could not enumerate the card's full declared check contract ...
treat that as an unknown rather than as a claim of completeness" — and then returned APPROVE.
It happened to verify every check by recording against keys and seeing them accepted, which is
luck rather than method: nothing told it whether one more existed.

WHAT MAKES A CARD BIG IS EVIDENCE, and evidence is the one part nobody needs in order to
enumerate. A check's key, text and status are a line each; its evidence is kilobytes of pasted
command output, and a work report carries several of those again. So the outline keeps every
field an agent reasons about and replaces the bulk with a manifest.

THE MANIFEST IS THE POINT, not the saving. A truncation an agent cannot see is the defect — it
reasons over a partial card believing it is whole. Every omission here is named, sized, and
carries the exact call that fetches it back.

Pure functions over a Card, deliberately: the MCP layer wraps them, and they can be tested
without a server, a store or a transport.
"""

from __future__ import annotations

from typing import Any

from kanban_pro.domain import Card

#: Kept whole because an agent has to reason about them, not merely list them. `description` is
#: the spec; dropping it would trade one blindness for another.
_SCALAR_FIELDS = (
    "id",
    "title",
    "description",
    "priority",
    "labels",
    "assignees",
    "start_date",
    "due_date",
    "archived",
    "created_at",
    "updated_at",
)


def _size(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value)
    import json

    return len(json.dumps(value, default=str))


def card_outline(card: Card) -> dict[str, Any]:
    """The card with its bulk replaced by a manifest of what was removed.

    Everything an agent must ENUMERATE survives at full fidelity — every check's key, text,
    status and required flag; every placement; the description. What is removed is evidence and
    work-report bodies, and each removal is named with its size and the call that returns it.
    """
    data = card.model_dump(mode="json")
    out: dict[str, Any] = {k: data[k] for k in _SCALAR_FIELDS if k in data}
    out["placements"] = data.get("placements") or []

    # THE CONTRACT, ALWAYS COMPLETE. This is the field whose absence caused the incident, so it
    # is the field that must never depend on how much output somebody pasted into an evidence
    # blob. Evidence is replaced by its size plus how to fetch it.
    out["checks"] = [
        {
            "key": c.get("key"),
            "text": c.get("text"),
            "status": c.get("status"),
            "required": c.get("required", True),
            "evidence_bytes": _size(c.get("evidence")),
            "fetch": f"card_part(card_id, 'check:{c.get('key')}')",
        }
        for c in (data.get("checks") or [])
    ]

    ext = dict(data.get("ext") or {})
    report = ext.pop("work_report", None) or {}
    sections = sorted(k for k in report if not k.startswith("_"))
    # `ext` minus the work report is small and often load-bearing (jira keys, attention,
    # sessions), so it is carried whole rather than summarised.
    out["ext"] = ext
    out["_omitted"] = {
        "why": (
            "Evidence and work-report bodies were removed so this card always fits. Nothing "
            "listed above was trimmed: every check and its status is complete. Fetch what you "
            "need with card_part."
        ),
        "work_report_sections": sections,
        "work_report_bytes": {k: _size(report.get(k)) for k in sections},
        "work_report_fetch": "card_part(card_id, 'work_report:<section>')",
    }
    return out


def card_part(card: Card, part: str) -> dict[str, Any]:
    """One piece the outline withheld. `check:<key>` or `work_report:<section>`.

    An unknown part RAISES and names what is available. Answering empty would repeat the
    original defect in miniature: "there is nothing there" and "I could not see it" must never
    look the same to a reader.
    """
    data = card.model_dump(mode="json")
    kind, _, name = part.partition(":")

    if kind == "check":
        for c in data.get("checks") or []:
            if c.get("key") == name:
                return dict(c)
        keys = [str(c.get("key")) for c in data.get("checks") or []]
        raise KeyError(
            f"no check {name!r} on this card; declared checks are: {', '.join(keys) or '(none)'}"
        )

    if kind == "work_report":
        report = (data.get("ext") or {}).get("work_report") or {}
        if name in report:
            return {name: report[name]}
        avail = sorted(k for k in report if not k.startswith("_"))
        raise KeyError(
            f"no work_report section {name!r}; sections are: {', '.join(avail) or '(none)'}"
        )

    raise KeyError(f"unknown part {part!r} — expected 'check:<key>' or 'work_report:<section>'")


#: Every name `project_cards` accepts — the canonical Card's own fields, read from the model
#: rather than kept by hand so a field added to `Card` is selectable the same day and one
#: removed stops being accepted.
CARD_FIELDS: frozenset[str] = frozenset(Card.model_fields)


def project_cards(cards: list[Card], fields: list[str]) -> list[dict[str, Any]]:
    """The listed cards carrying only the named fields (plus `id`, always).

    THE SAME BULK `card_outline` STRIPS FROM ONE CARD, stripped from a whole board — and for a
    harder reason than context. A caller that lists a board to match a title or pick out one
    lane reads two or three fields and is sent all of them, and what it is sent is dominated by
    `ext` (work reports, findings, session records) and check evidence, neither of which ever
    shrinks as a board ages. Measured on a 21-card board: 486 KB, of which `ext` was 387 KB
    (80%) and every title together 1.6 KB.

    That is a WALL, not an inefficiency. An MCP response travels as one server-sent event and
    the SSE client refuses an event over 1 MiB, so past that size the board stops being
    listable at all — for every caller, with the SDK reporting only "SSE stream ended without a
    response" because the real error is swallowed at debug level. A 21-card board reached it on
    2026-08-27 and took the orchestrator's dispatch sweep down with it.

    `id` IS ALWAYS INCLUDED, named or not: a projection you cannot act on is not worth
    returning, and a caller that forgets it would get a list it can only count.

    AN UNKNOWN NAME RAISES, the same way `card_part` refuses an unknown part and for the same
    reason — a typo silently dropped would return cards missing the very field the caller is
    about to branch on, and "the field is empty" must never be indistinguishable from "you
    asked for something that does not exist".
    """
    unknown = sorted(set(fields) - CARD_FIELDS)
    if unknown:
        raise KeyError(
            f"no such card field(s): {', '.join(unknown)}; "
            f"choose from: {', '.join(sorted(CARD_FIELDS))}"
        )
    keep = set(fields) | {"id"}
    return [c.model_dump(mode="json", include=keep) for c in cards]
