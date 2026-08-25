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
import json
import logging
import os
import re
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from pydantic import BaseModel

from kanban_pro import __version__, core
from kanban_pro.auth import (
    COOKIE_NAME,
    KEYS_ENV,
    KeyRing,
    KeyRingError,
    PrincipalMiddleware,
    current_principal,
    default_keys_path,
)
from kanban_pro.config import ACTOR_ENV, PROFILE_ENV, build_backend
from kanban_pro.core.work_report import (
    answer_work_report_question,
    cancel_work_report_question,
    open_questions,
)
from kanban_pro.domain import Board, Card, CardPatch, Comment
from kanban_pro.ports import KanbanError, NotFound, NotSupported
from kanban_pro.rpc import STATUS_BY_CODE, RpcRequest, encode_result, invoke, service_operations

logger = logging.getLogger("kanban_pro.api")

#: taxonomy -> HTTP lives in kanban_pro.rpc, which is also what the /rpc client decodes against.
#: Two copies would drift the moment a code was added, and the drift would be invisible.
_STATUS = STATUS_BY_CODE

_UI_FILE = Path(__file__).parent / "board.html"
#: animated agent status icons (monochrome SVG, transparent bg, looping,
#: honouring prefers-reduced-motion).
#: Served raw and INLINED by the page, not <img>-embedded, so the UI can recolour their strokes to
#: the agent's own hue — as shipped they are black-on-white, i.e. invisible on a dark board.
_AGENTS_DIR = Path(__file__).parent / "agents"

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

#: How long the browser keeps the key it was handed via `?key=`. A month, so the board is not
#: a re-authentication chore; re-visiting the `?key=` URL replaces it, and it is the only
#: credential store the page has.
_COOKIE_MAX_AGE = 30 * 24 * 3600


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
        out.append(
            {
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
        )
    bound = ext.get("kanban_pro.sessions")
    for role, b in (bound if isinstance(bound, dict) else {}).items():
        if isinstance(b, dict) and b.get("log"):
            out.append(
                {
                    "role": str(role),
                    "log": b["log"],
                    "kind": b.get("kind"),
                    "actor": b.get("actor"),
                    "runtime": b.get("runtime"),
                    "model": b.get("model"),
                    "where": b.get("where"),
                    "at": b.get("at"),
                }
            )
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


class AnswerQuestionRequest(BaseModel):
    answer: str
    author: str | None = None


class RetryRequest(BaseModel):
    resolution: str | None = None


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

    @app.get("/agents/{name}.svg")
    async def agent_icon(name: str) -> Response:
        """One animated icon per agent ROLE — shown while that agent is actually working a card."""
        path = (_AGENTS_DIR / f"{name}.svg").resolve()
        if not path.is_file() or path.parent != _AGENTS_DIR.resolve():
            raise NotFound(f"no animation for {name!r}")
        # `max-age=3600` meant a swapped icon file kept serving the OLD art for an hour — the v2
        # icon set landed on disk and the browser refused to show it. These are ~2.5 KB off
        # localhost and the page caches them in memory for its lifetime anyway (animCache), so
        # there is nothing to buy by caching them in the browser too. Revalidate every time.
        return Response(
            path.read_text(), media_type="image/svg+xml", headers={"Cache-Control": "no-cache"}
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
        manifest_path = Path(
            os.environ.get(
                "KANBAN_PRO_AGENT_MANIFEST", str(Path.home() / "verde" / "out" / "manifest.json")
            )
        )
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
            agents = (json.loads(manifest_path.read_text()) or {}).get("agents") or {}
        except (OSError, ValueError):
            agents = {}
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
        # HUMAN TIME PER TICKET, read from worklog-pro's own sqlite.
        #
        # The board can only ever see AGENT time — run durations stamped on a card — and billing
        # that as the whole job is how a day's work reported as 33 minutes. Human time is tracked
        # separately BECAUSE the two must never be summed: an agent may work three cards at once
        # and that overlap is real, a person may not.
        #
        # CONFIRMED entries only. A derived day is a proposal until it is approved, and a chip on
        # a card is exactly the kind of number that gets invoiced without anyone re-checking it.
        #
        # Read-only, one query per page rather than per card, and absent is fine — worklog-pro is
        # optional and the board must render without it. Same shape as the dispatcher manifest
        # read above: a sibling service's file, never a write.
        human_minutes: dict[str, int] = {}
        wl = Path(
            os.environ.get("WORKLOG_PRO_DB")
            or (
                Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
                / "worklog-pro"
                / "worklog.db"
            )
        )
        if wl.exists():
            try:
                import sqlite3

                con = sqlite3.connect(f"file:{wl}?mode=ro", uri=True, timeout=1.0)
                try:
                    for (raw,) in con.execute("SELECT entries FROM confirmations"):
                        for e in json.loads(raw) or []:
                            key = e.get("ticket")
                            mins = e.get("minutes")
                            if key and isinstance(mins, int):
                                human_minutes[key] = human_minutes.get(key, 0) + mins
                finally:
                    con.close()
            except Exception:  # noqa: BLE001 — an unreadable worklog must not break the board
                human_minutes = {}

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
            "human_minutes_by_ticket": human_minutes,
            "max_retries": max_retries,
            "capabilities": {
                cap.name.lower(): f.name.lower() for cap, f in core.fulfilments(be).items()
            },
        }

    @app.get("/api/boards")
    async def boards() -> list[Board]:
        return await (await _backend()).list_boards()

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
        return BoardSnapshot(
            board=await be.get_board(board_id),
            cards=cards,
            cursor=await log.head() if log else 0,
        )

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
        return {"card": card, "comments": comments, "relations": relations, "claim": claim_out}

    @app.patch("/api/cards/{card_id}")
    async def update_card_api(card_id: str, patch: CardPatch) -> Card:
        be = await _backend()
        return await be.update_card(card_id, patch)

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
            try:
                stat = _session_path(src["log"]).stat()
            except (NotFound, OSError):
                # a refused or vanished path is a session you cannot watch: say so, don't hide it
                out.append({**src, "exists": False, "live": False, "last_write": None, "size": 0})
                continue
            last = datetime.fromtimestamp(stat.st_mtime, UTC)
            out.append(
                {
                    **src,
                    "exists": True,
                    "live": (now - last).total_seconds() < _SESSION_LIVE_S,
                    "last_write": last.isoformat(),
                    "size": stat.st_size,
                }
            )
        return out

    @app.get("/api/cards/{card_id}/activity")
    async def card_activity(card_id: str) -> list[core.ChangeEvent]:
        be = await _backend()
        await be.get_card(card_id)  # 404 for unknown cards
        log = _changelog(be)
        if log is None:
            raise NotSupported("change-log is not wired for this backend")
        return await log.for_card(card_id)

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

    @app.post("/api/cards/{card_id}/work-report/questions/{question_id}/answer")
    async def answer_question(card_id: str, question_id: str, body: AnswerQuestionRequest) -> Card:
        return await answer_work_report_question(
            await _backend(),
            card_id,
            question_id,
            body.answer,
            author=body.author or actor or "unknown",
        )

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

    # --- change feed: pull + SSE push ---

    @app.get("/api/changes")
    async def changes(since: int = 0, limit: int = 100) -> list[core.ChangeEvent]:
        log = _changelog(await _backend())
        if log is None:
            raise NotSupported("change-log is not wired for this backend")
        return await log.since(since, min(max(limit, 1), 500))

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
