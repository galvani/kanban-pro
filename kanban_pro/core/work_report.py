"""Structured work-report helpers.

``ext.work_report`` is the current, concise task state for humans and workers.
The changelog is the audit trail; do not turn the report itself into an append-only
log.

**Versioning (``_v``).** ``ext`` is a bag with independent writers — kanban-pro owns
``work_report``/``kanban_pro.*``, adapters own their own namespace, the dispatcher owns
``work``. So a version cannot describe the whole blob; each structured namespace carries
its own, *inside itself*, so the version travels with the data when it is copied or
exported. Convention for every kanban-pro-owned namespace:

- ``_v`` is the format version. Underscore-prefixed keys are reserved metadata, never
  content (cf. the injected ``_claim``/``_last_comment``); a section may not be named
  with a leading underscore.
- **Missing ``_v`` means version 1** — the shape that existed before versioning. Readers
  migrate on read; writers stamp the current version.
- A report written by a NEWER version than this code understands is **refused for
  writing**, not silently rewritten: old code must not clobber a format it cannot
  represent. Reads still pass it through.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from kanban_pro.core.changelog import ChangeEvent
from kanban_pro.core.protected import HOLD_EXT_KEY, hold_of, internal_write
from kanban_pro.domain import Card, CardPatch, Comment
from kanban_pro.ports import Conflict, KanbanBackend

from .actor_policy import unwrap
from .human_gates import refuse_agent_closing
from .recording import ATTENTION_EXT_KEY, RecordingBackend

WORK_REPORT_EXT_KEY = "work_report"

#: Format version stamped into every report we write. Bump ONLY together with a
#: migration step in `_migrate_report`.
WORK_REPORT_VERSION = 1
#: Reserved metadata key holding the format version (see module docstring).
VERSION_KEY = "_v"

LIST_SECTIONS = frozenset({"questions", "findings", "plan", "needs", "analysis_log", "checks"})
# `estimate` (2026-08-17): one object per card — size/working_set/effort/confidence/
# calibration/ticket_estimate. Verde's prepare roles are gated on filing it
# (ext.work.report_required), which is how its absence from this vocabulary surfaced:
# the gate demanded a section record_work_report refused to accept.
#
# `reproduction` (2026-08-19): THE SAME FAULT, SECOND TIME. Verde's prepare-bugfix role
# requires it (library/agents/prepare/agent.yaml) and six airstop cards sat blocked on
# "missing: reproduction" — a section no agent could ever have filed. Twice is a class,
# not an accident, so finish.py now refuses an impossible contract outright instead of
# reporting it as the worker's failure; see _required_sections there.
SINGLETON_SECTIONS = frozenset(
    {"about", "handoff", "verdict", "estimate", "reproduction", "intent"}
)
INTENT_KINDS = frozenset({"bug", "implement", "general", "find-out"})
INTENT_MAX_CHARS = 1200
INTENT_MAX_PARAGRAPHS = 2
VALID_SECTIONS = LIST_SECTIONS | SINGLETON_SECTIONS
VALID_OPS = frozenset({"upsert", "replace", "remove"})

WORK_REPORT_SCHEMA: dict[str, object] = {
    "description": (
        "Current structured card state. History lives in the kanban-pro changelog via "
        "work_report.updated events."
    ),
    "version": WORK_REPORT_VERSION,
    "metadata_keys": {
        VERSION_KEY: (
            f"int — format version of this report (current: {WORK_REPORT_VERSION}); absent "
            "means 1. Underscore-prefixed keys are reserved metadata, never sections."
        )
    },
    "sections": {
        "about": "object|string — what this card is about; replace as current truth changes",
        "questions": (
            "list[{id, text, status: open|answered|canceled|none, for_actor?, url?, options?, "
            "asked_by?, context?, answer?, answered_by?, answered_at?}] — `for_actor: "
            "human:<name>` names someone OUTSIDE the board and `url` is where that person was "
            "actually asked (a comment or note that @mentions them, a message to them); a "
            "waiting lane refuses a card without both. An entry with no answer and no closing "
            "status is OPEN, and an open question BLOCKS the card in the dashboard by itself, "
            "flag or no flag. File one only when you are actually waiting on an answer; a "
            "status note belongs in `about` or `analysis_log`, or here with status 'none'. "
            "A non-empty `answer` stores the item as `answered` whatever status came with it; "
            "any other status is refused. An answered question's `text` is frozen — a "
            "follow-up is a NEW question with a new id. "
            "`options`: list of choices when the question is a choice — notifiers render them "
            "numbered, so an answer may name one by number. Each entry is EITHER a plain str "
            "label, OR an object {label: str, then?: str, action?: str} — `then` is one "
            "plain-words line of "
            'what picking that option sets in motion (e.g. "prepare re-runs and creates the '
            'build card; the estimate approval is your next ask"). Use the object form whenever '
            "an option has a consequence worth naming; a bare label otherwise. Mixed lists (some "
            "str, some object) are fine — nothing here normalises one shape into the other. "
            "`action` is for the orchestrator that carries a person's pick out (e.g. `approve`, "
            "`rearm:<role>`); the board stores it and acts on nothing itself. "
            "An OPEN question addressed to Jan (`for_actor` human:jan, bare human, or unset) "
            "is refused without a non-empty `context` — what it is, why it is needed, what the "
            "answer unblocks — and without at least one option carrying `then`."
        ),
        "findings": (
            "list[{id, summary, verdict?, fix?, severity?, evidence?, status?}] — one item per "
            "thing reported or established. `summary`: a short label a reader scans (a few words). "
            "`verdict`: confirmed | not-a-bug | disputed | unverified | fixed | wont-fix — what "
            "the examination concluded about the report; any other value is refused. `fix`: one "
            "line, "
            "the proposed solution. `evidence`: the file:line, command or observation that proves "
            "the verdict. A bare `text` still records, but the board shows it as an unlabelled "
            "paragraph."
        ),
        "plan": "list[{id, text, status: todo|doing|done|blocked, owner?, evidence?}]",
        "needs": (
            "list[{id, text, status: open|resolved|known, needed_from?, url?, context?, "
            "resolution?}] — "
            "`needed_from: human:<name>` plus `url` (where they were asked, mentioning them) is "
            "what lets a card enter a waiting lane; a "
            "non-empty `resolution`, or any of done|closed|satisfied|resolved, stores the item "
            "as `resolved`; `known` (met by whoever picks it up, not by a person) stays `known` "
            "and counts as closed; any other status is refused. Only `open` (or no status) "
            "waits on someone. An open need on Jan (`needed_from` human:jan, bare human, or "
            "unset) is refused without a non-empty `context` — what it is, why it is needed, "
            "what it unblocks."
        ),
        "analysis_log": (
            "bounded list[{id, text, at?, actor?}] of meaningful milestones, not every edit"
        ),
        # NOT the verification gate. Two things are called "checks" and confusing them shipped a
        # bug (AIR-2915): this section is narrative, `Card.checks` is what actually gates a lane.
        "checks": (
            "list[{id, name, status, evidence?}] — NARRATIVE notes about verification. This is "
            "NOT the gate: nothing reads it to decide whether a card may advance. The gate is "
            "Card.checks — declare_checks / record_check_result. Writing a 'pass' here proves "
            "nothing and blocks nothing."
        ),
        "verdict": "object|string — current review/result verdict",
        "handoff": "object|string — artifacts, next actor, branch/worktree, final outcome",
        "estimate": (
            "object|string — one per card: {size: S|M|L, working_set, effort: {prepare_min, "
            "chain_min, chain_runs, attention_min, reserve_min, reserve_pct, remaining_min, "
            "total_min}, confidence: high|medium|low, calibration, ticket_estimate}. Every "
            "figure is minutes under `effort`, one key each; a figure filed under another "
            "spelling (`chain_minutes`, `effort_chain_min`, `effort_minutes: {chain}`) is stored "
            "under the key named here. Prose fields stay as written."
        ),
        "reproduction": (
            "object|string — how the bug was made to happen: the steps, what was expected, what "
            "actually occurred, and where the artifacts live (the board stores no files, so "
            "reference screenshots and logs by path). 'Could not reproduce' belongs here too, "
            "with what was tried — an empty section reads as nobody having looked."
        ),
    },
    "write_rules": [
        "Use record_work_report; never rewrite the whole ext.work_report blob by hand.",
        "List sections are upserted by stable item id. An item with no id gets one derived "
        "from its content — supply your own only when you mean to revise that item later.",
        "A list item may be a plain string; it is stored as {text: <it>}. Prefer the shape "
        "you can emit correctly over the richest one you can nearly emit.",
        "Singleton sections are replaced as current state.",
        "Every successful write emits a work_report.updated changelog event.",
        "Use raise_attention only as the signal; put actual questions in questions[].",
    ],
}


def _normalise_report(raw: object) -> dict[str, Any]:
    return deepcopy(raw) if isinstance(raw, dict) else {}


def report_version(report: Mapping[str, Any]) -> int:
    """The report's format version. Absent `_v` == 1 (the pre-versioning shape)."""
    raw = report.get(VERSION_KEY, 1)
    return raw if isinstance(raw, int) and raw >= 1 else 1


def _migrate_report(report: dict[str, Any]) -> dict[str, Any]:
    """Bring a stored report up to WORK_REPORT_VERSION, in place of the caller's copy.

    Only ever called on the write path: a newer report is refused rather than downgraded,
    because this code cannot represent a format it has never seen and would silently drop
    whatever it doesn't recognise.
    """
    version = report_version(report)
    if version > WORK_REPORT_VERSION:
        raise Conflict(
            f"work_report is format v{version}; this kanban-pro understands "
            f"v{WORK_REPORT_VERSION} — refusing to overwrite it. Upgrade kanban-pro."
        )
    # v1 is the current shape; future bumps chain their migrations here, e.g.
    #   if version < 2: report = _v1_to_v2(report); version = 2
    if isinstance(report.get("estimate"), dict):
        report["estimate"] = canonical_estimate(report["estimate"])
    report[VERSION_KEY] = WORK_REPORT_VERSION
    return report


#: One estimate figure per concept, matched by concept and unit: `chain_min`, `effort_chain_min`
#: and `chain_minutes` are one number. A container named for the unit (`effort_minutes:
#: {chain: 55}`) lends it to bare keys.
_EFFORT_FIELDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "prepare_min",
        re.compile(r"^(prepare|spent|already_spent|spent_so_far)_min(utes)?(_spent)?$"),
    ),
    ("chain_min", re.compile(r"^chain_min(utes)?$")),
    ("chain_runs", re.compile(r"^chain_(worker_)?runs$")),
    ("attention_min", re.compile(r"^attention_min(utes)?$")),
    ("reserve_min", re.compile(r"^reserve_min(utes)?$")),
    ("reserve_pct", re.compile(r"^reserve_(pct|percent)$")),
    ("remaining_min", re.compile(r"^(remaining|remaining_forward|still_ahead|ahead)_min(utes)?$")),
    ("total_min", re.compile(r"^(total_)?min(utes)?$")),
)
_EFFORT_CONTAINERS = ("effort", "effort_minutes", "effort_min")
_UNIT_SUFFIX = re.compile(r"_(min|minutes|pct|percent|runs)$")
_NUMBER = re.compile(r"^-?\d+(\.\d+)?$")


def _effort_number(value: object) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str) and _NUMBER.match(value.strip()):
        number = float(value)
        return int(number) if number.is_integer() else number
    return None


def canonical_estimate(estimate: object) -> object:
    """The stored shape of an `estimate`: every effort figure under `effort`, one spelling each.

    A key naming no known figure, or carrying no readable number, stays where it was.
    """
    if not isinstance(estimate, dict):
        return estimate
    if estimate.get("effort") is not None and not isinstance(estimate["effort"], dict):
        return estimate
    figures: dict[str, int | float] = {}

    def take(obj: Mapping[str, object], unit_in_container: bool) -> dict[str, Any]:
        rest: dict[str, Any] = {}
        for key, value in obj.items():
            k = key[len("effort_") :] if key.startswith("effort_") else key
            if unit_in_container and not _UNIT_SUFFIX.search(k):
                k = f"{k}_min"
            field = next((f for f, pat in _EFFORT_FIELDS if pat.match(k)), None)
            number = _effort_number(value) if field else None
            if field is None or number is None:
                rest[key] = value
            elif field not in figures:
                figures[field] = number
        return rest

    leftovers: dict[str, Any] = {}
    for name in _EFFORT_CONTAINERS:
        container = estimate.get(name)
        if isinstance(container, dict):
            leftovers.update(take(container, unit_in_container=name != "effort"))
    top = {
        k: v for k, v in estimate.items() if not (k in _EFFORT_CONTAINERS and isinstance(v, dict))
    }
    kept = take(top, unit_in_container=False)
    effort = {**{f: figures[f] for f, _ in _EFFORT_FIELDS if f in figures}, **leftovers}

    out: dict[str, Any] = {}
    placed = not effort
    for key, value in estimate.items():
        if key in _EFFORT_CONTAINERS and isinstance(value, dict):
            if not placed:
                out["effort"] = effort
                placed = True
            continue
        if key in kept:
            out[key] = value
    if not placed:
        out["effort"] = effort
    return out


def _normalise_item(item: Mapping[str, object] | str) -> dict[str, Any]:
    """One report item in whichever shape the caller could actually produce.

    A bare string becomes `{"text": <it>}`. That exists because the depth of a section
    item is what small models fail on: asked for `[{"id": …, "text": …}]` they emit
    mangled JSON (keys re-quoted inside their own values) and then retry the identical
    broken call forever, because a malformed argument reads the same as a rejected one.
    A list of sentences is a shape they can hit, and the UI renders `text` already.
    """
    if isinstance(item, str):
        if not item.strip():
            raise Conflict("work_report item is an empty string — there is nothing to record")
        return {"text": item.strip()}
    if isinstance(item, Mapping):
        return dict(item)
    raise Conflict("work_report item must be an object or a string")


def _item_id(item: Mapping[str, object]) -> str:
    """The upsert key for a list item, DERIVED from its content when the caller gave none.

    Derived rather than random so the operation stays idempotent: the same finding sent
    twice updates one row instead of appending a second. The cost is that an item whose
    text later changes lands as a new row — an author who needs to revise one by id must
    supply that id, exactly as before. Refusing instead (which is what this did) cost a
    signals worker 210 identical retries and lost the analysis it was carrying.
    """
    raw = item.get("id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    seed = json.dumps({k: v for k, v in item.items() if k != "id"}, sort_keys=True, default=str)
    return "auto-" + hashlib.sha1(seed.encode()).hexdigest()[:10]


def normalise_section(section: str) -> str:
    """A section name with its own quoting stripped off.

    A model that cannot emit clean nested JSON puts the quotes INSIDE the key, so the
    section arrives as `'"findings"'` and is refused with *unknown work_report section
    '"findings"'; expected one of [..., 'findings', ...]* — an error that names the right
    answer in its own list while the caller cannot see what differs. One signals run read
    that message 189 times over 53 minutes and re-sent the identical key every time. No
    real section name contains a quote, so taking them off costs nothing and ends the loop.
    """
    return str(section).strip().strip("\"'").strip()


#: statuses that mean a question no longer awaits anyone. Mirrors the dashboard's
#: QUESTION_CLOSED (api/board.html) — the two must agree or the UI blocks on a question the
#: server considers closed. A question with NO status is open: that is the shape agents write.
QUESTION_CLOSED = frozenset({"none", "answered", "canceled", "cancelled", "resolved"})
QUESTION_STATUSES = frozenset({"open"}) | QUESTION_CLOSED
#: `known` is a need anyone can meet, so it is closed for open-ness but kept apart from
#: `resolved` (which says a person supplied it). Mirrors NEED_CLOSED in api/board.html.
NEED_RESOLVED = frozenset({"done", "closed", "satisfied", "resolved"}) | QUESTION_CLOSED
NEED_CLOSED = NEED_RESOLVED | {"known"}
FINDING_VERDICTS = frozenset(
    {"confirmed", "not-a-bug", "disputed", "unverified", "fixed", "wont-fix"}
)
NEED_STATUSES = frozenset({"open"}) | NEED_CLOSED
# A need that opens with a closed word but carries no closed status is closed only in prose;
# the board reads the status and would page a human for it.
_PROSE_CLOSED = re.compile(r"^\W*(resolved|satisfied|done|closed)\b", re.IGNORECASE)
# A need that says there is none — "none — all checks passed", "nothing", "n/a" — is an agent
# filling the section, not an ask; stored open, it put a blank item on Jan's desk.
# Mirrors NOTHING_NEEDED in api/board.html.
_NOTHING_NEEDED = re.compile(
    r"^\W*(none|nothing|n/a|no (open )?needs?|nothing (is )?needed)"
    r"(\W*$|\s*[—–:;.,(]|\s+-|\s+needed\b)",
    re.IGNORECASE,
)


def _status_of(row: Mapping[str, object]) -> str:
    return str(row.get("status") or "").strip().lower()


def _is_jan(addressee: object) -> bool:
    return str(addressee or "").strip().lower() in ("", "human", "human:jan")


def _refuse_bare_ask_to_jan(section: str, row: Mapping[str, object]) -> None:
    """An open ask on Jan must carry what he needs to decide it without opening the card."""
    if section == "questions":
        if not _is_jan(row.get("for_actor")) or _status_of(row) not in ("", "open"):
            return
    elif not _is_jan(row.get("needed_from")) or _status_of(row) not in ("", "open"):
        return
    missing = []
    if not str(row.get("context") or "").strip():
        missing.append(
            "`context` — a non-empty string saying what this is, why it is needed and what "
            "the answer unblocks, in plain words, glossing any id or internal term"
        )
    if section == "questions":
        options = row.get("options")
        if not isinstance(options, list) or not any(
            isinstance(o, Mapping) and str(o.get("then") or "").strip() for o in options
        ):
            missing.append(
                '`options` with at least one {"label": ..., "then": ...} — `then` is one '
                "plain-words line of what picking that option causes"
            )
    if missing:
        kind = "question" if section == "questions" else "need"
        raise Conflict(
            f"{kind} {row.get('id')!r} is an open ask to Jan and is missing "
            + "; and ".join(missing)
            + ". Add it to this item and send it again (addressing it to someone else, or "
            "closing it as answered/canceled/resolved, is not refused)"
        )


def _canonical_row(section: str, old: Mapping[str, object], row: dict[str, Any]) -> dict[str, Any]:
    """The stored shape of a questions/needs row: closed-shaped content closes the status."""
    status = _status_of(row)
    if section == "questions":
        if status and status not in QUESTION_STATUSES:
            raise Conflict(
                f"question {row.get('id')!r}: unknown status {row['status']!r}; expected one "
                f"of {sorted(QUESTION_STATUSES)}"
            )
        if (old.get("answer") or _status_of(old) == "answered") and any(
            str(row.get(k, "")) != str(old.get(k, "")) for k in ("text", "question")
        ):
            raise Conflict(
                f"answered question {row.get('id')!r} may not be reworded; add a new "
                "question with a new id"
            )
        if row.get("answer") and status not in QUESTION_CLOSED:
            status = "answered"
    elif section == "findings":
        verdict = str(row.get("verdict") or "").strip().lower().replace("_", "-").replace(" ", "-")
        if verdict and verdict not in FINDING_VERDICTS:
            raise Conflict(
                f"finding {row.get('id')!r}: unknown verdict {row['verdict']!r}; expected one "
                f"of {sorted(FINDING_VERDICTS)}"
            )
        if verdict:
            row["verdict"] = verdict
        return row
    elif section == "needs":
        if status and status not in NEED_STATUSES:
            raise Conflict(
                f"need {row.get('id')!r}: unknown status {row['status']!r}; expected one "
                f"of {sorted(NEED_STATUSES)}"
            )
        if row.get("resolution") or status in NEED_RESOLVED:
            status = "resolved"
        elif status in ("", "open") and _NOTHING_NEEDED.match(str(row.get("text") or "")):
            status = "none"
        elif status in ("", "open") and _PROSE_CLOSED.match(str(row.get("text") or "")):
            raise Conflict(
                f"need {row.get('id')!r} says it is closed in its text but its status is open; "
                "set status: resolved (with the evidence in `resolution`) or known — the board "
                "reads the status, not the prose, and an open need pages a human"
            )
    else:
        return row
    if status:
        row["status"] = status
    _refuse_bare_ask_to_jan(section, row)
    return row


def _merge_section(
    report: dict[str, Any], section: str, op: str, item: Mapping[str, object] | str
) -> tuple[dict[str, Any], str | None]:
    item = _normalise_item(item)
    section = normalise_section(section)
    if section.startswith("_"):
        raise Conflict(f"work_report section {section!r} is reserved (underscore = metadata)")
    if section not in VALID_SECTIONS:
        raise Conflict(f"unknown work_report section {section!r}")
    if op not in VALID_OPS:
        raise Conflict(f"unknown work_report op {op!r}; expected {sorted(VALID_OPS)}")

    merged = deepcopy(report)
    if section in SINGLETON_SECTIONS:
        if op == "remove":
            merged.pop(section, None)
        else:
            value = deepcopy(dict(item))
            merged[section] = canonical_estimate(value) if section == "estimate" else value
        return merged, None

    item_id = _item_id(item)
    # The id is STAMPED onto the row, not just used to find it: a derived id that never
    # reached storage made every re-send append a second copy, because the next lookup
    # had nothing to match on.
    item = {**deepcopy(dict(item)), "id": item_id}
    current = merged.get(section)
    rows = deepcopy(current) if isinstance(current, list) else []
    idx = next(
        (i for i, row in enumerate(rows) if isinstance(row, dict) and row.get("id") == item_id),
        None,
    )
    if op == "remove":
        if idx is not None:
            rows.pop(idx)
    elif idx is None:
        rows.append(_canonical_row(section, {}, item))
    else:
        old = rows[idx] if isinstance(rows[idx], dict) else {}
        rows[idx] = _canonical_row(section, old, {**old, **item})
    merged[section] = rows
    return merged, item_id


def _stamp_intent(item: Mapping[str, object], card: Card, actor: str | None) -> dict[str, Any]:
    text = item.get("text")
    text = text.strip() if isinstance(text, str) else ""
    if not text:
        raise Conflict(
            "intent needs a non-empty `text`: what Jan wants and why, then what done means"
        )
    if len(text) > INTENT_MAX_CHARS:
        raise Conflict(
            f"intent `text` is {len(text)} characters; the limit is {INTENT_MAX_CHARS}. "
            "Say it in two short paragraphs."
        )
    paragraphs = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paragraphs) > INTENT_MAX_PARAGRAPHS:
        raise Conflict(
            f"intent `text` has {len(paragraphs)} paragraphs; the limit is {INTENT_MAX_PARAGRAPHS} "
            "(separated by a blank line)."
        )
    out: dict[str, Any] = {"text": text}
    kind = item.get("kind")
    if kind is not None:
        if kind not in INTENT_KINDS:
            raise Conflict(
                f"intent `kind` {kind!r} is not valid; use one of {sorted(INTENT_KINDS)}"
            )
        out["kind"] = kind
    if "changed_since_confirmed" in item:
        out["changed_since_confirmed"] = bool(item["changed_since_confirmed"])
    if actor:
        out["by"] = actor
    out["at"] = datetime.now(UTC).isoformat()
    out["description_sha"] = hashlib.sha256((card.description or "").encode()).hexdigest()
    return out


def _refuse_overwriting_a_human_answer(
    report: Mapping[str, object], item: Mapping[str, object], op: str, actor: str
) -> None:
    """A person's answer is the only one the wake acts on; an agent re-filing it in its own
    name turns it into an answer nobody acts on."""
    if actor.startswith("human:"):
        return
    rows = report.get("questions")
    item_id = _item_id(item)
    old = (
        next((r for r in rows or [] if isinstance(r, dict) and r.get("id") == item_id), None)
        if isinstance(rows, list)
        else None
    )
    if not old or not str(old.get("answered_by") or "").startswith("human:"):
        return
    if op == "remove" or any(
        k in item and str(item.get(k) or "") != str(old.get(k) or "")
        for k in ("answer", "answered_by", "status")
    ):
        raise Conflict(
            f"question {item_id!r} was answered by {old['answered_by']} "
            f"({str(old.get('answer') or '').strip()!r}); an agent may not re-answer, re-attribute "
            "or remove it. Act on that answer, or ask a new question with a new id"
        )


async def record_work_report(
    backend: KanbanBackend,
    card_id: str,
    section: str,
    item: Mapping[str, object] | str,
    *,
    op: str = "upsert",
    idempotency_key: str | None = None,
) -> Card:
    """Update one work_report section/item and record a dedicated audit event."""
    item = _normalise_item(item)
    rec = unwrap(backend, RecordingBackend)
    if rec and idempotency_key:
        if hit := await rec.dedupe.get("work_report", idempotency_key):
            return Card.model_validate_json(hit)

    card = await backend.get_card(card_id)
    report = _migrate_report(_normalise_report(card.ext.get(WORK_REPORT_EXT_KEY)))
    if normalise_section(section) == "intent" and op != "remove":
        item = _stamp_intent(item, card, rec.actor if rec else None)
    if normalise_section(section) == "questions" and rec:
        _refuse_overwriting_a_human_answer(report, item, op, rec.actor)
    updated_report, item_id = _merge_section(report, section, op, item)
    # section-at-a-time upsert is the only sanctioned writer of the report (core/protected.py)
    with internal_write():
        updated = await backend.update_card(
            card_id, CardPatch(ext={WORK_REPORT_EXT_KEY: updated_report})
        )

    if rec:
        await rec.changelog.append(
            ChangeEvent(
                actor=rec.actor,
                entity="work_report",
                entity_id=card_id,
                op="updated",
                data={"card_id": card_id, "section": section, "op": op, "item_id": item_id},
            )
        )
        if idempotency_key:
            await rec.dedupe.put("work_report", idempotency_key, updated.model_dump_json())
    return updated


def open_questions(card: Card) -> list[dict[str, Any]]:
    """The report's questions still awaiting an answer (the thing that blocks the card)."""
    report = _normalise_report(card.ext.get(WORK_REPORT_EXT_KEY))
    rows = report.get("questions")
    if not isinstance(rows, list):
        return []
    return [
        q
        for q in rows
        if isinstance(q, dict)
        and not q.get("answer")
        and str(q.get("status") or "").lower() not in QUESTION_CLOSED
        and (q.get("question") or q.get("text"))
    ]


async def cancel_work_report_question(
    backend: KanbanBackend,
    card_id: str,
    question_id: str,
    reason: str | None = None,
    *,
    author: str | None = None,
) -> Card:
    """Close a question that will never be answered — it is moot, or it was never a question.

    Distinct from answering: an open question BLOCKS the card in the dashboard on its own
    (the banner synthesises a block from it, flag or no flag), so a status note filed in the
    `questions` section parks the card forever. Cancelling closes it honestly, without
    fabricating an answer nobody gave.
    """
    rec = unwrap(backend, RecordingBackend)
    actor = author or (rec.actor if rec else "human:jan")
    return await record_work_report(
        backend,
        card_id,
        "questions",
        {
            "id": question_id,
            "status": "canceled",
            "answered_by": actor,
            **({"cancel_reason": reason} if reason else {}),
        },
        op="upsert",
    )


async def _resolve_needs_naming(
    backend: KanbanBackend, card: Card, question_id: str, answer: str, actor: str
) -> Card:
    """An open need on a person that names the question just answered is that answer."""
    report = (card.ext or {}).get(WORK_REPORT_EXT_KEY) or {}
    needs = report.get("needs") if isinstance(report, dict) else None
    pattern = re.compile(rf"(?<![\w-]){re.escape(question_id)}(?![\w-])")
    for need in needs or []:
        if not isinstance(need, dict) or str(need.get("status") or "open") != "open":
            continue
        who = str(need.get("needed_from") or "")
        if who and not who.startswith("human:"):
            continue
        if not pattern.search(str(need.get("text") or "")):
            continue
        card = await record_work_report(
            backend,
            card.id,
            "needs",
            {
                **need,
                "status": "resolved",
                "resolution": f"answered on {question_id} by {actor}: {answer}",
            },
            op="upsert",
        )
    return card


async def answer_work_report_question(
    backend: KanbanBackend,
    card_id: str,
    question_id: str,
    answer: str,
    *,
    author: str | None = None,
    answered_at: str | None = None,
    hold_roles: list[str] | None = None,
) -> Card:
    """Answer one structured question and mirror the answer as a normal comment.

    `hold_roles` turns the answer into a dispatch hold on those roles (`ext["kanban_pro.hold"]`,
    reason `"<question id>: <answer>"`) — the orchestrator's path right after a human decides
    "drop review": the decision then REFUSES the reassignment instead of merely being on record.
    """
    rec = unwrap(backend, RecordingBackend)
    actor = author or (rec.actor if rec else "human:jan")
    await refuse_agent_closing(
        backend, await backend.get_card(card_id), actor, what="answer_work_report_question"
    )
    answered_at = answered_at or datetime.now(UTC).isoformat(timespec="seconds")
    card = await record_work_report(
        backend,
        card_id,
        "questions",
        {
            "id": question_id,
            "status": "answered",
            "answer": answer,
            "answered_by": actor,
            "answered_at": answered_at,
        },
        op="upsert",
    )
    await backend.add_comment(
        Comment(card_id=card_id, author=actor, body=f"Answer to {question_id}: {answer}")
    )
    if hold_roles:
        # Widens an existing hold rather than replacing it — that is the only shape of hold
        # write the guard lets an agent make, so this path never depends on who is asking.
        existing = hold_of(card.ext)
        roles = list(existing["roles"]) if existing else []
        roles += [r.strip() for r in hold_roles if r.strip() and r.strip() not in roles]
        hold = {
            "roles": roles,
            "by": actor,
            "reason": f"{question_id}: {answer}",
            "at": answered_at,
        }
        card = await backend.update_card(card_id, CardPatch(ext={HOLD_EXT_KEY: hold}))

    # AN ANSWER RETRACTS THE ASK. Recording the answer and clearing the "needs a person"
    # flag used to be two separate writes and only the first was automatic, so a card
    # answered while sitting in `blocked` kept a flag demanding the decision that had just
    # been made. A board auto-clears attention only on arrival in a resting lane, and
    # `blocked` is deliberately not one — so nothing ever retracted it and the card stayed
    # halted on a question with an answer written on it. (LETU-361, 2026-08-31: Jan
    # answered on Slack, the flag stood, and the next reader could not tell the card was
    # decided. LETU-348 had bounced into that lane four times carrying an attention whose
    # own text ended "No response needed.")
    #
    card = await _resolve_needs_naming(backend, card, question_id, answer, actor)

    # Only a flag WAITING ON A PERSON is retracted. One addressed to another agent means
    # something else went wrong — a stalled run, a dead environment — and answering a
    # question does not resolve it.
    if rec is not None:
        attention = (card.ext or {}).get(ATTENTION_EXT_KEY)
        if isinstance(attention, dict):
            target = attention.get("for")
            if target is None or str(target).startswith("human:"):
                card = await rec.clear_attention(card_id, resolution=f"answered: {question_id}")
    return card
