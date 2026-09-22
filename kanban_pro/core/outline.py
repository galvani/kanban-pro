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

from typing import Any, get_origin

from kanban_pro.domain import Card, Comment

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
    tickets = _tickets(ext)
    if tickets:
        out["tickets"] = tickets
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


#: What a WRITE hands back: the state the caller acts on next — where the card is, who holds
#: it, what its contract says, whether a flag is up — and never a body. A move that returned
#: the whole card cost 75KB per call on a card carrying a day of work reports; nothing in the
#: turn after a move reads those, and a caller that wants one asks for it by name.
_RECEIPT_EXT = ("kanban_pro.attention", "kanban_pro.claim", "kanban_pro.hold", "verde.project")


def card_receipt(card: Card) -> dict[str, Any]:
    data = card.model_dump(mode="json")
    ext = data.get("ext") or {}
    out: dict[str, Any] = {
        "id": data.get("id"),
        "title": data.get("title"),
        "placements": data.get("placements") or [],
        "assignees": data.get("assignees") or [],
        "archived": data.get("archived", False),
        "updated_at": data.get("updated_at"),
        "checks": [
            {"key": c.get("key"), "status": c.get("status"), "required": c.get("required", True)}
            for c in (data.get("checks") or [])
        ],
        "ext": {k: ext[k] for k in _RECEIPT_EXT if k in ext},
        "_receipt": "state only — card_outline(card_id) for the contract and description, "
        "card_part(card_id, 'work_report:<section>') for a report body",
    }
    return out


#: The two stamps a card may carry about its Jira tickets: `jira_ticket` is the card's OWN
#: ticket (ours, the one written to); `jira_origin` is the ticket it mirrors on somebody else's
#: tracker. Both are written by whatever mirrors the boards; this only reads them.
_TICKET_STAMPS = (("jira_ticket", "ours"), ("jira_origin", "customer"))


def _tickets(ext: dict[str, Any]) -> dict[str, Any] | None:
    """The card's tickets in plain words, so no reader has to guess which of two keys is
    ours from their names. A project key on a customer's Jira may echo our own product's
    name and the other way round; a name settles nothing, the stamp does."""
    rows = []
    for key, default_owner in _TICKET_STAMPS:
        stamp = ext.get(key)
        if not isinstance(stamp, dict) or not stamp.get("card"):
            continue
        owner = str(stamp.get("owner") or default_owner)
        rows.append(
            {
                "key": str(stamp["card"]),
                "owner": owner,
                "site": str(stamp.get("site") or ""),
                "status": str(stamp.get("status") or ""),
                "reporter": str(stamp.get("reporter") or ""),
                "assignee": str(stamp.get("assignee") or ""),
                "url": str(stamp.get("url") or ""),
                "writable": owner == "ours",
            }
        )
    if not rows:
        return None
    ours = [r for r in rows if r["writable"]]
    theirs = [r for r in rows if not r["writable"]]
    parts = []
    if ours:
        r = ours[0]
        who = f", reported by {r['reporter']}" if r["reporter"] else ""
        parts.append(
            f"{r['key']} on {r['site'] or 'our Jira'} is OURS{who}: every comment and estimate "
            "goes there, addressed to its reporter — an internal note when the reporter is one "
            "of us."
        )
    for r in theirs:
        status = f" ({r['status']})" if r["status"] else ""
        parts.append(
            f"{r['key']} on {r['site'] or 'their Jira'} is the CUSTOMER'S{status}: read-only, "
            "never written to, never addressed."
        )
    return {"rows": rows, "note": " ".join(parts)}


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

    raise KeyError(
        f"unknown part {part!r} — expected 'check:<key>', 'work_report:<section>' or 'spend'"
    )


#: Every name `project_cards` accepts as a path ROOT — the canonical Card's own fields, read
#: from the model rather than kept by hand so a field added to `Card` is selectable the same day
#: and one removed stops being accepted.
CARD_FIELDS: frozenset[str] = frozenset(Card.model_fields)

#: The roots a dotted path may narrow: the model fields that are mappings. `ext` is the one that
#: matters — it is free-form and it is most of a board's bytes — but deriving the set from the
#: model means another mapping field is pathable the day it appears.
MAPPING_FIELDS: frozenset[str] = frozenset(
    name for name, f in Card.model_fields.items() if get_origin(f.annotation) is dict
)

#: A field `list_cards` computes on request rather than reads off the card: the newest comment,
#: as `{author, created_at, head}` (`head` is its first line), or null on a card without one.
#: A reader whose question per card is "has anyone spoken since I last did?" answers it from
#: the listing instead of one `list_comments` round trip per card — jay's board review was
#: twenty such trips, each a model call over the whole transcript, every wake.
LAST_COMMENT = "last_comment"


def _narrow(value: Any, paths: list[tuple[str, ...]]) -> dict[str, Any]:
    """`value` carrying only the named sub-paths.

    A path that does not resolve is simply ABSENT, which is the opposite of the rule for root
    names one level up — and deliberately. A root is a model field, so a typo is checkable and
    is refused. `ext` has no schema at all: every card fills it differently, and most carry no
    work report, so refusing an unresolved path would refuse the ordinary card rather than the
    typo. Callers already read these through `(c.get("ext") or {}).get(...)`.

    THE LONGEST LITERAL KEY WINS AT EACH LEVEL, because a dot in `ext` is not reliably a
    descent: its top-level keys are namespaced and carry dots of their own — `verde.project`,
    `estes.signal`. Joining the longest prefix first reads `ext.verde.project` as the single
    stamp key it actually is, and still reads `ext.work_report.handoff` as two levels, with no
    second escaping syntax for a caller to get wrong.
    """
    out: dict[str, Any] = {}
    deeper: dict[str, list[tuple[str, ...]]] = {}
    for path in paths:
        for cut in range(len(path), 0, -1):
            head = ".".join(path[:cut])
            if head not in value:
                continue
            if rest := path[cut:]:
                deeper.setdefault(head, []).append(rest)
            else:
                out[head] = value[head]
            break
    for head, rests in deeper.items():
        if head in out:  # asking for the whole subtree beats asking for part of it
            continue
        sub = value[head]
        out[head] = _narrow(sub, rests) if isinstance(sub, dict) else {}
    return out


def project_cards(cards: list[Card], fields: list[str]) -> list[dict[str, Any]]:
    """The listed cards carrying only the named fields (plus `id`, always).

    A name may be a DOTTED PATH into a mapping field — `ext.work_report.handoff` — and then only
    that subtree is sent. Naming `ext` alone does not narrow anything, and a caller that needs
    one nested value out of it was still shipping the whole blob: the projection looked applied
    and bought nothing. That is not a hypothetical saving. `verde-mr-watch` asks each card for
    `ext.work_report.handoff.{branch,mr_state}` to know which branches are awaiting a merge; it
    listed three fields including `ext`, went back over the 1 MiB ceiling below as boards filled,
    and stopped arming subscriptions on three boards — the same failure its own comment records
    having fixed once already, in the same call, for the same reason.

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

    AN UNKNOWN ROOT RAISES, the same way `card_part` refuses an unknown part and for the same
    reason — a typo silently dropped would return cards missing the very field the caller is
    about to branch on, and "the field is empty" must never be indistinguishable from "you
    asked for something that does not exist". So does a dotted path on a root that is not a
    mapping, which cannot mean anything. Segments BELOW the root are the exception and
    `_narrow` says why.
    """
    whole: set[str] = set()
    nested: dict[str, list[tuple[str, ...]]] = {}
    for f in fields:
        parts = f.split(".")
        if any(not p for p in parts):
            raise KeyError(f"malformed field path {f!r}: empty segment")
        if len(parts) == 1:
            whole.add(parts[0])
        else:
            nested.setdefault(parts[0], []).append(tuple(parts[1:]))

    unknown = sorted((whole | set(nested)) - CARD_FIELDS - {LAST_COMMENT})
    if unknown:
        raise KeyError(
            f"no such card field(s): {', '.join(unknown)}; "
            f"choose from: {', '.join(sorted(CARD_FIELDS))}"
        )
    flat = sorted(set(nested) - MAPPING_FIELDS)
    if flat:
        raise KeyError(
            f"cannot take a path into non-mapping field(s): {', '.join(flat)}; "
            f"a dotted path narrows one of: {', '.join(sorted(MAPPING_FIELDS))}"
        )

    keep = (whole | set(nested) | {"id"}) - {LAST_COMMENT}
    out = [c.model_dump(mode="json", include=keep) for c in cards]
    for root, paths in nested.items():
        if root in whole:  # `ext` and `ext.a` together: the whole field wins
            continue
        for card in out:
            card[root] = _narrow(card.get(root) or {}, paths)
    return out


def last_comment(comments: list[Comment]) -> dict[str, Any] | None:
    """The `last_comment` projection of one card's comments, newest by `created_at`."""
    if not comments:
        return None
    last = max(comments, key=lambda c: c.created_at.isoformat() if c.created_at else "")
    return {
        "author": last.author,
        "created_at": last.created_at.isoformat() if last.created_at else None,
        "head": last.body.strip().splitlines()[0] if last.body.strip() else "",
    }
