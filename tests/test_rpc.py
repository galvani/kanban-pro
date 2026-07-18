"""The /rpc service surface — the one write path in server mode.

These assert the properties the architecture depends on (docs/server-mode-plan.md):
the surface is the SERVICE not the port, only registered tools are reachable, a
multi-step core operation happens in ONE call, and the error taxonomy survives the
process boundary. If any of these stop holding, server mode is unsound.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.api import create_app
from kanban_pro.core import AugmentingBackend, ChangeLog, RecordingBackend


@pytest.fixture
def client() -> TestClient:
    backend = RecordingBackend(AugmentingBackend(MemoryBackend()), ChangeLog(), "agent:test")
    return TestClient(create_app(backend=backend))


def call(client: TestClient, method: str, **params: object) -> dict:
    return client.post("/rpc", json={"method": method, "params": params}).json()


def make_board(client: TestClient) -> tuple[str, str]:
    board = call(client, "create_board", board={"name": "B", "columns": [{"name": "todo"}]})
    board = board["result"]
    return board["id"], board["columns"][0]["id"]


def test_a_domain_model_round_trips_through_the_wire(client: TestClient) -> None:
    board_id, column_id = make_board(client)
    got = call(client, "get_board", board_id=board_id)["result"]
    assert got["name"] == "B"
    assert got["columns"][0]["id"] == column_id


def test_a_model_param_is_coerced_from_json(client: TestClient) -> None:
    """`create_card` takes a Card; the wire carries a dict. validate_call bridges it."""
    board_id, column_id = make_board(client)
    card = call(
        client,
        "create_card",
        card={"title": "C", "placements": [{"board_id": board_id, "column_id": column_id}]},
    )["result"]
    assert card["title"] == "C"
    assert call(client, "get_card", card_id=card["id"])["result"]["id"] == card["id"]


def test_the_error_taxonomy_survives_the_boundary(client: TestClient) -> None:
    """A NotFound in the server must arrive as not_found, not as an opaque 500."""
    response = client.post("/rpc", json={"method": "get_card", "params": {"card_id": "nope"}})
    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_only_registered_tools_are_reachable(client: TestClient) -> None:
    """The allowlist is the tool registry, so module internals are not callable.

    `_get_backend` and `configure` are real module attributes; if the dispatch were a bare
    getattr they would be invocable over HTTP.
    """
    for method in ("_get_backend", "configure", "main", "__import__"):
        response = client.post("/rpc", json={"method": method, "params": {}})
        assert response.status_code == 404, f"{method} was reachable"
        assert response.json()["error"] == "not_found"


def test_a_multi_step_core_operation_is_one_call(client: TestClient) -> None:
    """declare_checks is get_card -> mutate -> save. Over a PORT-shaped rpc that would be two
    round trips with the audit §2.1 race spanning the network; as a service call it is one."""
    board_id, column_id = make_board(client)
    card = call(
        client,
        "create_card",
        card={"title": "C", "placements": [{"board_id": board_id, "column_id": column_id}]},
    )["result"]

    declared = call(
        client,
        "declare_checks",
        card_id=card["id"],
        checks=[{"key": "browser-verify", "text": "render the page"}],
    )["result"]
    assert [c["key"] for c in declared["checks"]] == ["browser-verify"]

    resolved = call(
        client,
        "record_check_result",
        card_id=card["id"],
        key="browser-verify",
        status="passed",
        evidence="no hydration warning",
    )["result"]
    assert resolved["checks"][0]["status"] == "passed"


def test_the_guard_holds_over_rpc_too(client: TestClient) -> None:
    """The write path that audit §1.1 walked around. /rpc must not become the new bypass."""
    board_id, column_id = make_board(client)
    card = call(
        client,
        "create_card",
        card={"title": "C", "placements": [{"board_id": board_id, "column_id": column_id}]},
    )["result"]
    call(client, "declare_checks", card_id=card["id"], checks=[{"key": "k", "text": "verify"}])

    response = client.post(
        "/rpc",
        json={"method": "update_card", "params": {"card_id": card["id"], "patch": {"checks": []}}},
    )
    assert response.status_code != 200
    assert call(client, "get_card", card_id=card["id"])["result"]["checks"][0]["key"] == "k"
