"""Card fields that only core may write, and the one door through.

`Card.checks` and `ext["work_report"]` are structured state with their own write protocols —
`declare_checks`/`record_check_result` and `record_work_report`. Both protocols exist to split a
write between two parties: the one who declares a check is not the one who resolves it, and a
report section is upserted by item id so one agent cannot blank another's findings.

A raw whole-object write through `update_card` collapses both. `CardPatch.checks` REPLACES the
list, so the worker being gated can delete the check it is about to fail; `CardPatch.ext` replaces
the report blob, so a careless patch drops every finding on the card.

**Why this lives in core and not in the MCP tool.** It used to live in the MCP tool. The REST
route `PATCH /api/cards/{id}` passed `CardPatch` straight to the backend and walked around it —
a gated worker could mark its own failing check `passed` and move into the gated lane with no
`forced` flag anywhere (audit 2026-07-18 §1.1). `core/checks.py` argues that "a gate that lives in
one consumer is only as good as that consumer's coverage"; the guard enforcing that argument was
itself in one consumer. Below every interface is the only place it means anything.

core's own writers open `internal_write()` around their save. That is the ONLY way through, and
it is deliberately not exported from `kanban_pro.core` — an interface that wants to write these
fields has a protocol to call instead.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from kanban_pro.domain import CardPatch
from kanban_pro.ports import Conflict, refuse_malformed_ext

#: Re-exported so `core` has ONE import site for "what may be written to a card". The predicate
#: itself lives in `ports` because ADAPTERS need it too, and an adapter importing `core` would
#: invert the layering (adapters sit below core, and native.py imports only domain + ports).
__all__ = [
    "WORK_REPORT_EXT_KEY",
    "internal_write",
    "refuse_malformed_ext",
    "refuse_protected_fields",
]

#: ext key the work report lives under. Duplicated from core.work_report to keep this module a
#: leaf — work_report imports the guard, so the guard cannot import work_report.
WORK_REPORT_EXT_KEY = "work_report"

#: Set only by `internal_write()`. A ContextVar rather than a flag because the guard runs inside
#: whatever async task the caller is on, and two concurrent writers must not see each other's.
_INTERNAL: ContextVar[bool] = ContextVar("kanban_pro_internal_card_write", default=False)


@contextmanager
def internal_write() -> Iterator[None]:
    """Open the door for one core write protocol. Wrap the save, not the whole operation."""
    token = _INTERNAL.set(True)
    try:
        yield
    finally:
        _INTERNAL.reset(token)


def refuse_protected_fields(patch: CardPatch) -> None:
    """Raise unless this patch is either clean or coming from core's own write protocol."""
    if _INTERNAL.get():
        return

    if patch.checks is not None:
        raise Conflict(
            "update_card may not write `checks` — it would REPLACE the card's whole verification "
            "contract, letting the worker being gated drop the check it is about to fail. Declare "
            "with declare_checks (the spec's job), record outcomes with record_check_result (the "
            "worker's job), remove one with retract_check (reasoned + audited)."
        )

    if patch.ext is not None and WORK_REPORT_EXT_KEY in patch.ext:
        # `ext` merges at the TOP LEVEL only, so this patch would REPLACE the whole report — every
        # section already filed, deleted. A builder did exactly that on 2026-07-13: it stamped its
        # session log with an update_card carrying a stale work_report key, wiped its own
        # plan/analysis_log/findings, and then looked to every gate downstream as though it had
        # never reported at all. The instructions have always said "never rewrite ext['work_report']
        # by hand" — but a request is something a model can talk itself out of, and this one did.
        raise Conflict(
            "update_card may not write ext.work_report — `ext` merges only at the top level, so "
            "this would DELETE every section already recorded (plan, findings, analysis_log, "
            "checks, verdict, handoff). Use record_work_report(card_id, '<section>', {...}): it "
            "upserts one section (or item) at a time and merges. update_card is for `assignees` "
            "and for other ext namespaces (ext.session, ext.work)."
        )
