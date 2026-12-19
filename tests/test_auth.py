"""API keys: the key IS the identity (kanban_pro.auth).

The properties these hold are the ones the feature is worth having for:

- auth on means the key is REQUIRED — every path, with no exemptions;
- a key that grants no board reaches NO board (never every board);
- the actor stamped on a write is the KEY's, not the server's flag, so one process can
  serve several agents without the change-log losing its meaning;
- a key's board scope is enforced on writes AND reads, including the change feed;
- and none of it is on unless a keyfile is configured — the unauthenticated localhost
  board must behave exactly as it did.

The last one is not a nicety. Auth here is opt-in, so the OFF path is the one almost
every existing deployment runs.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from kanban_pro.api import create_app
from kanban_pro.auth import (
    COOKIE_NAME,
    KEYS_CONTENT_ENV,
    KeyRing,
    KeyRingError,
    Principal,
    issue_key,
)

JAN = "kp_" + "j" * 40
VERDE = "kp_" + "v" * 40
READER = "kp_" + "r" * 40

KEYFILE = f"""
[keys.jan]
token = "{JAN}"
actor = "human:jan"
write = ["*"]

[keys.verde]
token = "{VERDE}"
actor = "agent:verde"
write = ["verde"]
read = ["shared"]

[keys.reader]
token = "{READER}"
actor = "agent:reader"
read = ["shared"]
"""


def write_keyfile(tmp_path, body: str = KEYFILE):
    path = tmp_path / "keys.toml"
    path.write_text(body)
    path.chmod(0o600)
    return path


@pytest.fixture
def keyring(tmp_path) -> KeyRing:
    return KeyRing.load(write_keyfile(tmp_path))


@pytest.fixture
def client(keyring: KeyRing, tmp_path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """A keyed server on the ephemeral memory profile, with the `verde` board registered so
    agents may write to it.

    No `backend=` on purpose: with keys there is no single backend for the process, and
    passing one would test a wiring the real server never uses.
    """
    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps({"projects": [{"name": "verde"}]}))
    monkeypatch.setenv("KANBAN_PROJECTS_REGISTRY", str(registry))
    return TestClient(create_app(profile="memory", keyring=keyring))


def call(client: TestClient, token: str | None, method: str, **params: object):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post("/rpc", json={"method": method, "params": params}, headers=headers)


def make_board(client: TestClient, token: str, board_id: str) -> str:
    """A board with one column, created by an unconfined key."""
    response = call(
        client,
        token,
        "create_board",
        board={"id": board_id, "name": board_id, "columns": [{"name": "todo"}]},
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]["columns"][0]["id"]


def make_card(client: TestClient, token: str, board_id: str, column_id: str, title: str):
    return call(
        client,
        token,
        "create_card",
        card={"title": title, "placements": [{"board_id": board_id, "column_id": column_id}]},
    )


# ── the keyfile ─────────────────────────────────────────────────────────────────


def test_a_key_carries_actor_and_both_board_sets(keyring: KeyRing) -> None:
    verde = keyring.resolve(VERDE)
    assert verde == Principal("verde", "agent:verde", frozenset({"verde"}), frozenset({"shared"}))
    # `*` is the ONE way to be unconfined, and it had to be typed out.
    assert keyring.resolve(JAN) == Principal("jan", "human:jan", None, None)
    # `read` alone is a read-only key: confined (not None) with nothing writable.
    assert keyring.resolve(READER).write_boards == frozenset()


def test_an_unknown_or_missing_token_resolves_to_nobody(keyring: KeyRing) -> None:
    assert keyring.resolve("kp_" + "x" * 40) is None
    assert keyring.resolve(None) is None
    assert keyring.resolve("") is None
    # A prefix of a real key is not a real key.
    assert keyring.resolve(VERDE[:-1]) is None


def test_a_world_readable_keyfile_is_refused(tmp_path) -> None:
    path = write_keyfile(tmp_path)
    path.chmod(0o644)
    with pytest.raises(KeyRingError, match="readable by group/other"):
        KeyRing.load(path)


@pytest.mark.parametrize(
    ("body", "match"),
    [
        (f'[keys.a]\ntoken = "{JAN}"\nactor = "reviewer"', "kind:name"),
        (f'[keys.a]\ntoken = "{JAN}"', "kind:name"),
        ('[keys.a]\ntoken = "short"\nactor = "human:jan"', "at least"),
        (f'[keys.a]\ntoken = "{JAN}"\nactor = "human:jan"\nwrites = ["b"]', "unknown field"),
        (f'[keys.a]\ntoken = "{JAN}"\nactor = "human:jan"\nwrite = "b"', "list of board ids"),
        ("[other]\nx = 1", "no \\[keys"),
    ],
)
def test_a_keyfile_that_would_mislead_is_refused_at_load(tmp_path, body: str, match: str) -> None:
    """Every one of these would otherwise surface as a puzzling refusal much later — an
    off-convention actor as "reads work, writes don't", a typo'd `writes` as a key that
    looks confined in the file and is not."""
    with pytest.raises(KeyRingError, match=match):
        KeyRing.load(write_keyfile(tmp_path, body))


def test_two_keys_sharing_a_token_are_refused(tmp_path) -> None:
    body = (
        f'[keys.a]\ntoken = "{JAN}"\nactor = "human:jan"\n'
        f'[keys.b]\ntoken = "{JAN}"\nactor = "agent:verde"'
    )
    with pytest.raises(KeyRingError, match="share a token"):
        KeyRing.load(write_keyfile(tmp_path, body))


# ── the gate ────────────────────────────────────────────────────────────────────


def test_without_a_key_nothing_is_reachable(client: TestClient) -> None:
    assert call(client, None, "list_boards").status_code == 401
    assert client.get("/api/boards").status_code == 401
    assert client.get("/api/meta").status_code == 401
    assert client.get("/api/changes").status_code == 401


def test_an_unknown_key_is_refused(client: TestClient) -> None:
    response = call(client, "kp_" + "x" * 40, "list_boards")
    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"


def test_auth_on_means_the_key_is_required_everywhere(client: TestClient) -> None:
    """No exemptions. An exemption list is a second, quieter policy that has to be kept in
    step with the first, and its failure is a route reachable without a key while the server
    reports auth enabled. The board page is not special."""
    for path in ("/", "/api/docs", "/api/openapi.json", "/agents/line/worker.svg", "/favicon.ico"):
        assert client.get(path).status_code == 401, f"{path} was reachable without a key"


def test_the_browser_bootstraps_a_cookie_from_the_key_in_the_url(client: TestClient) -> None:
    """The one concession to the browser, and it is not an exemption: `?key=` is a way of
    PRESENTING the key, checked exactly like a header. A navigation cannot set a header."""
    landing = client.get(f"/?key={JAN}", follow_redirects=False)
    assert landing.status_code == 303
    assert landing.headers["location"] == "/"  # the token must not stay in the address bar
    assert client.cookies[COOKIE_NAME] == JAN
    # and the cookie alone now authenticates the page's own fetches
    assert client.get("/api/meta").json()["actor"] == "human:jan"


def test_a_bad_key_in_the_url_sets_no_cookie(client: TestClient) -> None:
    assert client.get(f"/?key={'kp_' + 'x' * 40}", follow_redirects=False).status_code == 401
    assert COOKIE_NAME not in client.cookies


# ── the key IS the identity ─────────────────────────────────────────────────────


def test_the_write_is_stamped_with_the_keys_actor(client: TestClient) -> None:
    column_id = make_board(client, JAN, "shared")
    card = make_card(client, JAN, "shared", column_id, "by jan").json()["result"]
    events = client.get(
        f"/api/cards/{card['id']}/activity", headers={"Authorization": f"Bearer {JAN}"}
    ).json()
    assert {e["actor"] for e in events} == {"human:jan"}


def test_one_process_serves_two_identities_without_confusing_them(client: TestClient) -> None:
    """The property that makes a shared server possible at all. Before keys the actor was
    bound once at backend construction, so a second client on the same port wrote under the
    first one's name — the change-log looked audited and named the wrong agent."""
    column_id = make_board(client, JAN, "verde")
    jan_card = make_card(client, JAN, "verde", column_id, "jan's").json()["result"]
    verde_card = make_card(client, VERDE, "verde", column_id, "verde's").json()["result"]

    def actors(card_id: str) -> set[str]:
        response = client.get(
            f"/api/cards/{card_id}/activity", headers={"Authorization": f"Bearer {JAN}"}
        )
        return {e["actor"] for e in response.json()}

    assert actors(jan_card["id"]) == {"human:jan"}
    assert actors(verde_card["id"]) == {"agent:verde"}


def test_a_keys_actor_cannot_be_overridden_by_the_caller(client: TestClient) -> None:
    """`comment.author` is caller-supplied, but the EVENT's actor is not — that is the field
    the audit trail is built on, and it comes from the key.

    So the comment here claims to be Jan's, sent with verde's key: the body may say whatever
    the caller wants, and the log still records who actually wrote it."""
    column_id = make_board(client, JAN, "verde")
    card = make_card(client, JAN, "verde", column_id, "c").json()["result"]
    posted = call(
        client,
        VERDE,
        "add_comment",
        comment={"card_id": card["id"], "author": "human:jan", "body": "hi"},
    )
    assert posted.status_code == 200
    events = client.get(
        f"/api/cards/{card['id']}/activity", headers={"Authorization": f"Bearer {JAN}"}
    ).json()
    comment_events = [e for e in events if e["entity"] == "comment"]
    assert comment_events and {e["actor"] for e in comment_events} == {"agent:verde"}


# ── the ACL ─────────────────────────────────────────────────────────────────────


def test_a_scoped_key_cannot_write_outside_its_boards(client: TestClient) -> None:
    other = make_board(client, JAN, "private")
    response = make_card(client, VERDE, "private", other, "trespass")
    assert response.status_code == 409
    assert response.json()["error"] == "conflict"


def test_a_scoped_key_cannot_even_see_boards_it_has_no_claim_on(client: TestClient) -> None:
    make_board(client, JAN, "verde")
    make_board(client, JAN, "shared")
    make_board(client, JAN, "private")
    boards = call(client, VERDE, "list_boards").json()["result"]
    assert {b["id"] for b in boards} == {"verde", "shared"}
    # ...and Jan's own unconfined key still sees all of them
    assert len(call(client, JAN, "list_boards").json()["result"]) == 3


def test_read_only_means_read_only(client: TestClient) -> None:
    column_id = make_board(client, JAN, "shared")
    make_card(client, JAN, "shared", column_id, "visible")
    cards = call(client, READER, "list_cards", board_id="shared").json()["result"]
    assert [c["title"] for c in cards] == ["visible"]
    denied = make_card(client, READER, "shared", column_id, "nope")
    assert denied.status_code == 409
    assert "READ-ONLY" in denied.json()["message"]


def test_the_change_feed_is_scoped_too(client: TestClient) -> None:
    """`list_changes` reads the log directly, BELOW the backend decorator — so without
    ScopedChangeLog a confined key reads every board's history, comment bodies included."""
    verde_column = make_board(client, JAN, "verde")
    private_column = make_board(client, JAN, "private")
    make_card(client, JAN, "verde", verde_column, "mine")
    make_card(client, JAN, "private", private_column, "secret")

    seen = call(client, VERDE, "list_changes", since=0, limit=200).json()["result"]
    titles = [str(e.get("data", {})) for e in seen]
    assert not any("secret" in t for t in titles)
    assert any("mine" in t for t in titles)


def test_the_read_routes_are_scoped_the_same_as_rpc(client: TestClient) -> None:
    """One resolver per process: if the UI routes resolved their own backend they could read
    past the scope /rpc enforces."""
    make_board(client, JAN, "private")
    response = client.get("/api/boards/private", headers={"Authorization": f"Bearer {VERDE}"})
    assert response.status_code == 409
    assert client.get("/api/boards", headers={"Authorization": f"Bearer {VERDE}"}).json() == []


# ── optional: the OFF path ──────────────────────────────────────────────────────


def test_without_a_keyfile_nothing_authenticates_and_nothing_is_confined() -> None:
    """Auth and ACL are opt-in. This is the path every existing deployment runs, so it is
    tested as a first-class case rather than assumed."""
    client = TestClient(create_app(profile="memory", actor="human:jan"))
    assert client.get("/api/meta").status_code == 200
    assert client.get("/api/meta").json()["principal"] is None
    column_id = make_board(client, None, "anything")
    assert make_card(client, None, "anything", column_id, "no key needed").status_code == 200
    assert call(client, None, "list_boards").status_code == 200


def test_a_key_that_grants_nothing_reaches_nothing(client: TestClient, tmp_path) -> None:
    """The rule that matters most, and the one this originally got backwards: a key with no
    `write`/`read` used to mean UNCONFINED. A scope the operator forgot, mistyped, or has not
    written yet must reach no board at all — the same default-deny every other layer uses."""
    silent = "kp_" + "s" * 40
    ring = KeyRing.load(
        write_keyfile(tmp_path, f'[keys.silent]\ntoken = "{silent}"\nactor = "agent:silent"')
    )
    principal = ring.resolve(silent)
    assert principal.grants_nothing
    assert principal.write_boards == frozenset() and principal.read_boards == frozenset()

    scoped = TestClient(create_app(profile="memory", keyring=ring))
    # it authenticates — the key is real — and then reaches nothing
    assert call(scoped, silent, "list_boards").json()["result"] == []
    denied = call(scoped, silent, "create_board", board={"id": "x", "name": "x"})
    assert denied.status_code == 409
    assert call(scoped, silent, "list_cards", board_id="x").status_code == 409


def test_only_an_explicit_star_is_unconfined(client: TestClient) -> None:
    """`write = ["*"]` is the escape hatch, and it has to be written down."""
    make_board(client, JAN, "a")
    make_board(client, JAN, "b")
    assert len(call(client, JAN, "list_boards").json()["result"]) == 2


def test_read_all_with_a_narrower_write_is_refused_rather_than_reinterpreted(tmp_path) -> None:
    """Expressible in a keyfile, not expressible in the scope layer. Granting something
    narrower than what the operator wrote is the failure this module exists to prevent."""
    body = f'[keys.a]\ntoken = "{JAN}"\nactor = "human:jan"\nwrite = ["one"]\nread = ["*"]'
    with pytest.raises(KeyRingError, match="not supported"):
        KeyRing.load(write_keyfile(tmp_path, body))


def test_a_keyed_server_refuses_a_call_that_arrives_with_no_principal() -> None:
    """Fail CLOSED. Reaching a tool with keys configured and no principal bound means the
    guard did not run — an unauthenticated path, or a transport nobody wired it into. The
    process default must not quietly serve that call."""
    import kanban_pro.mcp as mcp_module

    mcp_module.configure(None, "memory", "human:jan", keyed=True)
    try:
        with pytest.raises(Exception, match="no API key"):
            import asyncio

            asyncio.run(mcp_module.list_boards())
    finally:
        mcp_module.configure(None)  # leave the module as the other tests expect it


# ── the ring from the environment (broker-held keys, no file on disk) ────────────────


def _ring_toml() -> str:
    return (
        "[keys.rook]\n"
        f'token = "{"kp_" + "R" * 40}"\n'
        'actor = "agent:rook"\n'
        'write = ["rook"]\n'
        'read = ["default"]\n'
    )


def test_the_ring_can_come_from_the_environment_with_no_file(monkeypatch, tmp_path) -> None:
    """The point of this path: a secret that must be readable on disk to be used is a secret
    in every backup that touches that disk. A broker holds the ring encrypted and hands it
    over as env at launch, so there is no keyfile to read, chmod, or forget about."""
    monkeypatch.setenv(KEYS_CONTENT_ENV, _ring_toml())
    ring = KeyRing.load_if_configured(tmp_path / "does-not-exist.toml")
    assert ring is not None and ring.labels == ["rook"]
    p = ring.resolve("kp_" + "R" * 40)
    assert p.actor == "agent:rook"
    assert p.write_boards == frozenset({"rook"}) and p.read_boards == frozenset({"default"})


def test_env_ring_is_held_to_the_same_rules_as_a_file(monkeypatch, tmp_path) -> None:
    """The file-mode check is the only one that cannot apply. Every other validation must,
    or the environment becomes a way to install a ring that the file loader would refuse."""
    monkeypatch.setenv(KEYS_CONTENT_ENV, '[keys.weak]\ntoken = "kp_short"\nactor = "agent:x"\n')
    with pytest.raises(KeyRingError, match="24 characters"):
        KeyRing.load_if_configured(tmp_path / "nope.toml")


def test_two_key_sources_are_refused_rather_than_ranked(monkeypatch, tmp_path) -> None:
    """Quietly preferring one loads the ring nobody meant, and nothing looks wrong until a
    token that should have been revoked still works."""
    keyfile = write_keyfile(tmp_path)
    monkeypatch.setenv(KEYS_CONTENT_ENV, _ring_toml())
    with pytest.raises(KeyRingError, match="two key sources"):
        KeyRing.load_if_configured(keyfile)


def test_no_env_and_no_file_says_both_are_missing(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv(KEYS_CONTENT_ENV, raising=False)
    with pytest.raises(KeyRingError, match="does not exist"):
        KeyRing.load_if_configured(tmp_path / "nope.toml")


def test_a_read_only_key_with_a_grant_can_be_minted_and_loaded() -> None:
    """`--issue-key` for a read + one-operation key: the shape a confined agent needs.

    `write = ["*"]` here would hand the key every board, and beside an `allow` the stanza
    is refused at load — so a mint that emitted it produced a key that could not be used
    and, with the allow line dropped, one that was unconfined.
    """
    stanza = issue_key(
        "jay",
        "agent:jay",
        read=["signals"],
        allow={"signals": ["add_comment"]},
    )
    assert "write = []" in stanza
    assert '"*"' not in stanza

    ring = KeyRing.loads(stanza, "test")
    principal = next(iter(ring._by_token.values()))
    assert principal.write_boards == frozenset()
    assert principal.read_boards == frozenset({"signals"})
    assert principal.allow == frozenset({("signals", "add_comment")})
