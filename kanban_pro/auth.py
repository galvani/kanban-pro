"""API keys: the key IS the identity.

Until now `--actor` was a CLIENT'S CLAIM about itself and `--board` was bound host-side per
process, which forced one server process per agent (see the comment in `mcp/main`). A key
carries both, so one server can serve every agent and neither is self-declared any more:

    Authorization: Bearer kp_…  ->  Principal(actor="agent:verde", write={"verde"}, read={"…"})

The keyfile is TOML, sections named for a HUMAN label rather than the token, so a log line
can say which key was used without printing the secret:

    # ~/.config/kanban-pro/keys.toml   (mode 0600)
    [keys.verde]
    token  = "kp_…"
    actor  = "agent:verde"
    write  = ["verde"]        # boards it may read AND write
    read   = ["default"]      # boards it may read only

    [keys.jan]
    token = "kp_…"
    actor = "human:jan"       # no write/read at all = unconfined, as today

`write`/`read` map straight onto `BoardScopeBackend`: BOTH ABSENT means unconfined, and
either one present means confined — so `read = [...]` with no `write` is a read-only key,
and `write = []` is a key that can write nothing. Absent-means-unconfined is the one place
this module fails open, and it does so only when the operator wrote no scope at all.

WHAT THIS BUYS, AND WHAT IT DOES NOT. Every process on this box runs as uid `jan`, so a
keyfile readable by `jan` does not stop a determined local process — it can read the file
and use the key. What it stops is the frequent, real failure: a harness configured with the
wrong actor, a client reaching a board that is none of its business, and an open write port
on a host where anything can dial 127.0.0.1. Real isolation needs a uid per agent or
SO_PEERCRED on a unix socket. Do not document this as more than it is.

OPT-IN. No keyfile configured means no authentication and today's behaviour exactly — the
stdio servers and Jan's own localhost UI are untouched. The surfaces say so at startup.
"""

from __future__ import annotations

import hmac
import logging
import secrets
import tomllib
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kanban_pro.core import is_anonymous
from kanban_pro.ports import Unauthorized

logger = logging.getLogger("kanban_pro.auth")

KEYS_ENV = "KANBAN_PRO_KEYS"

#: Cookie the browser UI carries, bootstrapped once from `?key=`. A page navigation cannot
#: set an Authorization header, so without this the UI could not authenticate at all.
COOKIE_NAME = "kanban_pro_key"

#: Tokens are compared, never parsed — the prefix is only so one is recognisable in a config
#: file or a shell history as a kanban-pro key rather than someone else's secret.
TOKEN_PREFIX = "kp_"

#: Short enough to be a typo, not a credential. Refused at load so it cannot be found out
#: later, by which time the key is already in three config files.
_MIN_TOKEN_LEN = 24


@dataclass(frozen=True)
class Principal:
    """Who a key says the caller is. Frozen and hashable — it keys the backend cache."""

    label: str
    actor: str
    #: None = unconfined (no scope written in the keyfile). See the module docstring.
    write_boards: frozenset[str] | None = None
    read_boards: frozenset[str] | None = None

    @property
    def scope_summary(self) -> str:
        if self.write_boards is None:
            return "all boards"
        rw = ",".join(sorted(self.write_boards)) or "-"
        ro = ",".join(sorted(self.read_boards or ())) or "-"
        return f"rw={rw} ro={ro}"


class KeyRingError(ValueError):
    """The keyfile is unusable. Always raised at LOAD time, never at request time: a bad key
    that surfaces on the first write is a bad key discovered in production."""


class KeyRing:
    """Tokens -> principals, loaded once at startup."""

    def __init__(self, principals: dict[str, Principal]) -> None:
        self._by_token = principals

    def __len__(self) -> int:
        return len(self._by_token)

    @property
    def labels(self) -> list[str]:
        return sorted(p.label for p in self._by_token.values())

    def resolve(self, token: str | None) -> Principal | None:
        """The principal this token proves, or None.

        A linear scan with `compare_digest` rather than a dict lookup: dict lookup compares
        strings early-exit, which leaks a token prefix through timing. There are a handful of
        keys, so the scan costs nothing and removes the question entirely.
        """
        if not token:
            return None
        for known, principal in self._by_token.items():
            if hmac.compare_digest(known, token):
                return principal
        return None

    # ── loading ─────────────────────────────────────────────────────────────────
    @classmethod
    def load(cls, path: Path) -> KeyRing:
        try:
            raw = tomllib.loads(path.read_text())
        except OSError as exc:
            raise KeyRingError(f"cannot read keyfile {path}: {exc}") from exc
        except tomllib.TOMLDecodeError as exc:
            raise KeyRingError(f"keyfile {path} is not valid TOML: {exc}") from exc

        # A keyfile the whole machine can read is a keyfile that has already leaked into the
        # next backup or sync. Refuse rather than warn: a warning on stderr of a daemon is a
        # warning nobody reads, and the fix is one chmod.
        mode = path.stat().st_mode & 0o077
        if mode:
            raise KeyRingError(
                f"keyfile {path} is readable by group/other (mode {mode:03o} bits set) — "
                f"`chmod 600 {path}`"
            )

        keys = raw.get("keys")
        if not isinstance(keys, dict) or not keys:
            raise KeyRingError(f"keyfile {path} has no [keys.<label>] sections")

        by_token: dict[str, Principal] = {}
        for label, entry in keys.items():
            principal, token = _parse_entry(str(label), entry, path)
            if token in by_token:
                raise KeyRingError(
                    f"keyfile {path}: keys {by_token[token].label!r} and {label!r} share a "
                    f"token — one of them would silently write as the other"
                )
            by_token[token] = principal
        return cls(by_token)

    @classmethod
    def load_if_configured(cls, path: Path | None) -> KeyRing | None:
        """The opt-in switch: an explicit path must exist, no path means no auth."""
        if path is None:
            return None
        if not path.exists():
            raise KeyRingError(f"keyfile {path} does not exist")
        return cls.load(path)


def _parse_entry(label: str, entry: Any, path: Path) -> tuple[Principal, str]:
    if not isinstance(entry, dict):
        raise KeyRingError(f"keyfile {path}: [keys.{label}] must be a table")
    token = entry.get("token")
    if not isinstance(token, str) or len(token) < _MIN_TOKEN_LEN:
        raise KeyRingError(
            f"keyfile {path}: [keys.{label}] needs a `token` of at least "
            f"{_MIN_TOKEN_LEN} characters (generate one with `kanban-pro-mcp --issue-key {label}`)"
        )
    actor = entry.get("actor")
    if not isinstance(actor, str) or is_anonymous(actor):
        # An off-convention actor authenticates into a connection ActorPolicyBackend will
        # refuse every write from — a key that works for reads and mysteriously not for
        # writes. Catch it here, where the message can name the file.
        raise KeyRingError(
            f'keyfile {path}: [keys.{label}] needs `actor = "kind:name"` '
            f"(e.g. agent:verde, human:jan); got {actor!r}"
        )
    write, read = entry.get("write"), entry.get("read")
    for field, value in (("write", write), ("read", read)):
        if value is not None and not _is_str_list(value):
            raise KeyRingError(
                f"keyfile {path}: [keys.{label}] `{field}` must be a list of board ids"
            )
    unknown = set(entry) - {"token", "actor", "write", "read"}
    if unknown:
        # Silently ignoring `writes = [...]` would hand out an unconfined key that looks
        # confined in the file — the failure mode this whole module exists to prevent.
        raise KeyRingError(
            f"keyfile {path}: [keys.{label}] has unknown field(s) {sorted(unknown)}; "
            f"known: token, actor, write, read"
        )
    if write is None and read is None:
        return Principal(label, actor), token
    return (
        Principal(label, actor, frozenset(write or ()), frozenset(read or ())),
        token,
    )


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def default_keys_path() -> Path:
    import os

    if env := os.environ.get(KEYS_ENV):
        return Path(env).expanduser()
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return config_home / "kanban-pro" / "keys.toml"


def issue_key(
    label: str,
    actor: str,
    write: Iterable[str] | None = None,
    read: Iterable[str] | None = None,
) -> str:
    """A keyfile stanza with a fresh token, for `--issue-key`.

    Printed, never written: the file holds secrets and belongs to the operator, and a tool
    that edits it would need to be trusted with the ones already in it.
    """
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    lines = [f"[keys.{label}]", f'token = "{token}"', f'actor = "{actor}"']
    if write is not None or read is not None:
        lines.append("write = [" + ", ".join(f'"{b}"' for b in sorted(write or ())) + "]")
        lines.append("read = [" + ", ".join(f'"{b}"' for b in sorted(read or ())) + "]")
    return "\n".join(lines)


# ── per-request identity ────────────────────────────────────────────────────────

_CURRENT: ContextVar[Principal | None] = ContextVar("kanban_pro_principal", default=None)


def current_principal() -> Principal | None:
    """The principal of the request being served, or None (stdio, or auth switched off)."""
    return _CURRENT.get()


def set_principal(principal: Principal | None) -> Any:
    """Bind the principal for this context; returns the token to `reset` with."""
    return _CURRENT.set(principal)


def reset_principal(token: Any) -> None:
    _CURRENT.reset(token)


def bearer_token(headers: Iterable[tuple[bytes, bytes]], cookies: str | None = None) -> str | None:
    """Pull a key out of an ASGI header list: `Authorization: Bearer …`, else the cookie."""
    for header, raw in headers:
        if header.lower() == b"authorization":
            scheme, _, token = raw.decode("latin-1").partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return token.strip()
    for part in (cookies or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE_NAME and value:
            return value
    return None


class PrincipalMiddleware:
    """ASGI middleware resolving the key on every request and binding its principal.

    PURE ASGI ON PURPOSE — not Starlette's BaseHTTPMiddleware. That one runs the downstream
    app in a SEPARATE anyio task, so a ContextVar set in `dispatch` is not reliably visible
    to the endpoint: the tools would read `current_principal() is None` and fall back to the
    process default. Failing OPEN, silently, with the right-looking code. Here the downstream
    app is awaited in this same task, where the contextvar simply holds.
    """

    def __init__(
        self,
        app: Any,
        keyring: KeyRing,
        exempt_exact: Iterable[str] = (),
        exempt_prefix: Iterable[str] = (),
    ) -> None:
        self.app = app
        self._keys = keyring
        # Exact and prefix are SEPARATE lists rather than one clever rule. Under any
        # "treat a trailing slash as a prefix" scheme, exempting `/` — which the UI needs,
        # so the page can load and collect its key — exempts the entire server.
        self._exact = frozenset(exempt_exact)
        self._prefix = tuple(p for p in exempt_prefix if p not in ("", "/"))

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or path in self._exact or path.startswith(self._prefix):
            await self.app(scope, receive, send)
            return

        headers = scope.get("headers") or []
        cookies = next(
            (v.decode("latin-1") for k, v in headers if k.lower() == b"cookie"),
            None,
        )
        token = bearer_token(headers, cookies)
        principal = self._keys.resolve(token)
        if principal is None:
            logger.warning("refused %s %s: %s", scope.get("method"), path, _why(token))
            await _send_401(send, _why(token))
            return

        reset = set_principal(principal)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_principal(reset)


def _why(token: str | None) -> str:
    return "no API key (Authorization: Bearer …)" if not token else "unknown API key"


async def _send_401(send: Any, detail: str) -> None:
    # Same body shape as the KanbanError handler, so a client already dispatching on
    # `error` does not need a second parser for the one status it can get before routing.
    body = f'{{"error":"{Unauthorized.code}","message":"{detail}"}}'.encode()
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", b'Bearer realm="kanban-pro"'),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


__all__ = [
    "COOKIE_NAME",
    "KEYS_ENV",
    "KeyRing",
    "KeyRingError",
    "Principal",
    "PrincipalMiddleware",
    "current_principal",
    "default_keys_path",
    "issue_key",
    "reset_principal",
    "set_principal",
]
