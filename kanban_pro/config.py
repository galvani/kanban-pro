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
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kanban_pro.adapters.hermes import HermesAdapter
from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.adapters.native import NativeStore
from kanban_pro.auth import Principal
from kanban_pro.core import (
    ActorPolicyBackend,
    AugmentingBackend,
    BoardScopeBackend,
    ChangeLog,
    ClaimStore,
    CoreBackend,
    DedupeStore,
    ExtStore,
    OperationPolicyBackend,
    RecordingBackend,
    ScopedChangeLog,
)
from kanban_pro.ports import Capability, KanbanBackend

PROFILE_ENV = "KANBAN_PRO_PROFILE"
DB_ENV = "KANBAN_PRO_DB"
ACTOR_ENV = "KANBAN_PRO_ACTOR"


def _data_dir() -> Path:
    data_home = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    return data_home / "kanban-pro"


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


def dedupe_path(profile: str) -> Path | None:
    """Per-profile idempotency cache db; None = in-memory (memory profile)."""
    if profile == "memory":
        return None
    path = _data_dir() / f"dedupe-{profile}.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def ext_path(profile: str) -> Path | None:
    """Per-profile Tier-2 ext overlay db (backends that can't store ext); None = in-memory."""
    if profile == "memory":
        return None
    path = _data_dir() / f"ext-{profile}.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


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
        widen past; board-scope = confinement to the boards this caller may reach, narrowed
        per-operation by `allow`.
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
            changelog = ScopedChangeLog(changelog, readable, self.adapter.get_card)
        recording = RecordingBackend(
            self.inner, changelog, actor, claims=self.claims, dedupe=self.dedupe
        )
        # an unidentified connection may read, but its writes would land in the log as
        # `actor: unknown` — audited-looking and unattributable. Refused unless a board opts in.
        identified = ActorPolicyBackend(recording, actor)
        # Inside the scope layer on purpose: a board the caller cannot even see is refused
        # for being out of scope, not for being denied — never a pass-through, an unconfined
        # key is bound here too. See the module docstring in core/operation_policy.py.
        policed = OperationPolicyBackend(identified)
        # OUTERMOST, and outside the actor layer on purpose: a call outside the scope must be
        # refused before anything asks whether its author was identified. `boards=None` (every
        # existing client, Jan's own connection included) is a transparent pass-through.
        return BoardScopeBackend(policed, write_boards, read_boards, allow, label)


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
    return BackendStack(
        profile=name,
        adapter=adapter,
        inner=AugmentingBackend(adapter, ext_store=ext_store),
        changelog=ChangeLog(changelog_path(name)),
        claims=ClaimStore(claims_path(name)),
        dedupe=DedupeStore(dedupe_path(name)),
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
