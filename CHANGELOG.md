# Changelog

What changed, for people who *use* kanban-pro. The reasoning behind each decision —
what was rejected, what broke, what's still a lie — lives in [JOURNAL.md](JOURNAL.md).

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); this project
uses [Semantic Versioning](https://semver.org/). Until 1.0.0 the canonical model, the MCP
tool surface, and the `ext` conventions may change without a major bump — pin a commit if
you need stability.

## [Unreleased]

Nothing yet.

## [0.1.0] - 2026-08-06

The first tagged release. Everything here had landed on `main` untagged against a package
that permanently reported `0.0.1`; this is where that stops. The version is now single-sourced
and every long-lived surface reports it — `--version`, `GET /api/meta`, `kanban://capabilities` —
because a server runs the classes it imported at startup, so "which build am I talking to" has
to be answerable without reading the source tree.

### Added

- **`list_work(…, board_id=…)` — narrow the queue to one board.** The queue is *actor*-scoped,
  so without this it spans every board in the store and the other boards' cards look exactly
  like yours — a poller driving one board cannot tell the difference. An unknown `board_id` is
  `not_found`, never an empty queue, because "no work" and "no such board" must not be the same
  answer. On a board-scoped connection, naming a board outside the scope is refused rather than
  filtered to empty.
- **The version is single-sourced and readable from a running server.** `kanban_pro.__version__`
  is the one definition (`pyproject.toml` reads it via hatchling, so the two cannot drift), and
  every long-lived surface reports it: `kanban-pro-mcp --version`, `kanban-pro-ui --version`,
  `GET /api/meta`, and the `kanban://capabilities` resource. A server holds the classes it
  imported at startup, so "which build am I actually talking to" needed an answer that does not
  come from reading the source tree.
- **API keys — the key is the identity (`--keys`, HTTP only, off by default).** A keyfile maps
  each token to the actor it writes as and the boards it may read and write, so one HTTP server
  serves every agent instead of one process per actor. Two rules define it:

  **Auth on means the key is required.** No exempt paths — not the board page, not the icons,
  not `/api/docs`. Anything without a valid key is `401`. Clients send
  `Authorization: Bearer kp_…`; a browser presents its key once as `/?key=…` and the server
  parks it in an HttpOnly cookie and redirects to drop it from the URL. That is a way of
  presenting the key, not an exemption.

  **No permission granted means access denied.** A key with no `write`/`read` reaches **no
  board** — it authenticates and is then refused everything, and the server names it at
  startup. `write = ["*"]` is the only way to be unconfined and has to be typed out, so no
  omission can leave a key wider than intended.

  `kanban-pro-mcp --issue-key LABEL` prints a stanza with a generated token. The keyfile is
  refused at load if it is readable by group/other, has a token under 24 characters, names an
  actor that is not `kind:name`, reuses a token, carries a field kanban-pro does not know, or
  sets `read = ["*"]` alongside a narrower `write` (not expressible in the scope layer, so it
  is refused rather than quietly granted as something else). **Without `--keys` there is no
  authentication and nothing changes** — `--actor` still applies to the whole process, and
  stdio is untouched.
- **Per-board access control (`--board`, `--board-ro`), off by default.** Confines a connection to
  the boards it may write and the boards it may only read. Scope covers **reads too** —
  `list_boards`, `list_work` and the change feed are filtered — and a call that cannot be resolved
  to a board is refused rather than passed through. Omit both flags and the connection is
  unconfined, as before.
- **Checks — a card's verification contract, and the only card state that gates the flow.**
  `Card.checks[]` + three tools: `declare_checks` (what must be proven — the spec's job),
  `record_check_result(card_id, key, status, evidence)` (what happened — the worker's job), and
  `retract_check(card_id, key, reason)` (dropping a gate, reasoned and permanently attributed).
  New `CHECKS` capability; new change-log kinds `check.declared|resolved|retracted`.

  `status` ∈ `pending|passed|failed|skipped|blocked` — **only `passed` satisfies a required
  check**. `skipped` ("chose not to run it") and `blocked` ("could not run it") are recorded
  honestly and still gate the card; `evidence` is mandatory on every result. You may only record
  against a key someone else **declared**, so a greener check under a new name cannot stand in for
  a required one — which is exactly how a card once reached the rebaser with the bug it was opened
  for still unverified (AIR-2915). `update_card` refuses a `checks` patch: a whole-list replace
  would let the party being gated delete the gate.

- **The verification gate — `set_check_gate(board_id, column_ids)`.** Names the lanes that
  **refuse** a card whose required checks have not passed. Entry raises `Conflict` naming the
  failing keys — on **every way in**: `move_card`, `add_placement`, and `create_card` (a card must
  not be *born* in a gated lane). A card with **no checks at all** is refused too: an empty
  contract is not a pass, it is a card nobody specified.

  Enforced in `AugmentingBackend`, **beside the flow and WIP rules** — so no client can
  route around it: not a worker, not the dispatcher, not a script writing straight to the store. A
  gate that lives in one consumer is only as good as that consumer's coverage, which is precisely
  how the dispatcher's (correct) verification backstop still let AIR-2915 through — it inspected
  builder roles only, so the reviewer's APPROVE was routed onward unread. `force=true` overrides
  and stamps `forced: true` on the event forever.

  **Off by default on every board** — a board whose cards declare no checks must not find its
  lanes locked. For the `agent-lifecycle` preset the merge boundary is `waiting-for-mr` + `done`.

  **The gated party cannot write its own contract — enforced, not asked for.** Whoever holds the
  card's claim is refused `declare_checks` / `retract_check` (`Unauthorized`); they may only
  `record_check_result`. A backend that cannot store checks raises `NotSupported` instead of
  silently dropping the contract and leaving every gated lane open.

  **Purely additive** — existing agents keep working and simply never call the new tools; with no
  checks declared and no gate configured, nothing changes for any board.


- **Card ids are a board setting — `board.id_scheme`.** A 32-hex uuid is more id than a
  card needs, so a board now says what its cards are called: `short[:N]` (`k7f3q9xw`),
  `prefix:KAN[:N]` (`KAN-k7f3q9`), or `seq:KAN` (`KAN-1`, `KAN-2`, …); unset stays uuid.
  It's board data like the flow, set wherever a board is set up — `init_board(…,
  id_scheme=…)`, `create_board`, the HTTP API — and changeable with `update_board`. Each
  board counts on its own (`KAN-1` and `OPS-1` coexist), and changing a live board's scheme
  never rewrites the ids it already handed out. Random ids use a Crockford-style base32
  alphabet without `i`/`l`/`o`/`u`, so they survive being read aloud. The scheme covers
  cards only — board/column/comment ids stay uuids. `seq:` counters live in the store, so
  they survive restarts and skip numbers already taken; `hermes` mints ids its own way and
  ignores the scheme.

- **`kanban-pro-mcp --install-skills [DIR]`** — copy the example agent skills
  (`kanban-orchestrator`, `kanban-worker`, `kanban-pro-work-reporting`) into a skills dir
  (default `~/.claude/skills`); never overwrites an existing one. Surfaced by
  `--print-config claude`.
- **MCP server** over stdio — 41 tools and 9 `kanban://` resources. No daemon, no port;
  your harness spawns it. `--print-config claude|codex|opencode|hermes` prints the
  registration snippet.
- **Orientation instructions** in the MCP `initialize` result, so a connecting agent
  learns the board's rules (claim before touching, archive-first deletes, audited
  `force`) before its first call rather than after its first rejected one.
- **Native SQLite store** as the default backend, plus a `memory` profile (ephemeral) and
  a `hermes` adapter. All three pass one shared contract suite.
- **Actor identity** — `--actor agent:claude-code` / `human:jan`, stamped on every write.
- **Append-only change-log** with cursors: `list_changes(since)` to pull, and
  `wait_changes(since)` to long-poll (blocks until events land; `since=-1` probes the
  head without replaying history). A consumer that was down resumes from its cursor.
- **Claim/lease work distribution** — `list_work` returns your cards with their legal
  moves inline; `claim_card` is an atomic CAS lease with TTL, `heartbeat_claim` renews,
  and a crashed worker's lease expires so its card is reclaimable.
- **Flow engine** — `flows.yaml` declares named schemes and legal column transitions;
  `list_transitions` / `list_flows` expose them. Per-card schemes via
  `ext["kanban_pro.scheme"]`, one-off inline flows via `ext["kanban_pro.flow"]`, a
  built-in `free-roam`, and a `force=true` override that stamps `forced: true` on the
  event. No `flows.yaml` → the whole board is free-roam.
- **Structured work reports** — `record_work_report` upserts sections (`about`, `plan`,
  `findings`, `needs`, `analysis_log`, `checks`, `verdict`, `handoff`, `questions`) by
  item id, emitting a `work_report.updated` event. `answer_work_report_question` resolves
  a question and mirrors the answer as a comment. This is the handoff contract between
  one agent and the next.
- **Attention flag** — `raise_attention(card_id, reason, for_actor)` routes a decision to
  any actor, `agent:architect` as readily as `human:jan`, through the change-feed.
  `clear_attention` retires it.
- **Agent-safety semantics** — archive-first deletes (a live card cannot be purged),
  empty-only board/column deletes, WIP limits enforced on every move, and idempotency
  keys so a retried create returns the original instead of a duplicate.
- **Capability reporting** — `kanban://capabilities` reports each capability as `native`,
  `polyfilled`, or `unavailable` for the active backend.
- **Optional web board** (`kanban-pro-ui`, never auto-starts) — SSE-fed, drag-and-drop,
  card detail with activity timeline and relations, a live tail of the running agent's
  session log, and card retry.
- **Migration tool** (`kanban-pro-migrate`) — copies any profile into any other;
  idempotent, dry-run first, provenance-stamped. Has moved a real 172-card board.
- `docs/configuration.md`, `llms.txt`, `CONTRIBUTING.md`.

### Changed

- **Docs now call the engine a state machine, and name the identifiers it will use.** The
  concept a board enforces is a **state machine** (states + declared transitions) — the docs
  say so throughout, instead of calling it a "flow". **No API changed**: `set_flow`,
  `list_flows`, `clear_flow`, `board.flow`, `ext["kanban_pro.flow"]` and
  `flows-default.yaml` all still ship under exactly those names, and every tool reference
  and skill file still names what works today. A planned migration to `transitions`-based
  identifiers (`replace_transitions`, `clear_transitions`, `list_board_transitions`) is
  documented in [SPEC.md § Terminology](SPEC.md#terminology) — **not implemented, and it
  will land as a hard cut with no deprecation aliases**, because two names for one
  operation is worse than one loose name when your callers are agents.


- **A Checklist gates nothing, and is no longer described as a "definition of done."** That
  wording invited the reading that ticking the boxes meant the card was verified. `done` on a
  checklist item is a note the ticker wrote about itself; verification that blocks a card is a
  **Check** (above), which may reference a checklist item via `checklist_item_id`.
- **The work report's `checks` section is narrative only** and no gate reads it. It predates
  `Card.checks[]` and still works, so existing writers don't break.
- **`apply_patch` no longer round-trips values through `model_dump()`, and deep-copies them.**
  `model_copy(update=…)` re-validates nothing and copies nothing: a dumped model-typed field (the
  new `CardPatch.checks`) landed in the entity as plain **dicts**, and the entity then held a
  **reference** to the caller's list — mutating the patch afterwards silently mutated the stored
  card. Both are fixed for every list/dict field, not just `checks`; scalars are unaffected.

- **Card ids are minted by the store, not by the caller.** `Card.id` now defaults to `""`
  — "mint me one" — and `create_card` fills it in the shape the card's board asks for.
  Pinning an id still works (migration preserves the source's ids); the MCP/HTTP surface is
  unchanged, since `id` was already optional there.
- **`create_card` refuses an id that already exists** (`Conflict`) instead of silently
  overwriting that card — the guard that makes short random ids safe. Re-importing over
  existing cards is now explicit: `create_card(card, overwrite=True)`, which is what
  `kanban-pro-migrate` uses to stay a re-runnable upsert.
- **Workflow is now board data, not a config file.** Transition rules moved out of
  `flows-<profile>.yaml` (retired, along with `$KANBAN_PRO_FLOWS`) and onto the board as
  `board.flow` — allowed moves keyed by **column id**, administered over MCP. New tools:
  `set_flow`, `set_transitions`, `clear_flow`, and `init_board` (onboard a new board from a
  preset: `blank` / `simple-kanban` / `docs` / `agent-lifecycle`). `list_flows` now reports
  each board's flow instead of YAML schemes. Because edges reference the board's own
  columns, a flow can't dangle: `set_flow` refuses unknown column ids and `delete_column`
  cascades to strip edges. A per-card inline flow (`ext["kanban_pro.flow"]`) and the
  `"free-roam"` per-card escape are unchanged. `WORKFLOW` is now reported `polyfilled`
  wherever the backend doesn't own its own workflow.

### Fixed

- **The documented install path was broken by MCP SDK 2.0.** `mcp` was required as
  `>=1.28.1` with no upper bound. SDK v2 (2026-07-28) rebuilt the protocol layer and removed
  `mcp.server.fastmcp` — the import this server is built on — so `uvx --from git+…`, which
  resolves from package metadata and never sees `uv.lock`, installed 2.x and died with
  `ModuleNotFoundError: No module named 'mcp.server.fastmcp'`. Now pinned `>=1.28.1,<2`.

- The web board no longer freezes on writes from another process. A closed `EventSource`
  (server restart, laptop sleep, dropped connection) was never replaced; the stream now
  reconnects with backoff, refreshes on regaining focus or connectivity, and the server
  emits an idle heartbeat so a dead connection surfaces instead of hanging silent.
- The `done` lane sorts by recency rather than creation order.

### Known limitations

Stated plainly, because the docs used to imply otherwise:

- **No CLI.** It's described as a primary interface throughout the design docs; it does
  not exist.
- **Checklists are write-once.** `Card.checklists[]` is accepted at `create_card` and
  persists, but no API can tick an item — `CardPatch` has no `checklists` field. Use the
  work report's `plan[]` / `checks[]` for a live to-do list on a card.
- **`list_work` does not surface attention.** An agent that only polls its work queue
  will never see a question raised for it; watch `wait_changes` for `attention.raised`.
- **`clear_attention` is not access-controlled.** Any actor may clear any flag. The
  clearing actor is recorded, so it is auditable rather than prevented.
- **No bulk operations**, despite `bulk_create`/`bulk_move`/`bulk_update`/`bulk_archive`
  appearing in earlier docs. They were never implemented.
- **No Jira or Trello adapter, no multi-mount, no cross-backend sync.**
- **No MCP push notifications and no webhook listener registry.** `wait_changes` plus a
  stored cursor is the supported way to receive events.
- **No human-readable card keys.** Ids are uuid hex; `PRO-12` in the docs is aspirational.
- **The HTTP layer serves the web UI**, not a full canonical REST surface.
- **Write-through encoding is designed, not built.** With a backend attached, Tier-1 rules
  (WIP, flow) store nothing anywhere, but polyfilled comments and relations live in
  kanban-pro's overlay rather than in the backend's own containers.
- **Idempotency keys are optional**, though SPEC decision 8 specifies them as required.

### Security

- Licensed **AGPL-3.0-only** as of 2026-07-10 (previously unlicensed, i.e. all rights
  reserved). If you distribute a modified version, or run one as a service others can
  reach, you must publish your source.

[Unreleased]: https://github.com/galvani/kanban-pro/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/galvani/kanban-pro/releases/tag/v0.1.0
