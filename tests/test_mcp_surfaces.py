"""The worker and planner surfaces: what each lists, what each says on connect, and that a
keyed HTTP server serves all of them from one process behind the same key guard."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import pytest
from mcp.server.transport_security import TransportSecuritySettings
from starlette.testclient import TestClient

import kanban_pro.mcp as kmcp
from kanban_pro.auth import KeyRing, PrincipalMiddleware, issue_key

FULL = {t.name for t in asyncio.run(kmcp.mcp.list_tools())}


def _tools(name: str) -> set[str]:
    return {t.name for t in asyncio.run(kmcp.surface_server(name).list_tools())}


def test_every_surface_names_only_registered_tools() -> None:
    for name, spec in kmcp.SURFACES.items():
        assert spec.tools is None or spec.tools <= FULL, name


@pytest.mark.parametrize("name", ["worker", "planner"])
def test_a_trimmed_surface_lists_its_set_and_leaves_the_module_instance_whole(name: str) -> None:
    spec = kmcp.SURFACES[name]
    assert _tools(name) == spec.tools
    assert spec.tools is not None and spec.tools < FULL
    assert kmcp.surface_server(name).instructions == spec.instructions
    trimmed = kmcp.surface_server(name)._tool_manager._tools
    assert all(trimmed[n] is kmcp.mcp._tool_manager._tools[n] for n in trimmed)
    assert {t.name for t in asyncio.run(kmcp.mcp.list_tools())} == FULL
    assert kmcp.mcp.instructions == kmcp.INSTRUCTIONS
    assert kmcp.surface_server(name)._resource_manager is kmcp.mcp._resource_manager


def test_full_is_the_module_instance() -> None:
    assert kmcp.surface_server("full") is kmcp.mcp


def test_planner_is_worker_plus_minting_and_no_board_management() -> None:
    assert kmcp.PLANNER_TOOLS == kmcp.WORKER_TOOLS | {
        "create_card",
        "declare_checks",
        "add_relation",
    }
    assert not kmcp.PLANNER_TOOLS & {
        "create_board", "update_board", "delete_board", "create_column", "update_column",
        "delete_column", "set_flow", "set_transitions", "set_route", "clear_flow",
        "init_board", "set_check_gate", "delete_card", "archive_card", "retract_check",
        "set_board_instructions", "add_placement", "remove_placement", "copy_card",
    }  # fmt: skip


@pytest.mark.parametrize("name", ["full", "worker", "planner"])
def test_every_surface_carries_the_shared_rules(name: str) -> None:
    text = kmcp.SURFACES[name].instructions
    assert kmcp._CHECKS in text and kmcp._ASKING in text
    for rule in (
        "line beginning `$ `",
        "Do NOT run something cheaper",
        "`questions[]` item in the work report",
        "answer_work_report_question",
        "`block` (default)",
        "`warn`",
        "`info`",
        "auto_clear_attention_columns",
        "`plan`,\n  `findings`, `checks`, `verdict`, `handoff`",
        "NARRATIVE ONLY",
        'Never rewrite `ext["work_report"]`',
        "`attention.raised`",
    ):
        assert rule in text, (name, rule)


@pytest.mark.parametrize("name", ["worker", "planner"])
def test_a_trimmed_surface_only_tells_an_agent_to_call_what_it_lists(name: str) -> None:
    spec = kmcp.SURFACES[name]
    assert spec.tools is not None
    named = set(re.findall(r"`([a-z_]+)(?:\(|`)", spec.instructions)) & FULL
    # The checks rules say who DECLARES a check; a worker records against it and never calls it.
    mentioned_not_called = {"declare_checks"} if name == "worker" else set()
    assert named - mentioned_not_called <= spec.tools


def test_the_trimmed_texts_are_a_fraction_of_the_full_one() -> None:
    assert len(kmcp.WORKER_INSTRUCTIONS) < 0.65 * len(kmcp.INSTRUCTIONS)
    assert len(kmcp.PLANNER_INSTRUCTIONS) < 0.7 * len(kmcp.INSTRUCTIONS)


def test_http_refuses_a_stdio_surface_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "sys.argv", ["kanban-pro-mcp", "--http", "--actor", "agent:x", "--surface", "worker"]
    )
    with pytest.raises(SystemExit) as exc:
        kmcp.main()
    assert exc.value.code == 2


# ── one keyed process, every surface ─────────────────────────────────────────────────

ACCEPT = "application/json, text/event-stream"


def _ring() -> tuple[KeyRing, str, str]:
    admin = issue_key("jan", "human:jan", None, None, None)
    worker = issue_key(
        "reviewer", "verde:reviewer", None, ["b1"], {"b1": ["add_comment", "update_card"]}
    )
    ring = KeyRing.loads(admin + "\n" + worker, "test")
    tokens = {p.actor: t for t, p in ring._by_token.items()}
    return ring, tokens["human:jan"], tokens["verde:reviewer"]


def _payload(response: Any) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    if response.headers["content-type"].startswith("application/json"):
        body: dict[str, Any] = response.json()
        return body
    data = [ln[5:].strip() for ln in response.text.splitlines() if ln.startswith("data:")]
    body = json.loads(data[-1])
    return body


class _Session:
    def __init__(self, client: TestClient, path: str, token: str) -> None:
        self.client, self.path = client, path
        self.headers = {"Authorization": f"Bearer {token}", "Accept": ACCEPT}
        self._id = 0
        init = self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        )
        self.instructions = init["result"].get("instructions")
        self.client.post(
            self.path,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=self.headers,
        )

    def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._id += 1
        response = self.client.post(
            self.path,
            json={"jsonrpc": "2.0", "id": self._id, "method": method, "params": params},
            headers=self.headers,
        )
        if sid := response.headers.get("mcp-session-id"):
            self.headers["mcp-session-id"] = sid
        return _payload(response)

    def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        result: dict[str, Any] = self.rpc("tools/call", {"name": tool, "arguments": arguments})[
            "result"
        ]
        return result


@pytest.fixture
def keyed(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps({"projects": [{"name": "b1"}]}))
    monkeypatch.setenv("KANBAN_PROJECTS_REGISTRY", str(registry))
    ring, admin, worker = _ring()
    kmcp.configure(None, "memory", keyed=True)
    security = TransportSecuritySettings(allowed_hosts=["testserver"], allowed_origins=[])
    app = PrincipalMiddleware(kmcp.http_app(security), ring)
    try:
        with TestClient(app) as client:
            yield client, admin, worker
    finally:
        kmcp.configure(None)


def test_lite_without_a_key_is_refused(keyed: Any) -> None:
    client, _, _ = keyed
    for path in ("/mcp-lite", "/mcp-planner", "/mcp"):
        response = client.post(path, json={}, headers={"Accept": ACCEPT})
        assert response.status_code == 401, path
        response = client.post(
            path, json={}, headers={"Accept": ACCEPT, "Authorization": "Bearer kp_" + "x" * 40}
        )
        assert response.status_code == 401, path


def test_one_process_serves_each_surface_and_the_key_names_the_writer(keyed: Any) -> None:
    client, admin, worker = keyed
    full = _Session(client, "/mcp", admin)
    assert full.instructions == kmcp.INSTRUCTIONS
    board = json.loads(
        full.call("create_board", board={"id": "b1", "name": "b1", "columns": [{"name": "todo"}]})[
            "content"
        ][0]["text"]
    )
    card = json.loads(
        full.call(
            "create_card",
            card={
                "title": "c",
                "placements": [{"board_id": "b1", "column_id": board["columns"][0]["id"]}],
            },
        )["content"][0]["text"]
    )

    lite = _Session(client, "/mcp-lite", worker)
    assert lite.instructions == kmcp.WORKER_INSTRUCTIONS
    listed = {t["name"] for t in lite.rpc("tools/list", {})["result"]["tools"]}
    assert listed == kmcp.WORKER_TOOLS

    comment = lite.call("add_comment", card_id=card["id"], body="from lite")
    assert not comment.get("isError"), comment
    assert json.loads(comment["content"][0]["text"])["author"] == "verde:reviewer"

    hidden = lite.call("create_card", card={"title": "x", "placements": []})
    assert hidden.get("isError") and "Unknown tool" in hidden["content"][0]["text"]

    planner = _Session(client, "/mcp-planner", worker)
    assert planner.instructions == kmcp.PLANNER_INSTRUCTIONS
    walled = planner.call(
        "create_card",
        card={
            "title": "x",
            "placements": [{"board_id": "b1", "column_id": board["columns"][0]["id"]}],
        },
    )
    assert walled.get("isError")
    assert "refusing 'create_card'" in walled["content"][0]["text"]
