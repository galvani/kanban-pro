"""Profile-based backend selection.

A *profile* bundles a chosen adapter with its settings. The active profile is picked at
startup via `--profile` (CLI) or `KANBAN_PRO_PROFILE` (env); kanban-pro exposes the full
canonical surface regardless of profile — `capabilities` reports how each capability is
fulfilled (SPEC decisions 2 & 3).

v0: a registry of the two store adapters. Profile *files* (non-secret settings) and
env-held secrets arrive with the first remote adapter (SPEC decision 3).
"""

from __future__ import annotations

import asyncio
import json
import os
import tomllib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kanban_pro.adapters.hermes import HermesAdapter
from kanban_pro.adapters.jira import JiraAdapter
from kanban_pro.adapters.jira.client import _ISSUE_KEY_RE, WRITES, JiraSite
from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.adapters.native import NativeStore
from kanban_pro.auth import Principal
from kanban_pro.core import (
    ActorPolicyBackend,
    AugmentingBackend,
    BlobStore,
    BoardScopeBackend,
    CardLinks,
    ChangeLog,
    ClaimStore,
    CoreBackend,
    DedupeStore,
    ExtStore,
    OperationPolicyBackend,
    RecordingBackend,
    Route,
    RoutingBackend,
    ScopedChangeLog,
    ui_base,
    warn_collisions,
)
from kanban_pro.ports import Capability, KanbanBackend

PROFILE_ENV = "KANBAN_PRO_PROFILE"
DB_ENV = "KANBAN_PRO_DB"
ACTOR_ENV = "KANBAN_PRO_ACTOR"
#: Per-board adapter routing config (deliverable 2, SPEC §5): a TOML file of
#: `[routes.<name>]` tables, each naming an `adapter` and that adapter's own settings.
#: Absent file (the default on every box that has never configured one) means no routing
#: at all — see `routes_path`'s docstring for why that has to be exact, not approximate.
ROUTES_ENV = "KANBAN_PRO_ROUTES"
#: Adapter kinds `routes.toml` may name. A route naming anything else refuses at load,
#: with this tuple in the message, rather than failing later on a typo'd string nobody
#: connected to "route never fired."
_ROUTE_ADAPTERS = ("jira",)
#: The projects registry. A board is open to agents only while a project naming it is active.
REGISTRY_ENV = "KANBAN_PROJECTS_REGISTRY"


def _data_dir() -> Path:
    data_home = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    return data_home / "kanban-pro"


def registry_path() -> Path:
    return Path(os.environ.get(REGISTRY_ENV) or Path.home() / ".agents" / "data" / "projects.json")


_registry_cache: dict[tuple[str, int, int], list[dict[str, Any]]] = {}


def registry_rows() -> list[dict[str, Any]]:
    """The registry's project rows; an unreadable registry has none, so every board closes
    to agents rather than opening. Re-read whenever the file's mtime or size changes."""
    path = registry_path()
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
        if (rows := _registry_cache.get(key)) is not None:
            return rows
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    found = raw.get("projects", []) if isinstance(raw, dict) else []
    rows = [r for r in found if isinstance(r, dict)]
    _registry_cache.clear()
    _registry_cache[key] = rows
    return rows


def default_db_path() -> Path:
    """Native-store location: $KANBAN_PRO_DB, else XDG data dir."""
    if env := os.environ.get(DB_ENV):
        return Path(env)
    return _data_dir() / "kanban.db"


def changelog_path(profile: str) -> Path | None:
    """Per-profile change-log db; None = in-memory (ephemeral memory profile)."""
    if profile == "memory":
        return None
    path = _data_dir() / f"changelog-{profile}.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def claims_path(profile: str) -> Path | None:
    """Per-profile claim/lease db; None = in-memory (ephemeral memory profile)."""
    if profile == "memory":
        return None
    path = _data_dir() / f"claims-{profile}.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def prefs_path(profile: str) -> Path | None:
    """Per-profile UI-preferences db (favorite boards, and the like); None = in-memory."""
    if profile == "memory":
        return None
    path = _data_dir() / f"prefs-{profile}.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def dedupe_path(profile: str) -> Path | None:
    """Per-profile idempotency cache db; None = in-memory (memory profile)."""
    if profile == "memory":
        return None
    path = _data_dir() / f"dedupe-{profile}.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def poll_state_path(profile: str) -> Path | None:
    """Per-profile watermarks of the route poller (`core.polling`); None = not persisted."""
    if profile == "memory":
        return None
    return default_db_path().parent / f"poll-{profile}.json"


def attachments_dir(profile: str) -> Path | None:
    """Stored-file attachments, beside the native db (`kanban.db` -> `kanban-attachments/`);
    None = in-memory (memory profile)."""
    if profile == "memory":
        return None
    db = default_db_path()
    return db.with_name(f"{db.stem}-attachments")


def ext_path(profile: str) -> Path | None:
    """Per-profile Tier-2 ext overlay db (backends that can't store ext); None = in-memory."""
    if profile == "memory":
        return None
    path = _data_dir() / f"ext-{profile}.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def routes_path() -> Path:
    """Where `routes.toml` lives: `$KANBAN_PRO_ROUTES`, else the XDG config dir.

    An ABSENT file must produce today's exact stack — no `RoutingBackend`, not one — because
    this feature's on switch is "a file exists," and this codebase has been burned by that
    shape before: a switch like it turned the test suite into a live writer on the box where
    someone finally created the file (`state/signals.yaml`, verde's journal). The fixture in
    `tests/conftest.py` points this env var at an empty tmp path for every test for exactly
    that reason — a developer's real `routes.toml`, if one ever exists, must never reach a
    test run by accident.
    """
    if env := os.environ.get(ROUTES_ENV):
        return Path(env)
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return config_home / "kanban-pro" / "routes.toml"


def _build_jira_route(
    name: str, spec: dict[str, Any], overlay: KanbanBackend, ext_store: ExtStore
) -> Route:
    """One `[routes.<name>]` table with `adapter = "jira"` -> a `Route`.

    `overlay` is the DEFAULT adapter, not a fresh store — Jira has nowhere to keep a
    comment, a check or a work report, so those live in the same native store every
    non-routed board already uses, keyed by the Jira issue key instead of a native card
    id. Two AugmentingBackends sharing one overlay is deliberate, not incidental: it is
    what makes `delete_comment`/`delete_relation` (unaddressable by board, so routing
    always sends them to the default) land in the same place the data actually is.
    """
    if "comments" in spec:
        raise ValueError(
            f"routes.toml: route {name!r} has a comments key; say which writes the route"
            f" may make instead, writes = [{', '.join(repr(w) for w in sorted(WRITES))}]"
        )
    writes = [str(w) for w in spec.get("writes", [])]
    if unknown := sorted(set(writes) - WRITES):
        raise ValueError(
            f"routes.toml: route {name!r} has writes = {writes!r}; {', '.join(map(repr, unknown))}"
            f" is not one of {', '.join(sorted(WRITES))}"
        )
    site = _jira_site_from_spec(name, spec)
    backend = AugmentingBackend(JiraAdapter(site), overlay=overlay, ext_store=ext_store)
    keys = frozenset(site.project_keys)

    def owns_card_id(card_id: str, keys: frozenset[str] = keys) -> bool:
        return bool(_ISSUE_KEY_RE.match(card_id)) and card_id.split("-", 1)[0] in keys

    return Route(
        backend=backend,
        boards=keys,
        owns_card_id=owns_card_id,
        poll_minutes=site.poll_minutes,
        adapter="jira",
        writes=frozenset(writes),
        kind=str(spec.get("kind") or "external"),
        site=site.base_url.split("//", 1)[-1].rstrip("/"),
    )


def _jira_site_from_spec(name: str, spec: dict[str, Any]) -> JiraSite:
    """One `[routes.<name>]` table with `adapter = "jira"` -> the `JiraSite` it names.

    The credential path both a routed board AND a raw read (the worklog view's own
    `JiraClient`s — see `load_jira_sites`) share: same `base_url`, same whitelist, same
    env-var names, all from the same `routes.toml`. Carries no write validation — a raw
    read never writes anything regardless of what a route's `writes`/`comments` says;
    that check belongs to `_build_jira_route`, which actually wires up a routed board.
    """
    try:
        base_url = str(spec["base_url"])
    except KeyError:
        raise ValueError(f"routes.toml: route {name!r} (adapter=jira) needs a base_url") from None
    project_keys = [str(k).strip().upper() for k in spec.get("project_keys", [])]
    return JiraSite(
        base_url=base_url,
        project_keys=project_keys,
        email_env=str(spec.get("email_env", "GITLAB_PRO_JIRA_EMAIL")),
        token_env=str(spec.get("token_env", "GITLAB_PRO_JIRA_TOKEN")),
        poll_minutes=int(spec.get("poll_minutes", 5)),
        writes=[str(w) for w in spec.get("writes", [])],
    )


def load_jira_sites(path: Path | None = None) -> list[JiraSite]:
    """Every Jira site `routes.toml` names, for a caller that needs a raw `JiraClient`
    read outside the KanbanBackend port — the worklog view's JQL search and per-ticket
    worklog/time-tracking reads above all. Same file, same env-var credentials as board
    routing (`_jira_site_from_spec`); an absent file returns `[]`, same as `_load_routes`.

    `[reads.<name>]` tables add projects the worklog may READ without a routed board (a
    route makes a board and may write; widening its whitelist would widen both). Sites on
    one host merge into one, their project keys unioned, so a key is read once."""
    p = path if path is not None else routes_path()
    if not p.exists():
        return []
    with p.open("rb") as f:
        data = tomllib.load(f)
    specs = [
        (name, spec)
        for name, spec in (data.get("routes") or {}).items()
        if spec.get("adapter") == "jira"
    ] + list((data.get("reads") or {}).items())
    merged: dict[str, JiraSite] = {}
    for name, spec in specs:
        site = _jira_site_from_spec(name, spec)
        prev = merged.get(site.base_url)
        if prev is None:
            merged[site.base_url] = site.model_copy(update={"writes": []})
        else:
            keys = prev.project_keys + [k for k in site.project_keys if k not in prev.project_keys]
            merged[site.base_url] = prev.model_copy(update={"project_keys": keys})
    return list(merged.values())


def _load_routes(
    path: Path, overlay: KanbanBackend, ext_store_factory: Callable[[], ExtStore]
) -> list[Route]:
    """`routes.toml` -> every `Route` it names. `ext_store_factory` is called at most
    once, and only if a route actually needs one — an absent file, the common case, must
    never touch disk for it (see `routes_path`)."""
    if not path.exists():
        return []
    with path.open("rb") as f:
        data = tomllib.load(f)
    ext_store = ext_store_factory()
    routes: list[Route] = []
    for name, spec in (data.get("routes") or {}).items():
        kind = spec.get("adapter")
        if kind == "jira":
            routes.append(_build_jira_route(name, spec, overlay, ext_store))
        else:
            raise ValueError(
                f"routes.toml: route {name!r} names unknown adapter {kind!r} "
                f"(known: {', '.join(_ROUTE_ADAPTERS)})"
            )
    return routes


async def _open_native() -> KanbanBackend:
    path = default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return await NativeStore.open(path)


async def _open_memory() -> KanbanBackend:
    return MemoryBackend()


async def _open_hermes() -> KanbanBackend:
    return HermesAdapter()  # ~/.hermes; SQLite reads + `hermes kanban` CLI writes


#: name -> async factory (docs/adapter-structure.md "Registration & selection").
REGISTRY: dict[str, Callable[[], Awaitable[KanbanBackend]]] = {
    "default": _open_native,  # the native store IS the default profile
    "native": _open_native,
    "memory": _open_memory,  # ephemeral — tests / scratch boards
    "hermes": _open_hermes,  # the Hermes multi-agent board (thin remote adapter)
}


@dataclass
class BackendStack:
    """Everything ONE PROCESS shares, below the layers that depend on who is calling.

    The split exists because a keyed server serves many identities (see `kanban_pro.auth`):
    the actor and the board scope now arrive with each request instead of being bound once
    at startup, so they can no longer be baked into a single stack. What must NOT become
    per-request is anything holding state — the adapter that owns the database, the
    change-log, the claim and dedupe stores. Those stay one per process, which is the whole
    invariant server mode exists to hold; only the decorators above them, which are cheap
    and stateless, are rebuilt per principal.
    """

    profile: str
    adapter: KanbanBackend
    #: AugmentingBackend(adapter) — delegate/polyfill/enforce (decision 2)
    inner: KanbanBackend
    changelog: ChangeLog
    claims: ClaimStore
    dedupe: DedupeStore
    #: the routed backends (`routes.toml`), for the poller; empty without a routes file
    routes: list[Route] = field(default_factory=list)
    blobs: BlobStore = field(default_factory=BlobStore)

    def for_principal(
        self,
        actor: str,
        write_boards: frozenset[str] | None = None,
        read_boards: frozenset[str] | None = None,
        allow: frozenset[tuple[str, str]] = frozenset(),
        label: str | None = None,
    ) -> BoardScopeBackend:
        """The identity half of the stack:

            BoardScope(OperationPolicy(ActorPolicy(Recording(<shared inner>, ...))), boards)

        — recording = every write stamped into the per-profile change-log with the actor
        (decisions 9 & 10); actor-policy = an unidentified connection may read but not write
        (decision 10); operation-policy = a board's own denylist, which no key or flag can
        widen past, and the projects registry, which closes a board to agents unless an
        active project names it; board-scope = confinement to the boards this caller may
        reach, narrowed per-operation by `allow`.
        """
        # The change feed is per-PROFILE, so it spans every board in the store. A scoped
        # connection reading it raw would see the other boards' history — and `list_changes`
        # reads it directly off RecordingBackend, below the decorator that would have stopped
        # it. Wrap the log itself, so the guard cannot be forgotten by the next tool.
        # `ScopedChangeLog` is a read-side filter, not a ChangeLog subclass — it forwards
        # everything else — so this is deliberately the wider type.
        changelog: Any = self.changelog
        if write_boards is not None:
            readable = frozenset(write_boards | (read_boards or frozenset()))
            # `self.inner.get_card`, NOT `self.adapter.get_card`: with routing, the raw
            # adapter resolves only NATIVE cards, so a scoped connection's change feed
            # could never resolve a routed board's card ids to their boards and would
            # silently drop every one of that board's events (comment.added above all —
            # see ScopedChangeLog's own docstring on why board-less events matter here).
            changelog = ScopedChangeLog(changelog, readable, self.inner.get_card, registry_rows)
        recording = RecordingBackend(
            self.inner, changelog, actor, claims=self.claims, dedupe=self.dedupe, blobs=self.blobs
        )
        # an unidentified connection may read, but its writes would land in the log as
        # `actor: unknown` — audited-looking and unattributable. Refused unless a board opts in.
        identified = ActorPolicyBackend(recording, actor)
        # Inside the scope layer on purpose: a board the caller cannot even see is refused
        # for being out of scope, not for being denied — never a pass-through, an unconfined
        # key is bound here too. See the module docstring in core/operation_policy.py.
        policed = OperationPolicyBackend(identified, registry_rows)
        # Directly under the scope layer: a card is stamped with its board-UI link after the
        # last layer that could have refused it. Unset `KANBAN_PRO_UI_URL` = pass-through.
        linked = CardLinks(policed, ui_base())
        # OUTERMOST, and outside the actor layer on purpose: a call outside the scope must be
        # refused before anything asks whether its author was identified. `boards=None` (every
        # existing client, Jan's own connection included) is a transparent pass-through.
        return BoardScopeBackend(linked, write_boards, read_boards, allow, label, registry_rows)


async def open_stack(profile: str | None = None) -> BackendStack:
    """Resolve the active profile (arg > env > 'default') and open its shared half.

    Store profiles need no overlay (full-capability); a backend that cannot hold `ext` gets
    the Tier-2 ExtStore, so work reports / attention / origin work anyway. Workflow lives on
    the board (board.flow), administered over MCP — no config file.
    """
    name = profile or os.environ.get(PROFILE_ENV) or "default"
    try:
        factory = REGISTRY[name]
    except KeyError:
        known = ", ".join(sorted(REGISTRY))
        raise ValueError(f"unknown profile {name!r} (known: {known})") from None
    adapter = await factory()
    # Give the adapter an ext overlay ONLY if it can't store ext itself. A native store keeps
    # ext in the card row where it belongs — a sidecar there would be a second source of truth
    # for data the backend already holds perfectly well.
    ext_store = (
        None if Capability.CUSTOM_FIELDS in adapter.capabilities else ExtStore(ext_path(name))
    )
    default_backend = AugmentingBackend(adapter, ext_store=ext_store)
    # `ext_store` is reused for a route that needs one too — Jira's ext has nowhere else
    # to live, and it is the same kind of data as the default's, just keyed by a Jira
    # issue key instead of a native card id (see `_build_jira_route`). Built lazily: an
    # absent routes.toml (routes_path's whole point) must never touch this file's disk
    # even to CHECK whether it exists, when the default didn't already need it.
    routes = _load_routes(routes_path(), adapter, lambda: ext_store or ExtStore(ext_path(name)))
    inner: KanbanBackend = default_backend
    if routes:
        await warn_collisions(default_backend, routes)
        inner = RoutingBackend(default_backend, routes)
    return BackendStack(
        profile=name,
        adapter=adapter,
        inner=inner,
        changelog=ChangeLog(changelog_path(name)),
        claims=ClaimStore(claims_path(name)),
        dedupe=DedupeStore(dedupe_path(name)),
        routes=routes,
        blobs=BlobStore(attachments_dir(name)),
    )


async def build_backend(
    profile: str | None = None,
    actor: str | None = None,
    write_boards: frozenset[str] | None = None,
    read_boards: frozenset[str] | None = None,
    allow: frozenset[tuple[str, str]] = frozenset(),
    label: str | None = None,
) -> BoardScopeBackend:
    """One process, one identity — the stdio path, and every caller that predates keys."""
    stack = await open_stack(profile)
    return stack.for_principal(
        actor or os.environ.get(ACTOR_ENV) or "unknown", write_boards, read_boards, allow, label
    )


class PrincipalBackends:
    """One backend per principal, over one shared `BackendStack`.

    Lazily opened: a process that never serves a keyed request never opens a second store,
    which is what keeps the stdio and unauthenticated paths exactly as they were.
    """

    def __init__(self, profile: str | None = None, stack: BackendStack | None = None) -> None:
        self._profile = profile
        self._stack = stack
        self._cache: dict[Principal, CoreBackend] = {}
        self._lock = asyncio.Lock()

    async def stack(self) -> BackendStack:
        async with self._lock:
            if self._stack is None:
                self._stack = await open_stack(self._profile)
            return self._stack

    async def get(self, principal: Principal) -> CoreBackend:
        if (cached := self._cache.get(principal)) is not None:
            return cached
        stack = await self.stack()
        # Recomputing under contention is harmless — the decorators are stateless and the
        # state they wrap is the shared stack either way — so no second lock here.
        backend = stack.for_principal(
            principal.actor,
            principal.write_boards,
            principal.read_boards,
            principal.allow,
            principal.label,
        )
        self._cache[principal] = backend
        return backend
