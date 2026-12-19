"""MCP server — kanban-pro's PRIMARY interface (SPEC decision 5).

Every canonical operation is an MCP tool; the active profile's capability/fulfilment
set is an MCP resource (`kanban://capabilities`) — that's how a harness learns what
this kanban can do. Tool schemas are generated from the domain models, so the port,
the docs, and the MCP surface cannot drift.

Dispatch goes through the augmenting layer (`config.build_backend` wraps the adapter
in core's AugmentingBackend) and core guards. Idempotency-key dedupe (decision 8) and
event notifications (decision 9) land at v1/v2.

Runs on stdio: `kanban-pro-mcp [--profile NAME]` or `python -m kanban_pro.mcp`.
Logs go to stderr (stdout is the JSON-RPC channel — never print to it).

Three tool surfaces exist (`SURFACES`). `full` is every tool. `worker` trims it to the
read/comment/move + claim/check/report/finish loop a card worker needs and ships a shorter
instructions block; `planner` is the worker set plus what a spec-writer needs to mint a child
card and write its verification contract (`create_card`, `declare_checks`, `add_relation`).
Over HTTP one process serves all three, each at its own path (`/mcp`, `/mcp-lite`,
`/mcp-planner`), behind the same key guard and on the same backend stack. Over stdio one
process serves one (`--surface`, or the `kanban-pro-mcp-lite` entrypoint for `worker`).
A surface decides what a client is SHOWN; what a key may DO is its grant, enforced by the
board-scope guard on every call whichever path it arrived on. The module `mcp` instance (what
the UI, `/rpc`, the tool-ref generator and the tool-count test read) is always the full surface.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import socket
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pydantic_core
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.utilities import func_metadata
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import TextContent, ToolAnnotations

from kanban_pro import __version__, core
from kanban_pro.auth import (
    KEYS_ENV,
    KeyRing,
    KeyRingError,
    PrincipalMiddleware,
    current_principal,
    default_keys_path,
    issue_key,
    validate_grants,
)
from kanban_pro.config import (
    ACTOR_ENV,
    PROFILE_ENV,
    PrincipalBackends,
    build_backend,
    poll_state_path,
)
from kanban_pro.core import waits as _waits
from kanban_pro.core.actor_policy import ANONYMOUS_WRITES_EXT_KEY
from kanban_pro.core.attachments import add_file_from_path as _add_file_from_path
from kanban_pro.core.attachments import add_link as _add_link
from kanban_pro.core.attachments import read_attachment_text as _read_attachment_text
from kanban_pro.core.attachments import remove_attachment as _remove_attachment
from kanban_pro.core.checks import (
    declare_checks as _declare_checks,
)
from kanban_pro.core.checks import (
    record_check_result as _record_check_result,
)
from kanban_pro.core.checks import (
    retract_check as _retract_check,
)
from kanban_pro.core.copy import copy_card as _copy_card
from kanban_pro.core.finish import (
    finish_card as _finish_card,
)
from kanban_pro.core.outline import LAST_COMMENT, _size, last_comment, project_cards
from kanban_pro.core.outline import card_outline as _card_outline
from kanban_pro.core.outline import card_part as _card_part
from kanban_pro.core.outline import card_receipt as _card_receipt
from kanban_pro.core.polling import run_poller
from kanban_pro.core.presets import PRESETS, build_preset_board
from kanban_pro.core.retention import stale_cards
from kanban_pro.core.spend import card_spend_with_progress
from kanban_pro.core.verification import CHECK_GATE_EXT_KEY
from kanban_pro.core.work_report import (
    WORK_REPORT_SCHEMA,
)
from kanban_pro.core.work_report import (
    answer_work_report_question as _answer_work_report_question,
)
from kanban_pro.core.work_report import (
    record_work_report as _record_work_report,
)
from kanban_pro.domain import (
    Attachment,
    Board,
    BoardFlow,
    BoardPatch,
    Card,
    CardPatch,
    Column,
    ColumnCategory,
    ColumnPatch,
    Comment,
    Placement,
    Relation,
)
from kanban_pro.ports import Conflict, KanbanError, NotFound, NotSupported, Unauthorized

logger = logging.getLogger("kanban_pro.mcp")

# Sent to the client in the MCP `initialize` result, so an agent is oriented BEFORE its
# first call rather than after its first rejected one. Keep it short and behavioural:
# only the rules whose violation the server actually punishes (a conflict, a lost lease,
# an unanswerable question), not a feature tour. Tool docstrings carry the per-op detail.
# Each surface's text is assembled from these fragments; `_CHECKS` and `_ASKING` are shared
# verbatim by every surface, so a rule changed for one is changed for all.
_INTRO = """\
kanban-pro: a shared kanban board for agents and humans. Cards are the unit of work;
every write you make is stamped with this connection's actor and is permanently visible
in an append-only change-log.

"""

_WORKING = """\
Working a card:
1. `list_work` answers "what should I work on?" — your cards, each carrying its legal
   moves inline. Prefer it over `list_cards`.
2. `claim_card` BEFORE you touch anything. The lease is atomic: if it fails, another
   agent owns the card — pick a different one. Renew with `heartbeat_claim` on long work;
   an expired lease means your card can be taken. `release_claim` when you stop.
3. Move only along legal transitions. `list_transitions` tells you which; an illegal move
   is refused. `force=true` overrides but stamps `forced: true` on the event forever —
   it is allowed, it is never silent, and a human will see it.

"""

_CHECKS = """\
Verification — CHECKS gate the card; nothing else does:
- A card's `checks` are its verification contract: what must be proven before it may advance.
  Whoever specifies the work DECLARES them (`declare_checks`); whoever does the work RECORDS
  the outcome (`record_check_result(card_id, key, status, evidence)`). You may only record
  against a key someone declared — you cannot add, rename or drop one. That split is the
  point: the party being gated does not decide what it is gated on.
- `status`: `passed` (ran, green) · `failed` (ran, red) · `skipped` (chose not to run it) ·
  `blocked` (COULD not run it). ONLY `passed` lets a card advance. `evidence` is mandatory —
  the command and the output you actually observed, or why nobody could run it. A green
  type-check is not evidence that a page renders.
- Cannot run a required check? TRY IT FIRST, then record it `blocked` with the command you ran
  on a line beginning `$ ` and what it printed (evidence without that attempt is REFUSED), and
  `raise_attention` so the engineer can fix the environment. Do NOT run something cheaper
  and record that instead: a different green check satisfies nothing, and a card that reaches
  review with its real check unrun ships the bug it was opened for.
- A CHECKLIST is not a check. Checklists are plain lists of items (subtasks, notes) and gate
  NOTHING, however many boxes are ticked; `done` on a checklist item is a note about yourself,
  not evidence. Only `checks` block the flow.

"""

_ASKING = """\
Reporting, and asking:
- Put your current state in the card's work report via `record_work_report`: `plan`,
  `findings`, `checks`, `verdict`, `handoff`. It is CURRENT TRUTH, not a log — sections
  are upserted by item id. Never rewrite `ext["work_report"]` by hand through
  `update_card`. The next agent reads this, not your transcript.
- The report's `checks` section is NARRATIVE ONLY — notes for the next reader. It gates
  nothing and no gate reads it. Verification outcomes go to `record_check_result`, against a
  declared key; writing a green check into the report proves nothing to anyone.
- Blocked on a decision you are not entitled to make? Do NOT guess. File it as a
  `questions[]` item in the work report, then `raise_attention(card_id, reason,
  for_actor)`. `for_actor` is any actor — `agent:architect` as readily as `human:jan` —
  so escalate to the agent whose call it is, and only involve a human when no agent may
  decide. Answers arrive via `answer_work_report_question`.
- `severity` says whether the WORK stops. Pick it honestly:
  `block` (default) — "I cannot proceed without a decision": the card HALTS until someone
  clears the flag. `warn` — "this went sideways but the work stands": visible, surfaced by
  notifiers, card keeps flowing. `info` — "you should know": noted, non-blocking.
  A `warn` is NOT a way to be heard without stopping a card you actually need answered.
- A `block` is refused on a card resting in one of the board's `auto_clear_attention_columns`
  (typically `ready`/`todo`/`done`). Those lanes clear attention on arrival, so a flag raised
  there afterwards would be cleared by nothing and the card would be stranded — invisible to
  every queue, freeable only by hand. Move the card to a working lane first (e.g. `blocked`),
  or say `warn`/`info`, which cannot deadlock a lane.
- `list_work` does NOT surface attention raised for you. Watch `wait_changes` for
  `attention.raised` events targeting your actor.

"""

_ACROSS_BOARDS = """\
Working across boards — SHARE the card to work it, copy it only to keep it apart:
- To take on a card that lives on another board, `add_placement` it onto yours. You now
  have ONE card with TWO lanes: it can sit in `in-progress` on the origin board and
  `in-review` on yours simultaneously, each lane governed by that board's own flow.
- `copy_card` makes an INDEPENDENT card on your board with a `duplicates` relation back —
  nothing flows either way. Use it when the original is not yours to work, or cannot be
  placed at all: a routed board (a Jira project served read-only, listed by its project key
  with issue keys as card ids) accepts no placements, comments on it stay local, and
  `capabilities(board_id)` says what else it declines.
- Everything except the lane is shared: title, description, comments, relations, the claim,
  the attention flag, and the work report. So the origin board sees your plan, findings and
  verdict live, on the card it already has — you do not need to copy anything back, and
  there is nothing to keep in sync.
- Because of that sharing, TWO BOARDS CANNOT HOLD TWO STATES. One claim, one attention
  flag, one work report per card, globally. Do not put a card on your board if someone else
  is actively working it on theirs — you would take their lease and overwrite their report.
- Say "done, your turn" with `raise_attention(card_id, reason, for_actor=<their actor>)` —
  same card, so they see it where they already look. `info` to inform, `block` if their work
  genuinely cannot proceed without them acting.
- `list_transitions(card_id)` needs an explicit `board_id` for a multi-placed card: the
  legal moves depend on which board you are moving it on. `remove_placement` takes it off
  your board and leaves theirs intact; the last placement can't be removed (archive instead).

"""

_CLOSED_BOARD = """\
A board no active project names (suspended, retired or not in the projects registry) is closed
to agents: its cards are not in your `list_work`, and every write you send it is refused. Stop
working that board; do not retry or route the work elsewhere.
"""

_GUARDED = (
    """\
Destructive things are guarded, deliberately:
- Deletes are archive-first. `delete_card` on a live card is refused; `archive_card`
  first. Board/column deletes refuse while cards remain.
- WIP limits are enforced on every move. A refused move is the board working, not a bug.
- Retried creates: pass the same `idempotency_key` and you get the original back instead
  of a duplicate.
- Writes need an identity. A connection started without `--actor kind:name` (or
  $KANBAN_PRO_ACTOR) can READ, but its writes are refused: they would land in the log as
  `actor: unknown` — audited-looking and unattributable. A board can opt out
  (`update_board(ext={"anonymous_writes": "allow"})`), which suits a personal single-user
  board and nothing else. If you are refused, do not work around it — say which flag is
  missing.
"""
    + _CLOSED_BOARD
    + "\n"
)

_CONFINED = """\
You may be confined to certain boards, and you cannot widen it:
- Your identity and the boards you may reach are bound HOST-SIDE — by your connection's API
  key, or by the server's `--board` / `--board-ro`. Neither is anything you declare, so
  there is no argument, board setting or `force` that changes them.
- A board you may READ but not write refuses writes and says which; a board outside your
  scope is not listed by `list_boards`, not in your `list_work`, and not in the change feed.
  So a board you cannot see is a board you should treat as none of your business. A key can
  also be granted single named operations (e.g. `add_comment`) on a board it otherwise only
  reads — call `capabilities(board_id)` if you are unsure what a board actually lets you do.
- A board can refuse a specific operation outright, for every key including an unconfined
  one — that is the board's own setting, not your scope, and no grant overrides it.
- `list_boards` returning [] means you were granted no board at all — that is a
  misconfigured key, not an empty server. Say so and stop; do not go looking for a way in.
- If a call is refused for scope, that is the board working. Report it, name the board you
  needed, and let the operator fix the grant.

"""

_READING = """\
Reading the world: `kanban://capabilities` says what this backend can actually do
(native / polyfilled / unavailable), and reports the server's `version`; the `capabilities`
tool answers the same question mid-task, and for one board when passed `board_id`.
`list_changes(since)` and `wait_changes(since)` are the event feed — `since=-1` probes the
current cursor without replaying history.
"""

INSTRUCTIONS = (
    _INTRO + _WORKING + _CHECKS + _ASKING + _ACROSS_BOARDS + _GUARDED + _CONFINED + _READING
)

_WORKER_LOOP = """\
Loop:
1. `list_work` — your queue, each card carrying its legal moves. Take the top item.
2. `claim_card` BEFORE touching it; if it fails, another agent owns it — pick another.
   `heartbeat_claim` on long work; `release_claim` when you stop.
3. Work, then `move_card` along a legal lane (`list_transitions` says which; an illegal move
   is refused). `force=true` overrides but is stamped `forced: true` forever — unblocking,
   never routine. NEVER type a lane id: `list_columns` gives the board's lanes, and you match
   on `name` or `category` to find the one you mean. Ids differ per board and are not
   guessable — a hardcoded one is right on the board it was written for and wrong on the next.
4. End your turn with `finish_card` (report + check results + next lane) in one call.

"""

_SCOPE_AND_FEED = (
    """\
Your identity, the boards you may reach and the operations you may perform there are bound
host-side — by your API key, or by the server's flags. A call refused for scope is the board
working: report it, name the board you needed, and do not look for a way around it.
`list_changes` / `wait_changes` are the event feed — `since=-1` probes the current cursor
without replaying history.
"""
    + _CLOSED_BOARD
)

#: The worker-facing instructions: the full rules a card worker can break, minus what it
#: cannot do here, so the on-connect context is a fraction of the full one.
WORKER_INSTRUCTIONS = (
    """\
kanban-pro (worker): a shared kanban board. You work CARDS — read them, comment, move them
along their legal lanes, and report the outcome. Every write is stamped with this connection's
actor and is permanently visible in the append-only change-log.

"""
    + _WORKER_LOOP
    + _CHECKS
    + _ASKING
    + """\
You do not create, delete or archive cards, and you do not manage boards, columns, flows or
relations — that is the orchestrator's job. `update_card` edits a card's own fields.

"""
    + _SCOPE_AND_FEED
)

#: The planner-facing instructions: the worker rules plus the one thing a spec-writer may do
#: that a worker may not — mint the card it specifies and declare what proving it means.
PLANNER_INSTRUCTIONS = (
    """\
kanban-pro (planner): a shared kanban board. You work CARDS — read them, comment, move them
along their legal lanes, and report the outcome. Every write is stamped with this connection's
actor and is permanently visible in the append-only change-log.

"""
    + _WORKER_LOOP
    + _CHECKS
    + _ASKING
    + """\
You specify work, so you may also MINT it: `create_card` a child card for the work you
describe, `add_relation` (kind `parent`, from_card = the parent, to_card = the new card) to
attach it, and `declare_checks` on it to say what proving it means — including any human gate
such as an estimate approval. Declare the checks FIRST, assign the card LAST: a card that
appears before its contract does can be picked up unproven. You still record no check results
on the card you minted; whoever does the work records them. You delete and archive no cards,
and board, column and flow management stays the orchestrator's job, not yours.

"""
    + _SCOPE_AND_FEED
)


@dataclass(frozen=True)
class _Surface:
    """One MCP tool surface: which tools it exposes, the instructions it ships, and the HTTP
    path a keyed server serves it at. `tools=None` means every registered tool."""

    tools: frozenset[str] | None
    instructions: str
    path: str


#: The read/comment/move + claim/check/report/finish loop a card worker needs, plus the board
#: reads its prompts name. Excluded: board/column/flow management, card create/delete/archive,
#: relations, placements and check declaration — the orchestrator's surface.
WORKER_TOOLS: frozenset[str] = frozenset(
    {
        "list_work",
        "list_boards",
        "get_board",
        "list_flows",
        "get_card",
        "read_attachment",
        "add_attachment",
        # The reviewer and the scribe are the two roles that must read a card WHOLE, and they
        # are the two that meet the biggest cards. Without these, a card over the bridge's
        # preview limit is unreadable to the agent whose job is reading it.
        "card_outline",
        "card_part",
        "list_cards",
        "list_columns",
        "list_comments",
        "list_relations",
        "list_transitions",
        "add_comment",
        "move_card",
        "update_card",
        "claim_card",
        "heartbeat_claim",
        "release_claim",
        "record_check_result",
        "record_work_report",
        "answer_work_report_question",
        "add_wait",
        "cancel_wait",
        "list_open_waits",
        "finish_card",
        "raise_attention",
        "clear_attention",
        "list_changes",
        "wait_changes",
    }
)

#: The worker set plus what a spec-writer needs to CREATE and CONTRACT a child card. Excluded
#: on purpose: `set_check_gate` (a board setting), `retract_check` (dropping a gate is an
#: escalation, not a planning step) and everything the worker set already leaves out.
PLANNER_TOOLS: frozenset[str] = WORKER_TOOLS | {"create_card", "declare_checks", "add_relation"}

SURFACES: dict[str, _Surface] = {
    "full": _Surface(tools=None, instructions=INSTRUCTIONS, path="/mcp"),
    "worker": _Surface(tools=WORKER_TOOLS, instructions=WORKER_INSTRUCTIONS, path="/mcp-lite"),
    "planner": _Surface(
        tools=PLANNER_TOOLS, instructions=PLANNER_INSTRUCTIONS, path="/mcp-planner"
    ),
}

mcp = FastMCP("kanban_pro", instructions=INSTRUCTIONS)


def _one_text_block(result: Any) -> Any:
    """A list is one JSON document. FastMCP's own conversion emits one text block PER
    ITEM for a list return, which a client cannot parse back — one card and an empty
    list are indistinguishable from a card and from nothing, and joined blocks are not
    JSON. With structured output off, the text is the only copy, so it must round-trip."""
    if isinstance(result, list | tuple):
        return [
            TextContent(
                type="text",
                text=pydantic_core.to_json(list(result), fallback=str, indent=2).decode(),
            )
        ]
    return _fastmcp_convert(result)


_fastmcp_convert = func_metadata._convert_to_content
func_metadata._convert_to_content = _one_text_block

# Annotation presets (harness UX hints).
_RO = ToolAnnotations(readOnlyHint=True)
_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False)
_IDEMPOTENT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True)
_DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True)

_backend: core.CoreBackend | None = None
_profile: str | None = None
_actor: str | None = None
_write_boards: frozenset[str] | None = None
_read_boards: frozenset[str] | None = None
_allow: frozenset[tuple[str, str]] = frozenset()
#: Set only when this process serves API keys. Then the actor and the board scope come from
#: the key on each request instead of from the flags above — see `kanban_pro.auth`.
_principals: PrincipalBackends | None = None


def configure(
    backend: core.CoreBackend | None,
    profile: str | None = None,
    actor: str | None = None,
    write_boards: frozenset[str] | None = None,
    read_boards: frozenset[str] | None = None,
    keyed: bool = False,
    allow: frozenset[tuple[str, str]] = frozenset(),
) -> None:
    """Bind the backend tools dispatch to (startup wiring + tests).

    `keyed=True` switches this process to per-request identity: every call must then arrive
    with a principal bound, and the flags above stop being the identity of anything.
    """
    global _backend, _profile, _actor, _write_boards, _read_boards, _allow, _principals
    _backend, _profile, _actor = backend, profile, actor
    _write_boards, _read_boards = write_boards, read_boards
    _allow = allow
    # Rebuilt rather than kept: a reconfigure that left the old per-principal backends in
    # place would serve the previous process wiring to any key already seen — and in tests,
    # the previous test's store.
    _principals = PrincipalBackends(profile) if keyed else None


_SERVERS: dict[str, FastMCP] = {}


def surface_server(name: str) -> FastMCP:
    """The MCP server instance for one surface, built once per process.

    `full` is the module's own `mcp`. Every other surface is a separate `FastMCP` holding the
    SAME import-time `Tool` objects, filtered, and the same resources: a call dispatches to the
    same function and the same backend resolution, and only the tool list and the instructions
    differ. The module `mcp` — what the UI, `/rpc`, the tool-ref generator and the tool-count
    test read — is never trimmed.
    """
    if name == "full":
        return mcp
    if name not in _SERVERS:
        spec = SURFACES[name]
        assert spec.tools is not None
        server = FastMCP("kanban_pro", instructions=spec.instructions)
        server._tool_manager._tools = {
            n: t for n, t in mcp._tool_manager._tools.items() if n in spec.tools
        }
        server._resource_manager = mcp._resource_manager
        server._prompt_manager = mcp._prompt_manager
        _SERVERS[name] = server
    return _SERVERS[name]


def http_app(transport_security: TransportSecuritySettings | None = None) -> Any:
    """One ASGI app serving every surface at its own path (`SURFACES[*].path`).

    One process, one backend stack, one change-log writer: the surfaces differ only in what
    they list and what they say on connect, never in what a key may do. Each call builds
    fresh session managers, because a session manager runs once.
    """
    from contextlib import AsyncExitStack, asynccontextmanager

    from mcp.server.fastmcp.server import StreamableHTTPASGIApp
    from starlette.applications import Starlette
    from starlette.routing import Route

    served = [(spec.path, surface_server(name)) for name, spec in SURFACES.items()]
    for _, server in served:
        if transport_security is not None:
            server.settings.transport_security = transport_security
        server._session_manager = None
        server.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_app: Any) -> Any:
        async with AsyncExitStack() as stack:
            for _, server in served:
                await stack.enter_async_context(server.session_manager.run())
            yield

    return Starlette(
        routes=[
            Route(path, endpoint=StreamableHTTPASGIApp(server.session_manager))
            for path, server in served
        ],
        lifespan=lifespan,
    )


async def _get_backend() -> core.CoreBackend:
    """The backend for THIS call: the current principal's when keys are in play, else the
    single one this process was configured with."""
    global _backend
    if _principals is not None:
        principal = current_principal()
        if principal is None:
            # Fail closed. Reaching a tool with keys configured and no principal means the
            # middleware did not run — an unauthenticated path, or a transport nobody wired
            # the guard into. Falling back to the process default here would serve that call
            # with whatever identity the flags happened to carry.
            raise ToolError(
                f"{Unauthorized.code}: this server authenticates every call, and this one "
                f"arrived with no API key bound"
            )
        return await _principals.get(principal)
    if _backend is None:
        _backend = await build_backend(_profile, _actor, _write_boards, _read_boards, _allow)
        logger.info(
            "backend built: profile=%s actor=%s rw=%s ro=%s",
            _profile or "default",
            _actor or "unknown",
            ",".join(sorted(_write_boards)) if _write_boards else "(all)",
            ",".join(sorted(_read_boards)) if _read_boards else "(none extra)",
        )
    return _backend


async def current_backend() -> core.CoreBackend:
    """Public alias of the per-call resolution, for the HTTP surface in `kanban_pro.api`.

    One resolver per process on purpose: `/rpc` dispatches to the tool functions below, so
    if the read routes resolved their own backend the two could disagree about who is
    calling — reads scoped to one principal, writes recorded as another.
    """
    return await _get_backend()


async def _call[T](op: Awaitable[T]) -> T:
    """Await a port call, surfacing canonical errors as taxonomy-coded tool errors."""
    try:
        return await op
    except KanbanError as e:
        logger.warning("%s: %s", e.code, e)
        raise ToolError(f"{e.code}: {e}") from e


# --- boards ---


@mcp.tool(annotations=_RO, structured_output=False)
async def list_boards() -> list[Board]:
    """List all boards."""
    return await _call((await _get_backend()).list_boards())


@mcp.tool(annotations=_RO, structured_output=False)
async def get_board(board_id: str) -> Board:
    """Get one board (includes its columns and label registry)."""
    return await _call((await _get_backend()).get_board(board_id))


async def _refuse_existing_board(backend: core.CoreBackend, board_id: str | None) -> None:
    """The store saves a board whole, so writing an existing id replaces its columns and flow
    and orphans the cards standing in them."""
    if not board_id:
        return
    try:
        await backend.get_board(board_id)
    except NotFound:
        return
    raise ToolError(
        f"conflict: board {board_id!r} already exists — edit it with update_board / "
        "create_column / set_flow / set_route / set_check_gate instead"
    )


@mcp.tool(annotations=_WRITE, structured_output=False)
async def create_board(board: Board, idempotency_key: str | None = None) -> Board:
    """Create a NEW board whole, in one call: `columns`, `flow` (`{"transitions": {from_id:
    [to_id, …]}}`), named `routes`, `ext` and `id_scheme` together, so it is never seen
    half-shaped. Column ids are `<board_id>:<slug>` and every edge must name one of them.
    Omit `id` to have one generated. Refused when the id already exists.

    Which tool makes the board:
    - a board another system owns the shape of → that system. verde's project boards are
      created by `verde boards mint <project> --apply`, from verde's standard flow; never
      hand-build one here or with init_board.
    - a hand-made board from a starting shape → `init_board` (presets).
    - a hand-made board with its own lanes → this tool.

    The verification gate is a separate call afterwards: `set_check_gate(board_id, [...])`.

    AN AGENT CANNOT USE A NEW BOARD UNTIL TWO THINGS OUTSIDE THIS CALL ARE TRUE — both are the
    operator's, not an agent's: an active row naming the board (`name` or `jira_key`) in the
    projects registry (`$KANBAN_PROJECTS_REGISTRY`), without which agent writes are refused
    and `list_work` hides the board; and an agent key whose scope reaches it (`@projects`
    covers every board an active row names). A human connection is not gated by either.

    Send an idempotency_key (any unique string, REUSED on retry) so a retried call
    returns the original board instead of creating a duplicate."""
    backend = await _get_backend()
    if idempotency_key and core.unwrap(backend, core.RecordingBackend):
        return await _call(backend.create_board(board, idempotency_key=idempotency_key))
    await _refuse_existing_board(backend, board.id)
    return await _call(backend.create_board(board))


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def update_board(board_id: str, patch: BoardPatch) -> Board:
    """Partially update a board — only the fields set in `patch` are applied."""
    return await _call((await _get_backend()).update_board(board_id, patch))


_INSTRUCTION_TOPIC = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
_INSTRUCTION_HISTORY = 10


@mcp.tool(annotations=_WRITE, structured_output=False)
async def set_board_instructions(board_id: str, topic: str, text: str, reason: str) -> Board:
    """Set a board's free-form instructions for one topic — what an agent reads before it works
    that topic on this project. First topic: `estimate`, how prepare sizes work here (e.g.
    "every deploy adds 70 min of Jan's time"). Agents that learn from outcomes adjust them.

    Stored at `board.ext["instructions"][topic]` as `{text, by, at, reason, history}`; every
    change records who, when and why, and the previous versions (newest first, at most 10)
    stay in `history`. `reason` is required — it is the audit trail. Blank `text` removes the
    topic; identical text is a no-op. Read them back with `get_board` (`ext.instructions`)."""
    if not _INSTRUCTION_TOPIC.fullmatch(topic):
        raise ToolError(
            f"invalid: topic {topic!r} must match ^[a-z][a-z0-9-]{{0,39}}$ "
            "(lowercase letters, digits and hyphens, starting with a letter)"
        )
    if not reason.strip():
        raise ToolError("invalid: `reason` must not be blank — it is the audit trail of the change")
    backend = await _get_backend()
    board = await _call(backend.get_board(board_id))
    current = dict((board.ext or {}).get("instructions") or {})
    old = current.get(topic)
    if not text.strip():
        if old is None:
            return board
        current.pop(topic)
    else:
        if old is not None and old.get("text") == text:
            return board
        recording = core.unwrap(backend, core.RecordingBackend)
        history = []
        if old is not None:
            prev = {k: old.get(k) for k in ("text", "by", "at", "reason")}
            history = [prev, *(old.get("history") or [])][:_INSTRUCTION_HISTORY]
        current[topic] = {
            "text": text,
            "by": (recording.actor if recording else None) or "unknown",
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "reason": reason.strip(),
            "history": history,
        }
    patch = BoardPatch(ext={"instructions": current or None})
    return await _call(backend.update_board(board_id, patch))


@mcp.tool(annotations=_DESTRUCTIVE, structured_output=False)
async def delete_board(board_id: str) -> str:
    """Delete a board permanently. Refused while live cards remain — move/archive first."""
    await _call(core.delete_board_guarded(await _get_backend(), board_id))
    return f"board {board_id} deleted"


# --- columns ---


@mcp.tool(annotations=_RO, structured_output=False)
async def list_columns(board_id: str) -> list[Column]:
    """List a board's columns (name, order, semantic category, wip_limit)."""
    return await _call((await _get_backend()).list_columns(board_id))


@mcp.tool(annotations=_WRITE, structured_output=False)
async def create_column(
    board_id: str, column: Column, idempotency_key: str | None = None
) -> Column:
    """Add a column to a board. `category` gives it portable semantics (e.g. 'done').
    idempotency_key (reused on retry) prevents duplicate creation."""
    backend = await _get_backend()
    if idempotency_key and core.unwrap(backend, core.RecordingBackend):
        return await _call(backend.create_column(board_id, column, idempotency_key=idempotency_key))
    return await _call(backend.create_column(board_id, column))


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def update_column(column_id: str, patch: ColumnPatch) -> Column:
    """Partially update a column (rename, reorder via `order`, set `wip_limit`...)."""
    return await _call((await _get_backend()).update_column(column_id, patch))


@mcp.tool(annotations=_DESTRUCTIVE, structured_output=False)
async def delete_column(column_id: str) -> str:
    """Delete a column permanently. Refused while live cards sit in it — move/archive first."""
    await _call(core.delete_column_guarded(await _get_backend(), column_id))
    return f"column {column_id} deleted"


# --- cards ---


@mcp.tool(annotations=_RO, structured_output=False)
async def list_cards(
    board_id: str, include_archived: bool = False, fields: list[str] | None = None
) -> list[Card] | list[dict[str, Any]]:
    """List a board's cards. Archived cards are hidden unless include_archived=true
    (that's how you find unarchive/purge targets).

    `fields` PROJECTS the result — name only what you will read and the rest is not sent.
    `id` is always included whether you name it or not, because a projection you cannot act
    on is not worth returning. An unknown name is refused rather than ignored: a silently
    dropped typo would return cards missing the field the caller is about to branch on.

    A name may be a DOTTED PATH into `ext` — `ext.work_report.handoff` — and then only that
    subtree is sent. Reach for it whenever you want one nested value: naming `ext` alone
    narrows NOTHING and hands you the whole blob, which is the wall below wearing the
    appearance of a projection. Segments beneath the root are not checked, because `ext` has
    no schema, so a path that does not resolve is absent rather than an error.

    ASK FOR THIS WHENEVER YOU ARE FILTERING. A card's size is dominated by `ext` (work
    reports, findings, session records) and check `evidence` — the same bulk `card_outline`
    exists to strip from a single card — and neither shrinks as a board ages. Measured on a
    21-card board: 486 KB total, of which `ext` was 387 KB (80%) and the titles 1.6 KB. A
    caller listing cards to match a title or pick out one lane was moving roughly 240x what
    it read.

    That is not merely wasteful, it is a wall. An MCP response travels as ONE server-sent
    event and the SSE client refuses an event over 1 MiB, so a board simply stops being
    listable once it grows past that — the whole board, for every caller, with the SDK
    reporting only "SSE stream ended without a response". A 21-card board reached it. Two
    fields instead of all of them is the difference between a call that works for years and
    one that dies on a Tuesday.

    `last_comment` is a field the listing COMPUTES: each card's newest comment as
    `{author, created_at, head}` (`head` is its first line), null on a card without one.
    Name it when your question per card is "has anyone spoken since I last did?" — it
    answers for the whole board in this one call, where `list_comments` per card is one
    round trip, and one model turn, per card.
    """
    be = await _get_backend()
    cards = await _call(be.list_cards(board_id, include_archived))
    if fields is None:
        return cards
    try:
        rows = project_cards(cards, fields)
    except KeyError as e:
        # `card_part` refuses an unknown part the same way. Surfaced as `invalid` so the
        # caller sees a canonical code rather than a bare KeyError's repr.
        raise ToolError(f"invalid: {e.args[0]}") from e
    if LAST_COMMENT in fields:
        for row in rows:
            row[LAST_COMMENT] = last_comment(await _call(be.list_comments(row["id"])))
    return rows


@mcp.tool(annotations=_RO, structured_output=False)
async def get_card(
    card_id: str, board_id: str | None = None, fields: list[str] | None = None
) -> Card | dict[str, Any]:
    """Get one card (works for archived cards too).

    PASS `fields`. Without it the whole card is sent, and a card that has been worked carries
    every work-report section and every check's pasted evidence — 75KB on a card a day old,
    most of which the next step never reads. `fields` PROJECTS the card the way `list_cards`
    does: name what you will read (`title`, `placements`, `assignees`, `checks`, or a dotted
    path into `ext` such as `ext.work_report.handoff` or `ext.kanban_pro.attention`) and only
    that is sent; `id` always comes. Naming `ext` alone narrows nothing. An unknown top-level
    name is refused rather than ignored.

    `board_id` disambiguates a card id that could belong to more than one board — a routed
    board (e.g. Jira) whose ids can collide with a native board's `seq:`/`prefix:` scheme.
    Pass it when a bare `card_id` call refuses as ambiguous.

    To be certain you have seen the whole verification contract, `card_outline` names every
    check and every report section with its size; `card_part` fetches one body."""
    card = await _call((await _get_backend()).get_card(card_id, board_id))
    if fields is None:
        return card
    try:
        (row,) = project_cards([card], fields)
    except KeyError as e:
        raise ToolError(f"invalid: {e.args[0]}") from e
    return row


@mcp.tool(annotations=_RO, structured_output=False)
async def card_outline(card_id: str) -> dict[str, Any]:
    """The card with its bulk removed and NAMED — use this when you must be certain you have
    seen everything, above all the full check contract.

    A card's size is dominated by check evidence and work-report bodies. Both are replaced here
    by a manifest giving each one's size and the exact `card_part` call that returns it; every
    field you need to ENUMERATE — every check's key, text, status and required flag — survives
    whole, whatever the evidence weighs.

    Why it exists: a reviewer on a 52KB card could not read that card, said so, and approved it
    anyway. A truncation an agent cannot SEE is the danger — it reasons over a partial card
    believing it is complete. Nothing here is silently missing."""
    card = await _call((await _get_backend()).get_card(card_id))
    return _card_outline(card)


@mcp.tool(annotations=_RO, structured_output=False)
async def card_part(card_id: str, part: str) -> dict[str, Any]:
    """One piece `card_outline` withheld: `check:<key>`, `work_report:<section>`, or `spend`.

    `spend` is what the card has cost so far, read live from the model proxy's log: every run
    per role with tokens (fresh, cached, completion), model time and a list-price-equivalent
    cost. Killed runs count; `source` is null when the log is not reachable.

    An unknown part is an ERROR naming what is available, never an empty answer — "there is
    nothing there" and "I could not see it" must not look alike."""
    card = await _call((await _get_backend()).get_card(card_id))
    if part == "spend":
        spend = await asyncio.to_thread(card_spend_with_progress, card.id, card.ext)
        return spend.model_dump(mode="json")
    return _card_part(card, part)


@mcp.tool(annotations=_WRITE, structured_output=False)
async def create_card(card: Card, idempotency_key: str | None = None) -> Card:
    """Create a card. `placements` must have >=1 entry (board_id, column_id, position).
    Send an idempotency_key (any unique string, REUSED on retry) so retries return the
    original card instead of duplicating it.

    On a Jira-routed board whose route lists `issues` in `writes`, the card is created as
    an issue: title = summary, description as plain text, labels; issue type from
    `ext.jira.issue_type` (default Task); assignee only by `ext.jira.assignee_account_id`,
    never by display name. It comes back with the issue key as its id, placed in the
    project's initial status whatever column the placement asked for."""
    backend = await _get_backend()
    if idempotency_key and core.unwrap(backend, core.RecordingBackend):
        return await _call(backend.create_card(card, idempotency_key=idempotency_key))
    return await _call(backend.create_card(card))


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def update_card(card_id: str, patch: CardPatch) -> dict[str, Any]:
    """Partially update a card — only the fields set in `patch` are applied.

    NOT for the work report: a patch carrying `ext.work_report` is REFUSED (use
    `record_work_report`, which upserts one section at a time). Nor for `checks` — declare with
    `declare_checks`, record with `record_check_result`, remove with `retract_check`. Nor for
    `attachments` — use `add_attachment` / `remove_attachment`.

    Both refusals live in `core/protected.py`, below every interface — they used to live here,
    and the REST route walked straight around them (audit 2026-07-18 §1.1).

    A card may carry a DISPATCH HOLD (`ext["kanban_pro.hold"]` = `{roles, by, reason, at}`): a
    human's recorded decision that those roles are not to run on it. Setting `assignees` to a
    held role is refused unless you are a human actor, and an agent may only ADD roles to the
    hold — removing the key or dropping a role from it is refused. A human assigning a held
    role lifts that role.

    Returns a RECEIPT — placements, assignees, check statuses, flags — not the card.
    """
    return _card_receipt(await _call((await _get_backend()).update_card(card_id, patch)))


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def record_work_report(
    card_id: str,
    section: str,
    item: dict[str, object] | str,
    op: str = "upsert",
    idempotency_key: str | None = None,
) -> dict[str, object]:
    """Update a work_report section/item; return the updated section.

    Current state lives in card.ext["work_report"]; every successful call also emits a
    work_report.updated changelog event. Use this instead of rewriting the whole ext
    blob. List sections are upserted by `item.id`; singleton sections are replaced.

    A list item may be a plain string — it is stored as `{"text": <it>}` — and an item
    with no `id` gets one derived from its content, so sending the same item twice
    updates one row rather than appending a second. Supply your own `id` when you intend
    to revise an item later: a derived id changes when the text does.

    Section `intent` (singleton): your read of what Jan wants and why, in your own words —
    `{"text": "...", "kind": "bug|implement|general|find-out", "changed_since_confirmed": bool}`.
    `text` is at most 2 paragraphs and 1200 characters; the board shows it as a banner at the top
    of the Brief. `by`, `at` and `description_sha` are stamped by the server.
    """
    card = await _call(
        _record_work_report(
            await _get_backend(),
            card_id,
            section,
            item,
            op=op,
            idempotency_key=idempotency_key,
        )
    )
    return _report_section(card, section)


# --- waits ---

_WAIT_NOTE = (
    "A wait is DATA on the card. kanban-pro validates and stores it and records its life in the "
    "change log; it never evaluates a condition and never performs an action — the dispatcher "
    "(verde) does both."
)


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def add_wait(
    card_id: str, wait: dict[str, object], idempotency_key: str | None = None
) -> dict[str, object]:
    """Make a card wait: "when ALL these conditions hold, do this one action; if not by the
    deadline, do that instead". Returns the stored wait with its server-assigned `id`.

    The dispatcher evaluates the wait and performs the action, not kanban-pro. Use it to park a
    card on something that has not happened yet instead of polling or holding the lane.

    `wait` = `{"for": [<condition>, ...1-8], "then": <action>, "deadline": "<ISO UTC, future, at
    most 90 days ahead>" (REQUIRED), "on_deadline": <action> (optional), "note": "<why, at most
    300 chars, shown to Jan>" (optional)}`.

    Conditions (`type` + fields; unknown type or field is refused). Board state, re-checked
    against the board each time: `card_in_lane {card, lane}` (`lane` is a lane name on that
    card's board, or `category:done`), `check_passed {card, key}`,
    `question_answered {card, question}`, `card_archived {card}`. One-shot external facts the
    dispatcher latches once seen: `ticket_commented {ticket, by?}` (a new comment on a Jira
    ticket such as AIR-3161), `ticket_status {ticket, category: new|indeterminate|done}`,
    `mr_merged {project, iid}`, `commit_landed {card}`, `jay_note {card}`. Every `card` must
    exist; a condition may name the waiting card itself.

    Actions (exactly one `kind`): `move {lane}` (a lane on this card's board), `assign {role}`
    (sets assignees to [role], which dispatches that agent), `dispatch {role}` (run the role
    without moving the card), `ask_jan {text <=500}`, `comment {text <=2000}`, and `wait {...}`
    — a nested wait without id/by/at/state (a chain), nested at most 3 deep.

    At most 20 open waits per card. `by`, `at`, `state`, `met` are stamped by the server.
    """
    return await _call(
        _waits.add_wait(await _get_backend(), card_id, wait, idempotency_key=idempotency_key)
    )


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def cancel_wait(
    card_id: str, wait_id: str, reason: str, idempotency_key: str | None = None
) -> dict[str, object]:
    """Cancel an OPEN wait: it becomes `cancelled` with `resolution=reason` and the dispatcher
    stops evaluating it. Cancelling an already-cancelled wait returns it unchanged; a wait that
    already fired or expired cannot be cancelled."""
    return await _call(
        _waits.cancel_wait(
            await _get_backend(), card_id, wait_id, reason, idempotency_key=idempotency_key
        )
    )


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def mark_wait_met(
    card_id: str,
    wait_id: str,
    condition_index: int,
    event_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, object]:
    """Dispatcher tool: latch condition `condition_index` of an open wait as met, so a one-shot
    external fact (a ticket comment, a merge, a commit) is remembered after it stops being
    observable. Idempotent on the same index. Refused for board-state conditions (card_in_lane,
    check_passed, question_answered, card_archived): those are re-evaluated, never latched.
    `event_id` is the source event, recorded in the change log. kanban-pro does not decide
    whether the fact happened; the caller does."""
    return await _call(
        _waits.mark_wait_met(
            await _get_backend(),
            card_id,
            wait_id,
            condition_index,
            event_id,
            idempotency_key=idempotency_key,
        )
    )


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def resolve_wait(
    card_id: str,
    wait_id: str,
    state: str,
    resolution: str,
    idempotency_key: str | None = None,
) -> dict[str, object]:
    """Dispatcher tool: close an open wait as `fired` (its conditions held and `then` ran) or
    `expired` (the deadline passed and `on_deadline` ran), with a short `resolution` text.
    Idempotent: resolving an already-resolved wait to the same state returns it unchanged;
    to a different state it is refused."""
    return await _call(
        _waits.resolve_wait(
            await _get_backend(),
            card_id,
            wait_id,
            state,
            resolution,
            idempotency_key=idempotency_key,
        )
    )


@mcp.tool(annotations=_RO, structured_output=False)
async def list_open_waits(board_id: str | None = None) -> list[dict[str, object]]:
    """Every OPEN wait as `[{card_id, board_id, wait}]`, on one board or (no `board_id`) on all
    boards you can read. Resolved and cancelled waits are not listed; read a card for those.
    The dispatcher loads this once at start."""
    return await _call(_waits.list_open_waits(await _get_backend(), board_id))


def _report_section(card: Card, section: str) -> dict[str, object]:
    """The section just written, and the size of every other one — a write that returned
    the whole report cost 50KB a call once a card carried a day of findings."""
    report = dict(card.ext.get("work_report", {}))
    return {
        "section": section,
        "value": report.get(section),
        "sections": {k: _size(v) for k, v in report.items() if not k.startswith("_")},
        "_fetch": "card_part(card_id, 'work_report:<section>')",
    }


@mcp.tool(annotations=_WRITE, structured_output=False)
async def answer_work_report_question(
    card_id: str, question_id: str, answer: str, hold_roles: list[str] | None = None
) -> dict[str, object]:
    """Answer a work_report question; return the updated `questions` section.

    `hold_roles` makes the answer BINDING: it writes a dispatch hold on those roles
    (`ext["kanban_pro.hold"]`, reason `"<question id>: <answer>"`), after which no agent can
    assign, hand off to, or claim as a held role — `update_card`, `finish_card` and `claim_card`
    refuse it, naming the reason. Use it whenever the answer says a role is NOT to run on this
    card ("drop review, hand me the rest" → `hold_roles=["reviewer"]`). Only a human (`human:*`)
    can lift a hold; an agent may add to one, never remove it.
    """
    card = await _call(
        _answer_work_report_question(
            await _get_backend(), card_id, question_id, answer, hold_roles=hold_roles
        )
    )
    return _report_section(card, "questions")


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def declare_checks(
    card_id: str,
    checks: list[dict[str, object]],
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Declare what a card must VERIFY before it may advance. The card's verification contract.

    This is the spec's job, not the worker's — whoever writes the task says what proving it
    means. Each check: `{key, text, required?, checklist_item_id?, order?}`. `key` is the stable
    name a result is later recorded against ("browser-verify"); `text` says what must be verified.
    `required` defaults to true (an optional gate is not a gate).

    Upserts by key and is safe to re-run: results already recorded SURVIVE a redeclaration, so
    refining the contract mid-flight never resets a check somebody ran green. Checks are the ONLY
    card state that gates the flow — a checklist does not, however many boxes are ticked.
    """
    return _card_receipt(
        await _call(
            _declare_checks(await _get_backend(), card_id, checks, idempotency_key=idempotency_key)
        )
    )


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def record_check_result(
    card_id: str,
    key: str,
    status: str,
    evidence: str,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Record what happened when you ran a declared check. `status` + `evidence`, against a `key`.

    status: `passed` (ran, green) · `failed` (red) · `skipped` (chose not to run it) ·
    `blocked` (the ENVIRONMENT is broken and only a human can fix it). Only `passed` lets the card
    advance; the other three leave it gated, which is the point. Do not reach for `skipped` to get
    moving.

    FAILED vs BLOCKED is decided by WHERE THE CAUSE LIVES, not by whether the check completed.
    Ask: *can another agent round fix this?*
      - cause IN THE REPO (the diff, the app, its config) -> `failed`, even if the check never ran.
        "The app crashed on startup so I could not exercise it" is FAILED: the crash is the red
        result and the reason is in the diff. A builder fixes it next round.
      - cause OUTSIDE THE REPO (dead disk, missing binary, no credentials, no network) -> `blocked`,
        paired with raise_attention. No agent can fix it, so it fetches a HUMAN.
    "I could not run it" alone is NOT `blocked`. `blocked` costs a person; `failed` costs a round —
    a stopped container, a crashing app or a bad config are all `failed`, not `blocked`.

    `evidence` is mandatory: the command and the output you actually observed (for passed/failed),
    or why nobody could run it (for skipped/blocked). "Type-check passes" is not evidence that a
    page renders.

    `blocked` evidence is REFUSED unless it shows the attempt — the exact command on its own line
    beginning "$ ", then what it printed:

        $ docker compose up -d
        Cannot connect to the Docker daemon at unix:///var/run/docker.sock

    "the stack is not running" names the state of the world, not something you tried, and a world
    you have not touched is not a blocker. Nothing to attempt because the check needs a human?
    Leave it pending and raise_attention.

    You may only record against a key someone DECLARED. Recording a different, greener check does
    not satisfy a required one — that is how a card once reached the rebaser with the very bug it
    was opened for still unverified (AIR-2915). If the contract is wrong, say so; don't route
    around it.
    """
    return _card_receipt(
        await _call(
            _record_check_result(
                await _get_backend(),
                card_id,
                key,
                status,
                evidence,
                idempotency_key=idempotency_key,
            )
        )
    )


@mcp.tool(annotations=_DESTRUCTIVE, structured_output=False)
async def retract_check(card_id: str, key: str, reason: str) -> dict[str, Any]:
    """Remove a declared check from a card. Requires a reason; permanently audited.

    Dropping a gate is the act that most needs to be visible, so it is never a side effect of
    another write. If you are the one being gated by this check, retracting it is not your call —
    raise_attention and let the actor who declared it decide.
    """
    return _card_receipt(await _call(_retract_check(await _get_backend(), card_id, key, reason)))


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def finish_card(
    card_id: str,
    outcome: str,
    report: dict[str, object] | None = None,
    checks: list[dict[str, object]] | None = None,
    next_role: str | None = None,
    reason: str | None = None,
    kind: str | None = None,
    for_actor: str | None = None,
    board_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """End your turn on a card in ONE call: report + check results + where it goes next.

    Prefer this over hand-rolling the sequence. Doing it by hand means eight-plus separate writes
    (a `record_work_report` per section, a `record_check_result` per check, `update_card` for the
    assignee, `move_card`, `release_claim`), and any subset of them can land — which is how a card
    ends up assigned to the role that just finished it, or moved to a lane with a stale assignee,
    or carrying a verdict nobody can verify. This validates EVERYTHING first and then applies it,
    so a step you forgot is a refusal you can act on, not a broken card someone finds later.

    `outcome` — and note you do NOT pick a lane; it follows from what you say happened:

      handoff   passing the work to another role. Requires `next_role`, and it may not be the
                role you are: handing a card back to yourself makes the dispatcher re-run you.
                → assignee `next_role`; lane `ready`, or the lane the board declares for that role
                (`ext["kanban_pro.role_lanes"]`).
      continue  this run of YOUR role is over and the next run of the same role picks the card
                up — for a card planned as several sequential runs. Requires `reason` (what this
                run did, what the next one starts on; posted as a comment) and a `report` entry
                from this run. → lane `ready`, assignee unchanged.
      done      the work is finished. Every REQUIRED check must be `passed` — `skipped` ("chose
                not to") and `blocked` ("could not") do not finish a card. → lane `done`.
      blocked   you cannot proceed and a human must fix something. Requires `reason`.
                → lane `blocked` + a blocking attention flag.
      question  you need a decision before continuing. Requires `reason`. → same as blocked; the
                difference is what your reason asks for. Optional `kind` (`work` | `machinery`)
                labels the flag: `machinery` for a fault in the plumbing around you, routed to
                whoever maintains it rather than to a person. Optional `for_actor` addresses the
                flag to that actor, as `raise_attention(for_actor=)` does. Both are refused on any
                other outcome.

    `report` is the whole work_report at once: `{"findings": [...], "verdict": {...}}` — list
    sections take a list (upserted by item id), singletons (`about`, `handoff`, `verdict`) take
    one object. A list item may be a plain string (`{"findings": ["...", "..."]}`) and an item
    with no `id` gets one derived from its content, so prefer the shape you can emit correctly
    over the richest one you can nearly emit. `checks` is `[{"key", "status", "evidence"}]`, each
    against a key someone already declared; evidence is mandatory, as in `record_check_result`.

    If the card carries a report contract (the dispatcher stamps `ext.work.report_required`), a
    `handoff`, `continue` or `done` missing any required section is refused. When that contract
    includes `checks`, a card with none declared is refused too — a pass on a card nobody
    specified is indistinguishable, afterwards, from one that was genuinely verified.

    A `handoff` to a role the card HOLDS (`ext["kanban_pro.hold"]` — a human's recorded "not
    this role") is refused before anything is written; the refusal names who set the hold and why.

    Your claim is released on success.
    """
    return _card_receipt(
        await _call(
            _finish_card(
                await _get_backend(),
                card_id,
                outcome,
                board_id=board_id,
                report=report,
                checks=checks or (),
                next_role=next_role,
                reason=reason,
                kind=kind,
                for_actor=for_actor,
                idempotency_key=idempotency_key,
            )
        )
    )


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def move_card(
    card_id: str,
    to_board_id: str,
    to_column_id: str,
    position: int = 0,
    force: bool = False,
) -> dict[str, Any]:
    """Move a card within a board it's already on (re-column / re-position).

    Errors if the card has no placement on to_board_id (use add_placement), or if the
    board's workflow forbids the transition — check list_transitions first.
    force=true deliberately overrides flow + WIP validation; the override is always
    recorded in the change-log, never silent.
    """
    backend = await _get_backend()
    if force and core.unwrap(backend, (core.RecordingBackend, core.AugmentingBackend)):
        return _card_receipt(
            await _call(backend.move_card(card_id, to_board_id, to_column_id, position, force=True))
        )
    return _card_receipt(
        await _call(backend.move_card(card_id, to_board_id, to_column_id, position))
    )


@mcp.tool(annotations=_RO, structured_output=False)
async def list_transitions(card_id: str, board_id: str | None = None) -> core.TransitionInfo:
    """What moves are legal for this card right now, and under which resolved flow.

    Sources: the board's own flow (by column id; set via set_flow/set_transitions), the
    backend's own workflow (e.g. hermes), a per-card inline flow / 'free-roam' escape, or
    free movement when the board has no flow.
    """
    backend = await _get_backend()
    if not core.unwrap(backend, (core.RecordingBackend, core.AugmentingBackend)):
        raise ToolError("not_supported: transitions query needs the core stack")
    return await _call(backend.transitions(card_id, board_id))


@mcp.tool(annotations=_RO, structured_output=False)
async def list_flows(board_id: str | None = None) -> dict[str, object]:
    """Every board's workflow — the allowed column->column moves (by column id) that
    `set_flow`/`set_transitions` administer — and its NAMED ROUTES (`set_route`): alternative
    workflows over the same columns, one of which a card follows instead of the board flow
    when its ext carries `kanban_pro.route = <name>`. A board with no flow is free-roam. The
    reserved per-card escape `ext['kanban_pro.scheme'] = 'free-roam'` frees one card;
    an inline per-card flow lives in `ext['kanban_pro.flow']`.

    `board_id` narrows the answer to ONE board (same shape, one entry under `boards`; an
    unknown id is refused). Name it whenever you drive a single board: the unfiltered answer
    carries every board's whole transition map and grows with the store."""
    backend = await _get_backend()
    if board_id is None:
        boards = await _call(backend.list_boards())
    else:
        boards = [await _call(backend.get_board(board_id))]

    def one(b: Board) -> dict[str, object] | None:
        flow = b.flow.transitions if b.flow and b.flow.transitions else None
        routes = {name: f.transitions for name, f in b.routes.items()}
        if flow is None and not routes:
            return None
        return {"transitions": flow, "routes": routes}

    return {
        "free_roam_scheme": core.FREE_ROAM,
        "scheme_ext_key": core.SCHEME_EXT_KEY,
        "route_ext_key": core.ROUTE_EXT_KEY,
        "presets": list(PRESETS),
        "boards": {b.id: one(b) for b in boards},
    }


# --- flow administration (per-board workflow, keyed by column id) ---


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def set_flow(board_id: str, transitions: dict[str, list[str]]) -> Board:
    """Replace a board's whole workflow. `transitions` maps a from-column id to the list
    of to-column ids a card may move to from that lane. Every id must be a real column on
    the board (a dangling reference is refused). Pass `{}` to clear (see clear_flow).

    A column named in no edge is unmodeled — moves in/out of it stay free. Enforcement is
    on `move_card`; `force=true` overrides and is audited."""
    backend = await _get_backend()
    return await _call(backend.set_flow(board_id, BoardFlow(transitions=transitions)))


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def set_transitions(board_id: str, from_column_id: str, to_column_ids: list[str]) -> Board:
    """Set the out-edges for ONE lane, leaving the rest of the board's flow untouched.
    `to_column_ids=[]` removes that lane's edges. All ids must be real columns."""
    backend = await _get_backend()
    board = await _call(backend.get_board(board_id))
    current = board.flow or BoardFlow()  # preserve the rest of the flow (e.g. auto_reset)
    edges = dict(current.transitions)
    if to_column_ids:
        edges[from_column_id] = to_column_ids
    else:
        edges.pop(from_column_id, None)
    return await _call(
        backend.set_flow(board_id, current.model_copy(update={"transitions": edges}))
    )


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def set_route(board_id: str, name: str, transitions: dict[str, list[str]]) -> Board:
    """Declare or replace one NAMED ROUTE on a board: an alternative workflow over the same
    columns, which a card follows instead of the board flow when its ext carries
    `kanban_pro.route = <name>`. `transitions` has set_flow's shape and every id must be a
    real column; `{}` drops the route. `default` is the board's own flow (set_flow).

    A route governs only the columns it names, exactly like the flow: an unmentioned lane
    stays FREE to enter. To shut a lane out of a route, list it as a key with no out-edges
    and never as a target. A card naming a route the board does not declare cannot move at
    all until the name is fixed or the route declared — it never falls back to default."""
    backend = await _get_backend()
    flow = BoardFlow(transitions=transitions) if transitions else None
    return await _call(backend.set_route(board_id, name, flow))


@mcp.tool(annotations=_DESTRUCTIVE, structured_output=False)
async def clear_flow(board_id: str) -> Board:
    """Drop a board's workflow entirely — it becomes free-roam (any move allowed)."""
    return await _call((await _get_backend()).set_flow(board_id, BoardFlow()))


@mcp.tool(annotations=_WRITE, structured_output=False)
async def init_board(
    board_id: str,
    name: str | None = None,
    preset: str = "simple-kanban",
    id_scheme: str | None = None,
    anonymous_writes: str = "refuse",
) -> Board:
    """Onboard a NEW hand-made board from a preset — columns + a matching workflow, built
    together so they can't drift.

    NOT FOR A verde PROJECT BOARD: those are created by `verde boards mint <project> --apply`
    from verde's standard flow (16 lanes, named routes, the check gate). Starting one here and
    reshaping it by hand is ~25 calls that drift from that flow. See `create_board` for which
    tool makes which board, and for the two operator steps without which no agent can use a
    new board.

    A board that runs agents almost certainly wants the VERIFICATION GATE on — without it, checks
    are only a record and nothing stops an unverified card reaching done. It is a separate call:
    `set_check_gate(board_id, ["<board>:done"])`. ASK THE USER.

    Presets: 'blank' (no columns, free-roam — build it yourself), 'simple-kanban'
    (todo/doing/done, the default), 'docs' (todo/ready/running/done, no review gate).

    `id_scheme` fixes the shape of THIS board's card ids (default: 'short:6', e.g. k7f3q9;
    'uuid' opts back into the old 32-hex shape): 'short:8' -> k7f3q9xw, 'prefix:KAN:6' ->
    KAN-k7f3q9, 'seq:KAN' -> KAN-1, KAN-2, KAN-3. Change it later with update_board; existing
    card ids never change (re-shape them with `kanban-pro-migrate reid` instead).

    `anonymous_writes` decides whether this board accepts writes from a connection that has no
    identity (one started with no `--actor kind:name` / $KANBAN_PRO_ACTOR — its events would be
    stamped `actor: unknown`). ASK THE USER, do not assume — the two answers suit different
    boards, and the explanation they need is:

      'refuse' (default)  Every write names who made it, so the change-log can answer "who did
                          this, and when" forever. An unidentified client gets a Conflict that
                          tells it exactly which flag to pass. Right for any board that more
                          than one person or agent touches — an unattributable event looks
                          audited but isn't, and nobody notices until they need the history.
      'allow'             The board accepts unattributed writes. Right for a personal,
                          single-user board where there is nobody to attribute to and the
                          identity ceremony buys nothing. The cost: `actor: unknown` rows in
                          the log that no later reader can trace back.

    Change it later on any board: update_board(ext={"anonymous_writes": "allow"|"refuse"}).
    Reads are never affected by either setting.

    To onboard by IMPORT instead (from Hermes or another store), use the
    `kanban-pro-migrate` CLI, not this tool. Errors if the board id already exists."""
    backend = await _get_backend()
    await _refuse_existing_board(backend, board_id)
    if anonymous_writes not in ("refuse", "allow"):
        raise ToolError(
            f"anonymous_writes must be 'refuse' or 'allow', got {anonymous_writes!r} — "
            "ask the user which they want; the tool doc explains the trade-off"
        )
    board = build_preset_board(board_id, name or board_id, preset, id_scheme)
    board.ext = {**(board.ext or {}), ANONYMOUS_WRITES_EXT_KEY: anonymous_writes}
    return await _call(backend.create_board(board))


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def set_check_gate(board_id: str, column_ids: list[str]) -> Board:
    """Turn the verification gate ON (or off) for a live board — which lanes refuse an
    unverified card.

    A card may not enter a gated column while any *required* check on it is not `passed` — the move
    is refused with the failing keys named. `[]` turns the gate off. This is the enforcement that
    makes `checks` mean something: without it they are only a record.

    Enforced at the BOARD, beside the flow and WIP rules — so no client can route around it, not a
    worker, not the dispatcher, not a script writing straight to the store. `force=true` on
    `move_card` still overrides, and stamps `forced: true` on the event forever: an honest escape
    hatch, never a silent one.

    Choose the lanes deliberately — they encode WHO must have proven WHAT by the time a card gets
    there. Gating the merge boundary (`waiting-for-mr`, `done`) stops unverified work from shipping;
    gating `review` as well stops a builder from handing an unproven diff to a reviewer at all, but
    only makes sense if the builder is the one expected to run every declared check.

    Off by default on every board, because a board whose cards declare no checks would otherwise
    find its lanes locked for no reason.
    """
    backend = await _get_backend()
    board = await _call(backend.get_board(board_id))
    known = {c.id for c in board.columns}
    if unknown := [c for c in column_ids if c not in known]:
        raise ToolError(
            f"no such column(s) on board {board_id!r}: {', '.join(unknown)} — "
            f"known: {', '.join(sorted(known))}"
        )
    return await _call(
        backend.update_board(board_id, BoardPatch(ext={CHECK_GATE_EXT_KEY: list(column_ids)}))
    )


@mcp.tool(annotations=_WRITE, structured_output=False)
async def add_placement(card_id: str, placement: Placement) -> dict[str, Any]:
    """Put a card on an additional board (one placement per board; errors if already on it).

    This is how a board takes on work that lives on another board — it SHARES the card
    (one record, two lanes, each under its own board's flow), it does not copy it. There is
    no copy tool: comments, relations, claim, attention and the work report stay shared, so
    the origin board sees your progress live. The flip side is that two boards cannot hold
    two states — one claim and one work report per card — so don't place a card someone else
    is actively working. See SPEC decision 4.
    """
    return _card_receipt(await _call((await _get_backend()).add_placement(card_id, placement)))


@mcp.tool(annotations=_WRITE, structured_output=False)
async def copy_card(
    card_id: str,
    to_board_id: str,
    to_column_id: str,
    position: int = 0,
    link: bool = True,
) -> Card:
    """Duplicate a card onto another board as an INDEPENDENT card — nothing flows back.

    Use this when the card is NOT yours to work and you want to try it anyway (a spike, an
    experiment, "how would I have done this"): the copy is yours, and neither the original
    nor its upstream issue ever sees what you do to it. If you mean to actually take the
    work on, you want `add_placement` instead — that SHARES the one card, and sharing is
    write-back by construction.

    Copied: title, description, checklists (items reset to not-done), dates, labels (by
    name), attachments. Dropped: comments, work report, attention, claim, assignees, ext.
    The copy gets a fresh id from the target board's scheme, and a `duplicates` relation
    back to the original for traceability (`link=false` to omit even that).
    """
    return await _call(
        _copy_card(
            await _get_backend(), card_id, to_board_id, to_column_id, position=position, link=link
        )
    )


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def add_attachment(
    card_id: str,
    url: str | None = None,
    file_path: str | None = None,
    title: str | None = None,
) -> Attachment:
    """Attach a link (`url`) or a file (`file_path`) to a card — exactly one of the two.

    A card has ONE attachment list: links and stored files are the same kind of entry, and every
    entry has a `url` (for a file, the board server's download route). A file entry also carries
    `file: {name, size, content_type, sha256, text, extractor}`; `text: true` means
    `read_attachment` returns a readable rendition (PDFs, plain text and Markdown get one).

    `file_path` is read by the kanban-pro server process, so it must be a path THAT process can
    see, under a directory the server allows. Adding the same url, or the same file under the
    same name, again returns the existing entry.

    Returns the attachment entry. Remove one with `remove_attachment`; `update_card` never
    writes this list.
    """
    if (url is None) == (file_path is None):
        raise ToolError(f"{Conflict.code}: pass exactly one of `url` or `file_path`")
    backend = await _get_backend()
    if url is not None:
        return await _call(_add_link(backend, card_id, url, title))
    assert file_path is not None
    return await _call(_add_file_from_path(backend, card_id, file_path, title))


@mcp.tool(annotations=_DESTRUCTIVE, structured_output=False)
async def remove_attachment(card_id: str, attachment_id: str) -> Attachment:
    """Detach one attachment (link or file) from a card by its id. Returns the removed entry."""
    return await _call(_remove_attachment(await _get_backend(), card_id, attachment_id))


@mcp.tool(annotations=_RO, structured_output=False)
async def read_attachment(card_id: str, attachment_id: str, max_chars: int | None = None) -> str:
    """The text of a stored file attachment (a PDF's extracted text, a Markdown or text file).

    Only entries whose `file.text` is true have one; the entry's `file.extractor` names what
    produced it. Long text is cut at `max_chars` (default: the server's cap) with a closing line
    saying how much was cut. The rendition is extracted text — layout, images and scanned pages
    are not in it; the file itself stays the source of record.
    """
    return await _call(
        _read_attachment_text(await _get_backend(), card_id, attachment_id, max_chars)
    )


@mcp.tool(annotations=_WRITE, structured_output=False)
async def remove_placement(card_id: str, board_id: str) -> dict[str, Any]:
    """Take a card off one board (its other placements stay). The last placement can't
    be removed — archive_card instead."""
    return _card_receipt(await _call((await _get_backend()).remove_placement(card_id, board_id)))


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def archive_card(card_id: str) -> dict[str, Any]:
    """Archive a card (soft, recoverable — the default way to remove one)."""
    return _card_receipt(await _call((await _get_backend()).archive_card(card_id)))


@mcp.tool(annotations=_WRITE, structured_output=False)
async def archive_stale(
    board_id: str,
    days: int = 14,
    categories: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Archive cards on this board that nobody has touched in `days`, and report which.

    ONLY FINISHED OR UNTRIAGED WORK. By default that means the `done`, `canceled` and
    `triage` categories — matched by CATEGORY, never by column name, because boards disagree
    on names (`wont-do` against `won't do`) and agree on categories. Anything `unstarted` or
    `started` is refused whatever you pass: a card in `ready`, `running`, `review` or
    `blocked` is live work, and a card blocked for three weeks is exactly the one that must
    stay visible.

    `backlog` is NOT in the default set on purpose — a swarm board maps
    `staging` to it, and a card in `staging` has merged and is waiting to be deployed. Name
    the categories explicitly if your board means something else by them.

    Age is `updated_at`: has anyone touched this card. A comment two days ago resets it,
    which is right — somebody was still using it. A card with no `updated_at` is left alone.

    Archiving is soft: `unarchive_card` puts any of these back, and every archive is in the
    change log under this connection's actor. `dry_run=true` returns exactly what would go
    without touching anything — worth doing once on a board you have not swept before.

    Returns `{"archived": [{id, title, column_id, updated_at}], "dry_run": bool, "days": int}`
    so the caller can say WHAT went, not just how many. A sweep nobody can read afterwards is
    how a board quietly loses something somebody wanted.
    """
    backend = await _get_backend()
    cols = await _call(backend.list_columns(board_id))
    by_column = {str(c.id): c.category for c in cols}
    cards = await _call(backend.list_cards(board_id))
    wanted = None
    if categories is not None:
        try:
            wanted = frozenset(ColumnCategory(c) for c in categories)
        except ValueError as e:
            raise ToolError(
                f"invalid: no such column category. Choose from: "
                f"{', '.join(c.value for c in ColumnCategory)}"
            ) from e
    try:
        doomed = stale_cards(cards, by_column, days=days, categories=wanted)
    except ValueError as e:
        raise ToolError(f"invalid: {e}") from e

    def _row(c: Card) -> dict[str, Any]:
        col = next((str(p.column_id) for p in c.placements), "")
        return {
            "id": c.id,
            "title": c.title,
            "column_id": col,
            "updated_at": c.updated_at.isoformat() if c.updated_at else None,
        }

    rows = [_row(c) for c in doomed]
    if not dry_run:
        for c in doomed:
            await _call(backend.archive_card(c.id))
    return {"archived": rows, "dry_run": dry_run, "days": days}


@mcp.tool(annotations=_IDEMPOTENT, structured_output=False)
async def unarchive_card(card_id: str) -> dict[str, Any]:
    """Restore an archived card."""
    return _card_receipt(await _call((await _get_backend()).unarchive_card(card_id)))


@mcp.tool(annotations=_DESTRUCTIVE, structured_output=False)
async def delete_card(card_id: str) -> str:
    """Permanently purge a card. Only allowed on an ARCHIVED card — archive_card first."""
    await _call(core.delete_card_guarded(await _get_backend(), card_id))
    return f"card {card_id} deleted"


# --- comments ---


@mcp.tool(annotations=_RO, structured_output=False)
async def list_comments(card_id: str, limit: int = 0) -> list[Comment]:
    """List a card's comments, oldest first.

    PASS `limit` — the NEWEST `limit` comments, still oldest first. A worked card carries
    every round's report as a comment, 60KB and more; what a reader wants after a wake is
    the last few. `0` (the default) returns them all."""
    rows = await _call((await _get_backend()).list_comments(card_id))
    return rows[-limit:] if limit > 0 else rows


@mcp.tool(annotations=_WRITE, structured_output=False)
async def add_comment(
    card_id: str | None = None,
    body: str | None = None,
    author: str | None = None,
    comment: Comment | str | None = None,
    idempotency_key: str | None = None,
) -> Comment:
    """Add a comment to a card: pass `card_id` and `body`. `author` (a User id) defaults
    to this connection's actor. `comment={card_id, author, body}` is the older wrapped
    form and still works — pass that OR the flat fields, never both.
    idempotency_key (reused on retry) prevents duplicate comments.
    On a Jira-routed board whose route posts comments, the body goes to Jira as plain
    text, one paragraph per line; `@Name` (first name or full name, diacritics ignored)
    becomes a real mention when exactly one person matches — the ticket's reporter,
    assignee or commenters first, else the project's assignable users — and the
    returned comment's `ext.mentioned` / `ext.unresolved_mentions` say who was and was
    not notified; an unresolved name notified nobody, and `ext.ambiguous_mentions`
    names the people a first name collided on, where the full name resolves."""
    # Flat fields exist because the wrapped-object-only signature was a documented trap:
    # this docstring named card_id/author/body, so callers sent them flat and were refused,
    # and weaker models degraded to `comment="<the text>"` — a bare string, no card named.
    # 123 refused calls across verde's session logs (100 of them that bare string) before
    # anyone noticed, because a refusal only ever reached the run log. The wrapped form is
    # kept working: verde's own watchers call this tool with it from ten call sites.
    #
    # `comment` also takes a plain string (the text, with `card_id` alongside) — not to
    # bless the shape but to disarm it: as a Comment-only field the string arrived at
    # FastMCP's validator, which answers "Input should be a valid dictionary" and never
    # reaches this function, so no message written here could have reached the caller.
    backend = await _get_backend()
    recording = core.unwrap(backend, core.RecordingBackend)
    if isinstance(comment, str):
        if body:
            raise ToolError(
                "invalid: the comment text arrived twice, as `body` and as `comment` — "
                "send it once, in `body`"
            )
        body, comment = comment, None
    if comment is None:
        if not card_id or not body:
            raise ToolError(
                "invalid: add_comment needs `card_id` and `body` (author defaults to this "
                "connection's actor). The wrapped form `comment={card_id, author, body}` "
                "also works, but `comment` must be an object — a bare string names no card."
            )
        comment = Comment(
            card_id=card_id,
            author=author or (recording.actor if recording else None) or "unknown",
            body=body,
        )
    elif card_id or body or author:
        raise ToolError(
            "invalid: pass either `comment` (the wrapped form) or the flat "
            "`card_id`/`body`/`author` — not both, so there is no question which one wins"
        )
    if idempotency_key and recording:
        return await _call(backend.add_comment(comment, idempotency_key=idempotency_key))
    return await _call(backend.add_comment(comment))


@mcp.tool(annotations=_DESTRUCTIVE, structured_output=False)
async def delete_comment(comment_id: str) -> str:
    """Delete a comment permanently."""
    await _call((await _get_backend()).delete_comment(comment_id))
    return f"comment {comment_id} deleted"


# --- relations ---


@mcp.tool(annotations=_RO, structured_output=False)
async def list_relations(card_id: str) -> list[Relation]:
    """List a card's typed relations (blocks, parent/child, duplicates, ...)."""
    return await _call((await _get_backend()).list_relations(card_id))


@mcp.tool(annotations=_WRITE, structured_output=False)
async def add_relation(relation: Relation, idempotency_key: str | None = None) -> Relation:
    """Link two cards. Subtask = kind 'parent', from_card = PARENT, to_card = CHILD (never 'child').
    Kind 'child' from A to B reads 'A is the child of B'.
    idempotency_key (reused on retry) prevents duplicate relations."""
    backend = await _get_backend()
    if idempotency_key and core.unwrap(backend, core.RecordingBackend):
        return await _call(backend.add_relation(relation, idempotency_key=idempotency_key))
    return await _call(backend.add_relation(relation))


@mcp.tool(annotations=_DESTRUCTIVE, structured_output=False)
async def delete_relation(relation_id: str) -> str:
    """Delete a relation permanently."""
    await _call((await _get_backend()).delete_relation(relation_id))
    return f"relation {relation_id} deleted"


# --- work distribution: the agent loop (claim -> work -> release) ---


def _recording(backend: core.CoreBackend) -> core.CoreBackend:
    """Assert the core stack is present, and hand back the SAME object.

    Not the unwrapped RecordingBackend: the call must keep going through the OUTER
    decorators (actor policy, board scope), or asking for the layer that implements an
    operation would be how you skip the layers that guard it.
    """
    if not core.unwrap(backend, core.RecordingBackend):
        raise ToolError("not_supported: work distribution needs the core stack")
    return backend


@mcp.tool(annotations=_RO, structured_output=False)
async def list_work(
    assignee: str | None = None, include_unassigned: bool = True, board_id: str | None = None
) -> core.WorkQueue:
    """What should I work on? Workable cards for `assignee` (default: YOU, this
    connection's actor) — assigned to you or unassigned, in backlog/ready/started
    columns, cards leased to others excluded. Each item carries its legal transitions,
    so one call gives you the whole plan.

    Ordered: started work first, then actionable, then queued — and WITHIN each of those,
    by `card.priority` (0-10, higher = more urgent; 0 = unprioritised). Priority does not
    outrank the tiers: a P10 backlog card is not offered ahead of the P2 card you already
    have in flight. Take the top item.

    `board_id` narrows the queue to ONE board. Omit it and the queue is actor-scoped ONLY —
    it spans every board in the store, and the other boards' cards look exactly like yours.
    If you drive a single board, name it."""
    return await _call(
        _recording(await _get_backend()).list_work(assignee, include_unassigned, board_id)
    )


@mcp.tool(annotations=_WRITE, structured_output=False)
async def claim_card(card_id: str, ttl_seconds: int = 3600, owner: str | None = None) -> core.Claim:
    """Atomically lease a card so no other agent picks it up (visible in list_work).
    The lease expires after ttl_seconds unless renewed via heartbeat_claim — a crashed
    agent's card becomes claimable again automatically. `owner` overrides the actor
    (claim on behalf of a specific worker); defaults to the connection's own actor.
    Convention: after claiming, assign yourself and move the card to a started column.
    A role the card holds (`ext["kanban_pro.hold"]`) cannot claim it; the refusal says why."""
    return await _call(_recording(await _get_backend()).claim_card(card_id, ttl_seconds, owner))


@mcp.tool(annotations=_WRITE, structured_output=False)
async def heartbeat_claim(
    card_id: str, ttl_seconds: int = 3600, owner: str | None = None
) -> core.Claim:
    """Renew your live lease on a card while still working it. `owner` must match
    the one the claim was taken with (claims held on a worker's behalf renew on
    that worker's behalf); defaults to the connection's own actor.
    A role the card holds (`ext["kanban_pro.hold"]`) cannot renew: a hold placed while
    the worker runs ends that run at its next heartbeat."""
    return await _call(
        _recording(await _get_backend()).heartbeat_claim(card_id, ttl_seconds, owner)
    )


@mcp.tool(annotations=_WRITE, structured_output=False)
async def release_claim(card_id: str, owner: str | None = None) -> str:
    """Release your lease (done or giving up). `owner` overrides the actor
    (release on behalf of the claimed worker); defaults to the connection's own actor."""
    await _call(_recording(await _get_backend()).release_claim(card_id, owner))
    return f"claim on {card_id} released"


# --- attention signal: "this card needs a decision/input" ---


@mcp.tool(annotations=_WRITE, structured_output=False)
async def raise_attention(
    card_id: str,
    reason: str,
    for_actor: str | None = None,
    severity: str = "block",
    kind: str = "work",
) -> dict[str, Any]:
    """Flag a card as needing a decision or input (e.g. a question only a human or a
    specific agent can answer). Routable: the change-log event carries the reason, the
    target actor, the severity and the kind, so notifier agents DM the right party. Put
    the actual question in a comment; this flag is the signal, not the discussion.

    `severity` decides whether the WORK STOPS:
      block  (default) "I cannot proceed without a decision" — a dispatcher will not work
             this card again until the flag is cleared. Use it for a real question.
      warn   "this went sideways but the work stands" — visible on the card and surfaced by
             notifiers; the card KEEPS FLOWING to the next role.
      info   "you should know" — noted, non-blocking, usually not worth a DM.

    Do not use warn/info for something you actually need answered: nobody is required to
    act on them, and the card will move on without you.

    A card shows one flag and the newest wins, but a warn/info never replaces a standing
    block: it is kept beside it (`ext["kanban_pro.attention_held"]`, shown as the card's
    note) and the call still succeeds. Clearing the block brings the newest kept flag back.

    `kind` decides WHO the flag is for:
      work       (default) a decision about the task that only a person can make.
      machinery  verde's own plumbing — provisioning, worktrees, gates, budgets, caps, a
                 refused board move, a crashed run. It goes to whoever maintains verde and
                 never to Jan's lane."""
    backend = await _get_backend()
    return _card_receipt(
        await _call(_recording(backend).raise_attention(card_id, reason, for_actor, severity, kind))
    )


@mcp.tool(annotations=_WRITE, structured_output=False)
async def clear_attention(card_id: str, resolution: str | None = None) -> dict[str, Any]:
    """Clear a card's attention flag (question answered / decision made). Put the
    answer in a comment; `resolution` is a one-liner for the event stream. A warn/info
    kept behind a cleared block becomes the card's flag."""
    backend = await _get_backend()
    return _card_receipt(await _call(_recording(backend).clear_attention(card_id, resolution)))


# --- change feed (decision 9 pull surface; WS/MCP push land with the UI) ---


@mcp.tool(annotations=_RO, structured_output=False)
async def list_changes(
    since: int = 0, limit: int = 100, card_id: str | None = None
) -> list[core.ChangeEvent]:
    """Change feed: every recorded write after cursor `since` (audit trail + sync).
    `card_id` keeps only events about that card, whatever their entity; paging is unchanged.

    Each event carries seq (the cursor — pass the last seq back as `since`), ts,
    actor (who did it), entity/op (e.g. card.moved), and a slim data payload.
    """
    backend = await _get_backend()
    if not (rec := core.unwrap(backend, core.RecordingBackend)):
        raise ToolError("not_supported: change-log is not wired for this backend")
    return await rec.changelog.since(since, min(max(limit, 1), 500), card_id)


@mcp.tool(annotations=_RO, structured_output=False)
async def wait_changes(
    since: int = -1, timeout_seconds: int = 25, limit: int = 100
) -> core.WaitResult:
    """Long-poll change feed: returns AS SOON AS events exist after cursor `since`
    (instant for writes through this server; other processes within ~2s), or empty
    after timeout_seconds. `since=-1` probes the current cursor without replaying
    history — call that once, then loop with the returned cursor. Push semantics
    without polling loops."""
    backend = await _get_backend()
    if not (rec := core.unwrap(backend, core.RecordingBackend)):
        raise ToolError("not_supported: change-log is not wired for this backend")
    return await rec.changelog.wait_since(
        since, float(min(max(timeout_seconds, 0), 60)), min(max(limit, 1), 500)
    )


@mcp.tool(annotations=_RO, structured_output=False)
async def capabilities(board_id: str | None = None) -> dict[str, str]:
    """Per-capability fulfilment: `native`, `polyfilled`, or `unavailable` (SPEC decision 2).

    Omit `board_id` for the process-wide answer `kanban://capabilities` also carries — a
    harness reads that resource once, on connect. Pass `board_id` mid-task to ask about one
    board instead, honestly: a routed board (a Jira project, say) can offer a different set
    than the process's default, and this is how you find out before relying on an operation
    it does not actually support."""
    backend = await _get_backend()
    if board_id is None:
        fulfilments = core.fulfilments(backend)
    else:
        try:
            board_caps = await backend.capabilities_for(board_id)
        except NotSupported:
            # No routes.toml, so no RoutingBackend layer exists to answer per board — every
            # board shares the one backend. `get_board` still confirms board_id is real and
            # in THIS connection's scope, the same way any other board-addressed read would.
            await _call(backend.get_board(board_id))
            fulfilments = core.fulfilments(backend)
        else:
            fulfilments = core.fulfilments(SimpleNamespace(capabilities=board_caps))
    return {cap.name.lower(): fulfilment.name.lower() for cap, fulfilment in fulfilments.items()}


# --- resources ---


@mcp.resource("kanban://event-schema")
async def event_schema_resource() -> str:
    """The full contract for consuming the change-feed — event shapes, data keys,
    attention routing, and the notifier pattern.  Call this once, then loop
    ``wait_changes`` / ``list_changes`` with confidence.
    """
    return json.dumps(
        {
            "WaitResult": {
                "cursor": "int — latest seq; pass back as `since` on the next call",
                "events": "list[ChangeEvent] — empty on timeout (no activity)",
            },
            "ChangeEvent": {
                "seq": "int — feed cursor, monotonically increasing",
                "ts": "iso8601 — when the write happened",
                "actor": "str — convention kind:name (agent:prepare, human:jan, …)",
                "entity": "str — board | column | card | comment | relation | attention"
                " | attachment | check | work_report",
                "entity_id": "str — the affected resource (task id, comment id, …)",
                "op": "str — created | updated | moved | archived | unarchived | deleted"
                " | added | removed | raised | cleared",
                "board_id": "str|null — board slug when the event is board-scoped",
                "data": "{…} — slim payload; key fields per (entity, op) below",
            },
            "event_kinds": {
                "card.created": {"data_keys": ["title", "column_id", "assignees"]},
                "card.moved": {
                    "data_keys": ["column_id", "forced (bool)", "forced_by (optional str)"]
                },
                "card.archived": {"data_keys": []},
                "card.unarchived": {"data_keys": []},
                "comment.added": {"data_keys": ["card_id", "author"]},
                "relation.added": {"data_keys": ["kind", "from_card", "to_card"]},
                "attachment.added": {
                    "data_keys": [
                        "card_id",
                        "attachment_id",
                        "kind (link|file)",
                        "url",
                        "title",
                        "name, size, sha256 (file only)",
                    ]
                },
                "attachment.removed": {"data_keys": ["same as attachment.added"]},
                "attention.raised": {
                    "data_keys": [
                        "reason",
                        "for (str|null — target actor; null = anyone, human:jan = Jan's DM)",
                        "severity (block|warn|info — block HALTS the card until cleared;"
                        " warn/info are visible but the work carries on)",
                    ],
                    "effect": "sets ext['kanban_pro.attention']"
                    " = {reason, raised_by, for, severity} on the card;"
                    " notifier filters on data.for, and may filter on data.severity",
                },
                "attention.cleared": {
                    "data_keys": ["resolution (str|null)"],
                    "effect": "removes ext['kanban_pro.attention'] from the card",
                },
            },
            "notifier_pattern": {
                "goal": "DM Jan when a worker needs his input or the board changes"
                " in a way he cares about.",
                "loop": "wait_changes(since=cursor) → filter events → DM Slack → save cursor",
                "filter": {
                    "jan_relevant": [
                        "card.created — new task on the board",
                        "card.moved — lane transition (especially → done)",
                        "card.archived",
                        "attention.raised where data.for == 'human:jan'",
                    ],
                    "ignore": [
                        "actor starts with 'migration:'",
                        "comments, relations, claims, updates",
                        "attention.raised where data.for != 'human:jan'",
                    ],
                },
                "cursor_storage": "file: .kanban-notifier-cursor.json → {'cursor': <int>}",
                "first_run": "wait_changes(since=-1) probes the head, saves cursor,"
                " NO DMs (baseline)",
            },
        },
        indent=2,
    )


@mcp.resource("kanban://capabilities")
async def capabilities_resource() -> str:
    """Active profile's capabilities, each with its fulfilment (SPEC decision 2):
    native (backend does it), polyfilled (kanban-pro fulfils it), unavailable."""
    backend = await _get_backend()
    caps = {
        cap.name.lower(): fulfilment.name.lower()
        for cap, fulfilment in core.fulfilments(backend).items()
    }
    return json.dumps(
        # The version is the RUNNING process's, not the source tree's — a server holds the
        # classes it imported at startup, so this is how a client tells a stale one apart
        # from a bug.
        {"version": __version__, "profile": _profile or "default", "capabilities": caps},
        indent=2,
    )


@mcp.resource("kanban://boards")
async def boards_resource() -> str:
    """All boards as canonical JSON."""
    boards = await (await _get_backend()).list_boards()
    return json.dumps([b.model_dump(mode="json") for b in boards], indent=2)


@mcp.resource("kanban://board/{board_id}")
async def board_resource(board_id: str) -> str:
    """One board as canonical JSON."""
    board = await (await _get_backend()).get_board(board_id)
    return board.model_dump_json(indent=2)


@mcp.resource("kanban://card/{card_id}")
async def card_resource(card_id: str) -> str:
    """One card as canonical JSON."""
    card = await (await _get_backend()).get_card(card_id)
    return card.model_dump_json(indent=2)


# ── Documentation resources (self-describing contract) ──


@mcp.resource("kanban://work-distribution")
async def work_distribution_resource() -> str:
    """The work-distribution contract: how agents claim/lease/work/release cards.

    ``list_work`` returns a ``WorkQueue {actor, items: [WorkItem, ...]}``.
    Each ``WorkItem`` has the full ``Card``, the column it's in (id/name/category),
    whether YOU currently hold the lease (``claimed_by_me``), and the legal transitions
    from this column (``transitions`` — see ``kanban://workflow``).

    The life of a claim:
      1. ``claim_card(card_id, ttl_seconds=900)`` — CAS lease.  Fails with ``conflict``
         if another agent holds it.
      2. ``heartbeat_claim(card_id, ttl_seconds)`` — keep the lease alive while working.
      3. When the worker finishes: move the card + ``release_claim(card_id)``.
      4. On crash / timeout: the lease expires, the card is reclaimable.
         The dispatcher / next agent sees it in ``list_work`` again.

    Claiming does NOT move or assign the card — convention: claim → assign yourself →
    move to a started column, all recorded in the change-log.
    """
    return json.dumps(
        {
            "WorkQueue": {
                "actor": "str — whose work queue this is",
                "items": "list[WorkItem] — cards I can work (unstarted/started, unexpired only)",
            },
            "WorkItem": {
                "card": "Card — the full card object",
                "board_id": "str",
                "column_id": "str",
                "column_name": "str — human-readable",
                "column_category": "str — triage|backlog|unstarted|started|done|canceled",
                "claimed_by_me": "bool — do I already hold the lease?",
                "transitions": "TransitionInfo — legal moves from here (see kanban://workflow)",
            },
            "claim_card": {
                "args": {"card_id": "str", "ttl_seconds": "int (default 900)"},
                "returns": "Claim {card_id, owner, expires_at}",
                "errors": "conflict — already claimed by someone else",
            },
            "heartbeat_claim": {
                "args": {"card_id": "str", "ttl_seconds": "int"},
                "returns": "Claim — with updated expires_at",
            },
            "release_claim": {
                "args": {"card_id": "str"},
                "returns": "str — confirmation; idempotent",
            },
            "pattern": {
                "worker_loop": "list_work(assignee='agent:<me>') → claim_card"
                " → update_card(assignees) → move_card(started) → do work"
                " → move_card(done) → release_claim",
                "self_report": "workers move their own cards + comment results;"
                " the dispatcher only backstops crashes",
            },
        },
        indent=2,
    )


@mcp.resource("kanban://workflow")
async def workflow_resource() -> str:
    """The workflow contract: how to move cards and what's legal.

    The workflow lives ON the board (``board.flow``): allowed column→column moves keyed by
    column id, administered with ``set_flow`` / ``set_transitions`` / ``clear_flow``. No
    config file. A board may also declare NAMED ROUTES (``board.routes``, ``set_route``):
    alternative workflows over the same columns; a card follows one instead of the board
    flow when its ext carries ``kanban_pro.route = <name>``, and ``list_transitions`` reports
    the name in ``route``. ``list_transitions(card_id, board_id?)`` returns a
    ``TransitionInfo``: ``{options: [{column_id, name}, ...], resolved_scheme, source, route}``.

    Each ``column_id`` in ``options[]`` is a valid target for ``move_card``.
    The ``source`` field tells you where the rules came from:
      - ``flow`` — the board's own ``board.flow``, or the card's named route (``route`` set)
      - ``inline`` — a per-card ``ext['kanban_pro.flow']`` (name-based, one card)
      - ``free-roam`` — a card with ``ext['kanban_pro.scheme'] = 'free-roam'``
      - ``backend`` — the adapter's own lifecycle (e.g. Hermes ready/blocked/done)
      - ``free`` — no board flow, or current column not modeled by it → free movement

    A column named in no edge is unmodeled → free to enter/leave (a flow governs only the
    columns it names). ``force=true`` on ``move_card`` overrides the flow + WIP checks. The
    override is ALWAYS recorded in the change-log — it's for unblocking, never routine.
    """
    return json.dumps(
        {
            "list_transitions": {
                "args": {
                    "card_id": "str",
                    "board_id": "str|null — default board if unset",
                },
                "returns": {
                    "card_id": "str",
                    "board_id": "str",
                    "current_column_id": "str|null",
                    "scheme": "str|null — the card's ext[kanban_pro.scheme], if set",
                    "resolved_scheme": "str|null — 'board'|'inline'|'free-roam' (what applied)",
                    "source": "str — flow|inline|free-roam|backend|free",
                    "route": "str|null — the named board route the card follows"
                    " (ext[kanban_pro.route])",
                    "options": "list[{column_id: str, name: str}] — valid targets for move_card",
                    "note": "str|null",
                },
            },
            "move_card": {
                "args": {
                    "card_id": "str",
                    "to_board_id": "str — must equal an existing placement's board_id",
                    "to_column_id": "str — must be in list_transitions().options or use force",
                    "position": "int (default 0)",
                    "force": "bool (default false) — override flow + WIP (recorded in change-log)",
                },
                "returns": "Card — with updated placement",
            },
            "flow_admin": {
                "discovery": "list_flows(board_id?) — every board's flow, or one board's",
                "set_flow": "set_flow(board_id, transitions) — replace a board's whole flow",
                "set_transitions": "set_transitions(board_id, from_column_id, to_column_ids)"
                " — set one lane's out-edges",
                "clear_flow": "clear_flow(board_id) — drop the flow (free-roam)",
                "set_route": "set_route(board_id, name, transitions) — declare/replace a named"
                " route; {} drops it; a card follows it via ext['kanban_pro.route'] = name",
                "init_board": "init_board(board_id, name?, preset) — new board from a preset",
                "per_card_override": "ext['kanban_pro.scheme'] = 'free-roam' frees one card;"
                " ext['kanban_pro.flow'] = {states, transitions} is an inline one-card flow",
            },
        },
        indent=2,
    )


@mcp.resource("kanban://domain")
async def domain_resource() -> str:
    """The canonical domain model: types, conventions, and ext namespaces.

    ``Card`` is the unit of work.  A card's ``placements[]`` (≥1) is where it lives —
    one placement per board.  ``ext`` is free-form metadata; these namespaces are reserved:

    | key | owner | meaning |
    |---|---|---|
    | ``kanban_pro.scheme`` | flow engine | ``'free-roam'`` frees this card (kanban://workflow) |
    | ``kanban_pro.route`` | flow engine | the board route this card follows (kanban://workflow) |
    | ``kanban_pro.attention`` | attention signal | ``{reason, raised_by, for, severity, kind}`` |
    | | | severity: ``block`` (default — HALTS the card) / ``warn`` / ``info``; absent = ``block`` |
    | | | kind: ``work`` (default, Jan's lane) / ``machinery`` (verde's maintainer); absent=work |
    | ``kanban_pro.attention_held`` | attention signal | warn/info flags raised under a block |
    | | | oldest first; clearing the block promotes the newest |
    | ``kanban_pro.migrated_from`` | migration | provenance ``\"<profile>/<board-id>\"`` |
    | ``hermes`` | hermes adapter | backend-specific fields |
    | ``work`` | kanban-dispatcher | ``{log, attempts, quota_hits, retry_at}`` |
    | ``session`` | the working agent | ``{actor, log, kind}`` — session log the UI tails live |

    Patches (``CardPatch``, ``BoardPatch``, …) are PARTIAL UPDATES: only set fields
    apply.  ``ext`` is a SHALLOW MERGE: patch keys → stored dict; a key set to None
    is REMOVED.  This protects concurrent writers from clobbering each other's ext data.
    """
    return json.dumps(
        {
            "Card": {
                "id": "str — unique, server-assigned",
                "title": "str — required",
                "description": "str|null",
                "placements": "list[{board_id, column_id, position}] — ≥1 required on create",
                "assignees": "list[str] — user/profile ids (e.g. agent:prepare)",
                "labels": "list[str] — label ids (board-scoped)",
                "checklists": "list[{id, title, items: [{text, done}]}]",
                "attachments": (
                    "list[{id, url, title, file}] — links and stored files in one list; `file` "
                    "is set only on a stored file: {name, size, content_type, sha256, text, "
                    "extractor}. Write with add_attachment / remove_attachment, never update_card"
                ),
                "archived": "bool — soft-delete (archive first, then delete)",
                "created_at": "iso8601|null",
                "updated_at": "iso8601|null",
                "ext": "dict — free-form (see namespaces above)",
            },
            "CardPatch": {
                "title": "str|null — set to change, omit to leave untouched",
                "description": "str|null",
                "assignees": "list[str]|null — replace the entire list",
                "ext": "dict|null — SHALLOW MERGE (null = no-op, {'key': None} = remove key)",
            },
            "Comment": {
                "id": "str",
                "card_id": "str",
                "author": "str — user id (agent:prepare, human:jan, …)",
                "body": "str — markdown",
                "created_at": "iso8601|null",
            },
            "Relation": {
                "id": "str — '<from_card>-><to_card>'",
                "kind": (
                    "str — parent|child|blocks|blocked_by|relates"
                    "|duplicates|duplicated_by|precedes|follows"
                ),
                "from_card": "str — card id",
                "to_card": "str — card id",
            },
            "Column": {
                "id": "str — e.g. 'default:done'",
                "name": "str — human-readable",
                "category": "str — triage|backlog|unstarted|started|done|canceled",
                "wip_limit": "int|null",
                "order": "int — display order",
            },
            "Board": {
                "id": "str — slug (e.g. 'default')",
                "name": "str",
                "columns": "list[Column]",
                "labels": "list[{id, name, color}] — board-scoped registry",
            },
            "ext_namespaces": {
                "kanban_pro.*": "reserved for kanban-pro features — never set by app code",
                "hermes": "hermes adapter backend fields",
                "work": "kanban-dispatcher runtime state (log, attempts, quota_hits, retry_at)",
                "work_report": "structured current card state; write via record_work_report",
                "session": "working agent's session log for the UI to tail (actor, log, kind)",
                "<backend>": "each adapter gets its own namespace",
            },
        },
        indent=2,
    )


@mcp.resource("kanban://work-report-schema")
async def work_report_schema_resource() -> str:
    """Structured card report schema and write rules."""
    return json.dumps(WORK_REPORT_SCHEMA, indent=2)


def _launch_command(script: str = "kanban-pro-mcp", surface: str | None = None) -> list[str]:
    """The spawn command a harness should use for this installation.

    Source checkout -> `uv run --directory <repo> <script>`; installed package
    (uv tool / pipx) -> the console script is on PATH. `script` is `kanban-pro-mcp-lite`
    for the worker surface, `kanban-pro-mcp` for the full one. A surface with no alias of
    its own (`planner`) rides as an explicit `--surface` flag on the full script.
    """
    root = Path(__file__).resolve().parents[2]
    cmd = (
        ["uv", "run", "--directory", str(root), script]
        if (root / "pyproject.toml").exists()
        else [script]
    )
    if surface:
        cmd += ["--surface", surface]
    return cmd


#: `--install-skills` ships EVERY skill in examples/skills — enumerated, never hand-listed.
#: A hardcoded tuple is a skill that silently never ships: `kanban-retro` and `kanban-upgrade`
#: were both in the repo and both missing from the list, so installing "the skills" quietly
#: installed three of five. The directory IS the list.
_DEFAULT_SKILLS_DIR = "~/.claude/skills"


def _skill_names() -> list[str]:
    src = _skills_source()
    if not src.is_dir():
        return []
    return sorted(d.name for d in src.iterdir() if (d / "SKILL.md").is_file())


def _skills_source() -> Path:
    """The bundled example skills dir (repo-root/examples/skills)."""
    return Path(__file__).resolve().parents[2] / "examples" / "skills"


def _install_skills(target: Path) -> None:
    """Copy the example agent skills into `target` (e.g. ~/.claude/skills). Never clobbers:
    an existing skill dir is left as-is so local edits survive. Touches nothing else."""
    src = _skills_source()
    if not src.is_dir():
        print(f"# skill sources not found at {src}")
        print("# (install from a source checkout of kanban-pro, or copy examples/skills/ manually)")
        return
    target.mkdir(parents=True, exist_ok=True)
    installed = skipped = 0
    for name in _skill_names():
        s, d = src / name, target / name
        if not s.is_dir():
            continue
        if d.exists():
            print(f"skip {name}: already at {d} (remove it to reinstall)")
            skipped += 1
            continue
        shutil.copytree(s, d)
        print(f"installed {name} -> {d}")
        installed += 1
    print(f"\n{installed} installed, {skipped} left in place. Reload skills to pick them up.")


def _print_config(
    harness: str,
    script: str = "kanban-pro-mcp",
    label: str = "kanban-pro",
    surface: str | None = None,
    url: str | None = None,
    key_env: str = "KANBAN_PRO_KEY",
) -> None:
    """Print the registration command/snippet for a harness. Touches no config files.

    `script`/`label` select the spawn command and the local server name, so the worker
    surface prints the `kanban-pro-mcp-lite` registration, not the full one; `surface` is
    appended as a flag for a surface that has no alias. With `url` the harness is registered
    as an HTTP client of a running keyed daemon instead, its bearer read from `key_env` in
    the harness's own environment at connect time — the token itself is never printed."""
    if url:
        _print_http_config(harness, label, url, key_env)
        return
    cmd = _launch_command(script, surface)
    if harness == "claude":
        print("# Claude Code (-s user = all projects):")
        print(f"claude mcp add {label} -s user -- " + " ".join(cmd))
        print("#")
        print("# then install the orchestrator + worker agent skills:")
        print(f"kanban-pro-mcp --install-skills   # -> {_DEFAULT_SKILLS_DIR}")
    elif harness == "codex":
        print("# add to ~/.codex/config.toml:")
        print(f"[mcp_servers.{label}]")
        print(f'command = "{cmd[0]}"')
        print("args = [" + ", ".join(f'"{a}"' for a in cmd[1:]) + "]")
    elif harness == "opencode":
        print('# merge into opencode.json under "mcp":')
        print(json.dumps({label: {"type": "local", "command": cmd, "enabled": True}}, indent=2))
    else:  # hermes / any stdio-MCP harness: it just needs the spawn command
        print("# stdio MCP server spawn command:")
        print(json.dumps(cmd))


def _print_http_config(harness: str, label: str, url: str, key_env: str) -> None:
    header = f"Authorization: Bearer ${{{key_env}}}"
    if harness == "claude":
        print(f"# Claude Code (-s user = all projects); launch it with {key_env} in its env:")
        print(f"claude mcp add --transport http -s user {label} {url} --header '{header}'")
    elif harness == "codex":
        print("# add to ~/.codex/config.toml:")
        print(f"[mcp_servers.{label}]")
        print(f'url = "{url}"')
        print(f'http_headers = {{ "Authorization" = "Bearer ${{{key_env}}}" }}')
    elif harness == "opencode":
        print('# merge into opencode.json under "mcp":')
        print(
            json.dumps(
                {
                    label: {
                        "type": "remote",
                        "url": url,
                        "enabled": True,
                        "headers": {"Authorization": f"Bearer {{env:{key_env}}}"},
                    }
                },
                indent=2,
            )
        )
    else:
        print("# streamable-HTTP MCP server; send the bearer on every request:")
        print(json.dumps({"url": url, "headers": {"Authorization": f"Bearer ${{{key_env}}}"}}))


class RoutePoller:
    """ASGI lifespan wrapper: the route poller runs for as long as the keyed daemon serves.

    Started on `lifespan.startup.complete` and cancelled on shutdown, so the ONE process that
    every client reaches is also the one process that asks each routed board what changed
    — a second poller anywhere else would write every remote change into the log twice.
    Without a routes file `run_poller` returns at once and nothing is running.
    """

    def __init__(self, app: Any, principals: PrincipalBackends) -> None:
        self._app = app
        self._principals = principals
        self._task: asyncio.Task[None] | None = None

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "lifespan":
            await self._app(scope, receive, send)
            return

        async def send_wrapped(message: dict[str, Any]) -> None:
            if message["type"] == "lifespan.startup.complete":
                stack = await self._principals.stack()
                self._task = asyncio.create_task(
                    run_poller(stack.routes, stack.changelog, poll_state_path(stack.profile))
                )
            elif message["type"] == "lifespan.shutdown.complete" and self._task is not None:
                self._task.cancel()
            await send(message)

        await self._app(scope, receive, send_wrapped)


def _listen(host: str, port: int) -> socket.socket:
    """A listening socket on one address, for a server that binds several.

    Bound here rather than by uvicorn because uvicorn takes ONE host: a keyed server reached
    from several container bridges has to hold one socket per gateway address.
    """
    try:
        return socket.create_server((host, port), reuse_port=False)
    except OSError as exc:
        raise SystemExit(f"cannot bind {host}:{port} — {exc}") from exc


def main(default_surface: str = "full") -> None:
    """Entry point: parse args, then serve MCP over stdio or streamable-HTTP.

    `default_surface` is the tool surface a caller gets unless `--surface` overrides it; the
    `kanban-pro-mcp-lite` entrypoint calls this with `"worker"`.
    """
    parser = argparse.ArgumentParser(
        prog="kanban-pro-mcp",
        description="kanban-pro MCP server (stdio by default, --http for a caged client)",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help=f"backend profile (default: ${PROFILE_ENV} or 'default' = native SQLite store)",
    )
    parser.add_argument(
        "--surface",
        default=None,
        choices=sorted(SURFACES),
        help=(
            "stdio only: which tools this connection exposes. 'full' (default) is every tool. "
            "'worker' trims it to the read/comment/move + claim/check/report/finish loop a "
            "card worker needs, with a shorter instructions block. 'planner' is the worker set "
            "plus create_card/declare_checks/add_relation, for a role that mints the card it "
            "specifies. --http serves all three at once, each at its own path ("
            + ", ".join(f"{spec.path} = {name}" for name, spec in SURFACES.items())
            + "). A surface narrows what a client is SHOWN; what a key may DO is its grant."
        ),
    )
    parser.add_argument(
        "--actor",
        default=None,
        help=(
            f"identity stamped on every write this connection makes (default: ${ACTOR_ENV}"
            " or 'unknown'); convention kind:name, e.g. agent:hermes-engineer, human:jan"
        ),
    )
    parser.add_argument(
        "--board",
        action="append",
        default=None,
        metavar="BOARD_ID",
        help=(
            "board this connection may READ AND WRITE (repeatable); omit both --board and "
            "--board-ro for every board. Bound "
            "here, host-side, for the same reason --actor is: on the client's side of the "
            "socket it is then a fact about which server it reached, not a claim it makes "
            "about itself. Reads are scoped too, and a call this server cannot resolve to a "
            "board is refused rather than passed through"
        ),
    )
    parser.add_argument(
        "--board-ro",
        action="append",
        default=None,
        metavar="BOARD_ID",
        help=(
            "board this connection may READ but not write (repeatable). Use with --board to "
            "give an agent its own board plus sight of a shared one it must not change"
        ),
    )
    parser.add_argument(
        "--allow",
        action="append",
        default=None,
        metavar="BOARD=OPERATION",
        help=(
            "grant this connection one operation (repeatable) on a board it can otherwise "
            "only READ (--board-ro) — e.g. --allow signals=add_comment. `--board` already "
            "grants every operation on its own boards, so naming one of those here is "
            "refused rather than silently narrowing nothing"
        ),
    )
    parser.add_argument(
        "--print-config",
        choices=["claude", "codex", "opencode", "hermes"],
        default=None,
        help="print the MCP registration snippet for a harness and exit",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="with --print-config: register the harness as an HTTP client of the keyed "
        "daemon at this URL instead of spawning a server over stdio",
    )
    parser.add_argument(
        "--key-env",
        default="KANBAN_PRO_KEY",
        help="with --print-config --url: the environment variable the harness reads its "
        "bearer key from at connect time (default: KANBAN_PRO_KEY)",
    )
    parser.add_argument(
        "--install-skills",
        nargs="?",
        const=_DEFAULT_SKILLS_DIR,
        default=None,
        metavar="DIR",
        help=(
            "copy the example agent skills (orchestrator / worker / work-reporting) into DIR"
            f" (default {_DEFAULT_SKILLS_DIR}) and exit; never overwrites an existing skill"
        ),
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging (stderr)")
    parser.add_argument("--version", action="version", version=f"kanban-pro {__version__}")
    parser.add_argument(
        "--keys",
        nargs="?",
        const="",
        default=None,
        metavar="FILE",
        help=(
            "authenticate every HTTP call against this keyfile, and take the actor and the "
            f"board scope FROM THE KEY (default {default_keys_path()}, or ${KEYS_ENV}). "
            "One server then serves every agent, and neither identity nor scope is something "
            "a client declares about itself. Without it there is no authentication and "
            "--actor/--board apply to the whole process"
        ),
    )
    parser.add_argument(
        "--issue-key",
        default=None,
        metavar="LABEL",
        help=(
            "print a keyfile stanza with a freshly generated token for LABEL, using --actor / "
            "--board / --board-ro as its identity and scope, and exit. Printed, never written: "
            "the keyfile holds secrets and stays the operator's"
        ),
    )
    # HTTP exists for ONE reason: a client that cannot spawn this process. A caged
    # agent in a container has no source tree and no business holding the board's
    # database — over stdio it would need both, and every guard in core/ would
    # become advisory because the writer owns the file. Over HTTP it is a client,
    # and the guards run on this side of the socket where they cannot be bypassed.
    #
    # WHO THE WRITES BELONG TO depends on --keys. With a keyfile, the actor and the
    # board scope are resolved per request from the bearer token, so one process
    # serves every agent and the audit trail keeps its meaning; the state below the
    # identity decorators is still one shared stack (config.BackendStack). WITHOUT
    # one, the actor is bound once at backend construction, so the process is a
    # single identity and needs its own port per agent.
    #
    # BIND LOOPBACK ANYWAY. Unkeyed, whoever reaches the port writes as --actor, so
    # 127.0.0.1 plus a container route to it is the entire access control. Keyed, the
    # keyfile is readable by this uid and so is every process running as it — the key
    # stops accidents and stray clients, not a local attacker. Either way --host is
    # deliberately not a convenience.
    parser.add_argument(
        "--http",
        action="store_true",
        help="serve over streamable-HTTP instead of stdio (one process per actor, or --keys)",
    )
    parser.add_argument(
        "--host",
        action="append",
        default=None,
        help=(
            "bind address for --http (repeatable; default 127.0.0.1; loopback or a private "
            "bridge even with --keys — see notes). One keyed server reached from several "
            "container networks names each bridge gateway here, so no client has to dial an "
            "address outside its own network"
        ),
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        metavar="HOST:PORT",
        help=(
            "Host header the server will accept (repeatable). Default: the bind "
            "address, localhost, and host.docker.internal, each with the port. "
            "DNS-rebinding protection stays on either way."
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8776,
        help="port for --http (default 8776)",
    )
    args = parser.parse_args()
    if args.http and args.surface not in (None, "full"):
        parser.error(
            "--http serves every surface at its own path ("
            + ", ".join(f"{spec.path} = {name}" for name, spec in SURFACES.items())
            + "); --surface applies to stdio"
        )
    surface = args.surface or default_surface

    if args.print_config:
        lite = surface == "worker"
        _print_config(
            args.print_config,
            script="kanban-pro-mcp-lite" if lite else "kanban-pro-mcp",
            label="kanban-pro-lite"
            if lite
            else "kanban-pro-planner"
            if surface == "planner"
            else "kanban-pro",
            surface=None if lite or surface == "full" else surface,
            url=args.url,
            key_env=args.key_env,
        )
        return

    if args.install_skills is not None:
        _install_skills(Path(args.install_skills).expanduser())
        return

    # `--board-ro X` alone is a read-only connection. None means "no scope written", which
    # means every board — so a read-only flag set must not leave it None.
    write_boards = frozenset(args.board) if args.board else (frozenset() if args.board_ro else None)
    read_boards = frozenset(args.board_ro) if args.board_ro else None

    allow_grants: dict[str, list[str]] = {}
    for item in args.allow or []:
        board, sep, op = item.partition("=")
        if not sep or not board or not op:
            parser.error(f"--allow needs BOARD=OPERATION, got {item!r}")
        allow_grants.setdefault(board, []).append(op)
    allow: frozenset[tuple[str, str]] = frozenset()
    try:
        allow = validate_grants(allow_grants, write_boards, read_boards)
    except KeyRingError as exc:
        parser.error(str(exc))

    if args.issue_key:
        actor = args.actor or os.environ.get(ACTOR_ENV)
        if not actor:
            parser.error("--issue-key needs the --actor the key will write as")
        print(issue_key(args.issue_key, actor, args.board, args.board_ro, allow_grants))
        return

    # stderr only — stdout carries JSON-RPC.
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    keyring = None
    if args.keys is not None:
        if not args.http:
            # stdio has one client and no headers to carry a key. A keyfile there would
            # authenticate nothing while looking like it did.
            parser.error("--keys applies to --http; over stdio use --actor/--board")
        try:
            keyring = KeyRing.load_if_configured(
                Path(args.keys).expanduser() if args.keys else default_keys_path()
            )
        except KeyRingError as exc:
            parser.error(str(exc))

    configure(
        None,
        args.profile,
        args.actor,
        write_boards,
        read_boards,
        keyed=keyring is not None,
        allow=allow,
    )
    if args.http:
        # Refuse anonymous writes at STARTUP rather than at the first write. Over
        # stdio an actorless server is merely useless; over HTTP it is a listening
        # socket that turns every client into `unknown`, and the failure would
        # surface as a confusing refusal much later. With --keys the actor comes from
        # each key instead, and the keyfile loader has already rejected an anonymous one.
        if keyring is None and not (args.actor or os.environ.get(ACTOR_ENV)):
            parser.error(
                f"--http requires --actor (or ${ACTOR_ENV}) — one server per actor — or --keys"
            )
        hosts = list(args.host or ["127.0.0.1"])
        # DNS-rebinding protection is ON by default in the MCP SDK and ships with an
        # EMPTY allowlist, which in practice means only `localhost:<port>` is accepted:
        # every other Host header is refused with 421 Misdirected Request. A caged
        # client never sends `localhost` — it dials the bridge, as
        # `host.docker.internal:8776` — so without this the server answers, the port is
        # open, TCP connects, and the MCP handshake fails anyway. That is exactly how it
        # failed: reachability checks passed while the client could not talk to it.
        #
        # Keep the protection ON and name the hosts instead of disabling it. The threat
        # it defends against is real, and a key does not cover it: DNS rebinding turns a
        # BROWSER into the client, and a browser on a page the attacker controls can be
        # made to carry a key it already holds.
        allowed = list(args.allowed_host) or [
            *(f"{host}:{args.port}" for host in hosts),
            f"localhost:{args.port}",
            f"host.docker.internal:{args.port}",
        ]
        security = TransportSecuritySettings(allowed_hosts=allowed, allowed_origins=allowed)
        logger.info(
            "kanban-pro MCP server starting on %s:%d (profile=%s, identity=%s)",
            ",".join(hosts),
            args.port,
            args.profile or "default",
            f"{len(keyring)} key(s): {', '.join(keyring.labels)}" if keyring else args.actor,
        )
        # Not mcp.run(): that serves one surface on one socket, with nothing to wrap in the
        # key guard.
        import uvicorn

        app: Any = http_app(security)
        if keyring is not None:
            app = PrincipalMiddleware(app, keyring)
            assert _principals is not None
            app = RoutePoller(app, _principals)
        sockets = [_listen(host, args.port) for host in hosts]
        uvicorn.Server(uvicorn.Config(app, log_level="info")).run(sockets=sockets)
        return
    logger.info(
        "kanban-pro MCP server starting (profile=%s, actor=%s)",
        args.profile or "default",
        args.actor or "unknown",
    )
    surface_server(surface).run()


def main_lite() -> None:
    """The `kanban-pro-mcp-lite` entrypoint: the worker surface by default over stdio.

    `--surface full` overrides it back to the whole tool set. With `--http` it serves every
    surface like `kanban-pro-mcp --http` does; workers dial `/mcp-lite`.
    """
    main("worker")


__all__ = [
    "configure",
    "current_backend",
    "http_app",
    "main",
    "main_lite",
    "mcp",
    "surface_server",
]
