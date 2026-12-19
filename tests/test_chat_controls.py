"""Abort and clear on the verde chat: what each tells opencode and what each forgets."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.api import create_app
from kanban_pro.core import AugmentingBackend, ChangeLog, RecordingBackend
from kanban_pro.domain import Board, Card, Column, Placement

POSTS: list[tuple[str, dict]] = []
HISTORY: list[dict] = []


class _Opencode(BaseHTTPRequestHandler):
    def log_message(self, *a):  # noqa: A002
        pass

    def _json(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._json(HISTORY if self.path.endswith("/message") else {"id": "ses_old"})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        POSTS.append((self.path, json.loads(raw or b"{}")))
        if self.path == "/session":
            return self._json({"id": "ses_new"})
        if self.path.endswith("/message"):
            HISTORY.append({"info": {"role": "user"}, "parts": [{"type": "text", "text": "x"}]})
        self._json(True)


@pytest.fixture
def opencode(monkeypatch, tmp_path):
    POSTS.clear()
    HISTORY.clear()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    server = HTTPServer(("127.0.0.1", 0), _Opencode)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("KANBAN_VERDE_OPENCODE", f"http://127.0.0.1:{server.server_port}")
    yield
    server.shutdown()


def _backend():
    return RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "human:jan")


async def _card(backend):
    board = await backend.create_board(Board(name="B", columns=[Column(name="todo")]))
    return await backend.create_card(
        Card(
            title="Admin",
            placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
            ext={"verde.chat": {"session": "ses_old"}},
        )
    )


def _client(backend):
    app = create_app(backend=backend, profile="memory", actor="human:jan")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def test_abort_posts_to_the_session_and_frees_the_turn(opencode) -> None:
    async def go():
        backend = _backend()
        card = await _card(backend)
        async with _client(backend) as c:
            await c.post(f"/api/verde/chat/{card.id}", json={"text": "go"})
            r = await c.post(f"/api/verde/chat/{card.id}/abort")
            again = await c.post(f"/api/verde/chat/{card.id}", json={"text": "again"})
        return r, again

    r, again = asyncio.run(go())
    assert r.status_code == 200 and r.json()["aborted"] is True
    assert ("/session/ses_old/abort", {}) in POSTS
    assert again.status_code == 200, "an aborted turn no longer blocks the next send"


def test_abort_with_opencode_down_is_an_honest_502(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("KANBAN_VERDE_OPENCODE", "http://127.0.0.1:1")

    async def go():
        backend = _backend()
        card = await _card(backend)
        async with _client(backend) as c:
            return await c.post(f"/api/verde/chat/{card.id}/abort")

    r = asyncio.run(go())
    assert r.status_code == 502 and "not reachable" in r.json()["message"]


def test_clear_drops_the_card_pointer_and_the_next_send_repins(opencode) -> None:
    async def go():
        backend = _backend()
        card = await _card(backend)
        async with _client(backend) as c:
            r = await c.post(f"/api/verde/chat/{card.id}/clear")
            kept = (await backend.get_card(card.id)).ext
            await c.post(f"/api/verde/chat/{card.id}", json={"text": "fresh start"})
            for _ in range(100):
                if any(p.endswith("/message") for p, _ in POSTS):
                    break
                await asyncio.sleep(0.02)
            after = (await backend.get_card(card.id)).ext
        return r, kept, after

    r, kept, after = asyncio.run(go())
    assert r.json()["cleared"] is True and "verde.chat" not in kept
    sent = next(b for p, b in POSTS if p == "/session/ses_new/message")
    assert "pinned to kanban card" in sent["parts"][0]["text"]
    assert after["verde.chat"]["session"] == "ses_new"


def test_clear_removes_a_view_thread_file(opencode, tmp_path) -> None:
    state = tmp_path / "kanban-pro"
    state.mkdir()
    (state / "verde-worklog-chat.json").write_text('{"session": "ses_old"}')

    async def go():
        async with _client(_backend()) as c:
            return await c.post("/api/verde/chat/worklog/clear")

    r = asyncio.run(go())
    assert r.json()["cleared"] is True
    assert not (state / "verde-worklog-chat.json").exists()
    assert ("/session/ses_old/abort", {}) in POSTS
