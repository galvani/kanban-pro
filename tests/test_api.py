"""HTTP API tests — snapshot, move, comments, change feed, SSE push, error mapping."""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime

import httpx
import pytest

from kanban_pro import __version__
from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.api import create_app
from kanban_pro.core import AugmentingBackend, ChangeLog, RecordingBackend
from kanban_pro.core.work_report import record_work_report
from kanban_pro.domain import Board, BoardFlow, Card, CardPatch, Column, Comment, Placement
from kanban_pro.ports import KanbanBackend
from tests.asks import ASK, ASK_CONTEXT


def _client(backend: KanbanBackend) -> httpx.AsyncClient:
    app = create_app(backend=backend, profile="memory", actor="human:test")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def _stack() -> RecordingBackend:
    return RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "human:test")


async def _seed(backend: KanbanBackend) -> tuple[Board, Card]:
    board = await backend.create_board(
        Board(name="B", columns=[Column(name="todo"), Column(name="doing")])
    )
    card = await backend.create_card(
        Card(title="T", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )
    return board, card


def test_snapshot_move_comment_feed() -> None:
    asyncio.run(_snapshot_move_comment_feed())


async def _snapshot_move_comment_feed() -> None:
    backend = _stack()
    board, card = await _seed(backend)
    async with _client(backend) as client:
        meta = (await client.get("/api/meta")).json()
        assert meta["actor"] == "human:test"
        # A running server holds the classes it imported at startup, so a client needs to be
        # able to ask which build it is actually talking to.
        assert meta["version"] == __version__
        assert meta["capabilities"]["wip_limits"] == "polyfilled"
        assert "report_required_by_assignee" in meta

        snap = (await client.get(f"/api/boards/{board.id}")).json()
        assert [c["title"] for c in snap["cards"]] == ["T"]
        assert snap["cursor"] == 2  # board.created + card.created already logged

        moved = await client.post(
            f"/api/cards/{card.id}/move",
            json={"to_board_id": board.id, "to_column_id": board.columns[1].id},
        )
        assert moved.status_code == 200

        posted = await client.post(f"/api/cards/{card.id}/comments", json={"body": "hi"})
        assert posted.json()["author"] == "human:test"  # defaults to the server actor

        changes = (await client.get(f"/api/changes?since={snap['cursor']}")).json()
        assert [c["op"] for c in changes] == ["moved", "added"]
        assert all(c["actor"] == "human:test" for c in changes)

        detail = (await client.get(f"/api/cards/{card.id}")).json()
        assert [c["body"] for c in detail["comments"]] == ["hi"]


def test_error_mapping() -> None:
    asyncio.run(_error_mapping())


async def _error_mapping() -> None:
    async with _client(_stack()) as client:
        missing = await client.get("/api/cards/nope")
        assert missing.status_code == 404
        assert missing.json()["error"] == "not_found"


def test_sse_pushes_events() -> None:
    # httpx.ASGITransport buffers whole responses, so an endless SSE stream needs a
    # REAL server: run uvicorn in-process on an ephemeral port and stream over TCP.
    asyncio.run(_sse_pushes_events())


async def _sse_pushes_events() -> None:
    import uvicorn

    backend = _stack()
    board, card = await _seed(backend)
    app = create_app(backend=backend, profile="memory", actor="human:test")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    serve_task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.01)
            port = server.servers[0].sockets[0].getsockname()[1]

            async with (
                httpx.AsyncClient() as client,
                client.stream("GET", f"http://127.0.0.1:{port}/api/events?since=0") as stream,
            ):
                lines = stream.aiter_lines()

                async def next_event() -> tuple[int, dict[str, object]]:
                    event_id = 0
                    async for line in lines:
                        if line.startswith("id: "):
                            event_id = int(line[4:])
                        elif line.startswith("data: "):
                            return event_id, json.loads(line[6:])
                    raise AssertionError("stream ended")

                seq1, first = await next_event()  # backlog replays from cursor 0
                assert (seq1, first["entity"], first["op"]) == (1, "board", "created")
                await next_event()  # card.created
                # a NEW write while connected must be pushed with no client action
                await backend.archive_card(card.id)
                seq3, pushed = await next_event()
                assert (seq3, pushed["op"]) == (3, "archived")
    finally:
        server.should_exit = True
        await serve_task


def test_card_detail_endpoints() -> None:
    asyncio.run(_card_detail_endpoints())


async def _card_detail_endpoints() -> None:
    backend = _stack()
    board, card = await _seed(backend)
    # a subcard + attention + a move give the detail endpoints something to show
    from kanban_pro.domain import Relation
    from kanban_pro.domain import RelationKind as RK

    child = await backend.create_card(
        Card(title="sub", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )
    await backend.add_relation(Relation(kind=RK.PARENT, from_card=card.id, to_card=child.id))
    await backend.raise_attention(card.id, "which db?", for_actor="human:jan")
    await backend.move_card(card.id, board.id, board.columns[1].id, 0)

    async with _client(backend) as client:
        detail = (await client.get(f"/api/cards/{card.id}")).json()
        (rel,) = detail["relations"]
        assert (rel["kind"], rel["other_id"], rel["other_title"]) == ("parent", child.id, "sub")
        assert detail["card"]["ext"]["kanban_pro.attention"]["reason"] == "which db?"

        trans = (await client.get(f"/api/cards/{card.id}/transitions")).json()
        assert trans["source"] == "free"  # no flows configured in this stack
        assert any(o["name"] == "todo" for o in trans["options"])

        activity = (await client.get(f"/api/cards/{card.id}/activity")).json()
        kinds = [f"{e['entity']}.{e['op']}" for e in activity]
        assert "card.created" in kinds and "attention.raised" in kinds and "card.moved" in kinds
        # the subcard's own creation is NOT this card's activity
        assert all(e["entity_id"] != child.id or e["entity"] == "relation" for e in activity)

        missing = await client.get("/api/cards/nope/activity")
        assert missing.status_code == 404


def test_session_log_endpoint(tmp_path) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_session_log(tmp_path))


def test_answer_work_report_question_endpoint() -> None:
    asyncio.run(_answer_work_report_question())


def test_retry_endpoint_moves_card_to_ready() -> None:
    asyncio.run(_retry_endpoint_moves_card_to_ready())


async def _retry_endpoint_moves_card_to_ready() -> None:
    backend = _stack()
    board = await backend.create_board(
        Board(name="B", columns=[Column(name="ready"), Column(name="running")])
    )
    card = await backend.create_card(
        Card(
            title="T",
            placements=[Placement(board_id=board.id, column_id=board.columns[1].id)],
            ext={
                "work": {"attempts": 2, "retry_at": 123},
                "kanban_pro.attention": {"reason": "needs answers"},
                "kanban_pro.attention_held": [{"reason": "a warning", "severity": "warn"}],
            },
        )
    )
    async with _client(backend) as client:
        res = await client.post(
            f"/api/cards/{card.id}/retry",
            json={"resolution": "answered"},
        )
        assert res.status_code == 200
        moved = res.json()
        assert moved["placements"][0]["column_id"] == board.columns[0].id
        assert "kanban_pro.attention" not in moved["ext"]
        assert "kanban_pro.attention_held" not in moved["ext"]
        assert moved["ext"]["work"] == {}


async def _answer_work_report_question() -> None:
    backend = _stack()
    _, card = await _seed(backend)
    from kanban_pro.core.work_report import record_work_report

    await record_work_report(
        backend,
        card.id,
        "questions",
        {"id": "q1", "text": "Which database?", "status": "open", **ASK},
    )
    async with _client(backend) as client:
        res = await client.post(
            f"/api/cards/{card.id}/work-report/questions/q1/answer",
            json={"answer": "Postgres"},
        )
        assert res.status_code == 200
        detail = (await client.get(f"/api/cards/{card.id}")).json()
        (question,) = detail["card"]["ext"]["work_report"]["questions"]
        assert question["status"] == "answered"
        assert question["answer"] == "Postgres"
        assert datetime.fromisoformat(question["answered_at"])
        assert detail["comments"][-1]["body"] == "Answer to q1: Postgres"


def test_work_report_question_options_object_shape_survives_http_round_trip() -> None:
    asyncio.run(_work_report_question_options_object_shape())


async def _work_report_question_options_object_shape() -> None:
    """`options` may mix bare-str labels with {label, then} objects (2026-08-23 decision:
    a bare label hid what picking it set in motion). This is a full HTTP round trip — JSON
    serialize out, JSON parse back — proving the object form isn't flattened or stringified
    anywhere between record_work_report and the /api/cards response the board UI reads."""
    backend = _stack()
    _, card = await _seed(backend)
    options = [
        "Keep waiting",
        {"label": "Escalate", "then": "raises attention on the parent ticket, sev warn"},
    ]
    await record_work_report(
        backend,
        card.id,
        "questions",
        {"id": "q1", "text": "What now?", "status": "open", **ASK_CONTEXT, "options": options},
    )
    async with _client(backend) as client:
        detail = (await client.get(f"/api/cards/{card.id}")).json()
        (question,) = detail["card"]["ext"]["work_report"]["questions"]
        assert question["options"] == options


def test_board_snapshot_exposes_flow_and_human_gates() -> None:
    asyncio.run(_board_snapshot_exposes_flow_and_human_gates())


async def _board_snapshot_exposes_flow_and_human_gates() -> None:
    """The journey strip (board.html dlgJourney) walks board.flow.transitions client-side and
    marks the human's steps from board.ext.human_gates — both must reach the UI through the
    plain /api/boards/{id} snapshot the dialog already fetches (lastBoard = snap.board), with
    no dedicated route. This nails down that the thin route stays thin: nothing strips flow
    or ext before it reaches the wire."""
    backend = _stack()
    board = await backend.create_board(
        Board(
            name="B",
            columns=[Column(name="todo"), Column(name="doing"), Column(name="done")],
            ext={"human_gates": {"doing": "your estimate approval"}},
        )
    )
    cols = board.columns
    await backend.set_flow(
        board.id, BoardFlow(transitions={cols[0].id: [cols[1].id], cols[1].id: [cols[2].id]})
    )
    async with _client(backend) as client:
        snap = (await client.get(f"/api/boards/{board.id}")).json()
        assert snap["board"]["ext"]["human_gates"] == {"doing": "your estimate approval"}
        assert snap["board"]["flow"]["transitions"][cols[0].id] == [cols[1].id]


async def _session_log(tmp_path) -> None:  # type: ignore[no-untyped-def]
    backend = _stack()
    board, card = await _seed(backend)
    async with _client(backend) as client:
        missing = await client.get(f"/api/cards/{card.id}/session-log")
        assert missing.status_code == 404  # nothing linked yet

        # dispatcher ext.work.log fallback: a plain .log is served line-wise
        wlog = tmp_path / f"{card.id}.log"
        wlog.write_text("worker says hi\nline two\n")
        await backend.update_card(card.id, CardPatch(ext={"work": {"log": str(wlog)}}))
        served = (await client.get(f"/api/cards/{card.id}/session-log")).json()
        assert served["kind"] == "log"
        assert [e["text"] for e in served["entries"]] == ["worker says hi", "line two"]

        # ext.session with a Claude Code transcript takes precedence and is normalised
        tlog = tmp_path / f"{card.id}.jsonl"
        tlog.write_text(
            json.dumps(
                {
                    "type": "user",
                    "message": {"role": "user", "content": "do it"},
                    "timestamp": "2026-07-08T10:00:00Z",
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "on it"},
                            {"type": "tool_use", "name": "Bash", "input": {"command": "ls -la"}},
                        ],
                    },
                    "timestamp": "2026-07-08T10:00:01Z",
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "content": [{"type": "text", "text": "file1 file2"}],
                            }
                        ],
                    },
                    "timestamp": "2026-07-08T10:00:02Z",
                }
            )
            + "\n"
        )
        await backend.update_card(
            card.id, CardPatch(ext={"session": {"log": str(tlog), "kind": "transcript"}})
        )
        got = (await client.get(f"/api/cards/{card.id}/session-log")).json()
        assert got["kind"] == "transcript"
        kinds = [(e["role"], e["kind"], e["text"]) for e in got["entries"]]
        assert kinds == [
            ("user", "text", "do it"),
            ("assistant", "text", "on it"),
            ("assistant", "tool_use", "Bash(ls -la)"),
            ("user", "tool_result", "file1 file2"),
        ]

        # incremental live-tail: ?after=<eof_offset> returns only what was appended
        eof = got["eof_offset"]
        with tlog.open("a") as fh:
            fh.write(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "done"}],
                        },
                        "timestamp": "2026-07-08T10:00:03Z",
                    }
                )
                + "\n"
            )
        delta = (await client.get(f"/api/cards/{card.id}/session-log?after={eof}")).json()
        assert [e["text"] for e in delta["entries"]] == ["done"]
        assert delta["eof_offset"] > eof

        # a linked path outside home/tmp (or a non-log suffix) is refused
        await backend.update_card(card.id, CardPatch(ext={"session": {"log": "/etc/passwd"}}))
        refused = await client.get(f"/api/cards/{card.id}/session-log")
        assert refused.status_code == 404


def test_report_times_survive_a_card_busier_than_the_activity_window() -> None:
    asyncio.run(_report_times_outlive_the_window())


async def _report_times_outlive_the_window() -> None:
    backend = _stack()
    board, card = await _seed(backend)
    await record_work_report(backend, card.id, "findings", {"id": "old-finding", "summary": "x"})
    await record_work_report(backend, card.id, "about", {"text": "written whole"})  # singleton

    # bury them under more events than /activity will ever hand back (it returns the newest 200).
    # This is the actual bug this endpoint exists for: deriving stamps from that window left the
    # OLDEST items — the ones whose age you want — silently undated on a busy card.
    for i in range(250):
        await backend.add_comment(Comment(card_id=card.id, author="agent:noise", body=f"n{i}"))

    async with _client(backend) as client:
        activity = (await client.get(f"/api/cards/{card.id}/activity")).json()
        times = (await client.get(f"/api/cards/{card.id}/report-times")).json()

    # the window really has pushed the write out of reach...
    assert not [e for e in activity if e["entity"] == "work_report"]
    # ...and the stamp is there anyway
    assert times["findings:old-finding"]["actor"] == "human:test"
    assert times["findings:old-finding"]["first"] == times["findings:old-finding"]["last"]
    assert "about:" in times  # a singleton keys on the section alone — it has no item_id
    assert "findings:" not in times  # ...and never collides with the list items


def test_report_times_track_first_and_last_write() -> None:
    asyncio.run(_report_times_first_and_last())


async def _report_times_first_and_last() -> None:
    backend = _stack()
    board, card = await _seed(backend)
    await record_work_report(backend, card.id, "plan", {"id": "s1", "text": "do it"})
    await record_work_report(backend, card.id, "plan", {"id": "s1", "status": "done"})
    async with _client(backend) as client:
        times = (await client.get(f"/api/cards/{card.id}/report-times")).json()
    row = times["plan:s1"]
    assert row["first"] < row["last"]  # an edited item keeps when it was FIRST recorded


def test_board_signals_route_by_key_and_fall_to_default(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_board_signals(tmp_path, monkeypatch))


async def _board_signals(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    backend = _stack()
    reg = tmp_path / "projects.json"
    reg.write_text(json.dumps({"projects": [{"name": "airstop", "jira_key": "AIR", "path": "/x"}]}))
    monkeypatch.setenv("KANBAN_PROJECTS_REGISTRY", str(reg))
    signals = await backend.create_board(
        Board(
            id="signals",
            name="signals",
            columns=[Column(name="new"), Column(name="decide"), Column(name="handled")],
        )
    )
    airstop = await backend.create_board(
        Board(id="airstop", name="airstop", columns=[Column(name="todo")])
    )
    vlm = await backend.create_board(
        Board(
            id="vlm",
            name="vlm",
            columns=[Column(name="todo")],
            ext={"kanban_pro.signal_keys": ["DESIGNDEV", "C0C1F3K6MGQ"]},
        )
    )
    await backend.create_board(Board(id="default", name="default", columns=[Column(name="todo")]))
    new, decide, handled = (c.id for c in signals.columns)

    def sig(title: str, lane: str, **ext: object) -> Card:
        return Card(
            title=title, placements=[Placement(board_id="signals", column_id=lane)], ext=ext
        )

    await backend.create_card(
        sig(
            "[JIRA] Ivo assigned AIR-2940 to you",
            decide,
            **{"estes.signal": {"source_kind": "email"}},
        )
    )
    await backend.create_card(
        sig("#C0C1F3K6MGQ: k tomu bank id", decide, **{"estes.signal": {"source_kind": "slack"}})
    )
    await backend.create_card(sig("Re: DESIGNDEV-43 comments", new))
    await backend.create_card(sig("Retrospektiva spoluprace", decide))
    await backend.create_card(sig("[JIRA] AIR-1 done long ago", handled))
    async with _client(backend) as client:
        air = (await client.get("/api/boards/airstop/signals")).json()
        vl = (await client.get("/api/boards/vlm/signals")).json()
        dflt = (await client.get("/api/boards/default/signals")).json()
        own = (await client.get("/api/boards/signals/signals")).json()
    assert [r["title"] for r in air] == [
        "[JIRA] Ivo assigned AIR-2940 to you"
    ]  # handled lane excluded
    assert (
        air[0]["source_kind"] == "email"
        and air[0]["lane"] == "decide"
        and air[0]["matched"] is True
    )
    assert sorted(r["title"] for r in vl) == [
        "#C0C1F3K6MGQ: k tomu bank id",
        "Re: DESIGNDEV-43 comments",
    ]
    assert [r["title"] for r in dflt] == ["Retrospektiva spoluprace"]  # only what no board claims
    assert dflt[0]["matched"] is False
    assert own == []
    assert airstop.id == "airstop" and vlm.id == "vlm"


def test_resolve_need_in_place() -> None:
    asyncio.run(_resolve_need())


async def _resolve_need() -> None:
    backend = _stack()
    board, card = await _seed(backend)
    await record_work_report(
        backend,
        card.id,
        "needs",
        {"id": "n1", "text": "a mirror ticket", "needed_from": "human:jan", **ASK_CONTEXT},
    )
    async with _client(backend) as client:
        r = await client.post(
            f"/api/cards/{card.id}/work-report/needs/n1/resolve",
            json={"resolution": "VLM-140 minted"},
        )
        assert r.status_code == 200
        (n1,) = r.json()["ext"]["work_report"]["needs"]
        assert n1["status"] == "resolved" and n1["resolution"] == "VLM-140 minted"
        assert n1["resolved_by"]
        missing = await client.post(
            f"/api/cards/{card.id}/work-report/needs/nope/resolve", json={"resolution": "x"}
        )
        assert missing.status_code == 404
        empty = await client.post(
            f"/api/cards/{card.id}/work-report/needs/n1/resolve", json={"resolution": ""}
        )
        assert empty.status_code == 422


def test_sessions_live_on_model_calls_while_log_is_quiet(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_sessions_model_calls(tmp_path, monkeypatch))


async def _sessions_model_calls(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # A run inside a subagent writes nothing to its log; its model calls are what prove it lives.
    import sqlite3
    from datetime import UTC, datetime, timedelta

    backend = _stack()
    board, card = await _seed(backend)
    quiet = tmp_path / f"{card.id}-reviewer.log"
    quiet.write_text("reviewer delegated to its lead\n")
    os.utime(quiet, (time.time() - 900, time.time() - 900))
    hist = tmp_path / "history.db"
    db = sqlite3.connect(hist)
    db.execute(
        "CREATE TABLE requests (id INTEGER PRIMARY KEY, ts TEXT, client_id TEXT, "
        "completion_tokens INTEGER, messages_raw TEXT)"
    )
    now = datetime.now(UTC)
    rows = [
        (
            (now - timedelta(hours=2)).isoformat(),
            f"verde/reviewer#{card.id}#1",
            50,
            '{"messages": [{"role": "system", "content": "## The board\'s rules"}]}',
        ),
        (
            (now - timedelta(minutes=5)).isoformat(),
            f"verde/reviewer#{card.id}#2",
            400,
            '{"messages": [{"role": "system", "content": "## The board\'s rules"}]}',
        ),
        (
            (now - timedelta(seconds=20)).isoformat(),
            f"verde/reviewer#{card.id}#2",
            900,
            '{"messages": [{"role": "system", '
            '"content": "## You are the mr-review lead\\n\\nThe reviewer"}]}',
        ),
        ((now - timedelta(seconds=5)).isoformat(), f"verde/builder-coder#{card.id}#1", 10, "{}"),
    ]
    db.executemany(
        "INSERT INTO requests(ts, client_id, completion_tokens, messages_raw) VALUES (?,?,?,?)",
        rows,
    )
    db.commit()
    db.close()
    monkeypatch.setenv("KANBAN_MODEL_HISTORY", str(hist))
    started = (now - timedelta(minutes=10)).isoformat()
    await backend.update_card(
        card.id,
        CardPatch(
            ext={
                "kanban_pro.sessions": {
                    "reviewer": {"log": str(quiet), "state": "running", "started_at": started}
                }
            }
        ),
    )
    async with _client(backend) as client:
        got = (await client.get(f"/api/cards/{card.id}/sessions")).json()
    (s,) = got
    assert s["live"] is True  # the log is 15 min old, the last model call 20 s old
    assert s["model_calls"]["calls"] == 2  # only this run's calls, not the run two hours ago
    assert s["model_calls"]["out_tokens"] == 1300
    assert s["model_calls"]["agent"] == "mr-review lead"

    monkeypatch.setenv("KANBAN_MODEL_HISTORY", str(tmp_path / "missing.db"))
    async with _client(backend) as client:
        (s2,) = (await client.get(f"/api/cards/{card.id}/sessions")).json()
    assert s2["live"] is False and s2["model_calls"] is None


def test_card_spend_endpoint(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_card_spend_endpoint(tmp_path, monkeypatch))


async def _card_spend_endpoint(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import sqlite3

    backend = _stack()
    board, card = await _seed(backend)
    hist = tmp_path / "history.db"
    db = sqlite3.connect(hist)
    db.execute(
        "CREATE TABLE requests (id INTEGER PRIMARY KEY, ts TEXT, client_id TEXT, "
        "resolved_model TEXT, backend TEXT, prompt_tokens INTEGER, cached_tokens INTEGER, "
        "completion_tokens INTEGER, duration_ms INTEGER)"
    )
    db.execute(
        "INSERT INTO requests(ts, client_id, resolved_model, backend, prompt_tokens, "
        "cached_tokens, completion_tokens, duration_ms) VALUES (?,?,?,?,?,?,?,?)",
        (
            "2026-09-18T09:00:00Z",
            f"verde/reviewer#{card.id}#1",
            "claude-max-opus-5",
            "claude",
            2_000_000,
            1_000_000,
            10_000,
            30_000,
        ),
    )
    db.commit()
    db.close()
    monkeypatch.setenv("KANBAN_MODEL_HISTORY", str(hist))
    async with _client(backend) as client:
        got = (await client.get(f"/api/cards/{card.id}/spend")).json()
        assert got["tokens"] == 2_010_000 and got["by_role"][0]["role"] == "reviewer"
        assert got["cost_usd"] == pytest.approx(5.0 + 0.5 + 0.25)
        assert got["progress"]["estimated"] is False and got["progress"]["pct"] > 0
        assert (await client.get("/api/cards/nope/spend")).status_code == 404
        rows = (await client.get(f"/api/boards/{board.id}/spend")).json()
        assert rows[card.id]["tokens"] == 2_010_000 and "pct" in rows[card.id]["progress"]
    mine = next(i for i in (await backend.list_work()).items if i.card.id == card.id)
    assert mine.spend is not None
    assert (mine.spend.runs, mine.spend.tokens) == (1, 2_010_000)
    assert mine.spend.cost_usd == pytest.approx(5.75)


def test_sessions_endpoint_reports_liveness(tmp_path) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_sessions_endpoint(tmp_path))


async def _sessions_endpoint(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # The picker's whole job: say which of a card's sessions is MOVING, without opening each.
    backend = _stack()
    board, card = await _seed(backend)
    fresh = tmp_path / f"{card.id}.log"
    fresh.write_text("worker is writing\n")
    stale = tmp_path / f"{card.id}.attention.log"
    stale.write_text("engineer finished an hour ago\n")
    os.utime(stale, (time.time() - 3600, time.time() - 3600))
    await backend.update_card(
        card.id,
        CardPatch(
            ext={
                "session": {"log": str(fresh), "kind": "log", "actor": "agent:reviewer"},
                "kanban_pro.sessions": {
                    "engineer": {
                        "log": str(stale),
                        "runtime": "hermes",
                        "seconds_total": 386,
                        "runs": 1,
                        "state": "ended",
                    }
                },
            }
        ),
    )
    async with _client(backend) as client:
        got = (await client.get(f"/api/cards/{card.id}/sessions")).json()
    by_role = {s["role"]: s for s in got}
    assert [s["role"] for s in got] == ["worker", "engineer"]  # worker first
    assert by_role["worker"]["live"] is True and by_role["worker"]["actor"] == "agent:reviewer"
    # an hour-old log is NOT live — the point of the stamp is that it can say no
    assert by_role["engineer"]["live"] is False
    assert by_role["engineer"]["last_write"] < by_role["worker"]["last_write"]
    assert all(s["exists"] for s in got)
    assert by_role["engineer"]["seconds_total"] == 386
    assert by_role["engineer"]["runs"] == 1
    assert by_role["engineer"]["state"] == "ended"
    assert "seconds_total" not in by_role["worker"]

    # a session whose log is refused/vanished is still LISTED, never silently dropped
    await backend.update_card(
        card.id, CardPatch(ext={"session": {"log": "/etc/passwd", "kind": "log"}})
    )
    async with _client(backend) as client:
        refused = (await client.get(f"/api/cards/{card.id}/sessions")).json()
    worker = next(s for s in refused if s["role"] == "worker")
    assert worker["exists"] is False and worker["live"] is False and worker["last_write"] is None


def test_claim_exposed_in_api() -> None:
    asyncio.run(_claim_exposed())


async def _claim_exposed() -> None:
    backend = _stack()
    board, card = await _seed(backend)
    async with _client(backend) as client:
        # unclaimed: no _claim on the tile, null claim in detail
        snap = (await client.get(f"/api/boards/{board.id}")).json()
        assert "_claim" not in (snap["cards"][0]["ext"] or {})
        detail = (await client.get(f"/api/cards/{card.id}")).json()
        assert detail["claim"] is None
        assert "_claim" not in (detail["card"]["ext"] or {})

        await backend.claim_card(card.id, ttl_seconds=3600, owner="agent:worker")

        snap = (await client.get(f"/api/boards/{board.id}")).json()
        assert snap["cards"][0]["ext"]["_claim"]["owner"] == "agent:worker"
        detail = (await client.get(f"/api/cards/{card.id}")).json()
        assert detail["claim"]["owner"] == "agent:worker"
        # the card page reads its status from the card alone, as a board tile does
        assert detail["card"]["ext"]["_claim"]["owner"] == "agent:worker"

        await backend.release_claim(card.id, owner="agent:worker")
        assert (await client.get(f"/api/cards/{card.id}")).json()["claim"] is None


def test_worker_log_readability(tmp_path) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_worker_log_readability(tmp_path))


async def _worker_log_readability(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # A dispatcher .log where each line is JSON-serialized agent I/O: the viewer must
    # de-escape \n/\" so it reads as text, and tag call/result lines for colouring.
    backend = _stack()
    board, card = await _seed(backend)
    wlog = tmp_path / f"{card.id}.log"
    wlog.write_text(
        '[called terminal({"command":"git commit -m \\"x\\"\\nline2"})]\n'
        'Tool result (terminal): {"output": "ok\\ndone"}\n'
        "plain narration line\n"
    )
    await backend.update_card(
        card.id, CardPatch(ext={"session": {"log": str(wlog), "kind": "log"}})
    )
    async with _client(backend) as client:
        got = (await client.get(f"/api/cards/{card.id}/session-log")).json()
    entries = got["entries"]
    assert entries[0]["kind"] == "tool_use"
    assert "\n" in entries[0]["text"] and "\\n" not in entries[0]["text"]  # de-escaped
    assert '"x"' in entries[0]["text"]  # \" unescaped
    assert entries[1]["kind"] == "tool_result"
    assert entries[2] == {"ts": None, "role": "log", "kind": "line", "text": "plain narration line"}


def test_stamped_log_lines_yield_a_ts(tmp_path) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_stamped_log_lines(tmp_path))


async def _stamped_log_lines(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # The contract with kanban-dispatcher: it prefixes `[HH:MM:SS] ` onto MESSAGE lines only.
    # The viewer lifts it into its own field so the clock leaves the agent's sentence.
    backend = _stack()
    board, card = await _seed(backend)
    wlog = tmp_path / f"{card.id}.log"
    wlog.write_text(
        "[12:04:31] [assistant] Backend tests have a failure.\n"
        '  [tool] bash({"command": "npm test"})\n'
        "[not a stamp] [assistant] still just text\n"
    )
    await backend.update_card(
        card.id, CardPatch(ext={"session": {"log": str(wlog), "kind": "log"}})
    )
    async with _client(backend) as client:
        entries = (await client.get(f"/api/cards/{card.id}/session-log")).json()["entries"]
    assert entries[0]["ts"] == "12:04:31"
    # stamp AND the `[assistant]` marker stripped — the row is labelled from `role` instead
    assert entries[0]["text"] == "Backend tests have a failure."
    assert entries[1]["ts"] is None and entries[1]["text"].startswith("  [tool]")  # bare, as sent
    # only a real clock is a stamp — anything else stays part of the line
    assert entries[2]["ts"] is None and entries[2]["text"].startswith("[not a stamp]")


def test_opencode_worker_log_is_structured_not_a_grey_wall(tmp_path) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_opencode_log_markers(tmp_path))


async def _opencode_log_markers(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """The SECOND worker-log format — opencode's, tee'd by `run-worker`.

    The parser was written for the retired kanban-dispatcher (`[HH:MM:SS] `, `[assistant] `,
    `[tool] `). opencode stamps a BARE `HH:MM:SS  `, marks prose `[text] `, calls `→ `, indents
    the result and prefixes step accounting with `· `. None of that matched, so every line of a
    current worker log fell through to an untagged `line` — the log the human actually reads
    today rendered as one undifferentiated wall.

    The briefing that opens the file is indented markdown and must NOT read as tool output:
    a result belongs to a call, and no call has happened yet.
    """
    backend = _stack()
    board, card = await _seed(backend)
    wlog = tmp_path / f"{card.id}-prepare.log"
    wlog.write_text(
        "- You are running on **claude2-pro-opus-4-8** (off-box).\n"
        "  `architect.prefers` = ['claude2-pro-opus-4-8']\n"
        "work kanban task abc\n"
        "14:22:11  [text] I'll look at the card first.\n"
        '14:22:11  → kanban-pro_get_card({"card_id": "abc"})\n'
        '    { "id": "abc", "title": "a card" }\n'
        "14:22:11  · step finished (tool-calls) · tokens in=4173 out=2\n"
        "14:22:17  [text] Two things stand out:\n"
        "1. The card already carries a work report.\n"
    )
    await backend.update_card(
        card.id, CardPatch(ext={"session": {"log": str(wlog), "kind": "log"}})
    )
    async with _client(backend) as client:
        entries = (await client.get(f"/api/cards/{card.id}/session-log")).json()["entries"]

    assert [(e["role"], e["kind"]) for e in entries] == [
        ("log", "line"),  # briefing prose
        ("log", "line"),  # indented, but no call has happened — NOT a tool result
        ("log", "line"),  # the dispatch prompt
        ("assistant", "text"),
        ("log", "tool_use"),
        ("log", "tool_result"),  # indented, and it follows a call
        ("log", "meta"),  # step/token accounting recedes furthest
        ("assistant", "text"),
        ("assistant", "text"),  # unmarked continuation of the message above
    ]
    # the bare clock is lifted out of the text, so the viewer can column it
    assert entries[3]["ts"] == "14:22:11"
    assert entries[3]["text"] == "I'll look at the card first."
    # the arrow is framing, not content — the viewer labels the row from `kind`
    assert entries[4]["text"].startswith("kanban-pro_get_card(")
    assert entries[6]["text"].startswith("step finished")


def test_worker_log_markers_separate_the_agent_from_the_machinery(tmp_path) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_worker_log_markers(tmp_path))


async def _worker_log_markers(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """The dispatcher's `[assistant]` / `[tool]` / `[step done:]` framing must reach the viewer as
    ROLES, not as three flavours of the same untagged `line`. Everything the agent says is
    `role=assistant`; everything the runtime does is not. A multi-line message stays one voice."""
    backend = _stack()
    board, card = await _seed(backend)
    wlog = tmp_path / f"{card.id}.log"
    wlog.write_text(
        "--- worker start 2026-07-22T09:25:10+0200 ---\n"
        "[09:25:25] [assistant] I'll read the card first.\n"
        '  [tool] bash({"command": "git status"}) completed\n'
        "  [step done: tool-calls]\n"
        "[09:26:11] [assistant] Here is what I found:\n"
        "\n"
        "1. **The spec pre-exists** and records binding decisions.\n"
        "2. The staleness figure is wrong.\n"
        "  [step done: stop, 181766 tokens]\n"
        "trailing line after the step marker\n"
    )
    await backend.update_card(
        card.id, CardPatch(ext={"session": {"log": str(wlog), "kind": "log"}})
    )
    async with _client(backend) as client:
        entries = (await client.get(f"/api/cards/{card.id}/session-log")).json()["entries"]

    roles = [(e["role"], e["kind"]) for e in entries]
    assert roles == [
        ("log", "line"),  # run separator — not the agent's voice
        ("assistant", "text"),
        ("log", "tool_use"),
        ("log", "line"),  # [step done:] is machinery, not a call
        ("assistant", "text"),
        ("assistant", "text"),  # continuation of the message above...
        ("assistant", "text"),  # ...and still the same message
        ("log", "line"),  # a step marker ENDS the message
        ("log", "line"),  # so the line after it is no longer the agent talking
    ]
    assert entries[1]["text"] == "I'll read the card first."  # marker stripped
    assert entries[5]["text"].startswith("1. **The spec pre-exists**")  # continuation kept verbatim


def test_resolve_closes_the_open_question() -> None:
    asyncio.run(_resolve_closes_the_open_question())


async def _resolve_closes_the_open_question() -> None:
    """Resolve must close open questions, not just the flag.

    An open question synthesizes the dashboard's attention banner all by itself (board.html),
    so a Resolve that only nulled the ext flag re-rendered the identical banner and reported
    success — the button could not clear the thing it was pointed at. Worse, the card here has
    NO flag at all: exactly the shape a `report_required: [questions]` gate produces when a
    worker with nothing to ask files a status note in `questions`.
    """
    backend = _stack()
    _, card = await _seed(backend)
    await record_work_report(
        backend, card.id, "questions", {"id": "q1", "text": "Status: nothing to ask.", **ASK}
    )
    async with _client(backend) as client:
        resolved = (await client.post(f"/api/cards/{card.id}/attention/clear", json={})).json()

    q = resolved["ext"]["work_report"]["questions"][0]
    assert q["status"] == "canceled"  # closed WITHOUT fabricating an answer
    assert "answer" not in q
    assert q["cancel_reason"] == "resolved from the dashboard"


def test_retry_closes_the_open_question() -> None:
    asyncio.run(_retry_closes_the_open_question())


async def _retry_closes_the_open_question() -> None:
    """Retry sends the card back to `ready` — it must not leave it blocked on arrival.

    An open question survives a Retry as a block, so the banner reappears on a card that was
    just relaunched, and the next worker inherits a question asked by a run that no longer
    exists. Retry is a stronger dismissal than Resolve, not a weaker one.
    """
    backend = _stack()
    board = await backend.create_board(
        Board(name="B", columns=[Column(name="blocked"), Column(name="ready")])
    )
    card = await backend.create_card(
        Card(title="T", placements=[Placement(board_id=board.id, column_id=board.columns[0].id)])
    )
    await backend.raise_attention(card.id, "which auth provider?", for_actor="human:jan")
    await record_work_report(
        backend, card.id, "questions", {"id": "q1", "text": "which auth provider?", **ASK}
    )
    async with _client(backend) as client:
        retried = (await client.post(f"/api/cards/{card.id}/retry", json={})).json()

    assert retried["placements"][0]["column_id"] == board.columns[1].id  # back to ready...
    assert "kanban_pro.attention" not in retried["ext"]  # ...with nothing left blocking it
    assert retried["ext"]["work_report"]["questions"][0]["status"] == "canceled"


def test_meta_report_contract_comes_from_the_dispatcher_manifest(tmp_path, monkeypatch) -> None:
    asyncio.run(_meta_report_contract(tmp_path, monkeypatch))


async def _meta_report_contract(tmp_path, monkeypatch) -> None:
    """`/api/meta` must read the report contract from the LIVE dispatcher's manifest.

    A role that owes nothing has to come back as an explicit empty list, not be absent:
    the board's "report incomplete" banner is driven by this map, and a stale second copy
    of it once told the board that every builder owed `plan` and `analysis_log` — sections
    no builder is asked for, so a finished card wore the banner for a contract nobody held.
    """
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "agents": {
                    "reviewer": {"report_required": ["findings", "checks"]},
                    "builder-coder": {"report_required": []},
                    "rebaser": {},
                }
            }
        )
    )
    monkeypatch.setenv("KANBAN_PRO_AGENT_MANIFEST", str(manifest))

    backend = _stack()
    async with _client(backend) as client:
        meta = (await client.get("/api/meta")).json()

    assert meta["report_required_by_assignee"] == {
        "reviewer": ["findings", "checks"],
        "builder-coder": [],
        "rebaser": [],
    }
    assert meta["known_assignees"] == ["builder-coder", "rebaser", "reviewer"]


def test_meta_survives_a_missing_manifest(tmp_path, monkeypatch) -> None:
    asyncio.run(_meta_missing_manifest(tmp_path, monkeypatch))


async def _meta_missing_manifest(tmp_path, monkeypatch) -> None:
    """No manifest ⇒ no contract enforced, and the page still loads. kanban-pro serves boards
    that have no dispatcher at all; an absent manifest is a normal deployment, not an error."""
    monkeypatch.setenv("KANBAN_PRO_AGENT_MANIFEST", str(tmp_path / "nope.json"))

    backend = _stack()
    async with _client(backend) as client:
        meta = (await client.get("/api/meta")).json()

    assert meta["known_assignees"] == []
    assert meta["report_required_by_assignee"] == {}
    assert meta["report_section_order"]  # the display order is kanban-pro's own, not the manifest's


def test_card_action_publish_is_recorded() -> None:
    asyncio.run(_card_action_publish())


async def _card_action_publish() -> None:
    backend = _stack()
    board, card = await _seed(backend)
    async with _client(backend) as client:
        resp = await client.post(
            f"/api/cards/{card.id}/actions",
            json={
                "kind": "publish",
                "payload": {
                    "request": "ticket_reply-d87rjvjp-pcc51c27ac",
                    "ticket": "VLM-121",
                    "source": "as-is",
                    "text": "posting this as-is",
                    "target": None,
                },
            },
        )
        assert resp.status_code == 200
        event = resp.json()
        assert event["actor"] == "human:test"
        assert event["entity"] == "action"
        assert event["entity_id"] == card.id
        assert event["op"] == "clicked"
        assert event["board_id"] == board.id
        assert event["data"]["kind"] == "publish"
        assert event["data"]["source"] == "as-is"
        assert event["data"]["text"] == "posting this as-is"

        activity = (await client.get(f"/api/cards/{card.id}/activity")).json()
        assert any(e["entity"] == "action" and e["op"] == "clicked" for e in activity)


def test_card_action_drop_allows_empty_text() -> None:
    asyncio.run(_card_action_drop())


async def _card_action_drop() -> None:
    backend = _stack()
    _board, card = await _seed(backend)
    async with _client(backend) as client:
        resp = await client.post(
            f"/api/cards/{card.id}/actions",
            json={
                "kind": "publish",
                "payload": {"request": "req-1", "ticket": "VLM-121", "source": "drop", "text": ""},
            },
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["source"] == "drop"


def test_card_action_publish_rejects_missing_request() -> None:
    asyncio.run(_card_action_missing_request())


async def _card_action_missing_request() -> None:
    backend = _stack()
    _board, card = await _seed(backend)
    async with _client(backend) as client:
        resp = await client.post(
            f"/api/cards/{card.id}/actions",
            json={"kind": "publish", "payload": {"source": "as-is", "text": "hi"}},
        )
        assert resp.status_code == 409


def test_card_action_publish_rejects_bad_source() -> None:
    asyncio.run(_card_action_bad_source())


async def _card_action_bad_source() -> None:
    backend = _stack()
    _board, card = await _seed(backend)
    async with _client(backend) as client:
        resp = await client.post(
            f"/api/cards/{card.id}/actions",
            json={
                "kind": "publish",
                "payload": {"request": "req-1", "source": "maybe", "text": "hi"},
            },
        )
        assert resp.status_code == 409


def test_card_action_unknown_kind_is_recorded_as_is() -> None:
    asyncio.run(_card_action_unknown_kind())


async def _card_action_unknown_kind() -> None:
    backend = _stack()
    board, card = await _seed(backend)
    async with _client(backend) as client:
        resp = await client.post(
            f"/api/cards/{card.id}/actions",
            json={"kind": "snooze", "payload": {"minutes": 30}},
        )
        assert resp.status_code == 200
        event = resp.json()
        assert event["data"] == {"card_id": card.id, "kind": "snooze", "minutes": 30}
        assert event["board_id"] == board.id


def test_search_carries_parent_and_children() -> None:
    asyncio.run(_search_carries_parent_and_children())


async def _search_carries_parent_and_children() -> None:
    backend = _stack()
    board, parent = await _seed(backend)
    from kanban_pro.domain import Relation
    from kanban_pro.domain import RelationKind as RK

    parent = await backend.update_card(parent.id, CardPatch(title="widget epic"))
    child = await backend.create_card(
        Card(
            title="widget subtask",
            placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
        )
    )
    await backend.add_relation(Relation(kind=RK.PARENT, from_card=parent.id, to_card=child.id))

    async with _client(backend) as client:
        rows = (await client.get("/api/search?q=widget")).json()["rows"]
        by_id = {r["id"]: r for r in rows}
        assert by_id[parent.id]["children"] == 1
        assert by_id[parent.id]["parent"] is None
        assert by_id[child.id]["parent"] == {"id": parent.id, "key": "", "title": "widget epic"}
        assert by_id[child.id]["children"] == 0


def test_card_tree_spans_both_parents_and_lists_related() -> None:
    asyncio.run(_card_tree_spans_both_parents_and_lists_related())


async def _card_tree_spans_both_parents_and_lists_related() -> None:
    backend = _stack()
    board, first = await _seed(backend)
    from kanban_pro.domain import Relation
    from kanban_pro.domain import RelationKind as RK

    def _new(title: str) -> Card:
        return Card(
            title=title,
            placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
        )

    second = await backend.create_card(_new("second parent"))
    child = await backend.create_card(_new("shared child"))
    grandchild = await backend.create_card(_new("grandchild"))
    aside = await backend.create_card(_new("aside"))
    await backend.add_relation(Relation(kind=RK.PARENT, from_card=first.id, to_card=child.id))
    await backend.add_relation(Relation(kind=RK.CHILD, from_card=child.id, to_card=second.id))
    await backend.add_relation(Relation(kind=RK.PARENT, from_card=child.id, to_card=grandchild.id))
    await backend.add_relation(Relation(kind=RK.RELATES, from_card=aside.id, to_card=child.id))

    async with _client(backend) as client:
        tree = (await client.get(f"/api/cards/{child.id}/tree")).json()
        assert {n["card"]["id"] for n in tree["nodes"]} == {
            first.id,
            second.id,
            child.id,
            grandchild.id,
        }
        assert {(e["parent"], e["child"]) for e in tree["edges"]} == {
            (first.id, child.id),
            (second.id, child.id),
            (child.id, grandchild.id),
        }
        assert [(r["card"]["id"], r["kind"]) for r in tree["related"]] == [(aside.id, "relates")]
        lane = tree["nodes"][0]["lane"]
        assert lane["board_id"] == board.id
        assert lane["name"] == board.columns[0].name


def test_a_tracker_cards_tree_carries_the_native_work_on_its_ticket() -> None:
    """VLM-126 on the Jira-routed board said "no MR yet" while MR !128 sat green on the build
    card under verde's own VLM-126 card: nothing joined the two."""
    asyncio.run(_tracker_cards_tree())


async def _tracker_cards_tree() -> None:
    from kanban_pro.core.card_state import tracker_key
    from kanban_pro.domain import Relation
    from kanban_pro.domain import RelationKind as RK

    backend = _stack()
    board = await backend.create_board(
        Board(id="vlm", name="VLM", columns=[Column(id="vlm:ready", name="ready")])
    )
    col = board.columns[0].id
    assert col == "vlm:ready", "native boards prefix their column ids, as the adapter does"
    ticket = await backend.create_card(
        Card(
            title="VLM-7: t",
            ext={
                "jira": {"key": "VLM-7"},
                "work_report": {
                    "questions": [
                        {"id": "q1", "text": "Close it?", "for_actor": "human:jan", **ASK}
                    ]
                },
            },
            placements=[Placement(board_id=board.id, column_id=col)],
        )
    )
    build = await backend.create_card(
        Card(title="[BUILD] VLM-7", placements=[Placement(board_id=board.id, column_id=col)])
    )
    other = await backend.create_card(
        Card(
            title="VLM-8: t",
            ext={"jira": {"key": "VLM-8"}},
            placements=[Placement(board_id=board.id, column_id=col)],
        )
    )
    await backend.add_relation(Relation(kind=RK.PARENT, from_card=ticket.id, to_card=build.id))

    jira = Card(
        id="VLM-7",
        title="t",
        ext={"jira": {"status_name": "In Progress"}},
        placements=[Placement(board_id="VLM", column_id="3")],
    )
    assert tracker_key(jira) == "VLM-7"
    assert tracker_key(ticket) == "", "a native card is not a tracker card"

    from kanban_pro.api import create_app  # noqa: F401 — the endpoint under test

    real_get = backend.get_card

    async def get_card(cid: str) -> Card:
        return jira if cid == "VLM-7" else await real_get(cid)

    backend.get_card = get_card  # type: ignore[method-assign]
    async with _client(backend) as client:
        tree = (await client.get("/api/cards/VLM-7/tree")).json()
    ids = {n["card"]["id"] for n in tree["nodes"]}
    assert {ticket.id, build.id} <= ids and other.id not in ids
    assert {("VLM-7", ticket.id), (ticket.id, build.id)} <= {
        (e["parent"], e["child"]) for e in tree["edges"]
    }
    lead = next(n["card"]["ext"]["_state"] for n in tree["nodes"] if n["card"]["id"] == "VLM-7")
    assert lead["state"] == "needs_you" and lead["sentence"].startswith("On VLM-7: t: ")
    assert lead["action"] is None, "a button from another card would answer on this one"


def test_prefs_round_trip() -> None:
    asyncio.run(_prefs_round_trip())


async def _prefs_round_trip() -> None:
    async with _client(_stack()) as client:
        assert (await client.get("/api/prefs")).json() == {}

        put = await client.put("/api/prefs/fav_boards", json=["b1", "b2"])
        assert put.status_code == 200
        assert put.json() == {"key": "fav_boards", "value": ["b1", "b2"]}
        assert (await client.get("/api/prefs")).json() == {"fav_boards": ["b1", "b2"]}

        deleted = await client.delete("/api/prefs/fav_boards")
        assert deleted.status_code == 200
        assert (await client.get("/api/prefs")).json() == {}


def test_prefs_bad_key_refused() -> None:
    asyncio.run(_prefs_bad_key_refused())


async def _prefs_bad_key_refused() -> None:
    async with _client(_stack()) as client:
        bad_char = await client.put("/api/prefs/bad!key", json="x")
        assert bad_char.status_code == 400

        bad_len = await client.put(f"/api/prefs/{'k' * 201}", json="x")
        assert bad_len.status_code == 400


def test_prefs_isolated_by_actor() -> None:
    asyncio.run(_prefs_isolated_by_actor())


async def _prefs_isolated_by_actor() -> None:
    from kanban_pro.core import PrefsStore

    store = PrefsStore(None)
    await store.set("human:a", "fav_boards", ["x"])
    await store.set("human:b", "fav_boards", ["y"])
    assert await store.get_all("human:a") == {"fav_boards": ["x"]}
    assert await store.get_all("human:b") == {"fav_boards": ["y"]}


# --- worklog: what Jan owes Jira, per ticket -------------------------------------------


class _FakeUrlResp:
    def __init__(self, payload: dict[str, object]) -> None:
        self._body = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeUrlResp:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _stub_worklog_days(monkeypatch, entries_by_date: dict[str, list[dict[str, object]]]) -> None:
    """Stubs verde's worklog `/day` endpoint — one entries list per ISO date."""
    from urllib.parse import parse_qs, urlparse

    def fake_urlopen(url: str, timeout: float = 1.0):  # type: ignore[no-untyped-def]
        day = parse_qs(urlparse(url).query)["date"][0]
        return _FakeUrlResp(
            {"day": day, "actor": "human:test", "entries": entries_by_date.get(day, [])}
        )

    from kanban_pro.core import worklog as worklog_core

    monkeypatch.setattr(worklog_core.urllib.request, "urlopen", fake_urlopen)
    worklog_core._all_time_cache.clear()
    worklog_core._all_time_days_cache.clear()


def _stub_jira_reads(  # type: ignore[no-untyped-def]
    monkeypatch,
    *,
    my_worklogs: dict[str, object] | None = None,
    tickets: dict[str, dict[str, object]] | None = None,
    not_whitelisted: frozenset = frozenset(),  # type: ignore[type-arg]
    not_found: frozenset = frozenset(),  # type: ignore[type-arg]
    error: str | None = None,
    ticket_errors: dict[str, str] | None = None,
    copies: dict[str, str] | None = None,
):
    """Stubs kanban-pro's own Jira read layer (`core/worklog_jira.py`) — no CLI, no HTTP.

    `my_worklogs`: `cached_my_worklogs`'s return, defaulting to an empty window. `tickets`:
    key -> `cached_ticket_lookup`'s return for that key (summary/estimate/logged/status).
    `not_whitelisted`/`not_found` make a key's lookup answer `None`/`{"not_found": True}`.
    `error` makes `cached_my_worklogs` report Jira unreadable. `ticket_errors` makes a
    key's `cached_ticket_lookup` raise (a read that failed, as opposed to one that
    answered "no such key"). Returns every call made, in order, for tests that care."""
    from kanban_pro.core import worklog_jira

    calls: list[tuple] = []  # type: ignore[type-arg]

    async def fake_my_worklogs(date_from: str, date_to: str, *, fresh: bool = False):  # type: ignore[no-untyped-def]
        calls.append(("my_worklogs", date_from, date_to, fresh))
        if error is not None:
            return {"error": error}
        return my_worklogs or {"rows": [], "totals_by_day": {}, "hit_keys": {}}

    async def fake_ticket_lookup(key: str, *, fresh: bool = False):  # type: ignore[no-untyped-def]
        calls.append(("ticket_lookup", key, fresh))
        if ticket_errors and key in ticket_errors:
            raise RuntimeError(ticket_errors[key])
        if key in not_whitelisted:
            return None
        if key in not_found:
            return {"not_found": True}
        return (tickets or {}).get(key)

    monkeypatch.setattr(worklog_jira, "cached_my_worklogs", fake_my_worklogs)

    async def fake_find_copies(keys: list[str], *, fresh: bool = False):  # type: ignore[no-untyped-def]
        calls.append(("find_copies", tuple(keys), fresh))
        return {k: c for k, c in (copies or {}).items() if k in keys}

    monkeypatch.setattr(worklog_jira, "cached_ticket_lookup", fake_ticket_lookup)
    monkeypatch.setattr(worklog_jira, "find_copies", fake_find_copies)
    return calls


def _ticket(key: str, **fields: object) -> dict[str, object]:
    """A `cached_ticket_lookup` result with sane defaults; override what a test cares about."""
    out: dict[str, object] = {
        "key": key,
        "site": "example",
        "summary": "",
        "estimate_minutes": 0,
        "remaining_minutes": 0,
        "logged_minutes": 0,
        "status": "",
        "status_category": "",
        "url": f"https://example/{key}",
    }
    out.update(fields)
    return out


def test_worklog_under_estimate_proposes_the_full_estimate(monkeypatch) -> None:
    asyncio.run(_worklog_under_estimate(monkeypatch))


async def _worklog_under_estimate(monkeypatch) -> None:
    """Jira estimate 3h, Jan tracked 20 min against the ticket: under the estimate, so the
    proposal is the FULL estimate — never shave what Jan under-logs."""
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(3)
    _stub_worklog_days(
        monkeypatch,
        {dates[-1]: [{"ticket": "AIR-1", "kind": "ticket", "minutes": 20}]},
    )
    _stub_jira_reads(
        monkeypatch,
        tickets={
            "AIR-1": _ticket(
                "AIR-1", summary="under estimate", estimate_minutes=180, remaining_minutes=160
            )
        },
    )
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    row = next(r for r in out["tickets"] if r["key"] == "AIR-1")
    assert row["needs_decision"] is False
    assert row["proposal"] == {"minutes": 180, "date": dates[-1]}
    assert out["owed_minutes"] == 180
    assert out["needs_decision_count"] == 0


def test_worklog_over_estimate_needs_a_decision(monkeypatch) -> None:
    asyncio.run(_worklog_over_estimate(monkeypatch))


async def _worklog_over_estimate(monkeypatch) -> None:
    """Jira estimate 3h, Jan tracked 4h: past the estimate, so kanban-pro proposes NOTHING —
    it offers "estimate" (3h) and "actual" (4h, already a multiple of 15) and waits."""
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(3)
    _stub_worklog_days(
        monkeypatch,
        {dates[-1]: [{"ticket": "AIR-2", "kind": "ticket", "minutes": 240}]},
    )
    _stub_jira_reads(
        monkeypatch,
        tickets={"AIR-2": _ticket("AIR-2", summary="over estimate", estimate_minutes=180)},
    )
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    row = next(r for r in out["tickets"] if r["key"] == "AIR-2")
    assert row["needs_decision"] is True
    assert row["proposal"] is None
    assert row["decision"] == {
        "estimate_total_minutes": 180,
        "estimate_delta_minutes": 180,
        "actual_total_minutes": 240,
        "actual_delta_minutes": 240,
        "logged_total_minutes": 0,
        "date": dates[-1],
    }
    # a row awaiting a decision contributes nothing to the auto-summed headline
    assert out["owed_minutes"] == 0
    assert out["needs_decision_count"] == 1


def test_worklog_decision_already_covered_by_the_estimate_reads_as_keep(monkeypatch) -> None:
    asyncio.run(_worklog_decision_keep(monkeypatch))


async def _worklog_decision_keep(monkeypatch) -> None:
    """Jira estimate 2h12m, ALREADY logged 2h30m (all time, everyone) on the ticket, Jan
    tracked 5h58m this window: the estimate side owes nothing (Jan already covered it), the
    actual side still owes the gap up to the rounded tracked total — both surface as one
    decision, never as a row that reads "fully logged" while actual still needs picking."""
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(3)
    _stub_worklog_days(
        monkeypatch,
        {dates[-1]: [{"ticket": "AIR-3106", "kind": "ticket", "minutes": 358}]},
    )
    _stub_jira_reads(
        monkeypatch,
        tickets={
            "AIR-3106": _ticket(
                "AIR-3106",
                summary="chybi loga",
                estimate_minutes=132,
                # all-time, everyone — ALREADY past the estimate
                logged_minutes=150,
            )
        },
    )
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    row = next(r for r in out["tickets"] if r["key"] == "AIR-3106")
    assert row["needs_decision"] is True
    assert row["fully_logged"] is False
    d = row["decision"]
    assert d["estimate_total_minutes"] == 132
    assert d["estimate_delta_minutes"] == 0  # 132 - 150 <= 0: "keep 2h30m (already logged)"
    assert d["actual_total_minutes"] == 360  # round_up_15(358)
    assert d["actual_delta_minutes"] == 210  # 360 - 150
    assert d["logged_total_minutes"] == 150


def test_worklog_already_logged_is_ticket_wide_not_window_only(monkeypatch) -> None:
    asyncio.run(_worklog_all_time_logged(monkeypatch))


async def _worklog_all_time_logged(monkeypatch) -> None:
    """A ticket logged out entirely BEFORE this window opened must not be proposed again: the
    subtraction uses Jira's ticket-wide total, not Jan's in-window worklog rows (which are
    empty here — the logging happened earlier)."""
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(3)
    _stub_worklog_days(
        monkeypatch,
        {dates[-1]: [{"ticket": "AIR-7", "kind": "ticket", "minutes": 90}]},
    )
    # Jan HAS a worklog history on AIR-7 (so its `cached_ticket_lookup` answers), but none
    # of it falls inside THIS window — `my_worklogs`' rows/hit_keys stay empty.
    _stub_jira_reads(
        monkeypatch,
        tickets={
            "AIR-7": _ticket(
                "AIR-7",
                summary="logged earlier",
                estimate_minutes=60,
                logged_minutes=120,  # covers the estimate already, all-time
                status_category="done",
            )
        },
    )
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    row = next(r for r in out["tickets"] if r["key"] == "AIR-7")
    assert row["jira_minutes_window"] == 0  # nothing of Jan's own falls in this window
    assert row["jira_minutes_total"] == 120
    assert row["fully_logged"] is True  # 60 (estimate) - 120 (all-time total) <= 0
    assert row["proposal"] is None
    assert row["decision"] is None


def test_worklog_no_estimate_rounds_tracked_time_up(monkeypatch) -> None:
    asyncio.run(_worklog_no_estimate(monkeypatch))


async def _worklog_no_estimate(monkeypatch) -> None:
    """Neither Jira nor our own card carries an estimate: propose the tracked time itself,
    rounded UP to 15 — Jan under-logs, so round up and never shave."""
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(3)
    _stub_worklog_days(
        monkeypatch,
        {
            dates[-1]: [
                {"ticket": "AIR-3", "kind": "ticket", "minutes": 50},
                # a gap is idle time, never work — it must not inflate the proposal
                {"kind": "gap", "minutes": 600},
            ]
        },
    )

    _stub_jira_reads(monkeypatch, tickets={"AIR-3": _ticket("AIR-3", summary="no estimate")})
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    row = next(r for r in out["tickets"] if r["key"] == "AIR-3")
    assert row["tracked_minutes"] == 50  # the gap never counted
    assert row["proposal"] == {"minutes": 60, "date": dates[-1]}  # 50 -> rounded up to 60


def test_worklog_not_whitelisted_ticket_is_shown_without_a_proposal(monkeypatch) -> None:
    asyncio.run(_worklog_not_whitelisted(monkeypatch))


async def _worklog_not_whitelisted(monkeypatch) -> None:
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(3)
    _stub_worklog_days(
        monkeypatch,
        {dates[-1]: [{"ticket": "SIDE-9", "kind": "ticket", "minutes": 30}]},
    )

    _stub_jira_reads(monkeypatch, not_whitelisted=frozenset({"SIDE-9"}))
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    row = next(r for r in out["tickets"] if r["key"] == "SIDE-9")
    assert row["not_whitelisted"] is True
    assert row["proposal"] is None
    assert row["decision"] is None
    assert out["owed_minutes"] == 0


def _stub_codehost_write_cli(monkeypatch, handler) -> None:  # type: ignore[no-untyped-def]
    """Stubs `run_codehost_cli`, the uncached path `/api/worklog/log`'s real Jira WRITE
    still goes through — `handler(args) -> (code, stdout, stderr)`, sync, wrapped async."""
    from kanban_pro.core import worklog as worklog_core

    async def fake_run(args: list[str]) -> tuple[int, str, str]:
        return handler(args)

    monkeypatch.setattr(worklog_core, "run_codehost_cli", fake_run)


def test_worklog_log_exit_3_is_reported_as_unknown_never_success(monkeypatch) -> None:
    asyncio.run(_worklog_log_exit_3(monkeypatch))


async def _worklog_log_exit_3(monkeypatch) -> None:
    def cli(args: list[str]) -> tuple[int, str, str]:
        assert args[:2] == ["log-work", "AIR-4"]
        return 3, "Tempo timed out mid-write", ""

    _stub_codehost_write_cli(monkeypatch, cli)
    async with _client(_stack()) as client:
        resp = await client.post(
            "/api/worklog/log", json={"key": "AIR-4", "minutes": 90, "date": "2026-01-05"}
        )
    body = resp.json()
    assert body["ok"] is None
    assert body["unknown"] is True


def test_worklog_log_refusal_surfaces_the_reason(monkeypatch) -> None:
    asyncio.run(_worklog_log_refused(monkeypatch))


async def _worklog_log_refused(monkeypatch) -> None:
    def cli(args: list[str]) -> tuple[int, str, str]:
        return (
            1,
            "",
            json.dumps({"error": "read_only_site", "reason": "customer site is read-only"}),
        )

    _stub_codehost_write_cli(monkeypatch, cli)
    async with _client(_stack()) as client:
        resp = await client.post(
            "/api/worklog/log", json={"key": "AIR-5", "minutes": 30, "date": "2026-01-05"}
        )
    body = resp.json()
    assert body["ok"] is False
    assert body["reason"] == "customer site is read-only"


def test_worklog_log_accepts_jans_edited_minutes_and_invalidates_the_cache(monkeypatch) -> None:
    asyncio.run(_worklog_log_edit_and_invalidate(monkeypatch))


async def _worklog_log_edit_and_invalidate(monkeypatch) -> None:
    """The proposal is only a suggestion: whatever number Jan actually typed is what gets
    logged. A successful log must also drop the Jira read cache so the next summary
    reflects it."""
    from kanban_pro.core import worklog_jira

    calls: list[list[str]] = []

    def cli(args: list[str]) -> tuple[int, str, str]:
        calls.append(args)
        if args[0] == "log-work":
            return 0, json.dumps({"key": "AIR-6", "minutes": int(args[3]), "date": args[5]}), ""
        raise AssertionError(f"unexpected CLI call {args}")

    _stub_codehost_write_cli(monkeypatch, cli)
    worklog_jira._ticket_cache["AIR-6"] = (1e18, {"key": "AIR-6"})
    async with _client(_stack()) as client:
        # Jan edited the suggested number before clicking Log — the server logs exactly that.
        resp = await client.post(
            "/api/worklog/log",
            json={"key": "AIR-6", "minutes": 45, "date": "2026-01-05", "start": "09:00"},
        )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert calls[-1] == [
        "log-work",
        "AIR-6",
        "--minutes",
        "45",
        "--date",
        "2026-01-05",
        "--start",
        "09:00",
    ]
    # the pre-seeded ticket cache entry must be gone after a successful log
    assert "AIR-6" not in worklog_jira._ticket_cache


def test_worklog_log_add_builds_on_the_days_logged_value(monkeypatch) -> None:
    asyncio.run(_worklog_log_add(monkeypatch))


async def _worklog_log_add(monkeypatch) -> None:
    """log-work SETS a day; an add of 15m on a day holding 1h45m must send 2h, never 15m."""
    from kanban_pro.core import worklog_jira

    calls: list[list[str]] = []

    def cli(args: list[str]) -> tuple[int, str, str]:
        calls.append(args)
        return 0, json.dumps({"key": args[1], "minutes": int(args[3]), "date": args[5]}), ""

    async def have(key: str, day: str, *, tz: str = "Europe/Prague") -> int | None:
        return {("AIR-7", "2026-01-05"): 105, ("AIR-7", "2026-01-06"): 0}.get((key, day))

    _stub_codehost_write_cli(monkeypatch, cli)
    monkeypatch.setattr(worklog_jira, "my_minutes_on", have)
    async with _client(_stack()) as client:
        on_logged = await client.post(
            "/api/worklog/log",
            json={"key": "AIR-7", "minutes": 15, "date": "2026-01-05", "add": True},
        )
        on_empty = await client.post(
            "/api/worklog/log",
            json={"key": "AIR-7", "minutes": 15, "date": "2026-01-06", "add": True},
        )
        unreadable = await client.post(
            "/api/worklog/log",
            json={"key": "AIR-8", "minutes": 15, "date": "2026-01-05", "add": True},
        )
    assert on_logged.json()["ok"] is True and calls[0][:4] == [
        "log-work",
        "AIR-7",
        "--minutes",
        "120",
    ]
    assert on_empty.json()["ok"] is True and calls[1][:4] == [
        "log-work",
        "AIR-7",
        "--minutes",
        "15",
    ]
    assert unreadable.json()["ok"] is False and "nothing was sent" in unreadable.json()["reason"]
    assert len(calls) == 2


def test_worklog_log_reports_before_and_after_for_add_and_set(monkeypatch) -> None:
    asyncio.run(_worklog_log_before_after(monkeypatch))


async def _worklog_log_before_after(monkeypatch) -> None:
    """Undo needs to know what a day held before this write — for both an add and a set."""
    from kanban_pro.core import worklog_jira

    def cli(args: list[str]) -> tuple[int, str, str]:
        return 0, json.dumps({"key": args[1], "minutes": int(args[3]), "date": args[5]}), ""

    async def have(key: str, day: str, *, tz: str = "Europe/Prague") -> int | None:
        return 45 if (key, day) == ("AIR-9", "2026-01-05") else None

    _stub_codehost_write_cli(monkeypatch, cli)
    monkeypatch.setattr(worklog_jira, "my_minutes_on", have)
    async with _client(_stack()) as client:
        added = await client.post(
            "/api/worklog/log",
            json={"key": "AIR-9", "minutes": 15, "date": "2026-01-05", "add": True},
        )
        s = await client.post(
            "/api/worklog/log", json={"key": "AIR-9", "minutes": 30, "date": "2026-01-05"}
        )
    assert added.json()["before"] == 45 and added.json()["after"] == 60
    assert s.json()["before"] == 45 and s.json()["after"] == 30


def test_worklog_log_zero_add_is_refused(monkeypatch) -> None:
    asyncio.run(_worklog_log_zero_add_refused(monkeypatch))


async def _worklog_log_zero_add_refused(monkeypatch) -> None:
    calls: list[list[str]] = []

    def cli(args: list[str]) -> tuple[int, str, str]:
        calls.append(args)
        return 0, json.dumps({"key": args[1], "minutes": int(args[3])}), ""

    _stub_codehost_write_cli(monkeypatch, cli)
    async with _client(_stack()) as client:
        resp = await client.post(
            "/api/worklog/log",
            json={"key": "AIR-10", "minutes": 0, "date": "2026-01-05", "add": True},
        )
    assert resp.json()["ok"] is False
    assert not calls


def test_worklog_log_success_is_recorded_to_the_published_pref(monkeypatch) -> None:
    asyncio.run(_worklog_log_published(monkeypatch))


async def _worklog_log_published(monkeypatch) -> None:
    from kanban_pro.core import worklog_jira

    def cli(args: list[str]) -> tuple[int, str, str]:
        return 0, json.dumps({"key": args[1], "minutes": int(args[3]), "date": args[5]}), ""

    async def have(key: str, day: str, *, tz: str = "Europe/Prague") -> int | None:
        return 45

    _stub_codehost_write_cli(monkeypatch, cli)
    monkeypatch.setattr(worklog_jira, "my_minutes_on", have)
    async with _client(_stack()) as client:
        await client.post(
            "/api/worklog/log", json={"key": "AIR-11", "minutes": 0, "date": "2026-01-05"}
        )
        prefs = (await client.get("/api/prefs")).json()
    rows = prefs["worklog_published"]
    assert len(rows) == 1
    assert rows[0]["key"] == "AIR-11" and rows[0]["before"] == 45 and rows[0]["after"] == 0
    assert rows[0]["at"]


def test_next_published_drops_entries_past_the_retention_window() -> None:
    from datetime import UTC, datetime

    from kanban_pro.core import worklog as worklog_core

    now = datetime(2026, 1, 20, tzinfo=UTC)
    current = [
        {
            "key": "A",
            "date": "2026-01-05",
            "before": 0,
            "after": 30,
            "at": "2026-01-14T00:00:00+00:00",
        },
        {
            "key": "B",
            "date": "2026-01-05",
            "before": 0,
            "after": 30,
            "at": "2026-01-01T00:00:00+00:00",
        },
        {"key": "C", "date": "2026-01-05", "before": 0, "after": 30, "at": "not a date"},
    ]
    entry = {"key": "D", "date": "2026-01-19", "before": 30, "after": 0, "at": now.isoformat()}
    out = worklog_core.next_published(current, entry, now=now)
    assert [r["key"] for r in out] == ["A", "D"]


def test_why_endpoint_serves_the_file_beside_the_session_log(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_why(tmp_path, monkeypatch))


async def _why(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    backend = _stack()
    _, card = await _seed(backend)
    monkeypatch.delenv("KANBAN_PRO_WHY_DIR", raising=False)
    async with _client(backend) as client:
        assert (await client.get(f"/api/cards/{card.id}/why")).status_code == 404
        log = tmp_path / f"{card.id}-reviewer.log"
        log.write_text("x\n")
        await backend.update_card(
            card.id,
            CardPatch(
                ext={"kanban_pro.sessions": {"reviewer": {"log": str(log), "state": "ended"}}}
            ),
        )
        (tmp_path / f"{card.id}.why.json").write_text(
            json.dumps(
                {"text": "Queued for `reviewer`.", "who": "reviewer", "at": "t", "lane": "ready"}
            )
        )
        got = (await client.get(f"/api/cards/{card.id}/why")).json()
        assert got["text"] == "Queued for `reviewer`."


def test_why_endpoint_reads_the_configured_dir_for_a_never_run_card(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    asyncio.run(_why_env(tmp_path, monkeypatch))


async def _why_env(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    backend = _stack()
    _, card = await _seed(backend)
    monkeypatch.setenv("KANBAN_PRO_WHY_DIR", str(tmp_path))
    (tmp_path / f"{card.id}.why.json").write_text(json.dumps({"text": "No role assigned."}))
    async with _client(backend) as client:
        got = (await client.get(f"/api/cards/{card.id}/why")).json()
        assert got["text"] == "No role assigned."


def test_worklog_a_mirrored_ticket_folds_into_its_copy(monkeypatch) -> None:
    asyncio.run(_worklog_mirror_fold(monkeypatch))


async def _worklog_mirror_fold(monkeypatch) -> None:
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(3)
    _stub_worklog_days(
        monkeypatch,
        {
            dates[0]: [{"ticket": "CUST-40", "kind": "ticket", "minutes": 50}],
            dates[-1]: [{"ticket": "VLM-122", "kind": "ticket", "minutes": 10}],
        },
    )
    _stub_jira_reads(
        monkeypatch,
        tickets={
            "VLM-122": _ticket("VLM-122", summary="[CUST-40] Admin export bugs"),
            "CUST-40": _ticket("CUST-40", summary="Admin export bugs"),
        },
    )
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    keys = [r["key"] for r in out["tickets"]]
    assert keys == ["VLM-122"]
    row = out["tickets"][0]
    assert row["mirrors"] == ["CUST-40"]
    assert row["tracked_minutes"] == 60
    assert row["proposal"]["minutes"] == 60
    assert row["proposal"]["date"] == dates[-1]


def test_worklog_a_customer_ticket_finds_its_copy_that_has_no_time(monkeypatch) -> None:
    asyncio.run(_worklog_copy_without_time(monkeypatch))


async def _worklog_copy_without_time(monkeypatch) -> None:
    """Time tracked only on the customer's ticket is proposed on its copy in our Jira,
    found by search — the copy need not have time of its own."""
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(3)
    _stub_worklog_days(
        monkeypatch, {dates[-1]: [{"ticket": "CUST-41", "kind": "ticket", "minutes": 50}]}
    )
    _stub_jira_reads(
        monkeypatch,
        tickets={
            "CUST-41": _ticket("CUST-41", summary="Mail templates"),
            "VLM-120": _ticket("VLM-120", summary="[CUST-41] Admin mail templates"),
        },
        copies={"CUST-41": "VLM-120"},
    )
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    assert [r["key"] for r in out["tickets"]] == ["VLM-120"]
    row = out["tickets"][0]
    assert row["mirrors"] == ["CUST-41"]
    assert row["tracked_minutes"] == 50
    assert row["proposal"] == {"minutes": 60, "date": dates[-1]}


def test_dashboard_spans_boards_and_honours_exclude() -> None:
    asyncio.run(_dashboard_spans_boards_and_honours_exclude())


async def _dashboard_spans_boards_and_honours_exclude() -> None:
    backend = _stack()
    first, running = await _seed(backend)
    second, flagged = await _seed(backend)
    plumbing = await backend.create_card(
        Card(
            title="plumbing",
            placements=[Placement(board_id=second.id, column_id=second.columns[0].id)],
        )
    )
    idle = await backend.create_card(
        Card(
            title="idle",
            placements=[Placement(board_id=first.id, column_id=first.columns[0].id)],
        )
    )
    await backend.claim_card(running.id, ttl_seconds=3600, owner="agent:worker")
    await backend.raise_attention(flagged.id, "which db?", for_actor="human:jan")
    await backend.raise_attention(plumbing.id, "runner died", kind="machinery")

    async with _client(backend) as client:
        dash = (await client.get("/api/dashboard")).json()
        assert [c["id"] for c in dash["running"]] == [running.id]
        assert dash["running"][0]["ext"]["_claim"]["owner"] == "agent:worker"
        assert dash["running"][0]["ext"]["_board"] == {"id": first.id, "name": "B"}
        assert [c["id"] for c in dash["attention"]] == [flagged.id]
        assert idle.id not in {c["id"] for c in dash["running"] + dash["attention"]}

        dash = (await client.get(f"/api/dashboard?exclude={first.id}")).json()
        assert dash["running"] == []
        assert [c["id"] for c in dash["attention"]] == [flagged.id]


def test_dashboard_leaves_out_suspended_and_retired_projects(monkeypatch, tmp_path) -> None:
    asyncio.run(_dashboard_leaves_out_suspended_and_retired_projects(monkeypatch, tmp_path))


async def _dashboard_leaves_out_suspended_and_retired_projects(monkeypatch, tmp_path) -> None:
    backend = _stack()
    live, live_card = await _seed(backend)
    suspended, suspended_card = await _seed(backend)
    retired, retired_card = await _seed(backend)
    for card in (live_card, suspended_card, retired_card):
        await backend.raise_attention(card.id, "which db?", for_actor="human:jan")
    reg = tmp_path / "projects.json"
    reg.write_text(
        json.dumps(
            {
                "projects": [
                    {"name": live.id},
                    {"name": "paused", "jira_key": suspended.id, "suspended": True},
                    {"name": "PAUSE", "suspended": True},
                    {"name": retired.id, "retired": True},
                ]
            }
        )
    )
    monkeypatch.setenv("KANBAN_PROJECTS_REGISTRY", str(reg))

    signal = await backend.create_card(
        Card(
            title="[JIRA] PAUSE-7 changed",
            placements=[Placement(board_id=live.id, column_id=live.columns[0].id)],
            ext={"estes.signal": {"ticket": "PAUSE-7"}},
        )
    )
    await backend.raise_attention(signal.id, "triage", for_actor="human:jan")

    async with _client(backend) as client:
        dash = (await client.get("/api/dashboard")).json()
        meta = (await client.get("/api/meta")).json()
    assert [c["id"] for c in dash["attention"]] == [live_card.id]
    assert meta["paused_boards"] == sorted(["paused", "PAUSE", suspended.id, retired.id])


def test_worklog_confirm_forwards_the_day_and_refuses_the_future(monkeypatch) -> None:
    """The cards' HUMAN clock counts confirmed days only, and nothing had confirmed one for a
    month; the Worklog page's button is the one path, a future day is refused before it."""
    from kanban_pro.core import worklog as worklog_core

    sent: list[str] = []
    monkeypatch.setattr(
        worklog_core,
        "confirm_day",
        lambda url, day: sent.append(day) or {"date": day, "entries": []},
    )

    async def run() -> None:
        async with _client(_stack()) as c:
            ok = (await c.post("/api/worklog/confirm", json={"date": "2026-09-24"})).json()
            assert ok["ok"] is True and sent == ["2026-09-24"]
            future = (await c.post("/api/worklog/confirm", json={"date": "2999-01-01"})).json()
            assert future["ok"] is False and "not happened" in future["reason"]
            bad = await c.post("/api/worklog/confirm", json={"date": "yesterday"})
            assert bad.status_code == 422
        assert sent == ["2026-09-24"]

    asyncio.run(run())


def test_worklog_confirm_says_why_when_the_service_is_down(monkeypatch) -> None:
    from kanban_pro.core import worklog as worklog_core

    def down(url: str, day: str) -> dict[str, object]:
        raise OSError("connection refused")

    monkeypatch.setattr(worklog_core, "confirm_day", down)

    async def run() -> None:
        async with _client(_stack()) as c:
            got = (await c.post("/api/worklog/confirm", json={"date": "2026-09-24"})).json()
            assert got["ok"] is False and "connection refused" in got["reason"]

    asyncio.run(run())


def test_a_day_the_service_holds_confirmed_is_marked_so() -> None:
    from kanban_pro.core import worklog as worklog_core

    days = worklog_core.build_days(
        ["2026-09-24", "2026-09-25"],
        {
            "2026-09-24": {"confirmed": True, "entries": []},
            "2026-09-25": {"confirmed": False, "entries": []},
        },
    )
    assert [d.confirmed for d in days] == [True, False]


def test_log_verdict_judges_jans_own_logged_against_his_own_tracked_time() -> None:
    from kanban_pro.core.worklog import log_verdict

    # a wording change estimated at ~2h, 47 min done, 2h45m logged by Jan himself: too much
    assert log_verdict(
        jira_estimate=0, our_estimate=119, tracked=47, jan_logged=165, logged_total=165
    ) == ("logged_more", 119, 119)
    # within the estimate the full estimate fits, and so does anything up to the rounded actual
    assert (
        log_verdict(
            jira_estimate=180, our_estimate=None, tracked=20, jan_logged=180, logged_total=180
        )[0]
        == "matches"
    )
    assert (
        log_verdict(
            jira_estimate=180, our_estimate=None, tracked=356, jan_logged=300, logged_total=300
        )[0]
        == "matches"
    )
    assert (
        log_verdict(
            jira_estimate=180, our_estimate=None, tracked=356, jan_logged=120, logged_total=120
        )[0]
        == "logged_less"
    )
    # no estimate: tracked rounded up to the quarter is the whole range
    assert log_verdict(
        jira_estimate=None, our_estimate=None, tracked=50, jan_logged=60, logged_total=60
    ) == ("matches", 60, 60)
    # Jira unread entirely: no verdict at all
    assert log_verdict(
        jira_estimate=90, our_estimate=None, tracked=10, jan_logged=0, logged_total=None
    ) == (None, None, None)
    # nothing tracked here (a meeting, overhead) but Jan logged something: never judged as over
    assert log_verdict(
        jira_estimate=None, our_estimate=None, tracked=0, jan_logged=28140, logged_total=28140
    ) == ("not_tracked", None, None)
    # nothing tracked and nothing logged at all: no row worth showing
    assert log_verdict(
        jira_estimate=None, our_estimate=None, tracked=0, jan_logged=0, logged_total=0
    ) == (None, None, None)
    # Jan logged this ticket before tracking began: not judged against an estimate here
    assert log_verdict(
        jira_estimate=180,
        our_estimate=None,
        tracked=20,
        jan_logged=2880,
        logged_total=2880,
        started_before_tracking=True,
    ) == ("before_tracking", None, None)


def test_worklog_judges_logged_against_all_time_tracked(monkeypatch) -> None:
    asyncio.run(_worklog_judges_logged_against_all_time_tracked(monkeypatch))


async def _worklog_judges_logged_against_all_time_tracked(monkeypatch) -> None:
    """20 min tracked in the window, 5h tracked since tracking began, Jan logged 5h himself
    that same day, estimate 3h: the window alone would call it over-logged; all time it fits."""
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(3)
    earlier = worklog_core.window_dates(90)[0]
    _stub_worklog_days(
        monkeypatch,
        {
            dates[-1]: [{"ticket": "AIR-1", "kind": "ticket", "minutes": 20}],
            earlier: [{"ticket": "AIR-1", "kind": "ticket", "minutes": 280}],
        },
    )

    _stub_jira_reads(
        monkeypatch,
        tickets={
            "AIR-1": _ticket("AIR-1", summary="long one", estimate_minutes=180, logged_minutes=300)
        },
        my_worklogs={
            "rows": [
                {
                    "key": "AIR-1",
                    "site": "example",
                    "date": earlier,
                    "minutes": 300,
                    "worklog_id": "1",
                    "comment": "",
                }
            ],
            "totals_by_day": {earlier: 300},
            "hit_keys": {"AIR-1": "example"},
        },
    )
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    assert out["tracking_start"] == earlier
    row = next(r for r in out["tickets"] if r["key"] == "AIR-1")
    assert row["tracked_minutes"] == 20
    assert row["tracked_all_minutes"] == 300
    assert row["jan_logged_minutes"] == 300
    assert row["started_before_tracking"] is False
    assert row["log_verdict"] == "matches"
    assert (row["log_low_minutes"], row["log_high_minutes"]) == (180, 300)


def test_worklog_audit_ignores_other_peoples_logged_time(monkeypatch) -> None:
    asyncio.run(_worklog_audit_ignores_other_peoples_logged_time(monkeypatch))


async def _worklog_audit_ignores_other_peoples_logged_time(monkeypatch) -> None:
    """A colleague logged hours on the same ticket: the everyone-all-time Jira total is way
    past the estimate, but Jan's own logged time (all Jira ever returns for `my_worklogs`)
    matches what he tracked — the row must read `matches`, not `logged_more`."""
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    start = worklog_core.window_dates(10)[0]
    _stub_worklog_days(
        monkeypatch,
        {start: [{"ticket": "AIR-9", "kind": "ticket", "minutes": 60}]},
    )
    _stub_jira_reads(
        monkeypatch,
        tickets={
            "AIR-9": _ticket(
                "AIR-9", summary="shared ticket", estimate_minutes=60, logged_minutes=600
            )
        },
        my_worklogs={
            "rows": [
                {
                    "key": "AIR-9",
                    "site": "example",
                    "date": start,
                    "minutes": 60,
                    "worklog_id": "1",
                    "comment": "",
                }
            ],
            "totals_by_day": {start: 60},
            "hit_keys": {"AIR-9": "example"},
        },
    )
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    row = next(r for r in out["tickets"] if r["key"] == "AIR-9")
    assert row["jira_minutes_total"] == 600  # everyone, all time — never compared against
    assert row["jan_logged_minutes"] == 60
    assert row["log_verdict"] == "matches"


def test_worklog_audit_overhead_ticket_with_no_tracking_is_not_over(monkeypatch) -> None:
    asyncio.run(_worklog_audit_overhead_ticket_with_no_tracking_is_not_over(monkeypatch))


async def _worklog_audit_overhead_ticket_with_no_tracking_is_not_over(monkeypatch) -> None:
    """A project-management ticket like AIR-2479: Jan logs meetings on it in Jira but
    worklog-pro never tracks a meeting, so tracked stays 0 — never "over", always neutral."""
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    recent = worklog_core.window_dates(3)[-1]
    _stub_worklog_days(monkeypatch, {})
    _stub_jira_reads(
        monkeypatch,
        tickets={
            "AIR-2479": _ticket(
                "AIR-2479", summary="Rezie projektu", estimate_minutes=0, logged_minutes=28140
            )
        },
        my_worklogs={
            "rows": [
                {
                    "key": "AIR-2479",
                    "site": "example",
                    "date": recent,
                    "minutes": 120,
                    "worklog_id": "1",
                    "comment": "",
                }
            ],
            "totals_by_day": {recent: 120},
            "hit_keys": {"AIR-2479": "example"},
        },
    )
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    row = next(r for r in out["tickets"] if r["key"] == "AIR-2479")
    assert row["tracked_minutes"] == 0
    assert row["tracked_all_minutes"] is None
    assert row["log_verdict"] == "not_tracked"


def test_worklog_audit_marks_tickets_started_before_tracking(monkeypatch) -> None:
    asyncio.run(_worklog_audit_marks_tickets_started_before_tracking(monkeypatch))


async def _worklog_audit_marks_tickets_started_before_tracking(monkeypatch) -> None:
    """AIR-2 has a Jira worklog of Jan's own dated well before tracking began (AIR-1's tracked
    entry sets that date), plus ongoing tracked time since — it cannot be judged against an
    estimate here, whatever the numbers say."""
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(3)
    tracking_started = dates[-1]
    before_tracking = worklog_core.window_dates(60)[0]
    _stub_worklog_days(
        monkeypatch,
        {
            tracking_started: [
                {"ticket": "AIR-1", "kind": "ticket", "minutes": 60},
                {"ticket": "AIR-2", "kind": "ticket", "minutes": 30},
            ],
        },
    )
    _stub_jira_reads(
        monkeypatch,
        tickets={
            "AIR-1": _ticket(
                "AIR-1", summary="tracked normally", estimate_minutes=60, logged_minutes=60
            ),
            "AIR-2": _ticket(
                "AIR-2", summary="already underway", estimate_minutes=60, logged_minutes=900
            ),
        },
        my_worklogs={
            "rows": [
                {
                    "key": "AIR-1",
                    "site": "example",
                    "date": tracking_started,
                    "minutes": 60,
                    "worklog_id": "1",
                    "comment": "",
                },
                {
                    "key": "AIR-2",
                    "site": "example",
                    "date": before_tracking,
                    "minutes": 900,
                    "worklog_id": "2",
                    "comment": "",
                },
            ],
            "totals_by_day": {before_tracking: 900, tracking_started: 60},
            "hit_keys": {"AIR-1": "example", "AIR-2": "example"},
        },
    )
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    assert out["tracking_start"] == tracking_started
    row = next(r for r in out["tickets"] if r["key"] == "AIR-2")
    assert row["started_before_tracking"] is True
    assert row["log_verdict"] == "before_tracking"
    other = next(r for r in out["tickets"] if r["key"] == "AIR-1")
    assert other["started_before_tracking"] is False
    assert other["log_verdict"] == "matches"


def test_worklog_never_proposes_for_a_key_jira_does_not_return(monkeypatch) -> None:
    asyncio.run(_worklog_never_proposes_for_unknown_key(monkeypatch))


async def _worklog_never_proposes_for_unknown_key(monkeypatch) -> None:
    """Tracked time on a key Jira has no ticket for (a board's own key, or text the tracker
    took for one) is shown as not loggable and never proposed."""
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(3)
    _stub_worklog_days(
        monkeypatch,
        {dates[-1]: [{"ticket": "UTF-8", "kind": "ticket", "minutes": 14}]},
    )

    _stub_jira_reads(monkeypatch, not_found=frozenset({"UTF-8"}))
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    row = next(r for r in out["tickets"] if r["key"] == "UTF-8")
    assert row["jira_unread"] == "not_found"
    assert row["proposal"] is None and row["decision"] is None
    assert out["owed_minutes"] == 0


def test_worklog_row_says_whether_the_work_is_finished(monkeypatch) -> None:
    asyncio.run(_worklog_row_says_whether_the_work_is_finished(monkeypatch))


async def _worklog_row_says_whether_the_work_is_finished(monkeypatch) -> None:
    """A proposed ticket carries Jira's status name and where its card sits on the board, so
    an unfinished ticket is visible as unfinished next to the time it proposes."""
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    board, card = await _seed(backend)
    await backend.update_card(card.id, CardPatch(title="[AIR-1] redesign"))
    await backend.move_card(card.id, board.id, board.columns[1].id, 0)
    await backend.claim_card(card.id, ttl_seconds=3600, owner="agent:worker")
    dates = worklog_core.window_dates(3)
    _stub_worklog_days(
        monkeypatch,
        {dates[-1]: [{"ticket": "AIR-1", "kind": "ticket", "minutes": 20}]},
    )

    _stub_jira_reads(
        monkeypatch,
        tickets={
            "AIR-1": _ticket(
                "AIR-1",
                estimate_minutes=180,
                status="In Progress",
                status_category="indeterminate",
            )
        },
    )
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    row = next(r for r in out["tickets"] if r["key"] == "AIR-1")
    assert row["jira_status"] == "In Progress"
    assert row["status_category"] == "indeterminate"
    assert row["cards"] == [
        {
            "id": card.id,
            "board": "B",
            "lane": "doing",
            "category": "unstarted",
            "running": True,
            "root": True,
            "customer": False,
        }
    ]


def test_worklog_row_carries_jans_own_worklogs_per_day(monkeypatch) -> None:
    asyncio.run(_worklog_row_carries_jans_own_worklogs_per_day(monkeypatch))


async def _worklog_row_carries_jans_own_worklogs_per_day(monkeypatch) -> None:
    """Two worklogs of Jan's on one day read as that day's one value — the unit log-work sets,
    and so the unit an adjustment edits."""
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(3)
    _stub_worklog_days(monkeypatch, {})
    rows = [
        {"key": "AIR-1", "date": dates[0], "minutes": 30, "comment": "first"},
        {"key": "AIR-1", "date": dates[0], "minutes": 15, "comment": "second"},
        {"key": "AIR-1", "date": dates[-1], "minutes": 60, "comment": ""},
    ]
    _stub_jira_reads(
        monkeypatch,
        my_worklogs={"rows": rows, "totals_by_day": {}, "hit_keys": {"AIR-1": "example"}},
        tickets={"AIR-1": _ticket("AIR-1", estimate_minutes=60, logged_minutes=105)},
    )
    async with _client(backend) as client:
        out = (await client.get("/api/worklog?days=3")).json()

    row = next(r for r in out["tickets"] if r["key"] == "AIR-1")
    assert row["my_worklogs"] == [
        {"date": dates[0], "minutes": 45, "comment": "first"},
        {"date": dates[-1], "minutes": 60, "comment": ""},
    ]


def test_overdue_days_count_only_loggable_time_past_the_deadline() -> None:
    from datetime import date

    from kanban_pro.core.worklog import DayBucket, overdue_days

    today = date(2026, 9, 25)
    days = [
        DayBucket(date="2026-09-22", tickets={"AIR-1": 120, "KPRO-1": 300}, logged_minutes=60),
        DayBucket(date="2026-09-23", tickets={"AIR-1": 70}, logged_minutes=60),
        DayBucket(date="2026-09-24", tickets={"AIR-1": 200}, logged_minutes=0),
        DayBucket(date="2026-09-21", tickets={"KPRO-1": 300}, logged_minutes=0),
    ]
    # 22nd: 1h short on AIR-1 (KPRO-1 is not a Jira ticket); 23rd: within the slack;
    # 24th: still inside a 1-day deadline; 21st: only non-Jira time
    got = overdue_days(days, {"AIR-1"}, 1, today)
    assert [(d.date, d.minutes) for d in got] == [("2026-09-22", 60)]
    assert overdue_days(days, {"AIR-1"}, 0, today) == []
    assert [d.date for d in overdue_days(days, {"AIR-1"}, 3, today)] == []


def test_worklog_overdue_endpoint_reads_the_summary(monkeypatch) -> None:
    asyncio.run(_worklog_overdue_endpoint(monkeypatch))


async def _worklog_overdue_endpoint(monkeypatch) -> None:
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(14)
    _stub_worklog_days(
        monkeypatch,
        {
            dates[-5]: [{"ticket": "AIR-1", "kind": "ticket", "minutes": 90}],
            dates[-5 + 1]: [{"ticket": "UTF-8", "kind": "ticket", "minutes": 90}],
        },
    )

    _stub_jira_reads(
        monkeypatch,
        tickets={"AIR-1": _ticket("AIR-1", estimate_minutes=90)},
        not_whitelisted=frozenset({"UTF-8"}),
    )
    async with _client(backend) as client:
        out = (await client.get("/api/worklog/overdue?due_days=1")).json()
        off = (await client.get("/api/worklog/overdue?due_days=0")).json()

    assert out == {"due_days": 1, "days": [{"date": dates[-5], "minutes": 90}]}
    assert off == {"due_days": 0, "days": []}


def test_worklog_overdue_says_when_jira_could_not_be_read(monkeypatch) -> None:
    asyncio.run(_worklog_overdue_jira_unreadable(monkeypatch))


async def _worklog_overdue_jira_unreadable(monkeypatch) -> None:
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(14)
    _stub_worklog_days(
        monkeypatch, {dates[-5]: [{"ticket": "AIR-1", "kind": "ticket", "minutes": 90}]}
    )
    _stub_jira_reads(monkeypatch, error="jira unreachable (ConnectError)")
    async with _client(backend) as client:
        summary = (await client.get("/api/worklog?days=14")).json()
        out = (await client.get("/api/worklog/overdue?due_days=1&fresh=true")).json()

    assert summary["jira_error"] == "jira unreachable (ConnectError)"
    assert out == {"due_days": 1, "days": [], "jira_error": "jira unreachable (ConnectError)"}


def test_worklog_skipped_ticket_proposes_only_time_tracked_since(monkeypatch) -> None:
    asyncio.run(_worklog_skipped_ticket(monkeypatch))


async def _worklog_skipped_ticket(monkeypatch) -> None:
    from kanban_pro.core import worklog as worklog_core

    backend = _stack()
    dates = worklog_core.window_dates(3)

    _stub_jira_reads(monkeypatch, tickets={"AIR-1": _ticket("AIR-1", estimate_minutes=30)})
    _stub_worklog_days(
        monkeypatch, {dates[-2]: [{"ticket": "AIR-1", "kind": "ticket", "minutes": 60}]}
    )
    async with _client(backend) as client:
        before = (await client.get("/api/worklog?days=3")).json()
        await client.put(
            "/api/prefs/worklog_skipped",
            json={"AIR-1": {"tracked": 60, "logged": 0, "date": dates[-2]}},
        )
        skipped = (await client.get("/api/worklog?days=3")).json()
        overdue = (await client.get("/api/worklog/overdue?due_days=0")).json()

        _stub_worklog_days(
            monkeypatch,
            {
                dates[-2]: [{"ticket": "AIR-1", "kind": "ticket", "minutes": 60}],
                dates[-1]: [{"ticket": "AIR-1", "kind": "ticket", "minutes": 20}],
            },
        )
        later = (await client.get("/api/worklog?days=3")).json()

    assert before["tickets"][0]["needs_decision"] is True
    row = skipped["tickets"][0]
    assert row["skipped"] is True and row["skipped_on"] == dates[-2]
    assert row["proposal"] is None and row["decision"] is None
    assert skipped["owed_minutes"] == 0 and skipped["needs_decision_count"] == 0
    assert overdue["days"] == []
    row = later["tickets"][0]
    assert row["skipped"] is False and row["skipped_on"] == dates[-2]
    assert row["proposal"] == {"minutes": 30, "date": dates[-1]}
    assert row["decision"] is None


def test_worklog_jira_caches_my_worklogs_until_fresh(monkeypatch) -> None:
    asyncio.run(_worklog_jira_caches_my_worklogs_until_fresh(monkeypatch))


async def _worklog_jira_caches_my_worklogs_until_fresh(monkeypatch) -> None:
    """A second `/api/worklog` load inside the TTL must not re-read Jira at all; `fresh=true`
    must."""
    from kanban_pro.core import worklog_jira

    worklog_jira.invalidate()
    calls = 0

    async def fake_fetch(date_from: str, date_to: str, tz: str) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"rows": [], "totals_by_day": {}, "hit_keys": {}}

    monkeypatch.setattr(worklog_jira, "_fetch_my_worklogs", fake_fetch)
    try:
        await worklog_jira.cached_my_worklogs("2026-01-01", "2026-01-03")
        await worklog_jira.cached_my_worklogs("2026-01-01", "2026-01-03")
        assert calls == 1

        await worklog_jira.cached_my_worklogs("2026-01-01", "2026-01-03", fresh=True)
        assert calls == 2
    finally:
        worklog_jira.invalidate()


def test_worklog_jira_caches_ticket_lookup_until_fresh(monkeypatch) -> None:
    asyncio.run(_worklog_jira_caches_ticket_lookup_until_fresh(monkeypatch))


async def _worklog_jira_caches_ticket_lookup_until_fresh(monkeypatch) -> None:
    """A second `cached_ticket_lookup` read inside the TTL must not re-read Jira at all;
    `fresh=true` must."""
    from kanban_pro.adapters.jira.client import JiraSite
    from kanban_pro.core import worklog_jira

    worklog_jira.invalidate()
    site = JiraSite(base_url="https://example.atlassian.net", project_keys=["AIR"])
    calls = 0

    class _FakeClient:
        async def issue(self, key: str, *, fields: str) -> dict[str, object]:
            nonlocal calls
            calls += 1
            return {"fields": {"summary": "x", "status": {}, "timetracking": {}}}

    monkeypatch.setattr(worklog_jira, "_site_for_key", lambda key: site)
    monkeypatch.setattr(worklog_jira, "_client_for", lambda s: _FakeClient())
    try:
        await worklog_jira.cached_ticket_lookup("AIR-1")
        await worklog_jira.cached_ticket_lookup("AIR-1")
        assert calls == 1

        await worklog_jira.cached_ticket_lookup("AIR-1", fresh=True)
        assert calls == 2
    finally:
        worklog_jira.invalidate()


def _serve_worklog(body: dict) -> tuple[str, object]:
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}", server


def test_jan_minutes_are_reread_and_say_when_the_worklog_is_down(monkeypatch) -> None:
    asyncio.run(_jan_minutes(monkeypatch))


async def _jan_minutes(monkeypatch) -> None:
    monkeypatch.setenv("KANBAN_WORKLOG_URL", "http://127.0.0.1:9")
    async with _client(_stack()) as c:
        down = (await c.get("/api/jan-minutes")).json()
        meta = (await c.get("/api/meta")).json()
        assert down == {"reachable": False, "minutes": {}}
        assert meta["jan_minutes_reachable"] is False

        url, server = _serve_worklog({"VLM-126": {"confirmed": 0, "total": 85}})
        monkeypatch.setenv("KANBAN_WORKLOG_URL", url)
        try:
            up = (await c.get("/api/jan-minutes")).json()
        finally:
            server.shutdown()
    assert up == {"reachable": True, "minutes": {"VLM-126": {"confirmed": 0, "total": 85}}}
