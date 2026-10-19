"""HTTP API + on-demand web UI (the SECONDARY interface, SPEC decision 5).

Started ONLY explicitly via `kanban-pro-ui` — never by default (Jan's rule: any UI is
optional and on-demand). The browser is PUSH-fed (Jan's rule #2): one REST snapshot at
load, then Server-Sent Events projected off the core change-log — no client polling
loops. Same-process writes push instantly (ChangeLog wakeup); writes from other
processes sharing the store surface within the SSE re-check window (~2s).

Thin like every interface: all behavior lives in core; routes just translate HTTP.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from pydantic import BaseModel, Field

from kanban_pro import __version__, core
from kanban_pro.adapters import native
from kanban_pro.api.states import (
    STATE_EXT_KEY,
    StateContext,
    dispatch_lanes,
    manifest_path,
    read_why,
)
from kanban_pro.auth import (
    COOKIE_NAME,
    KEYS_ENV,
    KeyRing,
    KeyRingError,
    PrincipalMiddleware,
    current_principal,
    default_keys_path,
)
from kanban_pro.config import ACTOR_ENV, PROFILE_ENV, build_backend, prefs_path
from kanban_pro.core import attachments as attachments_core
from kanban_pro.core import projects as projects_core
from kanban_pro.core import worklog as worklog_core
from kanban_pro.core import worklog_jira
from kanban_pro.core.card_state import tracker_key
from kanban_pro.core.checks import record_check_result
from kanban_pro.core.recording import ATTENTION_EXT_KEY, ATTENTION_HELD_EXT_KEY
from kanban_pro.core.spend import BoardSpendRow, CardSpend, board_spend, card_spend_with_progress
from kanban_pro.core.spend import history_path as spend_history_path
from kanban_pro.core.work_report import (
    WORK_REPORT_EXT_KEY,
    answer_work_report_question,
    cancel_work_report_question,
    open_questions,
    record_work_report,
)
from kanban_pro.domain import Attachment, Board, Card, CardPatch, Comment, RelationKind
from kanban_pro.ports import Conflict, KanbanBackend, KanbanError, NotFound, NotSupported
from kanban_pro.rpc import STATUS_BY_CODE, RpcRequest, encode_result, invoke, service_operations

logger = logging.getLogger("kanban_pro.api")

#: taxonomy -> HTTP lives in kanban_pro.rpc, which is also what the /rpc client decodes against.
#: Two copies would drift the moment a code was added, and the drift would be invisible.
_STATUS = STATUS_BY_CODE

_UI_FILE = Path(__file__).parent / "board.html"
#: animated agent status icons, one directory per THEME (see the /agents route).
#:   line/    — monochrome looping SVG, black-on-white; INLINED by the page, never <img>-embedded,
#:              so the UI can recolour its strokes to the agent's hue. Carries its own
#:              prefers-reduced-motion rule.
#:   animals/ — 128px 23-frame animated WebP, 5s, pre-coloured per role, last frame identical to
#:              the first so the loop is seamless. Raster: embedded as-is, never recoloured, and
#:              paired with a `-still` sibling because nothing can pause a decoding <img>.
_AGENTS_DIR = Path(__file__).parent / "agents"
#: the icon formats a theme may ship. Doubles as the extension whitelist for the route — an
#: extension that is not a key here never reaches the filesystem.
_ICON_MEDIA = {"svg": "image/svg+xml", "webp": "image/webp"}

# --- session-log serving (the "watch an agent work a card" feature) ---
#
# A card points at its agent's session log via ext.session.log (any agent kind may
# stamp it) or, for dispatcher-run cards, the older ext.work.log. The path is card
# data (agent-writable ext), so serving is guarded: only *.log / *.jsonl files under
# $HOME or the tmp dir — good enough for a localhost-only personal tool. A Claude Code
# transcript (.jsonl) is normalised into compact {ts, role, kind, text} entries so the
# browser doesn't have to know the transcript schema; a plain .log is served line-wise.

_LOG_SUFFIXES = (".log", ".jsonl")

#: A log appended to within this window is treated as LIVE. Liveness is the file's mtime and
#: nothing else: a claim can be held by an agent that died, and a heartbeat proves the runtime is
#: up, not that this session is producing anything. "Its log just moved" is the only claim the
#: server can actually stand behind — and it fails the safe way (a thinking agent reads quiet,
#: never a dead one reading live).
_SESSION_LIVE_S = 90.0

#: model-pro's request history. A run that has delegated to a subagent writes nothing to its
#: session log for as long as the subagent works, so the log's mtime alone reads a busy run as
#: dead; its model calls, tagged `verde/<role>#<card>#<run>`, are the liveness the log cannot give.
_AGENT_HEADING = re.compile(r'"content": "## (?:You are the |You are |The )?([^\\\n"]{3,60})')


def _model_calls(role: str, card_id: str, since: str | None) -> dict[str, Any] | None:
    """The last model call a session made, how many since it started, and which agent made it."""
    path = spend_history_path()
    if not path.exists():
        return None
    like = f"verde/{role}#{card_id}%"
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)
        try:
            row = db.execute(
                "SELECT ts, substr(messages_raw, 1, 400) FROM requests "
                "WHERE client_id LIKE ? ORDER BY id DESC LIMIT 1",
                (like,),
            ).fetchone()
            if row is None:
                return None
            count, out = db.execute(
                "SELECT count(*), coalesce(sum(completion_tokens), 0) FROM requests "
                "WHERE client_id LIKE ? AND ts >= ?",
                (like, since or ""),
            ).fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return None
    m = _AGENT_HEADING.search(row[1] or "")
    heading = m.group(1).strip() if m else ""
    return {
        "last_call": row[0],
        "calls": int(count),
        "out_tokens": int(out),
        "agent": heading if heading and heading.lower().endswith(" lead") else None,
    }


#: How long the browser keeps the key it was handed via `?key=`. A month, so the board is not
#: a re-authentication chore; re-visiting the `?key=` URL replaces it, and it is the only
#: credential store the page has.
_COOKIE_MAX_AGE = 30 * 24 * 3600


#: The board that holds what the outside world sent — a Jira assignment, a Slack line, a
#: Sentry mail — one card each, waiting in these lanes until somebody decides.
_SIGNALS_BOARD_ENV = "KANBAN_SIGNALS_BOARD"
_SIGNALS_BOARD_DEFAULT = "signals"
_SIGNAL_OPEN_LANES = ("new", "decide")
#: How the page reaches verde's `project suspend|unsuspend`; argv, split on whitespace.
_VERDE_CMD_ENV = "KANBAN_VERDE_CMD"
_VERDE_CMD_DEFAULT = f"{Path.home() / 'verde' / '.venv' / 'bin' / 'python'} -m verde.cli"
_REGISTRY_ENV = "KANBAN_PROJECTS_REGISTRY"
_REGISTRY_DEFAULT = Path.home() / ".agents" / "data" / "projects.json"
SIGNAL_KEYS_EXT_KEY = "kanban_pro.signal_keys"


def _registry_rows() -> list[dict[str, Any]]:
    path = Path(os.environ.get(_REGISTRY_ENV) or _REGISTRY_DEFAULT)
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    rows = raw.get("projects", []) if isinstance(raw, dict) else []
    return [r for r in rows if isinstance(r, dict)]


def _gitlab_path(repo: str) -> str:
    """`group/repo` of a checkout's origin remote, or ""."""
    try:
        got = subprocess.run(
            ["git", "-C", os.path.expanduser(repo), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    url = got.stdout.strip().removesuffix(".git")
    if got.returncode != 0 or not url:
        return ""
    parts = [p for p in url.replace(":", "/").split("/") if p]
    return "/".join(parts[-2:]) if len(parts) >= 2 else ""


def _registry_keys() -> dict[str, list[str]]:
    """Board id → the ticket keys the projects registry files under it."""
    out: dict[str, list[str]] = {}
    for proj in _registry_rows():
        if proj.get("board") is False:
            continue
        name, key = proj.get("name"), proj.get("jira_key")
        if isinstance(name, str) and isinstance(key, str):
            out.setdefault(name, []).append(key)
    return out


def _signal_tokens(board: Board, registry: Mapping[str, list[str]]) -> list[str]:
    """What names this board in a signal: its id, its name, the registry's ticket keys, and
    whatever `kanban_pro.signal_keys` on the board adds (a customer Jira key, a Slack channel)."""
    ext = board.ext if isinstance(board.ext, dict) else {}
    extra = ext.get(SIGNAL_KEYS_EXT_KEY)
    tokens = [board.id, board.name, *registry.get(board.id, [])]
    tokens += [t for t in (extra if isinstance(extra, list) else []) if isinstance(t, str)]
    return [t for t in tokens if t and t.strip()]


def _signal_matches(text: str, tokens: list[str]) -> bool:
    for tok in tokens:
        if tok.isupper() and tok.isalpha():  # a ticket key: AIR, DESIGNDEV — never a channel id
            if re.search(
                rf"\b{re.escape(tok)}-[A-Z0-9]+\b", text
            ):  # Sentry short ids: DISCUSSION-1Z
                return True
        elif re.search(rf"(?<![\w-]){re.escape(tok)}(?![\w-])", text, re.IGNORECASE):
            return True
    return False


def _signal_row(card: Card, lane_names: Mapping[str, str]) -> dict[str, Any]:
    ext = card.ext if isinstance(card.ext, dict) else {}
    raw_sig, raw_att = ext.get("estes.signal"), ext.get(ATTENTION_EXT_KEY)
    sig: dict[str, Any] = raw_sig if isinstance(raw_sig, dict) else {}
    att: dict[str, Any] = raw_att if isinstance(raw_att, dict) else {}
    lane = next((p.column_id for p in card.placements if p.column_id in lane_names), "")
    return {
        "id": card.id,
        "title": card.title,
        "lane": lane_names.get(lane, ""),
        "created_at": card.created_at.isoformat() if card.created_at else None,
        "source_kind": sig.get("source_kind"),
        "author": sig.get("author"),
        "subject": sig.get("subject"),
        "reason": att.get("reason"),
        "thread_id": sig.get("thread_id"),
    }


async def _attach_kinship(be: KanbanBackend, board_id: str, cards: list[Card]) -> None:
    """Stamp `_kin` on every card that is a parent or a child, for the board tiles.

    A parent and its children read as DUPLICATES on a board — the child is routinely the
    parent's own title with a "[BUILD]" prefix — so a board with a lot of breakdown looks like
    twice the work it is. The tile cannot tell them apart without knowing the kinship, and
    kinship lives only in the relations table (`ext.parent_card` exists on a handful of cards
    and agrees with that table nowhere, so it is not a source of truth).

    Reserved `_`-prefixed ext, like `_claim` and `_last_comment`: preview state for the browser,
    never persisted. Failure is silent and total — kinship is decoration, and a board that will
    not render is worse than one that renders without it.
    """
    try:
        relations = await be.list_relations_for_board(board_id)
    except Exception:
        # NotSupported (a backend with no bulk read) or anything else: no kinship, rather than
        # falling back to a per-card loop that costs 450 queries on this board.
        return
    on_board = {c.id for c in cards}
    kids: dict[str, list[str]] = {}
    parent_of: dict[str, str] = {}
    for rel in relations:
        # PARENT means `from` is the parent of `to`; CHILD is the same fact from the other side.
        parent, child = (
            (rel.from_card, rel.to_card)
            if rel.kind == RelationKind.PARENT
            else (rel.to_card, rel.from_card)
            if rel.kind == RelationKind.CHILD
            else (None, None)
        )
        if parent is None or child is None:
            continue
        kids.setdefault(parent, []).append(child)
        parent_of[child] = parent
    for card in cards:
        kin: dict[str, object] = {}
        if children := kids.get(card.id):
            # count only what is ON THIS BOARD — a tile promising "4 subcards" that shows three
            # is worse than saying three, and a child can be placed on another board entirely
            here = [c for c in children if c in on_board]
            kin["children"] = len(here)
            kin["children_total"] = len(children)
        if (parent := parent_of.get(card.id)) is not None:
            kin["parent"] = parent
            kin["parent_on_board"] = parent in on_board
        if kin:
            card.ext["_kin"] = kin


def _comment_preview(body: str, limit: int = 600) -> str:
    """Latest-comment preview for the card tile.

    The tile clamps this with CSS (two lines, own ellipsis), so the cap here only bounds the
    payload — it must comfortably exceed what two lines can hold at any column width. When the
    cap does bite, cut on a word and mark it: the old hard ``body[:120]`` ended mid-word with
    no ellipsis, which read as a rendering bug rather than a preview.
    """
    if len(body) <= limit:
        return body
    words = body[:limit].rsplit(maxsplit=1)
    return (words[0] if len(words) > 1 else body[:limit]) + "…"


#: A ticket key as every other system spells it: `AIR-2915`, `LETU-77`.
_TICKET_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]*-\d+)\b")


def _jan_minutes() -> dict[str, dict[str, int]] | None:
    """Jan's time per ticket from verde's worklog service: every day, with the confirmed share
    beside it, never summed with agent time. None when the service cannot be reached, which the
    board must show as unknown rather than as no time recorded."""
    worklog_url = os.environ.get("KANBAN_WORKLOG_URL", "http://127.0.0.1:8786")
    try:
        with urllib.request.urlopen(f"{worklog_url}/jan", timeout=2.0) as resp:
            raw = json.loads(resp.read().decode())
    except Exception:  # noqa: BLE001 — an unreachable worklog must not break the board
        return None
    return {
        str(k): {"confirmed": int(v.get("confirmed") or 0), "total": int(v.get("total") or 0)}
        for k, v in raw.items()
        if isinstance(v, dict)
    }


#: What a query token matching a given field is worth. An id or a ticket key is what you type
#: when you already KNOW which card you want, so it outranks everything else; a spec hit is the
#: last resort, because every long card mentions half the vocabulary of its board.
_HIT_ID = 1000
_HIT_TITLE_HEAD = 340  # ...and it starts the title — what a card is ABOUT leads its title
_HIT_TITLE_WORD = 300  # the token starts a word in the title — "auth" finds "auth policy"
_HIT_TITLE = 160  # ...anywhere in the title — "auth" finds "reauthorize"
_HIT_TAG = 90  # a label or an assignee
_HIT_PLACE = 50  # the board or the lane it sits in
_HIT_SPEC = 25


_TREE_MAX_NODES = 40


def _ticket_key(card: Card) -> str:
    """The key every OTHER system calls this work — the origin id, else one read off the title.

    Same rule the card panel headlines with (`board.html` openCard), deliberately: searching
    `AIR-2915` must find the card imported FROM that ticket and the card that merely names it
    in its title, because a human typing a key does not know which of the two they stored.
    """
    origin = (card.ext or {}).get("kanban_pro.origin")
    if isinstance(origin, Mapping) and origin.get("id"):
        return str(origin["id"])
    m = _TICKET_KEY_RE.search(card.title)
    return m.group(1) if m else ""


def _search_terms(query: str) -> list[tuple[str, re.Pattern[str]]]:
    """Query -> (token, word-start matcher) pairs. Compiled ONCE per request, not per card."""
    return [
        (t, re.compile(r"(?:^|[^0-9a-z])" + re.escape(t)))
        for t in {w for w in query.lower().split() if w}
    ]


def _match_card(
    card: Card,
    *,
    key: str,
    place: str,
    terms: list[tuple[str, re.Pattern[str]]],
) -> tuple[int, str] | None:
    """Score `card` against every term, or None if any term matches nothing.

    AND across terms, best-field within a term: "verde auth" means both words, wherever each
    lands. OR would rank a card matching one common word above the card matching both, which is
    exactly the pile you are already failing to search by eye.
    """
    ident = f"{card.id} {key}".lower()
    title = card.title.lower()
    tags = " ".join([*card.labels, *card.assignees]).lower()
    spec = (card.description or "").lower()
    total, best_field = 0, "title"
    best_score = -1
    for token, word in terms:
        if token in ident:
            hit, field = (_HIT_ID, "id")
        elif title.startswith(token):
            hit, field = (_HIT_TITLE_HEAD, "title")
        elif word.search(title):
            hit, field = (_HIT_TITLE_WORD, "title")
        elif token in title:
            hit, field = (_HIT_TITLE, "title")
        elif token in tags:
            hit, field = (_HIT_TAG, "tag")
        elif token in place:
            hit, field = (_HIT_PLACE, "place")
        elif token in spec:
            hit, field = (_HIT_SPEC, "spec")
        else:
            return None
        total += hit
        if hit > best_score:
            best_score, best_field = hit, field
    return total, best_field


def _spec_snippet(
    description: str, terms: list[tuple[str, re.Pattern[str]]], width: int = 110
) -> str:
    """A window of the spec around the first term that hit it — a spec-only match must SHOW why."""
    low = description.lower()
    for token, _ in terms:
        i = low.find(token)
        if i < 0:
            continue
        start = max(0, i - width // 3)
        text = " ".join(description[start : start + width].split())
        return ("…" if start else "") + text + ("…" if start + width < len(description) else "")
    return ""


def _session_sources(ext: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every session bound to a card, worker first, in the order the viewer should offer them.

    ONE resolver for what sessions exist, because the picker and the tail must never disagree:
    a chip you can click and then get a 404 — or a live session the picker doesn't list — is
    worse than no picker at all.
    """
    out: list[dict[str, Any]] = []
    raw_sess, raw_work = ext.get("session"), ext.get("work")
    sess: dict[str, Any] = raw_sess if isinstance(raw_sess, dict) else {}
    work: dict[str, Any] = raw_work if isinstance(raw_work, dict) else {}
    # dispatcher-run cards predate ext.session and only have ext.work.log
    if worker_log := (sess.get("log") or work.get("log")):
        row: dict[str, Any] = {
            "role": "worker",
            "log": worker_log,
            "kind": sess.get("kind"),
            "actor": sess.get("actor"),
            "runtime": sess.get("runtime"),
            # newer dispatcher entries stamp what the run actually served on; absent on
            # older cards, and the viewer degrades to not mentioning a model at all
            "model": sess.get("model") or work.get("model"),
            "where": sess.get("where") or work.get("where"),
        }
        for key in ("seconds_total", "runs"):
            if key in sess:
                row[key] = sess[key]
            elif key in work:
                row[key] = work[key]
        out.append(row)
    bound = ext.get("kanban_pro.sessions")
    for role, b in (bound if isinstance(bound, dict) else {}).items():
        if isinstance(b, dict) and b.get("log"):
            row2: dict[str, Any] = {
                "role": str(role),
                "log": b["log"],
                "kind": b.get("kind"),
                "actor": b.get("actor"),
                "runtime": b.get("runtime"),
                "model": b.get("model"),
                "where": b.get("where"),
                "at": b.get("at"),
            }
            for key in ("seconds_total", "runs", "state", "exit", "started_at", "ended_at"):
                if key in b:
                    row2[key] = b[key]
            out.append(row2)
    return out


def _session_path(raw: object) -> Path:
    """Resolve+guard a card-supplied log path. The path is agent-writable ext, so it is never
    trusted: only *.log / *.jsonl under $HOME or the tmp dir. See the module notes."""
    path = Path(str(raw)).expanduser().resolve()
    allowed = (Path.home().resolve(), Path(tempfile.gettempdir()).resolve())
    if path.suffix not in _LOG_SUFFIXES or not any(path.is_relative_to(b) for b in allowed):
        raise NotFound("linked log path refused")
    return path


def _brief(value: object, limit: int = 140) -> str:
    """One-line gist of a tool input / arbitrary value for the transcript view."""
    if isinstance(value, dict):
        # surface the fields that identify the action, else compact JSON
        for key in ("command", "file_path", "path", "pattern", "query", "url", "description"):
            field = value.get(key)
            if isinstance(field, str):
                return field[:limit]
        text = json.dumps(value, ensure_ascii=False)
    else:
        text = str(value)
    return text[:limit]


def _brief_result(content: object, limit: int = 240) -> str:
    """Flatten a tool_result content (str | list[block]) to a short preview."""
    if isinstance(content, list):
        parts = [
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        ]
        content = " ".join(p for p in parts if p) or json.dumps(content, ensure_ascii=False)
    return str(content).strip()[:limit]


def _summarize_transcript_obj(obj: object) -> list[dict[str, object]]:
    """One Claude Code transcript line -> zero or more display entries."""
    if not isinstance(obj, dict):
        return []
    ts = obj.get("timestamp")
    if obj.get("type") == "summary":
        return [{"ts": ts, "role": "summary", "kind": "meta", "text": str(obj.get("summary", ""))}]
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return []
    role = str(msg.get("role") or obj.get("type") or "?")
    content = msg.get("content")
    if isinstance(content, str):
        return (
            [{"ts": ts, "role": role, "kind": "text", "text": content[:4000]}]
            if content.strip()
            else []
        )
    out: list[dict[str, object]] = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        bt = block.get("type")
        if bt == "text" and str(block.get("text", "")).strip():
            out.append({"ts": ts, "role": role, "kind": "text", "text": block["text"][:4000]})
        elif bt == "thinking" and str(block.get("thinking", "")).strip():
            out.append(
                {"ts": ts, "role": role, "kind": "thinking", "text": block["thinking"][:2000]}
            )
        elif bt == "tool_use":
            out.append(
                {
                    "ts": ts,
                    "role": role,
                    "kind": "tool_use",
                    "text": f"{block.get('name', 'tool')}({_brief(block.get('input'))})",
                }
            )
        elif bt == "tool_result":
            out.append(
                {
                    "ts": ts,
                    "role": role,
                    "kind": "tool_result",
                    "text": _brief_result(block.get("content")),
                }
            )
    return out


#: `[HH:MM:SS] ` leading a message line. The dispatcher stamps only MESSAGE lines, with the
#: event's own time (see kanban-dispatcher's `EventStreamRuntime.stamp`) — tool/step lines are
#: deliberately bare. Lifted out of the text so the viewer can column it instead of leaving a
#: clock in the middle of the agent's sentence. A clock, not a date: it is what a human reads,
#: and the card already says which day the session ran.
#: Two producers, two shapes. The retired kanban-dispatcher wrote `[HH:MM:SS] `; `run-worker`
#: tees opencode's own stream, which stamps a BARE `HH:MM:SS` followed by two spaces. Only the
#: bracketed form was matched, so every line of a current worker log kept its clock inside the
#: text and matched none of the markers below — the whole log rendered as one grey wall.
_LOG_TS_RE = re.compile(r"^(?:\[(\d{2}:\d{2}:\d{2})\]\s+|(\d{2}:\d{2}:\d{2})\s{2})")

#: The dispatcher frames each record in a worker log with a marker: `[assistant] <prose>` for the
#: agent's own words, `[tool] name(args) completed` for a call, `[step done: ...]` for a step
#: boundary. This parser only knew the OLDER markers (`[called `, `Tool result`), so every line of
#: the current format fell through to a plain `line` — the agent's reasoning was tagged, and
#: rendered, exactly like the tool chatter surrounding it. That is the whole log reading as one
#: undifferentiated grey wall.
#: opencode marks the agent's own prose `[text] `; the dispatcher used `[assistant] `.
_LOG_ASSISTANT_RE = re.compile(r"^(?:\[assistant\]|\[text\])\s?")
_LOG_MARKER_RE = re.compile(
    r"^\s*(?:\[tool\]|\[step\b|\[called |Tool result|Tool error|\d{2}:\d{2}:\d{2}\s{2})"
)
#: opencode's tool call: `→ name({json})`. Its RESULT is the following indented block, carrying
#: no marker of its own, and its step/token accounting lines start `· `.
_LOG_CALL_RE = re.compile(r"^\s*(?:→|->)\s")
_LOG_META_RE = re.compile(r"^\s*(?:·|·)\s")
#: `--- worker start <iso> ---`: a run boundary the dispatcher writes between attempts on one card
_LOG_SEPARATOR_RE = re.compile(r"^-{3,}\s")


def _log_line_entry(
    ln: str, *, continued: bool = False, after_call: bool = False
) -> dict[str, object]:
    """A plain .log line (e.g. a dispatcher worker log): the content is often
    JSON-serialized agent I/O, so de-escape \\n/\\t/\\" to render real line breaks
    instead of a wall of literal escapes, and tag call/result lines so the viewer
    can colour them like transcript tool calls.

    `continued` says this line is the CONTINUATION of the agent's previous message — see
    `_parse_session_lines`, which owns that state.
    """
    text = ln.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')
    # Indentation is the ONLY thing marking an opencode tool result, so read it before any
    # lstrip. A stamped line is never a result — opencode indents results and stamps nothing.
    indented = ln[:1].isspace()
    ts: str | None = None
    if stamped := _LOG_TS_RE.match(text):
        ts = stamped.group(1) or stamped.group(2)
        text = text[stamped.end() :]
    head = ln.lstrip()
    if head.startswith(("[called ", "[tool] ")) or _LOG_CALL_RE.match(text):
        return {"ts": ts, "role": "log", "kind": "tool_use", "text": _LOG_CALL_RE.sub("", text, 1)}
    # `not continued` matters: the agent's own prose can be indented too (a nested markdown
    # list), and mislabelling the middle of its reasoning as tool output is the exact greying-out
    # this change exists to undo.
    # `not _LOG_MARKER_RE` matters for the DISPATCHER format, whose `[step done: ...]` is itself
    # indented and follows a call — without it, a step boundary reads as that call's output.
    if head.startswith(("Tool result", "Tool error")) or (
        indented and ts is None and not continued and after_call and not _LOG_MARKER_RE.match(ln)
    ):
        return {"ts": ts, "role": "log", "kind": "tool_result", "text": text.strip()}
    # Step boundaries and token accounting: real information, but not the agent talking. Its own
    # kind so the viewer can recede it rather than colouring it like prose.
    if _LOG_META_RE.match(text):
        return {"ts": ts, "role": "log", "kind": "meta", "text": _LOG_META_RE.sub("", text, 1)}
    if spoken := _LOG_ASSISTANT_RE.match(text):
        # drop the marker: the viewer labels the row from `role`, so keeping it prints the word
        # twice — and it is the agent's sentence that should start the line, not our framing
        return {"ts": ts, "role": "assistant", "kind": "text", "text": text[spoken.end() :]}
    if continued:
        return {"ts": ts, "role": "assistant", "kind": "text", "text": text}
    return {"ts": ts, "role": "log", "kind": "line", "text": text}


def _parse_session_lines(lines: list[str], kind: str) -> list[dict[str, object]]:
    if kind != "transcript":
        # An agent message can span many physical lines — the final report is a page of markdown
        # under ONE `[assistant]` marker — so an unmarked line following the agent's prose is the
        # REST of it, not a new record. Only a marker, a run separator or a fresh stamped record
        # ends the message.
        #
        # This state is per BATCH, and a live poll parses only the bytes appended since the last
        # one (`after=<eof_offset>`), so a message split across two polls loses the tag on its
        # tail. It degrades to the old behaviour — an untagged line — never to a wrong one.
        plain: list[dict[str, object]] = []
        continued = False
        # An indented line is opencode's tool OUTPUT — but only after a call. The dispatch
        # briefing that opens every worker log is indented markdown, and without this it was
        # rendered as the result of a call that had not happened yet.
        after_call = False
        for ln in lines:
            if not ln.strip():
                continue
            boundary = bool(_LOG_MARKER_RE.match(ln) or _LOG_SEPARATOR_RE.match(ln))
            entry = _log_line_entry(ln, continued=continued and not boundary, after_call=after_call)
            continued = entry["role"] == "assistant"
            after_call = entry["kind"] in ("tool_use", "tool_result")
            plain.append(entry)
        return plain
    out: list[dict[str, object]] = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.extend(_summarize_transcript_obj(json.loads(ln)))
        except (ValueError, TypeError):
            out.append({"ts": None, "role": "raw", "kind": "text", "text": ln[:500]})
    return out


def _read_session_log(path: Path, kind: str, after: int, tail: int) -> dict[str, object]:
    """Read new bytes since `after` (or the tail when after<0) and parse them.

    Only whole lines (up to the last newline) are consumed, so a half-written last
    line on a live transcript is left for the next poll instead of failing to parse.
    """
    data = path.read_bytes()
    size = len(data)
    start = 0 if after < 0 else min(after, size)
    chunk = data[start:]
    nl = chunk.rfind(b"\n")
    consumed = nl + 1 if nl != -1 else 0
    lines = chunk[:consumed].decode("utf-8", "replace").splitlines()
    entries = _parse_session_lines(lines, kind)
    if after < 0 and tail > 0:
        entries = entries[-tail:]
    return {"kind": kind, "entries": entries, "eof_offset": start + consumed, "size": size}


class MoveRequest(BaseModel):
    to_board_id: str
    to_column_id: str
    position: int = 0
    #: override the board's flow. Never silent: the change-log event carries `forced: true`
    #: forever, and the UI only offers it behind a deliberate ⌘/Ctrl-click on a lane the flow
    #: forbids — an accidental drag can't produce one.
    force: bool = False


class CommentRequest(BaseModel):
    body: str
    author: str | None = None  # defaults to the server's actor


class LinkRequest(BaseModel):
    url: str
    title: str | None = None


#: served inline; anything else downloads, so a stored HTML or SVG never runs in the board's origin
_INLINE_TYPES = frozenset(
    {"application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp", "text/plain"}
)


def _download_headers(name: str, content_type: str | None) -> dict[str, str]:
    disposition = "inline" if content_type in _INLINE_TYPES else "attachment"
    return {
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(name, safe='')}",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
    }


class ChatSendRequest(BaseModel):
    text: str
    board: str | None = None
    about: list[str] = []
    #: the worklog thread: the window Jan is looking at, so the rows verde reads match his
    worklog_days: int | None = None


class AnswerQuestionRequest(BaseModel):
    answer: str
    author: str | None = None
    hold_roles: list[str] | None = None  # make the answer binding: see ext["kanban_pro.hold"]


class RetryRequest(BaseModel):
    resolution: str | None = None


class CheckResultRequest(BaseModel):
    status: str
    evidence: str


class ResolveNeedRequest(BaseModel):
    resolution: str = Field(min_length=1)


class ActionRequest(BaseModel):
    kind: str
    payload: dict[str, Any] = Field(default_factory=dict)


class WorklogLogRequest(BaseModel):
    key: str = Field(min_length=1)
    minutes: int = Field(ge=0)
    date: str = Field(min_length=1)
    start: str | None = None
    comment: str | None = None
    #: `minutes` is added to what Jan already has on that ticket and day, read live at send
    #: time; without it `minutes` is the day's new value
    add: bool = False


class WorklogConfirmRequest(BaseModel):
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


_ACTION_REQUEST_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_PUBLISH_SOURCES = {"as-is", "edited", "drop"}
_CHAT_PREFIXES = (
    "[this chat is pinned to kanban card ",
    "[card ",
    "[you are on board ",
    "[worklog view, ",
    "[about card ",
)


def _open_question_note(card: Card) -> str:
    """What the agent must know to file the human's reply: the card's open questions, and
    that a typed answer closes one exactly as a click does.

    A question and the reply to it arrive here together and nowhere else. The click has a
    relay — a drop file, the wake's sweep, `answered_by: human:jan` — and a sentence typed
    into this chat had none: it reached the agent as bare text, was answered in prose, and
    the question stayed open while its asker said it was waiting. Riding the message is the
    point; a standing rule in the agent's prompt is what failed. The `source` is minted here
    rather than by the agent because this is where the human's words physically arrive.
    """
    lines: list[str] = []
    asked = 0
    for q in open_questions(card):
        text = str(q.get("text") or q.get("question") or "").strip()
        qid = str(q.get("id") or "").strip() or "?"
        lines.append(f"  {qid}: {text}")
        asked += 1
        options = q.get("options")
        if isinstance(options, list):
            for i, opt in enumerate(options, 1):
                label = opt.get("label") if isinstance(opt, dict) else opt
                lines.append(f"      option {i} — {label}")
    if not lines:
        return ""
    at = datetime.now(UTC).isoformat()
    source = json.dumps(
        {"channel": "chat", "kind": "typed", "user": "human:jan", "card": card.id, "at": at},
        ensure_ascii=False,
    )
    plural = "question" if asked == 1 else "questions"
    return (
        f"[card {card.id} is waiting on Jan — {plural} still open:\n"
        + "\n".join(lines)
        + "\n\n If the message below answers one, it IS the answer: file it before you reply,\n"
        " with `answer_work_report_question(card_id, question_id, <his words>)`, then\n"
        ' `record_work_report(card_id, "questions", {"id": <question id>,\n'
        f' "answered_by": "human:jan", "relayed_by": "agent:verde", "source": {source}}})`.\n'
        " The source says a person answered, whatever actor filed it — a typed answer closes\n"
        " a question exactly as a Slack click does. If it answers none of them, ignore this.]"
    )


def _validate_publish_payload(payload: dict[str, Any]) -> None:
    request = payload.get("request")
    if not isinstance(request, str) or not _ACTION_REQUEST_RE.match(request):
        raise Conflict("publish action needs a request id matching ^[A-Za-z0-9._-]+$")
    source = payload.get("source")
    if source not in _PUBLISH_SOURCES:
        raise Conflict("publish action's source must be as-is, edited, or drop")
    text = payload.get("text")
    if source != "drop" and not (isinstance(text, str) and text):
        raise Conflict("publish action needs non-empty text unless source is drop")
    if text is not None and not isinstance(text, str):
        raise Conflict("publish action's text must be a string")
    target = payload.get("target")
    if target is not None and not (
        isinstance(target, dict) and isinstance(target.get("kind"), str)
    ):
        raise Conflict("publish action's target must be null or an object with a string kind")


class BoardSnapshot(BaseModel):
    board: Board
    cards: list[Card]
    cursor: int  # change-log position AT snapshot time — SSE resumes from here


def create_app(
    backend: core.CoreBackend | None = None,
    profile: str | None = None,
    actor: str | None = None,
    keyring: KeyRing | None = None,
) -> FastAPI:
    """The HTTP surface. With a `keyring`, every request must carry a key and the actor and
    board scope come from it (`kanban_pro.auth`); without one, the whole process is the single
    identity `actor` — Jan's localhost board, unchanged."""
    app = FastAPI(title="kanban-pro", docs_url="/api/docs", openapi_url="/api/openapi.json")
    state: dict[str, core.CoreBackend] = {}
    #: the service operations, built once on first use — empty until then
    ops: dict[str, Callable[..., Awaitable[Any]]] = {}
    wired = False
    # UI-only settings (favorite boards, and the like) — one small sidecar db, keyed by
    # actor rather than routed through any adapter: these never were board data.
    prefs_store = core.PrefsStore(prefs_path(profile or os.environ.get(PROFILE_ENV) or "default"))

    def _prefs_actor() -> str:
        principal = current_principal()
        return principal.actor if principal else (actor or "unknown")

    if backend is not None:
        state["backend"] = backend
    if keyring is not None:
        # Guards EVERY path, the board page included. A navigation cannot send a header, so
        # the page is opened once as `/?key=…` and parks the key in a cookie from there.
        app.add_middleware(PrincipalMiddleware, keyring=keyring)

    async def _wire_service() -> None:
        """Point the tool module's global at the stack THIS process owns.

        The service functions are the MCP tool functions, and they reach their backend through
        the mcp module's own module-level global — so the server must point that global at the
        stack it owns, or /rpc would quietly build a SECOND backend over the same database and
        reintroduce the multi-writer problem this architecture exists to remove.
        """
        nonlocal wired
        if wired:
            return
        import kanban_pro.mcp as mcp_module

        if keyring is not None:
            # Nothing to bind: with keys there is no single backend for the process, and the
            # tools resolve the caller's own on every call.
            mcp_module.configure(None, profile, actor, keyed=True)
        else:
            mcp_module.configure(await _backend(), profile, actor)
        wired = True

    async def _backend() -> core.CoreBackend:
        if keyring is not None:
            import kanban_pro.mcp as mcp_module

            # ONE resolver for the whole process: the read routes below must see exactly the
            # backend /rpc writes through, or a scoped caller could read past its own scope.
            await _wire_service()
            return await mcp_module.current_backend()
        if "backend" not in state:
            state["backend"] = await build_backend(profile, actor)
            logger.info("backend built: profile=%s actor=%s", profile or "default", actor)
        return state["backend"]

    async def _service() -> dict[str, Callable[..., Awaitable[Any]]]:
        """The service operations, bound to THIS process's backend."""
        await _wire_service()
        if not ops:
            ops.update(await service_operations())
        return ops

    def _changelog(be: core.CoreBackend | None) -> core.ChangeLog | core.ScopedChangeLog | None:
        """The change-log BEHIND this caller's backend — scoped when the caller is.

        Takes the backend rather than reading a process global: with keys there is no single
        one, and reading the raw log here would hand a confined caller the whole feed (the
        very hole `ScopedChangeLog` exists to close).
        """
        rec = core.unwrap(be, core.RecordingBackend)
        return rec.changelog if rec else None

    def _claims(be: core.CoreBackend | None) -> core.ClaimStore | None:
        rec = core.unwrap(be, core.RecordingBackend)
        return rec.claims if rec else None

    @app.exception_handler(KanbanError)
    async def _kanban_error(_request: Request, exc: KanbanError) -> JSONResponse:
        return JSONResponse(
            status_code=_STATUS.get(exc.code, 500),
            content={"error": exc.code, "message": str(exc)},
        )

    # --- /rpc: the service surface, and the ONLY write path (see docs/server-mode-plan.md) ---

    @app.post("/rpc")
    async def rpc(request: RpcRequest) -> JSONResponse:
        """One service operation, executed here, inside this process's core stack.

        Every mutation from every client lands here — browser, MCP, dispatcher. The UI's own
        routes below are reads; when one of them needed to write, the guard it skipped is what
        let a worker mark its own failing check `passed` (audit §1.1).
        """
        result = await invoke(await _service(), request.method, request.params)
        return JSONResponse(content={"result": encode_result(result)})

    # --- UI (one self-contained page) ---

    @app.get("/", response_class=HTMLResponse)
    async def ui(key: str | None = None) -> Response:
        # no-store: the single-file UI carries its own JS, so a cached copy silently pins
        # an old client (e.g. missing an SSE-reconnect fix) — a plain reload must always
        # fetch the current board.html, never a heuristically-cached one.
        page = HTMLResponse(_UI_FILE.read_text(), headers={"Cache-Control": "no-store"})
        if keyring is None:
            return page
        # The browser's way in. A page navigation cannot carry an Authorization header, so
        # the key arrives once as `?key=…` and is parked in a cookie the /api/* calls then
        # send by themselves. Redirect so the token does not sit in the address bar, in the
        # history, or in the referrer of anything the page loads.
        if key is not None:
            # The middleware already refused an unknown one — reaching here means it resolved.
            redirect = RedirectResponse("/", status_code=303)
            redirect.set_cookie(
                COOKIE_NAME, key, httponly=True, samesite="strict", max_age=_COOKIE_MAX_AGE
            )
            return redirect
        return page

    @app.get("/agents/{theme}/{name}.{ext}")
    async def agent_icon(theme: str, name: str, ext: str) -> Response:
        """One animated icon per agent ROLE — shown while that agent is actually working a card.

        Icons come in THEMES, one directory each, because the two sets are different media and
        cannot share a pipeline: `line` ships black-on-white SVG the page inlines and recolours to
        the agent's hue, `animals` ships pre-coloured 128px animated WebP that must stay untouched.
        The theme is the caller's choice (a board setting), so it is part of the path.
        """
        media = _ICON_MEDIA.get(ext)
        if media is None:
            raise NotFound(f"unknown icon format {ext!r}")
        root = (_AGENTS_DIR / theme).resolve()
        path = (root / f"{name}.{ext}").resolve()
        # Both parents are checked: `theme` and `name` are untrusted path segments, and only
        # confirming the file's own parent leaves `theme` free to climb out of _AGENTS_DIR.
        if root.parent != _AGENTS_DIR.resolve() or path.parent != root or not path.is_file():
            raise NotFound(f"no {theme!r} animation for {name!r}")
        # `max-age=3600` meant a swapped icon file kept serving the OLD art for an hour — the v2
        # icon set landed on disk and the browser refused to show it. These are small, come off
        # localhost, and the page caches them for its lifetime anyway (animCache), so there is
        # nothing to buy by caching them in the browser too. Revalidate every time.
        return Response(path.read_bytes(), media_type=media, headers={"Cache-Control": "no-cache"})

    @app.get("/vendor/deep-chat.js")
    async def deep_chat_bundle() -> Response:
        """The vendored deep-chat web component (MIT), served from disk rather than a CDN —
        the board must not depend on the internet (or survive an ad-blocker) to chat."""
        path = Path(__file__).parent / "vendor" / "deep-chat-2.5.1.js"
        if not path.is_file():
            raise NotFound("deep-chat bundle missing from kanban_pro/api/vendor/")
        return Response(
            path.read_bytes(),
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    # --- meta / boards ---

    @app.get("/api/meta")
    async def meta() -> dict[str, object]:
        be = await _backend()
        # WHO CAN BE ASSIGNED, AND WHAT REPORT EACH ROLE OWES — from the LIVE dispatcher's
        # manifest, which it re-emits on every build, so this cannot drift from the roles that
        # actually run.
        #
        # It used to be read from the retired kanban-dispatcher's routing.yaml. That file stopped
        # being maintained the day verde replaced it and went on answering: it still claimed every
        # builder owed `plan` and `analysis_log`, sections no builder is asked for and none had
        # ever filed. So a card whose builder had filed a complete report wore a "report
        # incomplete — the route requires Plan, Analysis" banner for a contract nobody held, and
        # the board looked broken while both halves were behaving (2026-08-24). A second copy of a
        # contract is a contract that will disagree; there is now one source.
        #
        # An absent manifest means no dispatcher, which is a normal way to run kanban-pro — the
        # board simply enforces no contract, exactly as it did before one existed.
        manifest = manifest_path()
        known_assignees: list[str] = []
        report_required_by_assignee: dict[str, list[str]] = {}
        # kanban-pro's own DISPLAY order for the report sections — how a card reads, not what a
        # role owes. It is deliberately not taken from the manifest: the dispatcher decides the
        # contract, the board decides how to render it.
        report_section_order: list[str] = [
            "about",
            "needs",
            "questions",
            "verdict",
            "plan",
            "findings",
            "checks",
            "analysis_log",
            "handoff",
        ]
        max_retries = 5
        try:
            agents = (json.loads(manifest.read_text()) or {}).get("agents") or {}
        except (OSError, ValueError):
            agents = {}
        # WHO WORKS A ROUTED LANE, ON WHAT. The dispatcher's routed lanes and each role's model
        # come from verde's emitted tree; a model's locality from model-pro's generated sheet. All
        # three are optional — without them the page says nothing about routing rather than guess.
        dispatch: dict[str, object] = {"lanes": dispatch_lanes(manifest), "roles": {}}
        locality: dict[str, str] = {}
        try:
            sheet = (Path.home() / ".claude" / "model-pro.generated.md").read_text()
            for m in re.finditer(r"^\| `([\w.:-]+)` \| ([^|]+?) \|", sheet, re.M):
                locality[m.group(1)] = (
                    "on-box" if m.group(2).strip().startswith("on-box") else "off-box"
                )
        except OSError:
            pass
        try:
            agent_cfg = Path(
                os.environ.get(
                    "KANBAN_PRO_AGENT_CONFIG",
                    str(Path.home() / "verde" / "out" / "opencode" / "opencode.json"),
                )
            )
            roles_cfg = (json.loads(agent_cfg.read_text()) or {}).get("agent") or {}
            roles: dict[str, dict[str, str]] = {}
            for role, spec in roles_cfg.items():
                model = str((spec or {}).get("model") or "")
                virtual = model.split("/", 1)[-1]
                roles[str(role)] = {"model": virtual, "where": locality.get(virtual, "")}
            dispatch["roles"] = roles
        except (OSError, ValueError, AttributeError):
            pass
        if isinstance(agents, dict):
            for role, spec in sorted(agents.items()):
                known_assignees.append(str(role))
                required = (spec or {}).get("report_required") or []
                # Written even when EMPTY, and that is the point: an explicit [] is how the board
                # learns a role owes no report. Skipping the key would leave the UI's `|| []`
                # fallback indistinguishable from "this role is unknown to the dispatcher".
                report_required_by_assignee[str(role)] = [
                    str(section) for section in required if section
                ]
        jan_minutes = _jan_minutes()

        # With keys, "who am I" is the KEY's answer, not the process's — a page told the
        # server's --actor while writing as someone else is a page that lies about attribution.
        principal = current_principal()
        return {
            "version": __version__,
            "profile": profile or "default",
            "actor": principal.actor if principal else (actor or "unknown"),
            "principal": (
                {"label": principal.label, "scope": principal.scope_summary} if principal else None
            ),
            "known_assignees": known_assignees,
            "report_required_by_assignee": report_required_by_assignee,
            "report_section_order": report_section_order,
            "jan_minutes_by_ticket": jan_minutes or {},
            "jan_minutes_reachable": jan_minutes is not None,
            "dispatch": dispatch,
            "max_retries": max_retries,
            "paused_boards": sorted(projects_core.paused_boards(_registry_rows())),
            "capabilities": {
                cap.name.lower(): f.name.lower() for cap, f in core.fulfilments(be).items()
            },
        }

    @app.get("/api/boards")
    async def boards() -> list[Board]:
        return await (await _backend()).list_boards()

    @app.get("/api/prefs")
    async def prefs_get_all() -> dict[str, object]:
        """Every UI preference this actor has set — favorite boards, and whatever follows.

        Loaded once at page start so the browser never round-trips per read; `PUT`/`DELETE`
        below are the only writes.
        """
        return await prefs_store.get_all(_prefs_actor())

    @app.put("/api/prefs/{key}")
    async def prefs_set(key: str, request: Request) -> dict[str, object]:
        value = await request.json()  # the value IS the whole body — no {"value": …} wrapper
        try:
            await prefs_store.set(_prefs_actor(), key, value)
        except core.InvalidPrefKey as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except core.PrefValueTooLarge as e:
            raise HTTPException(status_code=413, detail=str(e)) from e
        return {"key": key, "value": value}

    @app.delete("/api/prefs/{key}")
    async def prefs_delete(key: str) -> dict[str, str]:
        try:
            await prefs_store.delete(_prefs_actor(), key)
        except core.InvalidPrefKey as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return {"key": key}

    @app.get("/api/boards/{board_id}")
    async def board_snapshot(board_id: str) -> BoardSnapshot:
        be = await _backend()
        log = _changelog(be)
        claims = _claims(be)
        live = await claims.live() if claims else {}
        cards = await be.list_cards(board_id)
        # attach live preview state as reserved _-prefixed ext keys (never persisted):
        # latest comment, and the live claim so tiles can badge the agent at work.
        for card in cards:
            try:
                comments = await be.list_comments(card.id)
                if comments:
                    last = max(comments, key=lambda c: c.created_at or "")
                    card.ext["_last_comment"] = _comment_preview(last.body)
            except Exception:
                pass
            claim = live.get(card.id)
            if claim is not None:
                card.ext["_claim"] = {
                    "owner": claim.owner,
                    "expires_at": claim.expires_at.isoformat(),
                }
        await _attach_kinship(be, board_id, cards)
        board = await be.get_board(board_id)
        await StateContext(be, live).stamp_board(board, cards)
        return BoardSnapshot(
            board=board,
            cards=cards,
            cursor=await log.head() if log else 0,
        )

    @app.get("/api/search")
    async def search(q: str = "", limit: int = 40, archived: bool = False) -> dict[str, object]:
        """Find a card ACROSS every board this connection can see.

        The board view answers "what is in this lane"; nothing answered "where did that task go",
        and with 9 boards the honest method was opening each one and reading. Ranked, not
        filtered: the top row is what you meant far more often than not, so Enter opens it.

        Scope rides for free — the scan walks `list_boards`/`list_cards` on the CALLER's backend,
        which BoardScopeBackend already filters, so a confined connection cannot search its way
        out of its boards. That is also why this is not a SQL LIKE in the native adapter: the
        cheap version would bypass the scope decorator and work on exactly one backend.

        Archived cards are excluded — archive is this system's delete — but a query that finds
        NOTHING is retried over them, because "I archived it" is a common reason a card is hard
        to find. `archived_only` in the reply says that is what you are looking at.
        """
        be = await _backend()
        terms = _search_terms(q)
        if not terms:
            return {"query": q, "rows": [], "boards": 0, "scanned": 0, "archived_only": False}
        rows, scanned, boards = await _run_search(be, terms, limit, include_archived=archived)
        archived_only = False
        if not rows and not archived:
            rows, scanned, boards = await _run_search(be, terms, limit, include_archived=True)
            archived_only = bool(rows)
        return {
            "query": q,
            "rows": rows,
            "boards": boards,
            "scanned": scanned,
            "archived_only": archived_only,
        }

    @app.get("/api/dashboard")
    async def dashboard(exclude: str = "") -> dict[str, object]:
        """What is running and what waits on Jan, across every board but the excluded ones and
        those of suspended or retired projects. A signal about a paused project's ticket is
        left out too, wherever it sits.

        `running` is every card holding a live claim; `attention` every card whose state is
        `needs_you`. Each card carries `_claim` and `_state` like the board snapshot, plus
        `_board` so a tile can name where it lives.
        """
        be = await _backend()
        paused = projects_core.paused_boards(_registry_rows())
        skip = {b for b in exclude.split(",") if b} | paused
        claims = _claims(be)
        live = await claims.live() if claims else {}
        running: dict[str, Card] = {}
        attention: dict[str, Card] = {}
        states = StateContext(be, live)
        for board in await be.list_boards():
            if board.id in skip:
                continue
            try:
                cards = await be.list_cards(board.id)
            except KanbanError:
                continue
            await states.stamp_board(board, cards)
            for card in cards:
                if card.id in running or card.id in attention:
                    continue
                claim = live.get(card.id)
                flagged = card.ext[STATE_EXT_KEY]["state"] == "needs_you"
                if claim is None and not flagged:
                    continue
                sig = card.ext.get("estes.signal")
                ticket = str(sig.get("ticket") or "") if isinstance(sig, dict) else ""
                if ticket and ticket.split("-")[0] in paused:
                    continue
                card.ext["_board"] = {"id": board.id, "name": board.name}
                if claim is not None:
                    card.ext["_claim"] = {
                        "owner": claim.owner,
                        "expires_at": claim.expires_at.isoformat(),
                    }
                    running[card.id] = card
                if flagged:
                    attention[card.id] = card
        return {
            "running": list(running.values()),
            "attention": list(attention.values()),
        }

    async def _run_search(
        be: core.CoreBackend,
        terms: list[tuple[str, re.Pattern[str]]],
        limit: int,
        *,
        include_archived: bool,
    ) -> tuple[list[dict[str, object]], int, int]:
        claims = _claims(be)
        live = await claims.live() if claims else {}
        #: card id -> (score, updated_at, row). Score and timestamp ride OUTSIDE the row so the
        #: dedupe and the sort read them as the ints and strings they are.
        hits: dict[str, tuple[int, str, dict[str, object]]] = {}
        scanned = 0
        board_list = await be.list_boards()
        for board in board_list:
            try:
                cards = await be.list_cards(board.id, include_archived=include_archived)
            except KanbanError:
                # a board that vanished between the list and the read, or one this backend
                # refuses: skip it rather than 500 the whole search
                continue
            lanes = {c.id: c.name for c in board.columns}
            # Kinship for THIS board, same PARENT/CHILD duality _attach_kinship reads: a parent
            # ranks over its own matching children in the panel, and a child whose parent didn't
            # match still gets to say whose card it belongs to.
            try:
                board_relations = await be.list_relations_for_board(board.id)
            except Exception:
                board_relations = []
            card_by_id = {c.id: c for c in cards}
            kids: dict[str, list[str]] = {}
            parent_of: dict[str, str] = {}
            for rel in board_relations:
                parent, child = (
                    (rel.from_card, rel.to_card)
                    if rel.kind == RelationKind.PARENT
                    else (rel.to_card, rel.from_card)
                    if rel.kind == RelationKind.CHILD
                    else (None, None)
                )
                if parent is None or child is None:
                    continue
                kids.setdefault(parent, []).append(child)
                parent_of[child] = parent
            for card in cards:
                scanned += 1
                col = next((p.column_id for p in card.placements if p.board_id == board.id), "")
                # A card can sit in a lane the board no longer declares (`default:backlog` still
                # holds cards nobody moved). Say the lane, the way the UI's laneLabel does — a
                # blank lane reads as missing data rather than as a lane that was retired.
                lane = lanes.get(col) or (col.split(":")[-1] if ":" in col else "")
                key = _ticket_key(card)
                matched = _match_card(
                    card, key=key, place=f"{board.name} {lane}".lower(), terms=terms
                )
                if matched is None:
                    continue
                score, field = matched
                # A card placed on several boards is ONE result: keep the placement that scored
                # best, or a shared card would fill the panel with copies of itself.
                if (prev := hits.get(card.id)) is not None and prev[0] >= score:
                    continue
                claim = live.get(card.id)
                updated = card.updated_at.isoformat() if card.updated_at else ""
                parent_id = parent_of.get(card.id)
                parent_row: dict[str, object] | None = None
                if parent_id is not None:
                    pc = card_by_id.get(parent_id)
                    parent_row = {
                        "id": parent_id,
                        "key": _ticket_key(pc) if pc else "",
                        "title": pc.title if pc else "",
                    }
                hits[card.id] = (
                    score,
                    updated,
                    {
                        "id": card.id,
                        "key": key,
                        "title": card.title,
                        "board_id": board.id,
                        "board": board.name,
                        "lane": lane,
                        "assignees": card.assignees,
                        "priority": card.priority,
                        "archived": card.archived,
                        "updated_at": updated or None,
                        "claim": claim.owner if claim else None,
                        "matched": field,
                        "snippet": _spec_snippet(card.description or "", terms)
                        if field == "spec"
                        else "",
                        "score": score,
                        "parent": parent_row,
                        "children": len(kids.get(card.id, [])),
                    },
                )
        # score first, then recency: two cards whose titles match equally well are separated by
        # which one is actually moving — the stale twin is almost never the one you meant.
        ranked = sorted(hits.values(), key=lambda h: (h[0], h[1]), reverse=True)
        return [row for _, _, row in ranked[: max(1, limit)]], scanned, len(board_list)

    # --- cards (the ops the board UI needs; everything else = MCP/CLI) ---

    @app.get("/api/cards/{card_id}")
    async def card_detail(card_id: str) -> dict[str, object]:
        be = await _backend()
        card = await be.get_card(card_id)
        try:
            comments = await be.list_comments(card_id)
        except NotSupported:
            comments = []
        relations: list[dict[str, object]] = []
        try:
            for rel in await be.list_relations(card_id):
                other_id = rel.to_card if rel.from_card == card_id else rel.from_card
                # The related card's CONTRACT, carried on the edge. We already fetch the card for
                # its title, so this costs nothing extra — and it is the whole point of the parent
                # view: a ticket's subcards are where the work (and the gate) actually live, so
                # "is my child verified?" should be answerable without opening it. An empty
                # `other_checks` on a subcard is a real signal, not missing data: it means nobody
                # declared what proving that card means (see JOURNAL 2026-07-17 / AIR-2693).
                other_checks: list[dict[str, object]] = []
                try:
                    other = await be.get_card(other_id)
                    other_title = other.title
                    other_checks = [
                        {"key": c.key, "status": c.status.value, "required": c.required}
                        for c in other.checks
                    ]
                except KanbanError:
                    other_title = "(missing card)"
                relations.append(
                    {
                        "id": rel.id,
                        "kind": rel.kind.value,
                        "from_card": rel.from_card,
                        "to_card": rel.to_card,
                        "other_id": other_id,
                        "other_title": other_title,
                        "other_checks": other_checks,
                    }
                )
        except NotSupported:
            pass
        claims = _claims(be)
        claim = await claims.get(card_id) if claims else None
        claim_out = (
            {"owner": claim.owner, "expires_at": claim.expires_at.isoformat()}
            if claim is not None and not claim.expired
            else None
        )
        if claim_out is not None:
            card.ext["_claim"] = claim_out
        await StateContext(be, {card_id: claim} if claim_out and claim else {}).stamp(card)
        return {"card": card, "comments": comments, "relations": relations, "claim": claim_out}

    @app.get("/api/boards/{board_id}/signals")
    async def board_signals(board_id: str) -> list[dict[str, Any]]:
        """The unhandled signals that name this board — or, on the board nobody names, the
        ones no board claims. A signal names a board by ticket key, board name or a token the
        board lists under `kanban_pro.signal_keys`."""
        be = await _backend()
        boards = await be.list_boards()
        signals_id = os.environ.get(_SIGNALS_BOARD_ENV) or _SIGNALS_BOARD_DEFAULT
        if board_id == signals_id or not any(b.id == signals_id for b in boards):
            return []
        board = next((b for b in boards if b.id == board_id), None)
        if board is None:
            raise NotFound(f"board {board_id!r} not found")
        registry = _registry_keys()
        mine = _signal_tokens(board, registry)
        others = [
            (b.id, _signal_tokens(b, registry))
            for b in boards
            if b.id not in (board_id, signals_id)
        ]
        signals_board = next(b for b in boards if b.id == signals_id)
        open_lanes = {
            c.id: str(c.name).lower()
            for c in signals_board.columns
            if str(c.name).lower() in _SIGNAL_OPEN_LANES
        }
        out: list[dict[str, Any]] = []
        for card in await be.list_cards(signals_id):
            if not any(
                p.board_id == signals_id and p.column_id in open_lanes for p in card.placements
            ):
                continue
            row = _signal_row(card, open_lanes)
            text = " ".join(str(v) for v in (row["title"], row["subject"], row["reason"]) if v)
            claimed = [bid for bid, toks in others if _signal_matches(text, toks)]
            if _signal_matches(text, mine):
                row["matched"] = True
            elif board_id == "default" and not claimed:
                row["matched"] = False
            else:
                continue
            out.append(row)
        out.sort(key=lambda r: r["created_at"] or "", reverse=True)
        return out

    @app.get("/api/cards/{card_id}/tree")
    async def card_tree(card_id: str) -> dict[str, object]:
        """The card's whole family: every card joined to it by parent/child edges, on any board.

        A card can have more than one parent, so this is a graph: `nodes` carry the cards,
        `edges` the parent→child pairs, and the page draws a tree under every node no edge
        points at. `related` are the requested card's other relations, which carry no hierarchy.
        """
        be = await _backend()
        claims = _claims(be)
        live = await claims.live() if claims else {}
        log = _changelog(be)
        boards: dict[str, Board | None] = {}
        states = StateContext(be, live)

        async def _lane_since(card: Card) -> str | None:
            if log is None or not card.placements:
                return card.created_at.isoformat() if card.created_at else None
            col = card.placements[0].column_id
            try:
                events = await log.for_card(card.id)
            except Exception:  # noqa: BLE001 — the lane age is decoration
                events = []
            for ev in reversed(events):
                if (
                    ev.entity == "card"
                    and ev.op == "moved"
                    and (ev.data or {}).get("column_id") == col
                ):
                    return str(ev.ts.isoformat())
            return card.created_at.isoformat() if card.created_at else None

        async def _node(cid: str) -> dict[str, object] | None:
            try:
                card = await be.get_card(cid)
            except KanbanError:
                return None
            claim = live.get(cid)
            if claim is not None:
                card.ext["_claim"] = {
                    "owner": claim.owner,
                    "expires_at": claim.expires_at.isoformat(),
                }
            lane: dict[str, object] = {}
            if card.placements:
                place = card.placements[0]
                if place.board_id not in boards:
                    try:
                        boards[place.board_id] = await be.get_board(place.board_id)
                    except KanbanError:
                        boards[place.board_id] = None
                board = boards[place.board_id]
                col = (
                    next((c for c in board.columns if c.id == place.column_id), None)
                    if board
                    else None
                )
                lane = {
                    "board_id": place.board_id,
                    "board": board.name if board else place.board_id,
                    "column_id": place.column_id,
                    "name": col.name if col else place.column_id.split(":")[-1],
                    "category": col.category.value if col else None,
                }
            await states.stamp(card)
            return {"card": card, "lane": lane, "lane_since": await _lane_since(card)}

        nodes: dict[str, dict[str, object]] = {}
        edges: set[tuple[str, str]] = set()
        related: list[dict[str, object]] = []
        queue = [card_id]
        # A tracker card (a Jira issue on a routed board) has no relations of its own: the
        # work on that ticket lives on native cards that carry its key. They join its tree
        # as its children, so the page reads their MR and state instead of "no MR yet".
        try:
            root = await be.get_card(card_id)
        except KanbanError:
            root = None
        if root is not None and (key := tracker_key(root)):
            for twin in await states.ticket_work(key):
                if twin != card_id:
                    edges.add((card_id, twin))
                    queue.append(twin)
        while queue and len(nodes) < _TREE_MAX_NODES:
            cid = queue.pop(0)
            if cid in nodes:
                continue
            node = await _node(cid)
            if node is None:
                continue
            nodes[cid] = node
            try:
                rels = await be.list_relations(cid)
            except NotSupported:
                rels = []
            for rel in rels:
                if rel.kind == RelationKind.PARENT:
                    parent, child = rel.from_card, rel.to_card
                elif rel.kind == RelationKind.CHILD:
                    parent, child = rel.to_card, rel.from_card
                else:
                    if cid == card_id:
                        other = rel.to_card if rel.from_card == cid else rel.from_card
                        rel_node = await _node(other)
                        if rel_node is not None:
                            related.append(
                                {
                                    **rel_node,
                                    "kind": rel.kind.value,
                                    "from_here": rel.from_card == cid,
                                }
                            )
                    continue
                edges.add((parent, child))
                queue.append(child if parent == cid else parent)
        return {
            "nodes": list(nodes.values()),
            "edges": [
                {"parent": a, "child": b} for a, b in sorted(edges) if a in nodes and b in nodes
            ],
            "related": related,
        }

    @app.patch("/api/cards/{card_id}")
    async def update_card_api(card_id: str, patch: CardPatch) -> Card:
        be = await _backend()
        return await be.update_card(card_id, patch)

    @app.post("/api/cards/{card_id}/attachments")
    async def add_link_attachment(card_id: str, body: LinkRequest) -> Attachment:
        return await attachments_core.add_link(await _backend(), card_id, body.url, body.title)

    @app.post("/api/cards/{card_id}/attachments/upload")
    async def upload_attachment(
        card_id: str,
        file: UploadFile = File(...),  # noqa: B008
        title: str | None = Form(None),  # noqa: B008
    ) -> Attachment:
        cap = attachments_core.max_upload_bytes()
        data = await file.read(cap + 1)
        if len(data) > cap:
            raise HTTPException(
                status_code=413,
                detail=f"file is over the attachment limit of {cap} bytes "
                f"({attachments_core.MAX_BYTES_ENV} sets it)",
            )
        return await attachments_core.add_file(
            await _backend(), card_id, data, file.filename, file.content_type, title
        )

    @app.delete("/api/cards/{card_id}/attachments/{attachment_id}")
    async def delete_attachment(card_id: str, attachment_id: str) -> Attachment:
        return await attachments_core.remove_attachment(await _backend(), card_id, attachment_id)

    @app.get("/api/cards/{card_id}/attachments/{attachment_id}")
    async def download_attachment(card_id: str, attachment_id: str) -> Response:
        meta, data = await attachments_core.file_of(await _backend(), card_id, attachment_id)
        return Response(
            content=data,
            media_type=meta.content_type or "application/octet-stream",
            headers=_download_headers(meta.name, meta.content_type),
        )

    @app.get("/api/cards/{card_id}/attachments/{attachment_id}/text")
    async def attachment_text(
        card_id: str, attachment_id: str, max_chars: int | None = None
    ) -> PlainTextResponse:
        text = await attachments_core.read_attachment_text(
            await _backend(), card_id, attachment_id, max_chars
        )
        return PlainTextResponse(text)

    @app.get("/api/cards/{card_id}/transitions")
    async def card_transitions(card_id: str, board_id: str | None = None) -> core.TransitionInfo:
        be = await _backend()
        if not core.unwrap(be, (core.RecordingBackend, core.AugmentingBackend)):
            raise NotSupported("transitions query needs the core stack")
        # a card shared onto >1 board has different legal moves per board — the caller must
        # say which one it is asking about (the board view knows; it passes its own id)
        return await be.transitions(card_id, board_id)

    @app.get("/api/cards/{card_id}/session-log")
    async def session_log(
        card_id: str, after: int = -1, tail: int = 400, role: str | None = None
    ) -> dict[str, object]:
        """The agent's session log for this card, normalised for the viewer.

        Source, in order: a ROLE-bound session (`ext["kanban_pro.sessions"][role].log` — the
        engineer answering an attention flag has its own session, distinct from the worker's),
        else `ext.session.log` (any agent kind stamps it), else the older dispatcher
        `ext.work.log`. `after<0` returns the tail; `after=<eof_offset>` returns only what was
        appended since — the live-tail poll the UI runs while the card's claim is still held.
        See the module-level notes for the path guard.
        """
        be = await _backend()
        card = await be.get_card(card_id)
        ext = card.ext if isinstance(card.ext, dict) else {}
        # a card can have SEVERAL sessions at once (the worker that built it, the engineer that
        # was called in when it blocked) — `role` says which one you want to watch. An unknown
        # role falls back to the worker rather than 404ing.
        sources = _session_sources(ext)
        src = next((s for s in sources if s["role"] == role), None) or next(iter(sources), None)
        if src is None:
            raise NotFound(f"card {card_id!r} has no linked session log")
        path = _session_path(src["log"])
        if not path.exists():
            raise NotFound(f"log file missing: {path}")
        kind = src.get("kind")
        if kind not in ("transcript", "log"):
            kind = "transcript" if path.suffix == ".jsonl" else "log"
        return _read_session_log(path, str(kind), after, tail)

    @app.get("/api/cards/{card_id}/why")
    async def card_why(card_id: str) -> dict[str, object]:
        """The orchestrator's one-sentence account of why this card is or is not moving.

        Read from `<card>.why.json` beside the card's session logs, or in `KANBAN_PRO_WHY_DIR`
        for a card that has never run. The board stores nothing: the orchestrator writes the
        file, and this only serves it through the session-log path guard.
        """
        be = await _backend()
        got = read_why(await be.get_card(card_id))
        if got is None:
            raise NotFound(f"no why recorded for card {card_id!r}")
        return got

    @app.get("/api/cards/{card_id}/report-times")
    async def card_report_times(card_id: str) -> dict[str, dict[str, Any]]:
        """When each work_report item was written — see ChangeLog.report_times.

        Its own route rather than a slice of /activity: /activity is windowed (newest 200), and a
        stamp derived from a window blanks the oldest items. Returns a map, not events.
        """
        be = await _backend()
        await be.get_card(card_id)  # 404 for unknown cards
        log = _changelog(be)
        if log is None:
            raise NotSupported("change-log is not wired for this backend")
        return await log.report_times(card_id)

    @app.get("/api/cards/{card_id}/sessions")
    async def card_sessions(card_id: str) -> list[dict[str, object]]:
        """Every session on this card, each with its own liveness.

        The picker used to be able to say "live" about the worker only, and only from the claim —
        so watching a card with two agents on it meant opening each log and waiting to see whether
        anything moved. Liveness is per session and comes from the log's mtime (see
        `_SESSION_LIVE_S`); `last_write` is always reported, so a picker can rank quiet sessions by
        recency instead of pretending they're all equally stale.
        """
        be = await _backend()
        card = await be.get_card(card_id)
        ext = card.ext if isinstance(card.ext, dict) else {}
        now = datetime.now(UTC)
        out: list[dict[str, object]] = []
        for src in _session_sources(ext):
            calls = await asyncio.to_thread(
                _model_calls, str(src["role"]), card_id, src.get("started_at")
            )
            calling = False
            if calls and calls.get("last_call"):
                try:
                    at = datetime.fromisoformat(str(calls["last_call"]))
                    calling = (now - at).total_seconds() < _SESSION_LIVE_S
                except ValueError:
                    calling = False
            try:
                stat = _session_path(src["log"]).stat()
            except (NotFound, OSError):
                # a refused or vanished path is a session you cannot watch: say so, don't hide it
                out.append(
                    {
                        **src,
                        "exists": False,
                        "live": calling,
                        "last_write": None,
                        "size": 0,
                        "model_calls": calls,
                    }
                )
                continue
            last = datetime.fromtimestamp(stat.st_mtime, UTC)
            out.append(
                {
                    **src,
                    "exists": True,
                    "live": (now - last).total_seconds() < _SESSION_LIVE_S or calling,
                    "last_write": last.isoformat(),
                    "size": stat.st_size,
                    "model_calls": calls,
                }
            )
        return out

    @app.get("/api/cards/{card_id}/spend")
    async def card_spend_route(card_id: str) -> CardSpend:
        """What the card has cost so far: every run's model calls from the proxy's log, per role,
        priced at API list rates. Runs that died mid-flight count; nothing on the card does."""
        be = await _backend()
        card = await be.get_card(card_id)
        return await asyncio.to_thread(card_spend_with_progress, card_id, card.ext)

    @app.get("/api/cards/{card_id}/jira-time")
    async def card_jira_time_route(card_id: str) -> dict[str, Any]:
        """The Jira side of the card's ticket: estimate, logged by everyone, remaining, and
        Jan's own share per day. The ticket is the first key in the card title. `key` is
        null when the title names none, `unreadable` when the key is off the whitelist or
        unknown, `error` when the read failed."""
        be = await _backend()
        card = await be.get_card(card_id)
        m = _TICKET_KEY_RE.search(card.title or "")
        if not m:
            return {"key": None}
        key = m.group(1)
        try:
            data = await worklog_jira.cached_ticket_time(key)
        except (KanbanError, RuntimeError, ValueError) as exc:
            return {"key": key, "error": str(exc)}
        if data is None or data.get("not_found"):
            return {"key": key, "unreadable": True}
        return data

    @app.get("/api/jan-minutes")
    async def jan_minutes_route() -> dict[str, Any]:
        """Jan's worklog minutes per ticket, re-read on every board refresh and card open: the
        worklog service may come up after the page loaded."""
        minutes = await asyncio.to_thread(_jan_minutes)
        return {"reachable": minutes is not None, "minutes": minutes or {}}

    @app.get("/api/boards/{board_id}/spend")
    async def board_spend_route(board_id: str) -> dict[str, BoardSpendRow]:
        """Every card on the board that ever made a model call: its spend and how far along
        its estimate that is, for the rows of the tasks view."""
        be = await _backend()
        cards = await be.list_cards(board_id)
        return await asyncio.to_thread(board_spend, [(c.id, c.ext) for c in cards])

    @app.get("/api/cards/{card_id}/activity")
    async def card_activity(card_id: str) -> list[core.ChangeEvent]:
        be = await _backend()
        card = await be.get_card(card_id)  # 404 for unknown cards; resolves an alias too
        log = _changelog(be)
        if log is None:
            raise NotSupported("change-log is not wired for this backend")
        aliases = card.ext.get(native.ALIASES_EXT_KEY) if isinstance(card.ext, dict) else None
        return await log.for_card(card.id, aliases=aliases if isinstance(aliases, list) else None)

    @app.post("/api/cards/{card_id}/move")
    async def move(card_id: str, body: MoveRequest) -> Card:
        be = await _backend()
        return await be.move_card(
            card_id, body.to_board_id, body.to_column_id, body.position, force=body.force
        )

    @app.post("/api/cards/{card_id}/comments")
    async def add_comment(card_id: str, body: CommentRequest) -> Comment:
        be = await _backend()
        return await be.add_comment(
            Comment(card_id=card_id, author=body.author or actor or "unknown", body=body.body)
        )

    # ── chat with verde ──────────────────────────────────────────────────────────
    # One persistent conversation per CARD (plus one board-wide thread), held in verde's
    # own opencode server — the store of record for sessions, the same one verde's UI and
    # the dispatcher resume against. This side keeps only the POINTER: on the card in
    # ext["verde.chat"].session, for the board-wide thread in a state file. The upstream
    # binds loopback only, by design; a session id that no longer exists upstream (a wiped
    # opencode database) is replaced rather than resurrected as a dead thread.
    verde_url = os.environ.get("KANBAN_VERDE_OPENCODE", "http://127.0.0.1:7101")
    verde_agent = os.environ.get("KANBAN_VERDE_AGENT", "verde")
    board_chat_file = (
        Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
        / "kanban-pro"
        / "verde-board-chat.json"
    )
    #: threads that belong to a view rather than a card: key -> where its session id is kept
    view_chat_files = {
        "board": board_chat_file,
        "worklog": board_chat_file.with_name("verde-worklog-chat.json"),
    }

    def _verde_raw(path: str, data: dict[str, Any] | None = None, timeout: int = 300) -> Any:
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(
            f"{verde_url}{path}",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST" if data is not None else "GET",
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
        return json.loads(raw) if raw.strip() else None

    async def _verde(path: str, data: dict[str, Any] | None = None, timeout: int = 300) -> Any:
        # urllib blocks; a long chat turn must not stall every other request on the loop.
        # Only a message SEND earns the 300s budget — reads and session bookkeeping fail in
        # seconds, so a wedged opencode yields an honest error instead of a silent hang
        # (the chat pane rendered NOTHING for as long as a history call sat on a dead port).
        return await asyncio.to_thread(_verde_raw, path, data, timeout)

    def _chat_text(message: Any) -> str:
        """The readable text of an opencode message, whatever shape it arrived in."""
        if not isinstance(message, dict):
            return ""
        parts = message.get("parts") or (message.get("info") or {}).get("parts") or []
        texts = [
            p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text"
        ]
        return "\n\n".join(t for t in texts if t).strip()

    async def _chat_pointer(key: str) -> tuple[str | None, Card | None]:
        """The session id recorded for `key` — a card id or a view thread — unverified upstream."""
        view_file = view_chat_files.get(key)
        if view_file is not None:
            try:
                return json.loads(view_file.read_text()).get("session"), None
            except Exception:
                return None, None
        card = await (await _backend()).get_card(key)
        return (card.ext.get("verde.chat") or {}).get("session"), card

    async def _chat_session(key: str, create: bool) -> tuple[str | None, Card | None, bool]:
        """Resolve (session_id, card, freshly_minted) for `key` — a card id, or a view thread."""
        view_file = view_chat_files.get(key)
        sid, card = await _chat_pointer(key)
        if sid:
            try:
                await _verde(f"/session/{sid}", timeout=8)
            except urllib.error.HTTPError as e:
                # ONLY a definite 404 clears the pointer (a wiped opencode database). An
                # UNREACHABLE opencode must propagate instead: treating a timeout as "the
                # session is gone" would mint a fresh thread over the old one the moment
                # the outage ends — silently orphaning the whole conversation.
                if e.code == 404:
                    sid = None
                else:
                    raise
        if sid or not create:
            return sid, card, False
        title = f"kanban {key} chat" if card is None else f"kanban {key} — {card.title[:60]}"
        made = await _verde("/session", {"agent": verde_agent, "title": title}, timeout=15)
        sid = made["id"]
        if view_file is not None:
            view_file.parent.mkdir(parents=True, exist_ok=True)
            view_file.write_text(json.dumps({"session": sid}) + "\n")
        else:
            be = await _backend()
            await be.update_card(key, CardPatch(ext={"verde.chat": {"session": sid}}))
        return sid, card, True

    # A turn in flight, per session. The browser never waits on the turn itself: a request
    # held open for the minutes verde takes dies on the first network hiccup (Firefox drops
    # every in-flight request whenever a container's veth appears), so the send returns at
    # once and the thread is polled until `busy` clears. An entry holds the error of a
    # delivery that failed, handed over on the next history read and then forgotten.
    chat_turns: dict[str, dict[str, Any]] = {}

    async def _deliver(sid: str, text: str, turn: dict[str, Any]) -> None:
        # an aborted or cleared turn is no longer chat_turns[sid]; its late failure is not news
        try:
            await _verde(
                f"/session/{sid}/message",
                {"agent": verde_agent, "parts": [{"type": "text", "text": text}]},
                timeout=1800,
            )
        except OSError as e:
            if chat_turns.get(sid) is turn:
                chat_turns[sid] = {"error": f"verde/opencode: {e}"}
            return
        if chat_turns.get(sid) is turn:
            chat_turns.pop(sid)

    @app.get("/api/verde/chat/{key}")
    async def verde_chat_history(key: str) -> dict[str, Any]:
        try:
            sid, _, _ = await _chat_session(key, create=False)
        except OSError:
            return {"session": None, "messages": [], "offline": True}
        if not sid:
            return {"session": None, "messages": []}
        try:
            raw = await _verde(f"/session/{sid}/message", timeout=10) or []
        except OSError:
            raw = []
        messages = []
        for m in raw:
            info = m.get("info") or m
            if text := _chat_text(m):
                # the card-context prefixes are for verde, not for re-reading — the person
                # who typed the message never saw them
                while text.startswith(_CHAT_PREFIXES) and "]\n\n" in text:
                    text = text.partition("]\n\n")[2]
                created = (info.get("time") or {}).get("created")
                messages.append(
                    {
                        "role": "user" if info.get("role") == "user" else "ai",
                        "text": text,
                        "at": datetime.fromtimestamp(created / 1000, UTC).isoformat()
                        if isinstance(created, (int, float))
                        else None,
                    }
                )
        # THE CURRENT TURN'S STEPS, for a dock that would otherwise show nothing while verde works:
        # every tool part after the last human message, name, state and the first argument.
        activity: list[dict[str, str]] = []
        for m in raw:
            info = m.get("info") or m
            if info.get("role") == "user":
                activity = []
                continue
            for part in m.get("parts") or []:
                if not isinstance(part, dict) or part.get("type") != "tool":
                    continue
                state = part.get("state") or {}
                raw_arg = state.get("input")
                arg: dict[str, Any] = raw_arg if isinstance(raw_arg, dict) else {}
                first = next((str(v) for v in arg.values() if isinstance(v, (str, int))), "")
                tool = str(part.get("tool") or "")
                activity.append(
                    {
                        "tool": tool.rsplit("_", 1)[-1] if "_" in tool else tool,
                        "status": str(state.get("status") or ""),
                        "arg": first[:60],
                    }
                )
        turn = chat_turns.get(sid)
        error = turn.get("error") if turn else None
        if error:
            chat_turns.pop(sid, None)
        last = (raw[-1].get("info") or raw[-1]) if raw else {}
        # opencode stamps `completed` on an assistant message only when the turn is over, so a
        # turn this process did not start (a restart mid-turn) still reads as busy
        upstream_busy = last.get("role") == "assistant" and not (last.get("time") or {}).get(
            "completed"
        )
        busy = bool(turn and not error) or upstream_busy
        return {
            "session": sid,
            "messages": messages,
            "busy": busy,
            "error": error,
            "activity": activity[-12:],
        }

    @app.post("/api/verde/chat/{key}")
    async def verde_chat_send(key: str, body: ChatSendRequest) -> Any:
        text = body.text.strip()
        if not text:
            return JSONResponse({"message": "empty message"}, status_code=400)
        try:
            sid, card, fresh = await _chat_session(key, create=True)
        except OSError as e:
            return JSONResponse(
                {"message": f"verde's opencode is not reachable at {verde_url} — {e}"},
                status_code=502,
            )
        if sid is None:
            return JSONResponse(
                {"message": "verde's opencode returned no session to send to"}, status_code=502
            )
        if card is not None and not fresh:
            # a failed FIRST send would leave the session existing but pinless forever —
            # so the pin rides the first message that actually lands, not session creation
            try:
                fresh = not (await _verde(f"/session/{sid}/message", timeout=10) or [])
            except OSError:
                pass
        if fresh and card is not None:
            # the one place the thread learns WHICH card it is about; verde's board MCP
            # covers everything deeper than the title
            text = f"[this chat is pinned to kanban card {card.id}: {card.title}]\n\n{text}"
        if card is not None and (ask := _open_question_note(card)):
            text = f"{ask}\n\n{text}"
        # THE BOARD THREAD LEARNS WHERE JAN IS: which board he is looking at, and the cards he
        # tagged for this message — each with its lane, so verde need not look them up first.
        lead: list[str] = []
        if key == "board" and body.board:
            lead.append(f"[you are on board {body.board}]")
        if key == "worklog":
            try:
                summary = await worklog_summary(body.worklog_days or 30)
                lead.append(worklog_core.chat_note(summary))
            except Exception as e:
                lead.append(f"[worklog view: the rows could not be read here ({e})]")
        be = await _backend()
        for about in body.about[:8]:
            try:
                tagged = await be.get_card(about)
            except KanbanError:
                continue
            place = tagged.placements[0] if tagged.placements else None
            lane = ""
            if place:
                try:
                    board = await be.get_board(place.board_id)
                    lane = next((c.name for c in board.columns if c.id == place.column_id), "")
                except KanbanError:
                    lane = ""
            lead.append(
                f"[about card {tagged.id}: {tagged.title}{f' — in {lane}' if lane else ''}]"
            )
        if lead:
            text = "\n".join(lead) + f"\n\n{text}"
        if sid in chat_turns and chat_turns[sid].get("error") is None:
            return JSONResponse(
                {"message": "verde is still answering the last message"}, status_code=409
            )
        turn = {"started": datetime.now(UTC).isoformat()}
        chat_turns[sid] = turn
        asyncio.get_running_loop().create_task(_deliver(sid, text, turn))
        return {"session": sid, "pending": True}

    @app.post("/api/verde/chat/{key}/abort")
    async def verde_chat_abort(key: str) -> Any:
        try:
            sid, _ = await _chat_pointer(key)
            if sid:
                await _verde(f"/session/{sid}/abort", {}, timeout=15)
        except OSError as e:
            return JSONResponse(
                {"message": f"verde's opencode is not reachable at {verde_url} — {e}"},
                status_code=502,
            )
        if sid:
            chat_turns.pop(sid, None)
        return {"session": sid, "aborted": bool(sid)}

    @app.post("/api/verde/chat/{key}/clear")
    async def verde_chat_clear(key: str) -> Any:
        """Forget the pointer; the old opencode session is left in verde's store untouched."""
        sid, _ = await _chat_pointer(key)
        if sid:
            chat_turns.pop(sid, None)
            try:
                await _verde(f"/session/{sid}/abort", {}, timeout=8)
            except OSError:
                pass
        view_file = view_chat_files.get(key)
        if view_file is not None:
            view_file.unlink(missing_ok=True)
        elif sid:
            await (await _backend()).update_card(key, CardPatch(ext={"verde.chat": None}))
        return {"session": None, "cleared": bool(sid)}

    @app.post("/api/cards/{card_id}/work-report/needs/{need_id}/resolve")
    async def resolve_need(card_id: str, need_id: str, body: ResolveNeedRequest) -> Card:
        """A need on a person is closed by that person, in place, with what they did."""
        be = await _backend()
        card = await be.get_card(card_id)
        wr = (card.ext or {}).get(WORK_REPORT_EXT_KEY) or {}
        needs = wr.get("needs") if isinstance(wr, dict) else None
        if not any(isinstance(n, dict) and str(n.get("id")) == need_id for n in (needs or [])):
            raise NotFound(f"card {card_id!r} has no need {need_id!r}")
        return await record_work_report(
            be,
            card_id,
            "needs",
            {
                "id": need_id,
                "status": "resolved",
                "resolution": body.resolution,
                "resolved_by": actor or "unknown",
            },
        )

    @app.post("/api/cards/{card_id}/work-report/questions/{question_id}/answer")
    async def answer_question(card_id: str, question_id: str, body: AnswerQuestionRequest) -> Card:
        return await answer_work_report_question(
            await _backend(),
            card_id,
            question_id,
            body.answer,
            author=body.author or actor or "unknown",
            hold_roles=body.hold_roles,
        )

    @app.post("/api/cards/{card_id}/actions")
    async def record_card_action(card_id: str, body: ActionRequest) -> dict[str, Any]:
        """Record one custom-action click as a change-log event; the endpoint is generic —
        consumers decide what a `kind` means, except `publish`, whose payload is validated here
        because a queue on the other end reads `request`/`source`/`text` off it."""
        be = await _backend()
        rec = core.unwrap(be, core.RecordingBackend)
        if not rec:
            raise NotSupported("recording an action needs the core stack")
        if not body.kind:
            raise Conflict("an action needs a kind")
        if body.kind == "publish":
            _validate_publish_payload(body.payload)
        card = await be.get_card(card_id)
        board_id = card.placements[0].board_id if card.placements else None
        event = core.ChangeEvent(
            actor=rec.actor,
            entity="action",
            entity_id=card_id,
            op="clicked",
            board_id=board_id,
            data={"card_id": card_id, "kind": body.kind, **body.payload},
        )
        stamped = await rec.changelog.append(event)
        return stamped.model_dump(mode="json")

    @app.post("/api/cards/{card_id}/checks/{key}")
    async def record_check_api(card_id: str, key: str, body: CheckResultRequest) -> Card:
        """Record a declared check's result as the UI's actor — a human confirming something."""
        be = await _backend()
        return await record_check_result(be, card_id, key, body.status, body.evidence)

    @app.post("/api/cards/{card_id}/attention/clear")
    async def clear_attention_api(card_id: str, body: RetryRequest) -> Card:
        """Resolve an attention flag WITHOUT retrying — the dashboard's "resolve" action.

        `retry` also clears attention, but it additionally wipes the attempt counter and moves
        the card to `ready`; that is a different decision. Answering a question or simply
        acknowledging a warn should not relaunch the card.
        """
        be = await _backend()
        if not core.unwrap(be, core.RecordingBackend):
            raise NotSupported("clearing attention needs the core stack")
        resolution = body.resolution or "resolved from the dashboard"
        # An OPEN QUESTION blocks the card by itself: the dashboard synthesises the attention
        # banner from one even when no flag is set (board.html, AIR-2732). So clearing only the
        # flag made Resolve a no-op that reported success — the banner re-rendered unchanged, and
        # the card stayed blocked. Whatever put the question there, the human just said it is
        # handled; close it too, or this button lies.
        for question in open_questions(await be.get_card(card_id)):
            await cancel_work_report_question(
                be, card_id, str(question.get("id")), resolution, author=actor
            )
        await be.clear_attention(card_id, resolution)
        return await be.get_card(card_id)

    @app.post("/api/cards/{card_id}/retry")
    async def retry_card(card_id: str, body: RetryRequest) -> Card:
        be = await _backend()
        card = await be.get_card(card_id)
        ext = dict(card.ext or {})
        work = dict(ext.get("work") or {})
        # BOTH counters, or Retry is a placebo: `attempts` is the per-run failure count, but the
        # dispatcher's cycle cap counts `dispatches` (loop.py: _dispatches). Clearing only
        # `attempts` sent the card back to `ready` still holding dispatches >= cap, so the very
        # next dispatcher tick re-raised the block flag — the button appeared to do nothing.
        work.pop("attempts", None)
        work.pop("dispatches", None)
        work.pop("retry_at", None)
        patch_ext: dict[str, object] = {"work": work}
        if "kanban_pro.attention" in ext:
            patch_ext["kanban_pro.attention"] = None
        if ATTENTION_HELD_EXT_KEY in ext:
            patch_ext[ATTENTION_HELD_EXT_KEY] = None
        card = await be.update_card(card_id, CardPatch(ext=patch_ext))
        if core.unwrap(be, core.RecordingBackend):
            resolution = body.resolution or "retry requested from UI"
            # Same reason as Resolve above: an open question blocks the card on its own, so a Retry
            # that left one open put the card back in `ready` and STILL showed the banner — and the
            # next worker inherits a question whose asker is a run that no longer exists.
            for question in open_questions(card):
                await cancel_work_report_question(
                    be, card_id, str(question.get("id")), resolution, author=actor
                )
            await be.clear_attention(card_id, resolution)
            card = await be.get_card(card_id)
        placement = card.placements[0] if card.placements else None
        if placement is None:
            raise NotFound(f"card {card_id!r} has no board placement")
        ready = next(
            (c for c in await be.list_columns(placement.board_id) if c.name == "ready"), None
        )
        if ready is None:
            raise NotFound(f"board {placement.board_id!r} has no 'ready' column")
        return await be.move_card(card_id, placement.board_id, ready.id, 0)

    # --- worklog: what Jan owes Jira, per ticket, over a trailing window ---

    async def _card_ticket_data(be: core.CoreBackend) -> dict[str, dict[str, Any]]:
        """ticket key -> {"estimate": our agreed minutes or None, "agent_minutes": int}, summed
        across every card (any board) that carries that key — see AGENTS.md: several cards
        (a ticket card and its [BUILD] child) can share one key."""
        out: dict[str, dict[str, Any]] = {}
        claims = _claims(be)
        live = await claims.live() if claims else {}
        for board in await be.list_boards():
            try:
                cards = await be.list_cards(board.id, include_archived=True)
            except KanbanError:
                continue
            lanes = {c.id: c for c in board.columns}
            card_by_id = {c.id: c for c in cards}
            parent_of: dict[str, str] = {}
            try:
                for rel in await be.list_relations_for_board(board.id):
                    parent_id, child_id = (
                        (rel.from_card, rel.to_card)
                        if rel.kind == RelationKind.PARENT
                        else (rel.to_card, rel.from_card)
                        if rel.kind == RelationKind.CHILD
                        else (None, None)
                    )
                    if parent_id is not None and child_id is not None:
                        parent_of[child_id] = parent_id
            except Exception:  # noqa: BLE001 — kinship is a bonus for the estimate fallback
                pass
            for card in cards:
                key = _ticket_key(card)
                if not key:
                    continue
                ext = card.ext if isinstance(card.ext, dict) else {}
                parent_card = card_by_id.get(parent_of.get(card.id, ""))
                parent_exts = (
                    [parent_card.ext] if parent_card and isinstance(parent_card.ext, dict) else []
                )
                estimate = worklog_core.ticket_estimate_minutes(ext, parent_exts)
                agent_min = worklog_core.agent_minutes_for_sessions(_session_sources(ext))
                row = out.setdefault(key, {"estimate": None, "agent_minutes": 0, "cards": []})
                if row["estimate"] is None and estimate is not None:
                    row["estimate"] = estimate
                row["agent_minutes"] += agent_min
                if card.archived:
                    continue
                place = next((p for p in card.placements if p.board_id == board.id), None)
                lane = lanes.get(place.column_id) if place else None
                row["cards"].append(
                    worklog_core.CardState(
                        id=card.id,
                        board=board.name,
                        lane=lane.name if lane else "",
                        category=lane.category.value if lane else "",
                        running=card.id in live,
                        root=card.id not in parent_of,
                        customer=(board.ext or {}).get("kanban_pro.kind") == "customer",
                    )
                )
        return out

    @app.get("/api/projects")
    async def projects() -> dict[str, object]:
        """The projects page: every registry project with its state, customer, boards and what
        codehost-pro watches for it. `watches` is null on a row when codehost-pro could not
        be read."""
        registry = _registry_rows()
        be = await _backend()
        by_id = {b.id: b for b in await be.list_boards()}
        wanted = {str(r.get(k) or "") for r in registry for k in ("name", "jira_key")}
        boards = {bid: (by_id[bid], await be.list_cards(bid)) for bid in wanted if bid in by_id}
        code, out, _err = await worklog_core.run_codehost_cli(["subscriptions"])
        subs = None
        if code == 0:
            subs = []
            for line in out.splitlines():
                try:
                    subs.append(json.loads(line))
                except ValueError:
                    continue
        gitlab_of = {
            str(r.get("name")): await asyncio.to_thread(_gitlab_path, str(r.get("path") or ""))
            for r in registry
            if r.get("name") and r.get("path")
        }
        return {"projects": projects_core.project_rows(registry, boards, subs, gitlab_of)}

    @app.post("/api/projects/{name}/{action}")
    async def project_action(name: str, action: str) -> dict[str, object]:
        """Suspend or unsuspend a project through verde, which owns what listens for it."""
        if action not in ("suspend", "unsuspend"):
            raise HTTPException(status_code=404, detail=f"no project action {action!r}")
        if name not in {str(r.get("name")) for r in _registry_rows()}:
            raise HTTPException(status_code=404, detail=f"no project {name!r} in the registry")
        argv = [
            *os.environ.get(_VERDE_CMD_ENV, _VERDE_CMD_DEFAULT).split(),
            "project",
            action,
            name,
            "--apply",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=180)
        except (OSError, TimeoutError) as exc:
            return {"ok": False, "reason": f"couldn't run verde: {exc}"}
        text = (out.decode() + err.decode()).strip()
        if proc.returncode != 0:
            return {"ok": False, "reason": text.splitlines()[-1] if text else "verde failed"}
        return {"ok": True, "log": text.splitlines()}

    @app.get("/api/worklog")
    async def worklog_summary(
        days: int = 30, due_days: int = 0, fresh: bool = False
    ) -> worklog_core.WorklogSummary:
        """The worklog view's one call: the 30-day strip, and one row per ticket that has
        tracked time or a Jira worklog in the window. See `core/worklog.py` for the rules;
        the Jira reads themselves are `core/worklog_jira.py`, kanban-pro's own adapter, TTL-
        cached — `fresh=true` bypasses that cache."""
        be = await _backend()
        dates = worklog_core.window_dates(days)
        all_time_dates = worklog_core.window_dates(worklog_core.ALL_TIME_DAYS)
        worklog_url = os.environ.get(worklog_core.WORKLOG_URL_ENV, worklog_core.WORKLOG_URL_DEFAULT)
        raw_days, ticket_data, my_result, my_result_all, all_time_days = await asyncio.gather(
            worklog_core.fetch_days(worklog_url, dates),
            _card_ticket_data(be),
            worklog_jira.cached_my_worklogs(dates[0], dates[-1], fresh=fresh),
            worklog_jira.cached_my_worklogs(all_time_dates[0], all_time_dates[-1], fresh=fresh),
            worklog_core.all_time_day_buckets(worklog_url),
        )
        day_buckets = worklog_core.build_days(dates, raw_days)
        tracked = worklog_core.tracked_by_ticket(day_buckets)

        jira_error: str | None = None
        my_worklogs: dict[str, Any] = my_result
        if "error" in my_result:
            jira_error = str(my_result["error"])
            my_worklogs = {"rows": [], "totals_by_day": {}, "hit_keys": {}}
        worklog_core.apply_logged_marker(day_buckets, my_worklogs.get("totals_by_day") or {})
        worklog_core.mark_unlogged_segment(day_buckets)

        my_worklogs_all: dict[str, Any] = my_result_all
        if "error" in my_result_all:
            jira_error = jira_error or str(my_result_all["error"])
            my_worklogs_all = {"rows": [], "totals_by_day": {}, "hit_keys": {}}
        tracking_start_date = worklog_core.tracking_start(all_time_days)
        all_time = {k: m for k, (m, _) in worklog_core.tracked_by_ticket(all_time_days).items()}
        #: Jan's own worklogs dated on/after tracking start, per ticket — what the audit tab's
        #: "logged" bar is; other people's worklogs are never in `my_worklogs_all` to begin with
        jan_logged_since: dict[str, int] = {}
        #: keys Jan logged in Jira before tracking existed — cannot be judged against an estimate
        jan_logged_before: set[str] = set()
        for row in my_worklogs_all.get("rows") or []:
            key = row.get("key")
            minutes = row.get("minutes")
            if not key or not isinstance(minutes, (int, float)) or isinstance(minutes, bool):
                continue
            day = str(row.get("date") or "")
            if tracking_start_date is not None and day < tracking_start_date:
                jan_logged_before.add(key)
            else:
                jan_logged_since[key] = jan_logged_since.get(key, 0) + int(minutes)

        #: keys Jan logged a worklog of his own on, in the window — every other universe key
        #: is there only because it was TRACKED (worklog-pro's human clock), never a Jira one
        hit_keys: dict[str, str] = my_worklogs.get("hit_keys") or {}
        #: Jan's own minutes IN THIS WINDOW — display only ("N you"), and the fallback for the
        #: proposal subtraction when Jira carries no ticket-wide total at all.
        window_logged_by_key: dict[str, int] = {}
        #: key -> date -> (minutes, comment): Jan's own worklogs, one per day as log-work sets them
        my_days: dict[str, dict[str, tuple[int, str]]] = {}
        for row in my_worklogs.get("rows") or []:
            key = row.get("key")
            minutes = row.get("minutes")
            if key and isinstance(minutes, (int, float)) and not isinstance(minutes, bool):
                window_logged_by_key[key] = window_logged_by_key.get(key, 0) + int(minutes)
                day = str(row.get("date") or "")
                prev, note = my_days.setdefault(key, {}).get(day, (0, ""))
                my_days[key][day] = (prev + int(minutes), note or str(row.get("comment") or ""))

        universe = sorted(set(tracked) | set(hit_keys))

        async def _lookup(key: str) -> tuple[str, dict[str, Any] | None, str | None]:
            """-> (key, data, error). `data` is None when no configured site's whitelist
            claims the key's project; `error` is set only when the read itself failed."""
            try:
                data = await worklog_jira.cached_ticket_lookup(key, fresh=fresh)
            except (KanbanError, ValueError, RuntimeError) as exc:
                return key, None, str(exc) or "unavailable"
            return key, data, None

        lookups = await asyncio.gather(*(_lookup(k) for k in universe))

        not_whitelisted: set[str] = set()
        #: key -> why Jira returned nothing for it; such a key is never proposed
        jira_unread: dict[str, str] = {}
        ticket_by_key: dict[str, dict[str, Any]] = {}
        for key, data, err in lookups:
            if err is not None:
                jira_unread[key] = err
            elif data is None:
                not_whitelisted.add(key)
            elif data.get("not_found"):
                jira_unread[key] = "not_found"
            else:
                ticket_by_key[key] = data

        # a customer ticket's copy in our own Jira carries its time even when the copy has
        # none of its own yet, so it joins the universe here rather than only when tracked
        already_copies = set(
            worklog_core.mirror_pairs(
                {k: t.get("summary") or "" for k, t in ticket_by_key.items()}
            ).values()
        )
        copies = await worklog_jira.find_copies(
            [k for k in ticket_by_key if k not in already_copies], fresh=fresh
        )
        for copy_key in sorted({c for c in copies.values() if c not in ticket_by_key}):
            _, data, err = await _lookup(copy_key)
            if err is None and data and not data.get("not_found"):
                ticket_by_key[copy_key] = data
                universe.append(copy_key)
        summaries = {k: t.get("summary") or "" for k, t in ticket_by_key.items()}
        pairs = {
            orig: copy
            for orig, copy in worklog_core.mirror_pairs(summaries).items()
            if orig in universe and copy in universe
        }
        mirrors_of: dict[str, list[str]] = {}
        for orig, copy in pairs.items():
            mirrors_of.setdefault(copy, []).append(orig)
            o_min, o_last = tracked.pop(orig, (0, ""))
            c_min, c_last = tracked.get(copy, (0, ""))
            if o_min or c_min:
                tracked[copy] = (c_min + o_min, max(c_last, o_last) or dates[-1])
            o_cd = ticket_data.pop(orig, None)
            if o_cd:
                c_cd = ticket_data.setdefault(
                    copy, {"estimate": None, "agent_minutes": 0, "cards": []}
                )
                c_cd["agent_minutes"] += o_cd["agent_minutes"]
                c_cd["cards"] = c_cd.get("cards", []) + o_cd.get("cards", [])
                if c_cd["estimate"] is None:
                    c_cd["estimate"] = o_cd["estimate"]
        universe = [k for k in universe if k not in pairs]

        rows: list[worklog_core.TicketRow] = []
        for key in universe:
            tracked_min, last_date = tracked.get(key, (0, dates[-1]))
            t = ticket_by_key.get(key)
            cd = ticket_data.get(key, {"estimate": None, "agent_minutes": 0})
            if key in not_whitelisted or t is None:
                rows.append(
                    worklog_core.TicketRow(
                        key=key,
                        tracked_minutes=tracked_min,
                        our_estimate_minutes=cd["estimate"],
                        agent_minutes=cd["agent_minutes"],
                        not_whitelisted=key in not_whitelisted,
                        jira_unread=None
                        if key in not_whitelisted
                        else jira_unread.get(key, "unavailable"),
                    )
                )
                continue
            jira_estimate = t.get("estimate_minutes")
            # `logged_minutes` is the TICKET'S own total (everyone, all time); the window
            # slice is only ever a fallback for a ticket with no ticket-wide total at all.
            logged_total = t.get("logged_minutes")
            logged_window = window_logged_by_key.get(key, 0)
            summary = t.get("summary") or ""
            site = t.get("site")
            url = t.get("url")
            status_category = t.get("status_category")
            # The estimate is for the ticket as a WHOLE, so what's already logged must be too —
            # a ticket logged before this window opened is not proposed again (item 2, Jan).
            already_logged = logged_total if isinstance(logged_total, int) else logged_window
            proposal, decision, fully_logged = worklog_core.build_proposal(
                jira_estimate=jira_estimate if isinstance(jira_estimate, int) else None,
                our_estimate=cd["estimate"],
                tracked=tracked_min,
                already_logged=already_logged,
                last_date=last_date,
            )
            base = jira_estimate if jira_estimate else cd["estimate"]
            rows.append(
                worklog_core.TicketRow(
                    key=key,
                    site=site,
                    summary=summary,
                    url=url,
                    status_category=status_category,
                    jira_estimate_minutes=jira_estimate if isinstance(jira_estimate, int) else None,
                    our_estimate_minutes=cd["estimate"],
                    tracked_minutes=tracked_min,
                    agent_minutes=cd["agent_minutes"],
                    over_estimate=bool(base) and tracked_min > base * 1.25,
                    jira_minutes_window=logged_window,
                    jira_minutes_total=logged_total if isinstance(logged_total, int) else None,
                    proposal=proposal,
                    decision=decision,
                    needs_decision=decision is not None,
                    fully_logged=fully_logged,
                    mirrors=sorted(mirrors_of.get(key, [])),
                )
            )
        skips = (await prefs_store.get_all(_prefs_actor())).get(worklog_core.SKIP_PREF) or {}
        for r in rows:
            t = ticket_by_key.get(r.key)
            r.jira_status = t.get("status") if t else None
            r.my_worklogs = [
                worklog_core.MyWorklog(date=day, minutes=m, comment=c)
                for day, (m, c) in sorted(my_days.get(r.key, {}).items())
            ]
            r.cards = ticket_data.get(r.key, {}).get("cards", [])
            own = all_time.get(r.key)
            if own is not None:
                r.tracked_all_minutes = own + sum(all_time.get(m) or 0 for m in r.mirrors)
            r.jan_logged_minutes = jan_logged_since.get(r.key, 0) + sum(
                jan_logged_since.get(m, 0) for m in r.mirrors
            )
            r.started_before_tracking = r.key in jan_logged_before or any(
                m in jan_logged_before for m in r.mirrors
            )
            r.log_verdict, r.log_low_minutes, r.log_high_minutes = worklog_core.log_verdict(
                jira_estimate=r.jira_estimate_minutes,
                our_estimate=r.our_estimate_minutes,
                tracked=r.tracked_all_minutes
                if r.tracked_all_minutes is not None
                else r.tracked_minutes,
                jan_logged=r.jan_logged_minutes,
                logged_total=r.jira_minutes_total,
                started_before_tracking=r.started_before_tracking,
            )
            skip = skips.get(r.key) if isinstance(skips, dict) else None
            if isinstance(skip, dict) and not r.not_whitelisted and not r.jira_unread:
                worklog_core.apply_skip(r, skip, tracked.get(r.key, (0, dates[-1]))[1])
        rows.sort(
            key=lambda r: (
                not r.needs_decision,
                -(r.proposal.minutes if r.proposal else 0),
                r.key,
            )
        )
        owed = sum(r.proposal.minutes for r in rows if r.proposal)
        summary_out = worklog_core.WorklogSummary(
            days_requested=len(dates),
            since=dates[0],
            until=dates[-1],
            owed_minutes=owed,
            needs_decision_count=sum(1 for r in rows if r.needs_decision),
            tracked_ticket_minutes=sum(b.ticket_minutes for b in day_buckets),
            logged_minutes=sum(b.logged_minutes for b in day_buckets),
            days=day_buckets,
            tickets=rows,
            jira_error=jira_error,
            due_days=due_days,
            tracking_start=tracking_start_date,
        )
        loggable = {
            r.key for r in rows if not r.not_whitelisted and not r.jira_unread and not r.skipped
        }
        for r in rows:
            loggable.update(r.mirrors if r.key in loggable else [])
        summary_out.overdue = worklog_core.overdue_days(
            day_buckets, loggable, due_days, datetime.now().date()
        )
        return summary_out

    #: due_days -> (monotonic time, overdue days): the header badge reads this, never a live walk
    overdue_cache: dict[int, tuple[float, list[worklog_core.OverdueDay], str | None]] = {}
    overdue_lock = asyncio.Lock()

    @app.get("/api/worklog/overdue")
    async def worklog_overdue(due_days: int = 1, fresh: bool = False) -> dict[str, object]:
        """Days past Jan's logging deadline, for the Worklog button. A full worklog read takes
        seconds, so the answer is cached for ten minutes; `fresh` forces a new read."""
        if due_days <= 0:
            return {"due_days": 0, "days": []}
        async with overdue_lock:
            hit = overdue_cache.get(due_days)
            if fresh or hit is None or time.monotonic() - hit[0] > 600:
                summary = await worklog_summary(
                    days=max(14, due_days + 7), due_days=due_days, fresh=fresh
                )
                hit = (time.monotonic(), summary.overdue, summary.jira_error)
                overdue_cache[due_days] = hit
        out: dict[str, object] = {"due_days": due_days, "days": [d.model_dump() for d in hit[1]]}
        if hit[2]:
            out["jira_error"] = hit[2]
        return out

    @app.post("/api/worklog/log")
    async def worklog_log(body: WorklogLogRequest) -> dict[str, object]:
        """A real Jira write, on Jan's click alone. Sets that ticket/day's worklog duration, or
        REMOVES it when `minutes` is 0 — codehost-pro's `log-work` is idempotent per (ticket,
        day) either way, so both are safe to retry. An `add` is not: it is refused unless the
        day's current value can be read first, and `add` with 0 is refused outright (there is
        nothing to add to a removal).

        On success the response carries `before`/`after` — the day's total immediately before
        and after this write — and, when `before` was readable, the write is appended to the
        `worklog_published` pref (last 7 days) so the page can offer an Undo."""
        if body.add and body.minutes == 0:
            return {"ok": False, "reason": "0 removes a day; there is nothing to add to that"}
        have = await worklog_jira.my_minutes_on(body.key, body.date)
        minutes = body.minutes
        if body.add:
            if have is None:
                return {
                    "ok": False,
                    "reason": f"could not read your worklog on {body.key} for {body.date} "
                    "from Jira, so nothing was sent",
                }
            minutes += have
        args = ["log-work", body.key, "--minutes", str(minutes), "--date", body.date]
        if body.start:
            args += ["--start", body.start]
        if body.comment:
            args += ["--comment", body.comment]
        code, out, err = await worklog_core.run_codehost_cli(args)
        worklog_jira.invalidate()
        if code == 0:
            try:
                data = json.loads(out)
            except ValueError:
                data = {}
            result: dict[str, object] = {
                "ok": True,
                "before": have,
                "after": minutes,
                **(data if isinstance(data, dict) else {}),
            }
            if have is not None:
                actor = _prefs_actor()
                stored = (await prefs_store.get_all(actor)).get(worklog_core.PUBLISHED_PREF)
                current = stored if isinstance(stored, list) else []
                entry = {
                    "key": body.key,
                    "date": body.date,
                    "before": have,
                    "after": minutes,
                    "at": datetime.now(UTC).isoformat(),
                }
                next_published = worklog_core.next_published(current, entry, now=datetime.now(UTC))
                await prefs_store.set(actor, worklog_core.PUBLISHED_PREF, next_published)
            return result
        if code == 3:
            return {"ok": None, "unknown": True, "message": (out or err or "").strip()[:500]}
        try:
            reason = json.loads(err)
        except ValueError:
            reason = {"error": "unavailable", "reason": (err or out or "").strip()[:500]}
        return {"ok": False, **(reason if isinstance(reason, dict) else {})}

    @app.post("/api/worklog/confirm")
    async def worklog_confirm(body: WorklogConfirmRequest) -> dict[str, object]:
        """Approve one day's derived tiling on Jan's click — what the HUMAN clock counts.
        Confirming a day again replaces the earlier approval; a future day is refused."""
        if body.date > datetime.now().date().isoformat():
            return {"ok": False, "reason": f"{body.date} has not happened yet"}
        worklog_url = os.environ.get(worklog_core.WORKLOG_URL_ENV, worklog_core.WORKLOG_URL_DEFAULT)
        try:
            data = await asyncio.to_thread(worklog_core.confirm_day, worklog_url, body.date)
        except Exception as exc:  # noqa: BLE001 — the reason goes back to the page
            return {"ok": False, "reason": f"the worklog service refused or is down: {exc}"}
        return {"ok": True, **(data if isinstance(data, dict) else {})}

    # --- change feed: pull + SSE push ---

    @app.get("/api/changes")
    async def changes(
        since: int = 0, limit: int = 100, card_id: str | None = None
    ) -> list[core.ChangeEvent]:
        log = _changelog(await _backend())
        if log is None:
            raise NotSupported("change-log is not wired for this backend")
        return await log.since(since, min(max(limit, 1), 500), card_id)

    @app.get("/api/events")
    async def events(request: Request, since: int = 0) -> StreamingResponse:
        """SSE stream of change events. Browser reconnects resume via Last-Event-ID."""
        log = _changelog(await _backend())
        if log is None:
            raise NotSupported("change-log is not wired for this backend")
        last_event_id = request.headers.get("last-event-id")
        start = int(last_event_id) if last_event_id else since

        async def stream() -> AsyncIterator[str]:
            cursor = start
            yield "retry: 2000\n\n"
            idle_ticks = 0
            while not await request.is_disconnected():
                batch = await log.since(cursor, 200)
                if batch:
                    for event in batch:
                        yield f"id: {event.seq}\ndata: {event.model_dump_json()}\n\n"
                    cursor = batch[-1].seq
                    idle_ticks = 0
                else:
                    # instant wake on same-process writes; 2s re-check for foreign ones
                    await log.wait_for_change(2.0)
                    # Heartbeat comment (~every 16s idle): keeps intermediaries from
                    # buffering/timing out an event-less stream, and lets a dead
                    # connection surface as a write error instead of hanging silent —
                    # the client relies on that to trigger its reconnect.
                    idle_ticks += 1
                    if idle_ticks >= 8:
                        idle_ticks = 0
                        yield ": ping\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    return app


def main() -> None:
    """Entry point: `kanban-pro-ui` — the ONLY way the UI starts (on-demand rule)."""
    parser = argparse.ArgumentParser(
        prog="kanban-pro-ui",
        description="kanban-pro web UI + HTTP API (push-fed board; started on demand only)",
    )
    parser.add_argument("--profile", default=None, help=f"backend profile (${PROFILE_ENV})")
    parser.add_argument(
        "--actor", default=None, help=f"identity for writes made through the UI (${ACTOR_ENV})"
    )
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: localhost)")
    parser.add_argument("--port", type=int, default=8747, help="port (default: 8747)")
    parser.add_argument(
        "--keys",
        nargs="?",
        const="",
        default=None,
        metavar="FILE",
        help=(
            "authenticate every request against this keyfile, and take the actor and the board "
            f"scope FROM THE KEY (default {default_keys_path()}, or ${KEYS_ENV}). The browser "
            "gets its key once via http://host:port/?key=… and keeps it in a cookie. Without "
            "it there is no authentication and --actor applies to everything"
        ),
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=f"kanban-pro {__version__}")
    args = parser.parse_args()

    import uvicorn

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO)
    keyring = None
    if args.keys is not None:
        try:
            keyring = KeyRing.load_if_configured(
                Path(args.keys).expanduser() if args.keys else default_keys_path()
            )
        except KeyRingError as exc:
            parser.error(str(exc))
    app = create_app(profile=args.profile, actor=args.actor or "human:ui", keyring=keyring)
    logger.info(
        "kanban-pro UI on http://%s:%s (profile=%s, %s)",
        args.host,
        args.port,
        args.profile,
        f"{len(keyring)} key(s): {', '.join(keyring.labels)}" if keyring else "NO AUTH",
    )
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="info",
        # SSE streams never end on their own; without this, Ctrl+C/SIGTERM hangs
        # forever "gracefully" waiting for open event streams. Force-close instead.
        timeout_graceful_shutdown=2,
    )


__all__ = ["create_app", "main"]
