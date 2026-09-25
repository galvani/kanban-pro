"""The chat send, end to end: what the agent actually receives when Jan types.

The note itself is `test_chat_open_question`; this is the wiring — that it reaches the
message the agent is handed, on every message rather than only the first. A stub stands in
for the agent's opencode and records what was delivered.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.api import create_app
from kanban_pro.core import AugmentingBackend, ChangeLog, RecordingBackend
from kanban_pro.domain import Board, Card, Column, Placement

DELIVERED: list[str] = []
STAMP_MS = 1758788220000


class _Opencode(BaseHTTPRequestHandler):
    def log_message(self, *a):  # noqa: A002 — silence the stub's stderr
        pass

    def _json(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # "the session exists", and a history that GROWS with what was delivered — a second
        # send must see a used session, which is what makes the pin stop riding and the
        # question keep riding.
        if not self.path.endswith("/message"):
            return self._json({"id": "ses_stub"})
        self._json(
            [
                {
                    "info": {"role": "user", "time": {"created": STAMP_MS}},
                    "parts": [{"type": "text", "text": t}],
                }
                for t in DELIVERED
            ]
        )

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        sent = json.loads(raw or b"{}")
        DELIVERED.append(
            "\n\n".join(
                part.get("text", "")
                for part in (sent.get("parts") or [])
                if isinstance(part, dict) and part.get("type") == "text"
            )
        )
        self._json({"ok": True})


@pytest.fixture
def opencode(monkeypatch):
    DELIVERED.clear()
    server = HTTPServer(("127.0.0.1", 0), _Opencode)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("KANBAN_VERDE_OPENCODE", f"http://127.0.0.1:{server.server_port}")
    yield DELIVERED
    server.shutdown()


async def _seed(backend, questions):
    board = await backend.create_board(Board(name="B", columns=[Column(name="todo")]))
    return await backend.create_card(
        Card(
            title="[DESIGNDEV-40] Admin",
            placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
            ext={
                "verde.chat": {"session": "ses_stub"},
                "work_report": {"questions": questions},
            },
        )
    )


async def _send(backend, card_id, text):
    app = create_app(backend=backend, profile="memory", actor="human:jan")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        r = await client.post(f"/api/verde/chat/{card_id}", json={"text": text})
    assert r.status_code == 200, r.text
    before = len(DELIVERED) - 1
    for _ in range(100):  # the send hands off to a task; wait for the stub to record it
        if len(DELIVERED) > before + 1:
            return DELIVERED[-1]
        await asyncio.sleep(0.02)
    raise AssertionError("nothing was delivered")


def test_the_open_question_reaches_the_message_the_agent_is_handed(opencode) -> None:
    backend = RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "human:jan")

    async def go():
        card = await _seed(backend, [{"id": "q1", "status": "open", "text": "Build it now?"}])
        return await _send(backend, card.id, "yes do it")

    body = asyncio.run(go())
    assert "q1: Build it now?" in body
    assert "answer_work_report_question" in body
    assert body.rstrip().endswith("yes do it"), "Jan's own words stay last"
    assert "pinned to kanban card" in body, "the pin still rides the first message"


def test_a_card_with_no_open_question_delivers_jan_s_words_alone(opencode) -> None:
    backend = RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "human:jan")

    async def go():
        card = await _seed(backend, [{"id": "q1", "status": "answered", "text": "Build it?"}])
        return await _send(backend, card.id, "what is the status?")

    body = asyncio.run(go())
    assert "waiting on Jan" not in body and "answer_work_report_question" not in body
    assert body.rstrip().endswith("what is the status?")


def test_the_question_rides_the_second_message_though_the_pin_does_not(opencode) -> None:
    """The pin was the only thing ever injected and it rides the first message alone, so
    every later message — where the answer to a question actually arrives — was bare."""
    backend = RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "human:jan")

    async def go():
        card = await _seed(backend, [{"id": "q1", "status": "open", "text": "Build it now?"}])
        first = await _send(backend, card.id, "what do you need from me?")
        return first, await _send(backend, card.id, "yes do it")

    first, second = asyncio.run(go())
    assert "pinned to kanban card" in first and "pinned to kanban card" not in second
    assert "q1: Build it now?" in second
    assert second.rstrip().endswith("yes do it")


def test_history_shows_jan_his_own_words_not_the_note(opencode) -> None:
    backend = RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "human:jan")

    async def go():
        card = await _seed(backend, [{"id": "q1", "status": "open", "text": "Build it now?"}])
        await _send(backend, card.id, "hello")
        await _send(backend, card.id, "yes do it")
        app = create_app(backend=backend, profile="memory", actor="human:jan")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return (await client.get(f"/api/verde/chat/{card.id}")).json()["messages"]

    messages = asyncio.run(go())
    assert [m["text"] for m in messages] == ["hello", "yes do it"]
    assert [m["role"] for m in messages] == ["user", "user"]
    # when he asked, so a thread reopened weeks later can say so
    assert [m["at"] for m in messages] == [
        datetime.fromtimestamp(STAMP_MS / 1000, UTC).isoformat()
    ] * 2


def test_the_worklog_thread_hands_verde_the_rows_and_the_rule(
    opencode, tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("KANBAN_WORKLOG_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("KANBAN_CODEHOST_CLI", "/bin/false")
    (tmp_path / "kanban-pro").mkdir()
    (tmp_path / "kanban-pro" / "verde-worklog-chat.json").write_text('{"session": "ses_stub"}')
    backend = RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "human:jan")

    async def go():
        app = create_app(backend=backend, profile="memory", actor="human:jan")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            r = await client.post(
                "/api/verde/chat/worklog", json={"text": "why this much?", "worklog_days": 7}
            )
            assert r.status_code == 200, r.text
            for _ in range(100):
                if DELIVERED:
                    break
                await asyncio.sleep(0.02)
            history = (await client.get("/api/verde/chat/worklog")).json()["messages"]
        return DELIVERED[-1], history

    body, history = asyncio.run(go())
    assert body.startswith("[worklog view, ")
    assert "(7d)" in body
    assert "Proposal rule" in body, "the rule the proposal follows rides along"
    assert body.rstrip().endswith("why this much?"), "Jan's own words stay last"
    assert (tmp_path / "kanban-pro" / "verde-board-chat.json").exists() is False
    assert history[-1]["text"] == "why this much?", "the note is verde's, not re-shown to Jan"
