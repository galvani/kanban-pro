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
    actor = "human:jan"
    write = ["*"]             # every board — the one way to be unconfined, and it is typed out

TWO RULES, and they are the whole policy:

1. **Auth on means the key is required.** There are NO exempt paths — not the board page,
   not the icons, not `/api/docs`. An exemption list is a second, quieter policy that has to
   be kept in step with the first, and its failure mode is a route reachable without a key
   while the server reports "auth enabled".

2. **No permission granted means access denied.** A key with no `write`/`read` reaches NO
   board — not every board. The unconfined case exists (`write = ["*"]`) but has to be
   written down. This is the same default-deny `ActorPolicyBackend` and `BoardScopeBackend`
   already use, and the reason is the same: the cost of being wrong is not symmetric. A key
   that is too narrow produces an immediate, named refusal; a key that is silently too wide
   produces nothing at all until it matters.

`write`/`read` map onto `BoardScopeBackend` — `read` with no `write` is a read-only key, and
a board you may write is always a board you may read. "Read every board, write some" is not
expressible in that layer, so a `read = ["*"]` with a narrower `write` is refused at load
rather than quietly granted as something else.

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
import os
import secrets
import tomllib
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from kanban_pro.core import is_anonymous
from kanban_pro.core.addressing import COMPOSITE_OPERATIONS, GRANTABLE_OPERATIONS
from kanban_pro.ports import Unauthorized

logger = logging.getLogger("kanban_pro.auth")

KEYS_ENV = "KANBAN_PRO_KEYS"

#: The ring itself, as TOML, in the environment — so a broker (keys-pro) can hold the keys
#: encrypted and hand them to the server at launch WITHOUT ever writing a keyfile. The
#: file-based path stays for the hand-managed case; this exists because a secret that has to
#: be readable on disk to be used is a secret in every backup that touches that disk.
KEYS_CONTENT_ENV = "KANBAN_PRO_KEYS_TOML"

#: Cookie the browser UI carries, bootstrapped once from `?key=`. A page navigation cannot
#: set an Authorization header, so without this the UI could not authenticate at all.
COOKIE_NAME = "kanban_pro_key"

#: Tokens are compared, never parsed — the prefix is only so one is recognisable in a config
#: file or a shell history as a kanban-pro key rather than someone else's secret.
TOKEN_PREFIX = "kp_"

#: `write = ["*"]` — the ONLY way to be unconfined, and it must be typed out. Absent scope
#: means NO boards, never all of them.
ALL_BOARDS = "*"

#: A browser navigation cannot send an Authorization header, so a key may also arrive as
#: `?key=…` once; the page then parks it in a cookie and redirects to drop it from the URL.
QUERY_PARAM = "key"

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
    #: (board_id, operation) pairs this key may perform on a board it can otherwise only
    #: READ. A frozenset of tuples, not a dict — `Principal` is frozen and hashed as the
    #: backend cache key, and a dict is unhashable. Never widens a read; `write` already
    #: grants every operation on its own boards, so this only ever narrows a `read` board.
    allow: frozenset[tuple[str, str]] = frozenset()

    @property
    def scope_summary(self) -> str:
        if self.write_boards is None:
            return "every board"
        if not (self.write_boards or self.read_boards):
            # Worth its own wording: this key authenticates and reaches nothing, which is
            # almost always a keyfile someone has not finished writing.
            return "NO boards (grants nothing)"
        rw = ",".join(sorted(self.write_boards)) or "-"
        ro = ",".join(sorted(self.read_boards or ())) or "-"
        return f"rw={rw} ro={ro}"

    @property
    def grants_nothing(self) -> bool:
        return self.write_boards is not None and not (self.write_boards or self.read_boards)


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
            text = path.read_text()
        except OSError as exc:
            raise KeyRingError(f"cannot read keyfile {path}: {exc}") from exc

        # A keyfile the whole machine can read is a keyfile that has already leaked into the
        # next backup or sync. Refuse rather than warn: a warning on stderr of a daemon is a
        # warning nobody reads, and the fix is one chmod.
        mode = path.stat().st_mode & 0o077
        if mode:
            raise KeyRingError(
                f"keyfile {path} is readable by group/other (mode {mode:03o} bits set) — "
                f"`chmod 600 {path}`"
            )
        return cls.loads(text, str(path))

    @classmethod
    def loads(cls, text: str, source: str) -> KeyRing:
        """Parse a ring from TOML text. `source` only names it in errors — a path, or
        `$KANBAN_PRO_KEYS_TOML` when a broker handed it over and there is no file to name.

        Every validation lives here rather than in `load`, so a ring from the environment is
        held to exactly the same rules as one from disk. The ONLY check that cannot apply is
        the file mode, because there is no file — which is the point.
        """
        try:
            raw = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise KeyRingError(f"keyfile {source} is not valid TOML: {exc}") from exc

        path = source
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
        # Deny-all is the CORRECT reading of a key with no scope, and it is almost never what
        # the operator meant. Warned, not refused: the rule is "no permission = no access", so
        # the server must still start and still deny — it just says which key will be useless.
        for principal in by_token.values():
            if principal.grants_nothing:
                logger.warning(
                    "key %r grants no board — it will authenticate and be refused everything. "
                    'Add `write = ["<board>"]` (or `["%s"]` for all boards) to [keys.%s] in %s.',
                    principal.label,
                    ALL_BOARDS,
                    principal.label,
                    path,
                )
        return cls(by_token)

    @classmethod
    def load_if_configured(cls, path: Path | None) -> KeyRing | None:
        """The opt-in switch: `--keys` turns auth on, and decides WHERE the ring comes from.

        Environment first, so a broker can own the keys and no file need exist. If BOTH are
        present the server REFUSES rather than picking: two credential sources is precisely
        the situation where quietly choosing one loads the ring nobody meant and nothing looks
        wrong until an old token still works.
        """
        if path is None:
            return None
        content = os.environ.get(KEYS_CONTENT_ENV)
        if content and path.exists():
            raise KeyRingError(
                f"two key sources: ${KEYS_CONTENT_ENV} is set AND the keyfile {path} exists. "
                f"Pick one — delete the file if the broker owns the keys now, or unset the "
                f"variable if the file does."
            )
        if content:
            return cls.loads(content, f"${KEYS_CONTENT_ENV}")
        if not path.exists():
            raise KeyRingError(f"keyfile {path} does not exist (and ${KEYS_CONTENT_ENV} is unset)")
        return cls.load(path)


def _parse_entry(label: str, entry: Any, path: str | Path) -> tuple[Principal, str]:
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
    write, read, allow = entry.get("write"), entry.get("read"), entry.get("allow")
    for field, value in (("write", write), ("read", read)):
        if value is not None and not _is_str_list(value):
            raise KeyRingError(
                f"keyfile {path}: [keys.{label}] `{field}` must be a list of board ids"
            )
    unknown = set(entry) - {"token", "actor", "write", "read", "allow"}
    if unknown:
        # Silently ignoring `writes = [...]` would leave a key with the scope the operator
        # THINKS they wrote nowhere in effect — the failure this module exists to prevent.
        raise KeyRingError(
            f"keyfile {path}: [keys.{label}] has unknown field(s) {sorted(unknown)}; "
            f"known: token, actor, write, read, allow"
        )

    write, read = list(write or ()), list(read or ())
    if ALL_BOARDS in read and ALL_BOARDS not in write:
        # Expressible in a keyfile, not expressible in the scope layer (a board you may write
        # is a board you may read, and the readable set is derived from the writable one). Say
        # so instead of quietly granting something narrower than what was written.
        raise KeyRingError(
            f'keyfile {path}: [keys.{label}] has `read = ["{ALL_BOARDS}"]` with a narrower '
            f'`write`. "read every board, write some" is not supported — either list the '
            f'boards to read, or use `write = ["{ALL_BOARDS}"]` for an unconfined key.'
        )
    try:
        grants = validate_grants(allow, None if ALL_BOARDS in write else write, read)
    except KeyRingError as exc:
        raise KeyRingError(f"keyfile {path}: [keys.{label}] {exc}") from exc
    if ALL_BOARDS in write:
        # The ONLY way to be unconfined, and it has to be typed out. See the module docstring.
        return Principal(label, actor, None, None, grants), token
    # No boards named = no boards reachable. NOT "every board": a key whose scope the operator
    # forgot, mistyped, or has not written yet must reach nothing at all.
    return Principal(label, actor, frozenset(write), frozenset(read), grants), token


def validate_grants(
    allow: Any,
    write: Iterable[str] | None,
    read: Iterable[str] | None,
) -> frozenset[tuple[str, str]]:
    """Validate a `board -> [operation, …]` table against a key's write/read scope, and
    flatten it into the `(board, operation)` pairs `BoardScopeBackend` enforces.

    `write=None` means unconfined (`write = ["*"]` in a keyfile, or no `--board` at the
    stdio flags). Shared by the keyfile loader and `--allow` so the two paths cannot drift
    into disagreeing about what a grant means.
    """
    if not allow:
        return frozenset()
    if not isinstance(allow, dict) or not all(
        isinstance(board, str) and _is_str_list(ops) for board, ops in allow.items()
    ):
        raise KeyRingError("`allow` must be a table of board id -> list of operation names")
    if write is None:
        # An unconfined key can already do everything `allow` would name, so `allow` beside
        # it narrows nothing — the operator almost certainly believed it did.
        raise KeyRingError(
            "`allow` beside an unconfined write scope grants nothing new. Confine `write` "
            "to only the boards that should stay fully open, and use `allow` for the rest."
        )
    write_set, read_set = set(write), set(read or ())
    grants: set[tuple[str, str]] = set()
    for board, ops in allow.items():
        if board in write_set:
            # `write` already grants every operation on this board, so `allow` beside it
            # narrows nothing — the fix is to move the board, not to keep both.
            raise KeyRingError(
                f"`allow` names board {board!r}, which is already in `write` — `write` "
                f"already grants every operation there. Move {board!r} from `write` to "
                f"`read` to make `allow` the whole grant."
            )
        if board not in read_set:
            raise KeyRingError(
                f"`allow` names board {board!r}, which is in neither `read` nor `write` — "
                f"add it to `read` first."
            )
        for op in ops:
            if op in COMPOSITE_OPERATIONS:
                # It loads, it reads as a grant, and it would enforce nothing — the guard is
                # an attribute decorator and this name is not an attribute. Refuse, and name
                # the calls it is actually made of.
                raise KeyRingError(
                    f"`allow` names {op!r} for board {board!r}, which is not a single gated "
                    f"operation: it is composed of calls the guard sees under their own names "
                    f"({', '.join(sorted(GRANTABLE_OPERATIONS)[:3])}, …). Granting it would "
                    f"grant nothing at all. Name the operations it performs instead."
                )
            if op not in GRANTABLE_OPERATIONS:
                sample = ", ".join(sorted(GRANTABLE_OPERATIONS)[:5])
                raise KeyRingError(
                    f"`allow` names unknown operation {op!r} for board {board!r}; a grantable "
                    f"operation is one this layer can resolve to a board — valid names include "
                    f"{sample}, …"
                )
            grants.add((board, op))
    return frozenset(grants)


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
    allow: dict[str, list[str]] | None = None,
) -> str:
    """A keyfile stanza with a fresh token, for `--issue-key`.

    Printed, never written: the file holds secrets and belongs to the operator, and a tool
    that edits it would need to be trusted with the ones already in it.
    """
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    # Always emits a scope. A stanza with none would authenticate and reach no board, and the
    # operator would read the silence as "the key is broken" rather than "I granted nothing".
    # A read scope with no write one is READ-ONLY: `["*"]` there would hand it every board,
    # and beside an `allow` the stanza would not even load.
    boards = sorted(write or ())
    if not boards and not read:
        boards = [ALL_BOARDS]
    lines = [
        f"[keys.{label}]",
        f'token = "{token}"',
        f'actor = "{actor}"',
        "write = [" + ", ".join(f'"{b}"' for b in boards) + "]",
    ]
    if read:
        lines.append("read = [" + ", ".join(f'"{b}"' for b in sorted(read)) + "]")
    if boards == [ALL_BOARDS]:
        lines.append(f"# `{ALL_BOARDS}` = every board. Name boards instead to confine this key.")
    if allow:
        stanzas = []
        for board, ops in sorted(allow.items()):
            op_list = ", ".join(f'"{op}"' for op in sorted(ops))
            stanzas.append(f'"{board}" = [{op_list}]')
        lines.append(f"allow = {{ {', '.join(stanzas)} }}")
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


def bearer_token(
    headers: Iterable[tuple[bytes, bytes]],
    cookies: str | None = None,
    query: str | None = None,
) -> str | None:
    """The key this request carries, in the order a caller is expected to send it.

    Header first (every programmatic client), then the cookie the browser already holds, then
    `?key=` — which exists only because a page NAVIGATION cannot set a header, and is meant to
    be used once before the cookie takes over.
    """
    for header, raw in headers:
        if header.lower() == b"authorization":
            scheme, _, token = raw.decode("latin-1").partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return token.strip()
    for part in (cookies or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE_NAME and value:
            return value
    for part in (query or "").split("&"):
        name, _, value = part.partition("=")
        if name == QUERY_PARAM and value:
            return unquote(value)
    return None


class PrincipalMiddleware:
    """ASGI middleware resolving the key on every request and binding its principal.

    PURE ASGI ON PURPOSE — not Starlette's BaseHTTPMiddleware. That one runs the downstream
    app in a SEPARATE anyio task, so a ContextVar set in `dispatch` is not reliably visible
    to the endpoint: the tools would read `current_principal() is None` and fall back to the
    process default. Failing OPEN, silently, with the right-looking code. Here the downstream
    app is awaited in this same task, where the contextvar simply holds.
    """

    def __init__(self, app: Any, keyring: KeyRing) -> None:
        self.app = app
        self._keys = keyring

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        # NO EXEMPT PATHS. Not the board page, not the icons, not /api/docs. An exemption list
        # is a second, quieter policy that has to stay in step with the first, and the failure
        # is that a route is reachable without a key while the server reports "auth enabled".
        # The page itself is no exception: it fetches everything it shows, so serving it
        # unauthenticated bought a blank board and one more thing to keep right.
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")

        headers = scope.get("headers") or []
        cookies = next(
            (v.decode("latin-1") for k, v in headers if k.lower() == b"cookie"),
            None,
        )
        query = (scope.get("query_string") or b"").decode("latin-1")
        token = bearer_token(headers, cookies, query)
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
    """Why this request was refused — enough for a caller to fix it without reading the docs."""
    if not token:
        return (
            "no API key: send `Authorization: Bearer <key>`, or open the board once as "
            "`/?key=<key>` and the page will keep it in a cookie"
        )
    return "unknown API key"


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
    "ALL_BOARDS",
    "COOKIE_NAME",
    "KEYS_ENV",
    "KeyRing",
    "KeyRingError",
    "Principal",
    "PrincipalMiddleware",
    "QUERY_PARAM",
    "current_principal",
    "default_keys_path",
    "issue_key",
    "reset_principal",
    "set_principal",
    "validate_grants",
]
