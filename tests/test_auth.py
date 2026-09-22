"""API keys: the key IS the identity (kanban_pro.auth).

The properties these hold are the ones the feature is worth having for:

- a key that grants no board reaches NO board (never every board);
- the actor a write is stamped with is the KEY's, not the server's flag, so one process
  can serve several agents without the change-log losing its meaning;
- a keyfile that would mislead is refused at load, not obeyed;
- and none of it is on unless a keyfile is configured.

The last one is not a nicety. Auth here is opt-in, so the OFF path is the one almost
every existing deployment runs.
"""

from __future__ import annotations

import pytest

from kanban_pro.auth import (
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


def test_a_key_that_grants_nothing_reaches_nothing(tmp_path) -> None:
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
