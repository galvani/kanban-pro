# Plan — server mode: one owner of the database

Status: **PROPOSED — awaiting sign-off.** Nothing here has been executed.

## Why

Today there is no server. Every MCP connection is its own process that opens
`~/.local/share/kanban-pro/kanban.db` **directly** (`config.py:86-88` → `NativeStore.open`).
The web UI is not a server the others talk to — it is a fifth peer that happens to speak HTTP.

```
Claude Code ──stdio──> kanban-pro-mcp (proc 1) ─┐
Hermes      ──stdio──> kanban-pro-mcp (proc 2) ─┼──> kanban.db   (one file)
dispatcher  ──stdio──> kanban-pro-mcp (proc 3) ─┤
kanban-pro-ui (proc 4, HTTP :8747) ─────────────┘
```

Every rule this project enforces — legal transitions, check gates, WIP, archive-first, the
change-log — lives in a **library each client loads into its own process**. It holds only because
every client happens to import the same `kanban_pro.core`. That is a convention between cooperating
peers, not a boundary. A client running an older version, or a script opening the DB with plain
`sqlite3`, bypasses all of it.

Three findings in [audit-2026-07-18.md](audit-2026-07-18.md) are symptoms of this one fact:

| Audit finding | Root cause |
| --- | --- |
| §1.1 the guard lived in one consumer, another walked around it | no chokepoint |
| §2.1 concurrent `record_check_result` calls erase each other | N writers, no serialization |
| §2.2 SQLite per-operation, no WAL, no busy timeout | N writers on one file |

**And it is the only architecture in which authentication means anything.** You can only
authenticate what passes through a gate. Today nothing passes through anything.

## Target

```
browser ──HTTPS (tailnet)──> GET  /ui/*    read projections ─┐
browser ────────────────────> POST /rpc     writes            │
kanban-pro-mcp (thin) ──────> POST /rpc                       ├─> kanban-pro-server
dispatcher (via its MCP) ───> POST /rpc                       │     ActorPolicy(
                                                              │       Recording(
                                                              │         Augmenting(NativeStore)))
                                                              └─>   SOLE writer of kanban.db
```

Three rules define it:

1. **One write path.** Every mutation — browser, MCP, dispatcher — goes through `/rpc` and the one
   core stack. The UI gets no private write route. This is audit §1.1 turned into structure instead
   of a guard someone has to remember.
2. **Clients hold no core decorators.** A client is a bare `RemoteBackend` speaking HTTP. If a
   client wrapped `RecordingBackend` too, every write would be recorded twice and enforced twice.
3. **Many read shapes, explicitly derived.** `/ui/*` aggregates (activity, report-times,
   session-log) stay — a card panel that needs six round trips instead of one is a real cost. They
   are read-only projections over the same core, never a second source of truth.

### What the RPC surface actually is — the SERVICE, not the port

**Correction to the first draft of this plan**, which said Phase 1 should expose `KanbanBackend`
and ship a `RemoteBackend(KanbanBackend)` client. That is wrong, and reading `ports/__init__.py`
is what shows it.

The port stops at relations. Claims, attention, work reports, checks, `list_work`, `transitions`
and the change feed are **not on it** — they live on `RecordingBackend` and in the `core.*`
modules. More decisively, the core operations are multi-step read-modify-write:
`declare_checks` does `get_card` → mutate → `_save`. Run that through a port-shaped RPC and it
becomes two round trips with the race in audit §2.1 now spanning a network — strictly worse than
today, and the opposite of the point.

So the RPC surface is the **service surface: the 46 MCP operations**, each executing server-side,
in one call, inside the core stack where the write lock is. The port stays what it always was — an
internal seam between core and adapters, server-side only. There is no `RemoteBackend`.

This is also cheap, because the MCP tools are already plain module-level `async def` functions
(the test suite calls them directly). The server dispatches a method name to one of them against
an explicit allowlist; the client registers generic forwarders under the same names and
signatures, so there is one forwarder implementation rather than 46 hand-written ones.

### Why RPC and not REST

`POST /rpc {method, params}` mirrors the service surface exactly and cannot drift from it.
Hand-writing 46 REST routes means inventing and maintaining a URL/JSON shape for every operation,
for a **private protocol between our own client and our own server** — REST's discoverability buys
nothing here.

The existing 19 routes are UI-shaped (`activity`, `report-times`, `session-log`, `sessions`,
`agents/{name}.svg`, `retry`). They answer "what does this screen need", not "what can you do to a
board". They stay, under `/ui`, as reads.

## Identity: principal vs actor

The thing this unlocks. Today `actor` is **self-declared** (`--actor agent:claude-code`) and
anyone can claim anything — audit §1.5 showed a connection stamping `human:jan` on its own writes.

- **principal** — what the credential *proves*. From the bearer token, or from Tailscale's
  `Tailscale-User-Login` header for browser requests.
- **actor** — what the connection *declares*, and what the change-log stamps (unchanged).
- **binding** — an actor claim must be in its principal's allowed set, or the request is refused.

The change-log records **both**, so a mismatch is visible forever rather than inferred.

**Honesty about what this buys.** Everything on this box runs as uid `jan`, so a token in a file
readable by `jan` does not stop a determined local process — it can read the token. What it does
stop is **accidental misattribution**: a harness configured with the wrong actor, or the `owner=`
forgery, now fail loudly instead of writing under someone else's name. That is the frequent, real
failure (`actor_policy.py`'s docstring records a session that wrote a whole board as `unknown`).
Real isolation would need a uid per agent or `SO_PEERCRED` on a unix socket — out of scope, and
probably not worth it for a personal board. **The docs must say this, not imply a security
boundary the deployment cannot provide.**

## What it fixes for free

- **§2.1 lost check writes** — one process can serialize per-card writes (an asyncio lock keyed by
  card id) without distributed coordination.
- **§2.2 SQLite contention** — a single writer process; WAL + busy timeout set once at open.
- **§1.5 `owner=` forgery** — the server derives the lease owner from the principal; it stops being
  caller-supplied.
- **Version skew** — one process, one code version. No more "the long-lived MCP server is running
  the class it imported at startup".

## Checklist

### Phase 0 — prerequisites (no architecture change)

- [ ] Keep `build_backend()` returning the **local** stack. Tests construct backends directly and
      must keep working unchanged — this de-risks everything below.
- [ ] Decide the wire error mapping: `NotFound` / `Conflict` / `Unauthorized` / `NotSupported` /
      `BackendUnavailable` → HTTP status + taxonomy code, round-tripped back to the same exception
      type client-side. The MCP error surface is already taxonomy-coded; it must not change.

### Phase 1 — transport

- [ ] `POST /rpc`: `{"method": str, "params": {...}}` → dispatch to the named MCP service function
      against an **explicit allowlist** (never `getattr` on arbitrary input).
- [ ] Params validated against each operation's real signature, so a bad call fails at the edge
      with the same error a local call would raise.
- [ ] Generic client-side forwarder: one implementation registered under all 46 names, driven off
      the shared signatures — not 46 hand-written stubs.
- [ ] Round-trip test: every operation exercised client → server → `NativeStore`, asserting
      identical results and identical taxonomy-coded errors to the local path.

### Phase 2 — the server

- [ ] `kanban-pro-server` entrypoint (or a `--serve` mode on the existing UI app — decide, see
      Open decisions).
- [ ] WAL + `busy_timeout` set once at store open.
- [ ] Per-card asyncio write lock; make `record_check_result` and `native.move_card`
      read-modify-write atomic under it (audit §2.1).
- [ ] systemd **user** unit, opt-in like `kanban-dispatcher.service`. Never auto-enabled.
- [ ] Health endpoint + a clear failure mode when the server is down.

### Phase 3 — MCP becomes a client

- [ ] `--server URL` (env `KANBAN_PRO_SERVER`) selects `RemoteBackend`; absent = today's local
      stack, so nothing breaks until the flag is passed.
- [ ] `--print-config` emits the client form for each harness.
- [ ] **Availability change, call it out:** MCP currently works standalone. As a client it needs
      the server up. Decide: auto-start on first connect, or fail with a message naming the unit.

### Phase 4 — authentication

- [ ] Token store `~/.config/kanban-pro/tokens.yaml`, hashed at rest, `0600`:
      `{token_hash: {principal, allowed_actors[]}}`.
- [ ] `Authorization: Bearer` + `X-Kanban-Actor` on every `/rpc` call.
- [ ] Refuse when the declared actor is not in the principal's allowed set.
- [ ] Trust `Tailscale-User-Login` as principal **only** when the request arrives via the Tailscale
      proxy — the app must not be reachable directly, or a client can just set the header itself.
- [ ] Record principal alongside actor in the change-log (schema addition — additive, nullable).
- [ ] Loopback-without-token policy: refuse by default, `allow` opt-in for a single-user box.
      Mirrors the existing `anonymous_writes` board opt-out.
- [ ] Derive lease owner from principal; drop caller-supplied `owner=` (audit §1.5).

### Phase 5 — the UI split

- [ ] Move the 19 existing routes under `/ui`, reads only.
- [ ] Repoint every UI **write** at `/rpc` — including `PATCH /api/cards/{id}`, the route that
      caused audit §1.1. Deleting it is the point of the exercise.
- [ ] SSE (`/api/events`) stays; it is a read.

### Phase 6 — Tailscale (optional, decide separately)

- [ ] Container with its own `tailscaled` → own MagicDNS name `kanban-pro.<tailnet>.ts.net` +
      HTTPS. (`tailscale serve` on the host gives a path under `aida.<tailnet>.ts.net` instead —
      simpler, no container, no separate node identity.)
- [ ] Bind the app to the container-internal interface only.
- [ ] Never enable Funnel: public requests carry no identity and would defeat Phase 4.
- [ ] SQLite bind-mount only matters if the server is containerized — the DB must have exactly one
      writer, so the server and the volume must not be split.

### Phase 7 — close the door

- [ ] Once every client is remote: make direct `NativeStore` access the server's private business.
- [ ] Docs: SPEC architecture section, README deployment, AGENTS.md, `docs/internals.md` layer
      diagram, and the honest note about what auth does and does not buy.
- [ ] JOURNAL entry + CHANGELOG.

## Decisions (Jan, 2026-07-18)

1. **A separate `kanban-pro-server` binary.** Not `--serve` on the UI app. The UI stays on-demand
   and becomes one client among several; board availability is not coupled to the UI running.
2. **Server down → fail loudly.** No fallback to direct DB access. A fallback would reintroduce the
   multi-writer problem this whole change exists to remove, and would do it silently, at exactly
   the moment nobody is watching.
3. **Server mode lands before the `flow` → `transitions` rename**, so the rename applies to a
   surface that is not about to move.
4. **The unit is required.** No auto-start on first connect. An MCP client that cannot reach the
   server errors with the systemd unit name in the message. This is a real regression from today's
   standalone MCP and is accepted deliberately: an implicit auto-start would mean any agent could
   bring up the board's sole writer as a side effect of connecting.

### Still open

- **Does the dispatcher need changes?** It reaches the board only through its MCP client and
  defines its own `TransitionInfo`, so probably none. Verify before assuming.

## Risks

- **Availability.** A board that needs a running server is a board that can be down. Today it
  cannot. This is the single biggest behavioural regression and the reason Phase 3 needs a decision
  on auto-start.
- **Latency.** Every port call becomes an HTTP round trip. `list_work` already calls `transitions()`
  per card (audit §17); over RPC that becomes N round trips and will need batching server-side.
- **Partial migration.** While some clients are local and some remote, there are still N writers and
  the guarantees are *weaker* than either end state. Keep the window short and land Phase 3 for all
  harnesses together.
