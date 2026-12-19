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

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from kanban_pro.domain import Card, CardPatch
from kanban_pro.ports import Conflict, refuse_malformed_ext

#: Re-exported so `core` has ONE import site for "what may be written to a card". The predicate
#: itself lives in `ports` because ADAPTERS need it too, and an adapter importing `core` would
#: invert the layering (adapters sit below core, and native.py imports only domain + ports).
__all__ = [
    "HOLD_EXT_KEY",
    "WAITS_EXT_KEY",
    "WORK_REPORT_EXT_KEY",
    "bare_role",
    "enforce_hold",
    "hold_of",
    "internal_write",
    "is_human",
    "refuse_held_role",
    "refuse_forged_files",
    "refuse_malformed_ext",
    "refuse_protected_fields",
]

#: ext key of the dispatch hold: `{roles: [..], by: actor, reason: str, at: iso}`. Absent = no
#: hold. A held role cannot be assigned, handed off to, or claimed by an agent — see `enforce_hold`.
HOLD_EXT_KEY = "kanban_pro.hold"

#: ext key of the card's waits: a list of wait objects, written only by `core.waits`.
WAITS_EXT_KEY = "kanban_pro.waits"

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

    _refuse_waits_write(patch)

    if patch.checks is not None:
        raise Conflict(
            "update_card may not write `checks` — it would REPLACE the card's whole verification "
            "contract, letting the worker being gated drop the check it is about to fail. Declare "
            "with declare_checks (the spec's job), record outcomes with record_check_result (the "
            "worker's job), remove one with retract_check (reasoned + audited)."
        )

    if patch.attachments is not None:
        raise Conflict(
            "update_card may not write `attachments` — it would REPLACE the whole list, so a "
            "caller holding a stale copy would drop every link and file added since. Use "
            "add_attachment (a link or a file) and remove_attachment (one entry by id)."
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


def _refuse_waits_write(patch: CardPatch) -> None:
    if patch.ext is not None and WAITS_EXT_KEY in patch.ext:
        raise Conflict(
            "update_card may not write ext['kanban_pro.waits'] — a wait is stamped (id, by, at, "
            "state) and validated by the server. Use add_wait, cancel_wait, mark_wait_met and "
            "resolve_wait."
        )


def refuse_forged_files(card: Card) -> None:
    """A stored-file entry is minted by the upload that stored its bytes, never supplied whole."""
    if _INTERNAL.get():
        return
    if WAITS_EXT_KEY in (card.ext or {}):
        raise Conflict(
            "a card cannot be created carrying ext['kanban_pro.waits'] — waits are stamped and "
            "validated by add_wait. Create the card, then add each wait."
        )
    if any(a.file is not None for a in card.attachments):
        raise Conflict(
            "a card cannot be created carrying a stored-file attachment — the file entry is "
            "written by the upload that stores its bytes. Create the card with its link "
            "attachments, then add each file with add_attachment."
        )


# ─── the dispatch hold ──────────────────────────────────────────────────────────────────
#
# A decision a human records on a card used to be prose. 2026-09-01: Jan answered q3 "drop
# review, hand me the rest"; the orchestrator wrote "Answer to q3: …" as a comment; the next
# morning another agent session set the assignee back to `reviewer` and re-dispatched it — a day
# of runs and eleven messages, because nothing REFUSED the reassignment. The hold is that answer
# as a mechanism, and it lives here for the same reason the other guards do: an agent can talk
# itself past a comment, but not past core.
#
# The lifting rule, chosen to be the simplest one an agent cannot satisfy: a non-human actor may
# only ever GROW the set of held roles. Removing the key, or writing it back with a role missing,
# is refused. A `human:*` actor may do anything — and a human assigning a held role lifts that
# role, because the assignment IS the decision and a hold that still named it would refuse the
# very next claim on the human's own instruction.


def bare_role(assignee: str) -> str:
    """`agent:reviewer`, `Reviewer` and `reviewer` are one role — compare on the bare name."""
    return assignee.split(":", 1)[-1].strip().lower()


def is_human(actor: str | None) -> bool:
    """Only a `human:*` actor may lift a hold or assign across one."""
    return bool(actor) and str(actor).strip().lower().startswith("human:")


def hold_of(ext: object) -> dict[str, Any] | None:
    """The card's hold, or None. A hold with no roles is no hold."""
    if not isinstance(ext, dict):
        return None
    hold = ext.get(HOLD_EXT_KEY)
    if hold is None:
        return None
    _validate_hold(hold)
    return hold if hold["roles"] else None


def _validate_hold(hold: object) -> None:
    if not isinstance(hold, dict) or not isinstance(hold.get("roles"), list):
        raise Conflict(
            f"ext[{HOLD_EXT_KEY!r}] must be an object {{roles: [<role>, …], by, reason, at}} — "
            f"got {type(hold).__name__}"
        )
    if not all(isinstance(r, str) and r.strip() for r in hold["roles"]):
        raise Conflict(f"ext[{HOLD_EXT_KEY!r}].roles must be a list of non-empty role names")


def _held(hold: Mapping[str, Any], role: str) -> bool:
    return any(bare_role(r) == bare_role(role) for r in hold["roles"])


def _refusal(hold: Mapping[str, Any], role: str) -> Conflict:
    """The one message a model reads when it runs into a hold — who, since when, and why."""
    return Conflict(
        f"refused: {bare_role(role)} is held on this card by {hold.get('by', 'unknown')} since "
        f"{hold.get('at', 'unknown')} ({hold.get('reason', 'no reason recorded')}) — only a "
        f"human (human:*) can lift it: assign the role yourself, or patch ext[{HOLD_EXT_KEY!r}]. "
        f"An agent may not assign, hand off to, or claim as a held role, and may not remove "
        f"the hold."
    )


def refuse_held_role(card: Card, role: str, actor: str | None) -> None:
    """Raise if `role` is held on `card` and `actor` is not a human."""
    hold = hold_of(card.ext)
    if hold is None or is_human(actor) or not _held(hold, role):
        return
    raise _refusal(hold, role)


def enforce_hold(old: Card, patch: CardPatch, actor: str | None) -> CardPatch:
    """The hold's rules for one `update_card`. Returns the patch to apply — amended when a human's
    assignment lifts a role, unchanged otherwise — or raises."""
    if _INTERNAL.get():
        return patch
    human = is_human(actor)
    before = hold_of(old.ext)

    touches_hold = patch.ext is not None and HOLD_EXT_KEY in patch.ext
    if touches_hold:
        assert patch.ext is not None
        after = hold_of({HOLD_EXT_KEY: patch.ext[HOLD_EXT_KEY]})
        if before is not None and not human:
            for role in before["roles"]:
                if after is None or not _held(after, role):
                    raise Conflict(
                        f"refused: this patch would lift the hold on {bare_role(role)} "
                        f"(set by {before.get('by', 'unknown')}: "
                        f"{before.get('reason', 'no reason recorded')}) — only a human (human:*) "
                        f"can lift a hold. An agent may only add roles to it."
                    )
        before = after  # the same patch may lift and assign — judge the assignment on the result

    if patch.assignees is None or before is None:
        return patch
    if not human:
        for role in patch.assignees:
            if _held(before, role):
                raise _refusal(before, role)
    if touches_hold:
        return patch
    # a human assigned a held role without touching the hold: the assignment lifts that role
    assigned = {bare_role(a) for a in patch.assignees}
    remaining = [r for r in before["roles"] if bare_role(r) not in assigned]
    if len(remaining) == len(before["roles"]):
        return patch
    lifted: dict[str, Any] | None = {**before, "roles": remaining} if remaining else None
    return patch.model_copy(update={"ext": {**(patch.ext or {}), HOLD_EXT_KEY: lifted}})
