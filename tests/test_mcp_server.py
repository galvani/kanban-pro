"""MCP interface tests — tools dispatch over the port and enforce core rules.

Adapter behavior is covered by the adapter suites; here we test the MCP layer's own
contract: tool registration, dispatch, the taxonomy-coded error surface, the delete
guard (decision 7), and the capabilities resource.
"""

from __future__ import annotations

import asyncio
import json
import socket

import pytest
from mcp.server.fastmcp.exceptions import ToolError

import kanban_pro.mcp as kmcp
from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.core import AugmentingBackend, ChangeLog, RecordingBackend, Route, RoutingBackend
from kanban_pro.core.protected import internal_write
from kanban_pro.core.work_report import WORK_REPORT_VERSION
from kanban_pro.domain import Board, Card, CardPatch, CheckStatus, Column, Comment, Placement
from kanban_pro.ports import Capability
from tests.asks import ASK, ASK_CONTEXT


@pytest.fixture(autouse=True)
def fresh_backend() -> None:
    """Each test gets its own full core stack (recording > augmenting > memory)."""
    kmcp.configure(
        RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "agent:test"),
        "memory",
    )


async def _make_board_with_card() -> tuple[Board, Card]:
    board = await kmcp.create_board(Board(name="B", columns=[Column(name="todo")]))
    card = await kmcp.create_card(
        Card(
            title="C",
            placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
        )
    )
    return board, card


def test_tools_registered_match_methods_doc() -> None:
    tools = {t.name for t in asyncio.run(kmcp.mcp.list_tools())}
    expected = {
        "list_boards", "get_board", "create_board", "update_board", "delete_board",
        "list_columns", "create_column", "update_column", "delete_column",
        "list_cards", "get_card", "create_card", "update_card", "move_card",
        # Added 2026-08-24 after a reviewer could not read a 52KB card, said so, and approved
        # it anyway. See kanban_pro/core/outline.py.
        "card_outline", "card_part",
        "declare_checks", "record_check_result", "retract_check",
        "record_work_report", "answer_work_report_question", "finish_card",
        "add_placement", "copy_card", "remove_placement",
        "add_attachment", "remove_attachment", "read_attachment",
        # `archive_stale` added 2026-08-27: a board only grows, and one crossed the 1 MiB
        # SSE ceiling and stopped being listable. See kanban_pro/core/retention.py.
        "archive_card", "archive_stale", "unarchive_card", "delete_card",
        "list_comments", "add_comment", "delete_comment",
        "list_relations", "add_relation", "delete_relation",
        "list_changes", "list_transitions", "list_flows",
        "set_flow", "set_transitions", "set_route", "clear_flow", "init_board",
        "set_check_gate", "set_board_instructions", "list_work", "claim_card", "heartbeat_claim", "release_claim",
        "raise_attention", "clear_attention", "wait_changes", "capabilities",
        "add_wait", "cancel_wait", "mark_wait_met", "resolve_wait", "list_open_waits",
    }  # fmt: skip
    assert tools == expected


def test_surfaces_trim_and_restore() -> None:
    """`--surface worker` trims the live instance to the worker tool set + worker instructions;
    `full` restores the exact original Tool objects (identity preserved at the manager level, so
    a re-listed tool keeps its imported schema — nothing re-derived). Self-restoring."""
    original = dict(kmcp.mcp._tool_manager._tools)  # name -> underlying Tool, import-time
    try:
        kmcp._apply_surface("worker")
        assert set(kmcp.mcp._tool_manager._tools) == kmcp.WORKER_TOOLS
        assert kmcp.WORKER_TOOLS < set(original)  # a real trim, not a re-label
        assert {t.name for t in asyncio.run(kmcp.mcp.list_tools())} == kmcp.WORKER_TOOLS
        assert kmcp.mcp.instructions == kmcp.WORKER_INSTRUCTIONS

        kmcp._apply_surface("full")
        restored = dict(kmcp.mcp._tool_manager._tools)
        assert set(restored) == set(original)
        assert all(restored[n] is original[n] for n in original)  # same objects, not re-derived
        assert {t.name for t in asyncio.run(kmcp.mcp.list_tools())} == set(original)
        assert kmcp.mcp.instructions == kmcp.INSTRUCTIONS
    finally:
        kmcp._apply_surface("full")


def test_planner_surface_is_worker_plus_minting() -> None:
    """`--surface planner` is the worker loop plus exactly what a spec-writer needs to mint a
    child card and write its verification contract — nothing that edits boards, columns or
    flows, and no check RESULTS beyond what a worker already records."""
    original = dict(kmcp.mcp._tool_manager._tools)
    assert kmcp.PLANNER_TOOLS == kmcp.WORKER_TOOLS | {
        "create_card",
        "declare_checks",
        "add_relation",
    }
    assert kmcp.PLANNER_TOOLS < set(original)
    assert not kmcp.PLANNER_TOOLS & {
        "create_board", "update_board", "delete_board", "create_column", "update_column",
        "delete_column", "set_flow", "set_transitions", "set_route", "clear_flow",
        "init_board", "set_check_gate", "delete_card", "retract_check",
    }  # fmt: skip
    try:
        kmcp._apply_surface("planner")
        assert set(kmcp.mcp._tool_manager._tools) == kmcp.PLANNER_TOOLS
        assert {t.name for t in asyncio.run(kmcp.mcp.list_tools())} == kmcp.PLANNER_TOOLS
        assert kmcp.mcp.instructions == kmcp.PLANNER_INSTRUCTIONS
        assert "declare_checks" in kmcp.PLANNER_INSTRUCTIONS
    finally:
        kmcp._apply_surface("full")


def test_surface_switching_is_idempotent_across_all_three() -> None:
    """full -> planner -> worker -> full ends with the exact import-time objects: each surface is
    rebuilt from the snapshot, never from the previous surface, so order cannot leak tools."""
    original = dict(kmcp.mcp._tool_manager._tools)
    try:
        for name in ("planner", "worker", "planner", "full"):
            kmcp._apply_surface(name)
            expected = kmcp.SURFACES[name].tools or set(original)
            assert set(kmcp.mcp._tool_manager._tools) == set(expected)
            assert kmcp.mcp.instructions == kmcp.SURFACES[name].instructions
        assert all(kmcp.mcp._tool_manager._tools[n] is original[n] for n in original)
    finally:
        kmcp._apply_surface("full")


def test_print_config_carries_the_planner_surface(capsys: pytest.CaptureFixture[str]) -> None:
    """A planner has no console-script alias, so the printed spawn command must say
    `--surface planner` itself — otherwise the registration silently starts a full server."""
    kmcp._print_config("hermes", label="kanban-pro-planner", surface="planner")
    cmd = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert cmd[-3:] == ["kanban-pro-mcp", "--surface", "planner"]
    kmcp._print_config("hermes", script="kanban-pro-mcp-lite")
    cmd = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert cmd[-1] == "kanban-pro-mcp-lite"  # the lite alias carries no flag


def test_print_config_with_a_url_registers_an_http_client_of_the_keyed_daemon(
    capsys: pytest.CaptureFixture[str],
) -> None:
    kmcp._print_config("claude", url="http://127.0.0.1:8775/mcp", key_env="CLAUDE_KANBAN_TOKEN")
    out = capsys.readouterr().out
    assert "claude mcp add --transport http -s user kanban-pro http://127.0.0.1:8775/mcp" in out
    assert "Authorization: Bearer ${CLAUDE_KANBAN_TOKEN}" in out
    assert "uv run" not in out
    kmcp._print_config("opencode", url="http://127.0.0.1:8775/mcp", key_env="K")
    cfg = json.loads("\n".join(capsys.readouterr().out.splitlines()[1:]))
    assert cfg["kanban-pro"]["type"] == "remote"
    assert cfg["kanban-pro"]["headers"]["Authorization"] == "Bearer {env:K}"


def test_the_route_poller_lives_and_dies_with_the_daemons_lifespan() -> None:
    asyncio.run(_poller_lifespan())


async def _poller_lifespan() -> None:
    from kanban_pro.config import BackendStack, PrincipalBackends
    from kanban_pro.core.dedupe import DedupeStore
    from kanban_pro.core.work import ClaimStore
    from kanban_pro.ports import PollsChanges

    class Remote:
        calls: list[int] = []

        async def changed_since(self, board_id: str, minutes: int) -> list[Card]:
            self.calls.append(minutes)
            return []

    PollsChanges.register(Remote)
    route = Route(backend=Remote(), boards=frozenset({"REM"}), owns_card_id=lambda c: False,
                  poll_minutes=1)
    stack = BackendStack(profile="memory", adapter=MemoryBackend(), inner=MemoryBackend(),
                         changelog=ChangeLog(None), claims=ClaimStore(None),
                         dedupe=DedupeStore(None), routes=[route])
    seen: list[str] = []

    async def inner_app(scope, receive, send):
        while True:
            message = await receive()
            seen.append(message["type"])
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return

    wrapper = kmcp.RoutePoller(inner_app, PrincipalBackends("memory", stack))
    queue: asyncio.Queue[dict] = asyncio.Queue()
    sent: list[str] = []

    async def send(message):
        sent.append(message["type"])

    await queue.put({"type": "lifespan.startup"})
    lifespan = asyncio.create_task(wrapper({"type": "lifespan"}, queue.get, send))
    for _ in range(50):
        await asyncio.sleep(0.01)
        if Remote.calls:
            break
    assert Remote.calls == [1], "the poller ran its first pass once the app was up"
    assert wrapper._task is not None and not wrapper._task.done()
    await queue.put({"type": "lifespan.shutdown"})
    await lifespan
    await asyncio.sleep(0.01)
    assert wrapper._task.cancelled()
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]


async def _create_and_list_roundtrip() -> None:
    board, card = await _make_board_with_card()
    assert [b.id for b in await kmcp.list_boards()] == [board.id]
    assert [c.id for c in await kmcp.list_cards(board.id)] == [card.id]


def test_create_and_list_roundtrip() -> None:
    asyncio.run(_create_and_list_roundtrip())


async def _canonical_error_is_taxonomy_coded() -> None:
    with pytest.raises(ToolError, match=r"^not_found: "):
        await kmcp.get_card("nope")


def test_canonical_error_is_taxonomy_coded() -> None:
    asyncio.run(_canonical_error_is_taxonomy_coded())


async def _delete_card_guarded_archive_first() -> None:
    _, card = await _make_board_with_card()
    with pytest.raises(ToolError, match=r"^conflict: "):
        await kmcp.delete_card(card.id)  # live card -> refused
    await kmcp.archive_card(card.id)
    assert "deleted" in await kmcp.delete_card(card.id)
    with pytest.raises(ToolError, match=r"^not_found: "):
        await kmcp.get_card(card.id)


def test_delete_card_guarded_archive_first() -> None:
    asyncio.run(_delete_card_guarded_archive_first())


async def _delete_board_guarded_empty_only() -> None:
    board, card = await _make_board_with_card()
    with pytest.raises(ToolError, match=r"^conflict: "):
        await kmcp.delete_board(board.id)  # live card -> refused (Q14)
    await kmcp.archive_card(card.id)
    assert "deleted" in await kmcp.delete_board(board.id)


def test_delete_board_guarded_empty_only() -> None:
    asyncio.run(_delete_board_guarded_empty_only())


async def _change_feed_records_actor() -> None:
    board, card = await _make_board_with_card()
    await kmcp.move_card(card.id, board.id, board.columns[0].id, 3)
    events = await kmcp.list_changes(since=0)
    assert [e.kind for e in events] == ["board.created", "card.created", "card.moved"]
    assert all(e.actor == "agent:test" for e in events)
    # cursoring: resume from the last seen seq
    assert await kmcp.list_changes(since=events[-1].seq) == []


def test_change_feed_records_actor() -> None:
    asyncio.run(_change_feed_records_actor())


async def _record_work_report_updates_current_state_and_changelog() -> None:
    _, card = await _make_board_with_card()
    await kmcp.record_work_report(
        card.id,
        "questions",
        {"id": "q1", "text": "Which database?", "status": "open", **ASK},
        idempotency_key="prep:q1",
    )
    await kmcp.record_work_report(
        card.id,
        "questions",
        {"id": "q1", "status": "answered", "answer": "Postgres"},
    )
    updated = await kmcp.get_card(card.id)
    assert updated.ext["work_report"]["questions"] == [
        {
            "id": "q1",
            "text": "Which database?",
            **ASK,
            "status": "answered",
            "answer": "Postgres",
        }
    ]
    events = await kmcp.list_changes(since=0)
    assert [e.kind for e in events][-4:] == [
        "card.updated",
        "work_report.updated",
        "card.updated",
        "work_report.updated",
    ]
    assert events[-1].data == {
        "card_id": card.id,
        "section": "questions",
        "op": "upsert",
        "item_id": "q1",
    }


async def _writes_return_a_receipt_and_reads_project() -> None:
    """One orchestrator's day: 14 writes returned the whole card, 72-75KB each, and 15
    unprojected get_card calls another 866KB — half the context of every wake session."""
    board, card = await _make_board_with_card()
    big = "x" * 20_000
    await kmcp.record_work_report(card.id, "findings", {"id": "f1", "text": big})
    written = await kmcp.record_work_report(card.id, "handoff", {"id": "h", "text": "take it"})
    assert written["section"] == "handoff" and written["value"]["text"] == "take it"
    assert written["sections"]["findings"] > 20_000
    assert big not in json.dumps(written["value"])
    moved = await kmcp.move_card(card.id, board.id, board.columns[0].id, 3)
    assert moved["id"] == card.id and moved["placements"][0]["position"] == 3
    assert big not in json.dumps(moved) and len(json.dumps(moved)) < 2_000
    assert moved["_receipt"].startswith("state only")
    flagged = await kmcp.raise_attention(card.id, "look", "human:jan", "block")
    assert flagged["ext"]["kanban_pro.attention"]["reason"] == "look"
    assert len(json.dumps(flagged)) < 2_000
    slim = await kmcp.get_card(card.id, fields=["title", "ext.work_report.handoff"])
    assert slim == {"id": card.id, "title": card.title,
                    "ext": {"work_report": {"handoff": written["value"]}}}
    assert isinstance(await kmcp.get_card(card.id), Card)
    with pytest.raises(ToolError, match=r"^invalid: "):
        await kmcp.get_card(card.id, fields=["titel"])
    for i in range(4):
        await kmcp.add_comment(card.id, f"round {i}", "verde:reviewer")
    last = await kmcp.list_comments(card.id, limit=2)
    assert [c.body for c in last] == ["round 2", "round 3"]
    assert len(await kmcp.list_comments(card.id)) == 4


def test_writes_return_a_receipt_and_reads_project() -> None:
    asyncio.run(_writes_return_a_receipt_and_reads_project())


def test_record_work_report_updates_current_state_and_changelog() -> None:
    asyncio.run(_record_work_report_updates_current_state_and_changelog())


async def _update_card_may_not_replace_the_checks_contract() -> None:
    """The escape hatch that would undo the whole design: a worker patching its gate away."""
    _, card = await _make_board_with_card()
    await kmcp.declare_checks(card.id, [{"key": "browser-verify", "text": "render the page"}])

    with pytest.raises(ToolError, match="declare_checks"):
        await kmcp.update_card(card.id, CardPatch(checks=[]))

    still_there = await kmcp.get_card(card.id)
    assert [c.key for c in still_there.checks] == ["browser-verify"]


def test_update_card_may_not_replace_the_checks_contract() -> None:
    asyncio.run(_update_card_may_not_replace_the_checks_contract())


async def _checks_gate_survives_the_mcp_surface() -> None:
    _, card = await _make_board_with_card()
    await kmcp.declare_checks(card.id, [{"key": "browser-verify", "text": "render the page"}])

    # the AIR-2915 move: record a cheaper, greener check instead of the one that was asked for
    with pytest.raises(ToolError, match="ssr-render"):
        await kmcp.record_check_result(card.id, "ssr-render", "passed", "curl -> HTTP 200")

    # a shrug about the world is refused at the MCP edge too — `blocked` must show the attempt
    with pytest.raises(ToolError, match="ATTEMPT"):
        await kmcp.record_check_result(card.id, "browser-verify", "blocked", "no dev server in CI")

    await kmcp.record_check_result(
        card.id, "browser-verify", "blocked", "$ npm run dev\nECONNREFUSED 127.0.0.1:3000"
    )
    (check,) = (await kmcp.get_card(card.id)).checks
    assert check.status is CheckStatus.BLOCKED  # honest, and still gated — not a pass

    await kmcp.record_check_result(card.id, "browser-verify", "passed", "no hydration warning")
    assert [c.status for c in (await kmcp.get_card(card.id)).checks] == [CheckStatus.PASSED]


def test_checks_gate_survives_the_mcp_surface() -> None:
    asyncio.run(_checks_gate_survives_the_mcp_surface())


async def _answer_work_report_question_mirrors_comment() -> None:
    _, card = await _make_board_with_card()
    await kmcp.record_work_report(
        card.id,
        "questions",
        {"id": "q2", "text": "Which slug?", "status": "open", **ASK},
    )
    await kmcp.answer_work_report_question(card.id, "q2", "Use the existing estimate slug.")
    updated = await kmcp.get_card(card.id)
    (question,) = updated.ext["work_report"]["questions"]
    assert question["status"] == "answered"
    assert question["answer"] == "Use the existing estimate slug."
    comments = await kmcp.list_comments(card.id)
    assert comments[-1].body == "Answer to q2: Use the existing estimate slug."


def test_answer_work_report_question_mirrors_comment() -> None:
    asyncio.run(_answer_work_report_question_mirrors_comment())


async def _record_work_report_question_options_accept_both_shapes() -> None:
    """`questions[].options` may be a bare str label (unchanged) or an object
    {label, then} carrying one plain-words line of consequence (2026-08-23 decision: bare
    labels hid what picking one actually set in motion). Nothing in `record_work_report`
    normalises one shape into the other — the merge is a dict upsert by item id, so the
    options list travels through byte-for-byte."""
    _, card = await _make_board_with_card()
    options = [
        "Roll forward",
        {"label": "Roll back", "then": "reverts the migration; the DB stays on v12"},
        {"label": "Wait"},  # object form with no `then` — optional, must not be invented
    ]
    await kmcp.record_work_report(
        card.id,
        "questions",
        {"id": "q1", "text": "Which way?", "status": "open", **ASK_CONTEXT, "options": options},
    )
    (question,) = (await kmcp.get_card(card.id)).ext["work_report"]["questions"]
    assert question["options"] == options  # exact round trip — no coercion either direction

    # a second write to a DIFFERENT field on the same item must not disturb the options list
    await kmcp.record_work_report(
        card.id, "questions", {"id": "q1", "status": "answered", "answer": "Roll back"}
    )
    (question,) = (await kmcp.get_card(card.id)).ext["work_report"]["questions"]
    assert question["options"] == options


def test_record_work_report_question_options_accept_both_shapes() -> None:
    asyncio.run(_record_work_report_question_options_accept_both_shapes())


async def _work_report_is_stamped_with_format_version() -> None:
    _, card = await _make_board_with_card()
    await kmcp.record_work_report(card.id, "plan", {"id": "p1", "text": "ship", "status": "todo"})
    report = (await kmcp.get_card(card.id)).ext["work_report"]
    assert report["_v"] == WORK_REPORT_VERSION


def test_work_report_is_stamped_with_format_version() -> None:
    asyncio.run(_work_report_is_stamped_with_format_version())


async def _legacy_unversioned_report_migrates_on_write() -> None:
    """A report written before versioning has no `_v`; it means v1 and is stamped."""
    _, card = await _make_board_with_card()
    # seed a legacy report: update_card refuses ext.work_report at the CORE layer (it would clobber
    # the whole report), so even a store-level fixture opens core's own door to plant one
    backend = await kmcp._get_backend()
    with internal_write():
        await backend.update_card(card.id, CardPatch(ext={"work_report": {"about": "legacy"}}))
    await kmcp.record_work_report(card.id, "plan", {"id": "p1", "text": "x", "status": "todo"})
    report = (await kmcp.get_card(card.id)).ext["work_report"]
    assert report["_v"] == WORK_REPORT_VERSION
    assert report["about"] == "legacy"  # pre-existing content survives the migration


def test_legacy_unversioned_report_migrates_on_write() -> None:
    asyncio.run(_legacy_unversioned_report_migrates_on_write())


async def _newer_report_version_refuses_overwrite() -> None:
    """Old code must never silently clobber a format it cannot represent."""
    _, card = await _make_board_with_card()
    backend = await kmcp._get_backend()  # store-level seed; see the migration test above
    with internal_write():
        await backend.update_card(
            card.id,
            CardPatch(ext={"work_report": {"_v": WORK_REPORT_VERSION + 1, "about": "future"}}),
        )
    with pytest.raises(ToolError, match="refusing to overwrite"):
        await kmcp.record_work_report(card.id, "plan", {"id": "p1", "text": "x"})
    # the future report is untouched
    assert (await kmcp.get_card(card.id)).ext["work_report"]["about"] == "future"


def test_newer_report_version_refuses_overwrite() -> None:
    asyncio.run(_newer_report_version_refuses_overwrite())


async def _underscore_section_is_reserved() -> None:
    _, card = await _make_board_with_card()
    with pytest.raises(ToolError, match="reserved"):
        await kmcp.record_work_report(card.id, "_v", {"id": "x"})


def test_underscore_section_is_reserved() -> None:
    asyncio.run(_underscore_section_is_reserved())


async def _capabilities_resource_reports_fulfilment() -> None:
    payload = json.loads(await kmcp.capabilities_resource())
    assert payload["profile"] == "memory"
    caps = payload["capabilities"]
    assert caps["comments"] == "native"
    assert caps["wip_limits"] == "polyfilled"  # Tier-1 core enforcement
    assert caps["workflow"] == "polyfilled"  # Tier-1: per-board flow engine


def test_capabilities_resource_reports_fulfilment() -> None:
    asyncio.run(_capabilities_resource_reports_fulfilment())


async def _capabilities_tool_matches_resource_process_wide() -> None:
    resource = json.loads(await kmcp.capabilities_resource())
    assert await kmcp.capabilities() == resource["capabilities"]


def test_capabilities_tool_matches_resource_process_wide() -> None:
    asyncio.run(_capabilities_tool_matches_resource_process_wide())


async def _capabilities_tool_without_routing_falls_back_to_process_wide() -> None:
    """No `routes.toml` means no `RoutingBackend` layer at all (see `config.routes_path`), so
    `capabilities_for` does not exist anywhere in the stack. board_id must still get an
    honest answer — the process-wide one, since there is only one backend to ask."""
    board = await kmcp.create_board(Board(name="B", columns=[Column(name="todo")]))
    assert await kmcp.capabilities(board.id) == await kmcp.capabilities()


def test_capabilities_tool_without_routing_falls_back_to_process_wide() -> None:
    asyncio.run(_capabilities_tool_without_routing_falls_back_to_process_wide())


async def _capabilities_tool_without_routing_still_checks_the_board_exists() -> None:
    with pytest.raises(ToolError):
        await kmcp.capabilities("no-such-board")


def test_capabilities_tool_without_routing_still_checks_the_board_exists() -> None:
    asyncio.run(_capabilities_tool_without_routing_still_checks_the_board_exists())


class _FakeRoutedAdapter:
    """Just enough of a backend for `RoutingBackend.capabilities_for`: it never calls
    anything but `.capabilities` when resolving by board id."""

    capabilities = frozenset({Capability.LABELS})


async def _capabilities_tool_answers_per_routed_board() -> None:
    default = MemoryBackend()
    await default.create_board(Board(id="default", name="default", columns=[Column(name="todo")]))
    route = Route(
        backend=_FakeRoutedAdapter(), boards=frozenset({"REM"}), owns_card_id=lambda cid: False
    )
    router = RoutingBackend(default, [route])
    kmcp.configure(RecordingBackend(router, ChangeLog(), "agent:test"), "memory")

    default_caps = await kmcp.capabilities("default")
    routed_caps = await kmcp.capabilities("REM")
    assert default_caps != routed_caps
    assert routed_caps["labels"] == "native"
    assert routed_caps["comments"] == "unavailable"  # the fake route never declares it


def test_capabilities_tool_answers_per_routed_board() -> None:
    asyncio.run(_capabilities_tool_answers_per_routed_board())


def test_server_ships_orientation_instructions() -> None:
    """The `initialize` result must carry the agent's operating rules — a connecting
    harness reads these before its first call. Guards against the instructions being
    dropped when FastMCP is reconfigured."""
    assert kmcp.mcp.instructions == kmcp.INSTRUCTIONS
    for rule in ("claim_card", "archive", "force=true", "raise_attention", "wait_changes"):
        assert rule in kmcp.INSTRUCTIONS


def test_init_board_seeds_preset_and_refuses_existing() -> None:
    asyncio.run(_init_board_guard())


async def _init_board_guard() -> None:
    board = await kmcp.init_board("b-flow", preset="simple-kanban")
    assert {c.name for c in board.columns} == {"todo", "doing", "done"}
    assert board.flow is not None and board.flow.transitions  # preset wired a flow
    # a second init on the same id must REFUSE — create_board upserts, so without the
    # guard this would silently overwrite the board's columns/flow and orphan its cards.
    with pytest.raises(ToolError, match="already exists"):
        await kmcp.init_board("b-flow", preset="blank")


async def _update_card_refuses_to_clobber_the_report() -> None:
    """`ext` merges at the TOP LEVEL, so an update_card carrying `work_report` REPLACES the whole
    report. A builder did exactly that on 2026-07-13 — stamped its session log with an update_card
    that still held a stale `work_report` key, wiped its own plan/analysis_log/findings, and then
    looked to every gate downstream as if it had never reported at all. The instructions always said
    "don't"; a request is something a model can talk itself out of. This is the rule."""
    _, card = await _make_board_with_card()
    await kmcp.record_work_report(card.id, "plan", {"id": "p1", "text": "built it"})

    with pytest.raises(ToolError, match="may not write ext.work_report"):
        await kmcp.update_card(
            card.id, CardPatch(ext={"work_report": {"verdict": {"status": "pass"}}})
        )

    # the refused write never reached the card: the plan is still there
    report = (await kmcp.get_card(card.id)).ext["work_report"]
    assert report["plan"][0]["text"] == "built it"

    # ...and the other ext namespaces still work — this guards ONE key, not update_card itself
    await kmcp.update_card(card.id, CardPatch(ext={"session": {"log": "/tmp/x.log"}}))
    assert (await kmcp.get_card(card.id)).ext["session"]["log"] == "/tmp/x.log"


def test_update_card_refuses_to_clobber_the_report() -> None:
    asyncio.run(_update_card_refuses_to_clobber_the_report())


def test_http_refuses_an_anonymous_actor(monkeypatch: pytest.MonkeyPatch) -> None:
    """--http without an actor must die at STARTUP, not at the first write.

    The actor is bound once, when the backend is built, so an HTTP server started
    without one is a listening socket that stamps every client as `unknown` — and
    over a shared transport that silently destroys what the change-log is for.
    Over stdio the same mistake is merely useless; over HTTP it is a wrong audit
    trail, so this is the one place the two transports must behave differently.
    """
    monkeypatch.delenv("KANBAN_PRO_ACTOR", raising=False)
    monkeypatch.setattr("sys.argv", ["kanban-pro-mcp", "--http"])

    with pytest.raises(SystemExit) as exc:
        kmcp.main()
    assert exc.value.code == 2  # argparse usage error, not a crash


def test_http_accepts_the_actor_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """$KANBAN_PRO_ACTOR is the documented fallback (config.py), so the guard must
    honour it — checking only the flag would reject a correctly-configured server."""
    monkeypatch.setenv("KANBAN_PRO_ACTOR", "agent:verde")
    monkeypatch.setattr("sys.argv", ["kanban-pro-mcp", "--http", "--port", "0"])
    # Stop before actually binding: we are testing the guard, not uvicorn.
    ran: dict[str, str] = {}
    monkeypatch.setattr(kmcp.mcp, "run", lambda transport="stdio": ran.update(t=transport))

    kmcp.main()
    assert ran == {"t": "streamable-http"}


async def _add_comment_accepts_flat_fields_and_the_wrapped_form() -> None:
    """The signature was wrapped-object-only while its own docstring named card_id/author/
    body, so callers sent them flat and were refused — 123 times across verde's logs, 100
    of those degraded to `comment="<the text>"`. Every shape below must land a comment."""
    _, card = await _make_board_with_card()

    flat = await kmcp.add_comment(card_id=card.id, body="flat")
    assert (flat.body, flat.author) == ("flat", "agent:test")  # author = connection actor

    named = await kmcp.add_comment(card_id=card.id, body="named", author="human:jan")
    assert named.author == "human:jan"

    # The wrapped form is what verde's watchers send from ten call sites — it keeps working.
    wrapped = await kmcp.add_comment(
        comment=Comment(card_id=card.id, author="agent:verde", body="wrapped")
    )
    assert wrapped.body == "wrapped"

    # The bare string never reached this function before: FastMCP's validator refused it
    # with "Input should be a valid dictionary" and the text died in a run log.
    loose = await kmcp.add_comment(card_id=card.id, comment="loose")
    assert (loose.body, loose.author) == ("loose", "agent:test")

    bodies = {c.body for c in await kmcp.list_comments(card.id)}
    assert bodies == {"flat", "named", "wrapped", "loose"}


def test_add_comment_accepts_flat_fields_and_the_wrapped_form() -> None:
    asyncio.run(_add_comment_accepts_flat_fields_and_the_wrapped_form())


async def _add_comment_refuses_an_ambiguous_or_cardless_call() -> None:
    _, card = await _make_board_with_card()

    # No card named — the exact shape the signals worker retried 13 times.
    with pytest.raises(ToolError, match="needs `card_id` and `body`"):
        await kmcp.add_comment(body="text with no card")

    with pytest.raises(ToolError, match="needs `card_id` and `body`"):
        await kmcp.add_comment(card_id=card.id)

    # Two shapes at once: refuse rather than silently pick one.
    with pytest.raises(ToolError, match="not both"):
        await kmcp.add_comment(
            card_id=card.id,
            body="flat",
            comment=Comment(card_id=card.id, author="a", body="wrapped"),
        )

    with pytest.raises(ToolError, match="send it once"):
        await kmcp.add_comment(card_id=card.id, body="flat", comment="loose")

    assert await kmcp.list_comments(card.id) == []


def test_add_comment_refuses_an_ambiguous_or_cardless_call() -> None:
    asyncio.run(_add_comment_refuses_an_ambiguous_or_cardless_call())


def test_board_ro_alone_is_read_only_not_unconfined(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--board-ro X` reads as "may only read X". An unwritten write scope means EVERY
    board, so leaving it unset here granted the opposite of what the flag says."""
    seen: dict[str, object] = {}
    monkeypatch.setattr(
        kmcp,
        "configure",
        lambda *a, **k: seen.update(write=a[3], read=a[4], allow=k.get("allow")),
    )
    monkeypatch.setattr(kmcp.mcp, "run", lambda transport="stdio": None)
    monkeypatch.setattr(
        "sys.argv",
        [
            "kanban-pro-mcp",
            "--http",
            "--port",
            "0",
            "--actor",
            "agent:jay",
            "--board-ro",
            "signals",
            "--allow",
            "signals=add_comment",
        ],
    )

    kmcp.main()

    assert seen["write"] == frozenset()
    assert seen["read"] == frozenset({"signals"})
    assert seen["allow"] == frozenset({("signals", "add_comment")})


def test_several_bind_addresses_become_several_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """One keyed server is reached from several container bridges, and uvicorn takes one
    host — so each address needs its own listening socket, and each its own allowed Host
    header or the handshake fails after the port answers."""
    bound: list[tuple[str, int]] = []
    monkeypatch.setattr(kmcp, "_listen", lambda host, port: bound.append((host, port)))
    served: dict[str, object] = {}

    class _Server:
        def __init__(self, config: object) -> None:
            served["config"] = config

        def run(self, sockets: object = None) -> None:
            served["sockets"] = sockets

    monkeypatch.setattr("uvicorn.Server", _Server)
    monkeypatch.setattr(
        "sys.argv",
        [
            "kanban-pro-mcp",
            "--http",
            "--port",
            "8775",
            "--actor",
            "agent:verde",
            "--host",
            "127.0.0.1",
            "--host",
            "172.28.12.1",
        ],
    )

    kmcp.main()

    assert bound == [("127.0.0.1", 8775), ("172.28.12.1", 8775)]
    assert "sockets" in served
    allowed = kmcp.mcp.settings.transport_security.allowed_hosts
    assert "127.0.0.1:8775" in allowed
    assert "172.28.12.1:8775" in allowed
    assert "host.docker.internal:8775" in allowed


def test_a_bind_address_that_is_taken_says_so_and_stops() -> None:
    """Two servers on one address is a silent half-migration: the old one keeps serving and
    the new one dies. Name the address that could not be bound."""
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        with pytest.raises(SystemExit, match=f"127.0.0.1:{port}"):
            kmcp._listen("127.0.0.1", port)


async def _last_comment_rides_the_listing() -> None:
    """One `list_cards` answers "has anyone spoken since I last did?" for every card — the
    question jay's board review used to ask with one `list_comments` round trip per card."""
    board, judged = await _make_board_with_card()
    fresh = await kmcp.create_card(Card(
        title="fresh", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)]))
    silent = await kmcp.create_card(Card(
        title="silent", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)]))
    await kmcp.add_comment(judged.id, "arrival\nbody", "estes")
    await kmcp.add_comment(judged.id, "reaction: none\nnothing to send", "agent:jay")
    await kmcp.add_comment(fresh.id, "reaction: reply\n---\ndraft", "agent:jay")
    await kmcp.add_comment(fresh.id, "another mail folded on", "estes")

    rows = {r["id"]: r for r in await kmcp.list_cards(board.id, fields=["title", "last_comment"])}
    assert set(rows[judged.id]) == {"id", "title", "last_comment"}
    assert rows[judged.id]["last_comment"]["author"] == "agent:jay"
    assert rows[judged.id]["last_comment"]["head"] == "reaction: none"
    assert rows[judged.id]["last_comment"]["created_at"]
    assert rows[fresh.id]["last_comment"]["author"] == "estes"
    assert rows[fresh.id]["last_comment"]["head"] == "another mail folded on"
    assert rows[silent.id]["last_comment"] is None

    plain = await kmcp.list_cards(board.id, fields=["title"])
    assert all("last_comment" not in r for r in plain)
    with pytest.raises(ToolError, match="invalid"):
        await kmcp.list_cards(board.id, fields=["last_comments"])


def test_last_comment_rides_the_listing() -> None:
    asyncio.run(_last_comment_rides_the_listing())


async def _list_changes_card_filter() -> None:
    board, card = await _make_board_with_card()
    other = await kmcp.create_card(
        Card(
            title="Other",
            placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
        )
    )
    await kmcp.add_comment(card.id, "mine", author="agent:test")
    await kmcp.add_comment(other.id, "theirs", author="agent:test")
    await kmcp.move_card(card.id, board.id, board.columns[0].id, 3)
    events = await kmcp.list_changes(since=0, card_id=card.id)
    assert [e.kind for e in events] == ["card.created", "comment.added", "card.moved"]
    assert all(card.id in (e.entity_id, e.data.get("card_id")) for e in events)
    assert await kmcp.list_changes(since=events[-1].seq, card_id=card.id) == []


def test_list_changes_card_filter() -> None:
    asyncio.run(_list_changes_card_filter())
