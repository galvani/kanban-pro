# Changelog

What changed, for people who *use* kanban-pro. The reasoning behind each decision —
what was rejected, what broke, what's still a lie — lives in [JOURNAL.md](JOURNAL.md).

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); this project
uses [Semantic Versioning](https://semver.org/). Until 1.0.0 the canonical model, the MCP
tool surface, and the `ext` conventions may change without a major bump — pin a commit if
you need stability.

> **The releases below 0.12.1 were reconstructed** from JOURNAL.md and the git history on
> 2026-08-06. The project shipped continuously from 2026-07-03 without ever tagging, so the
> dates are real and the boundaries are a reading of where one body of work ended and the
> next began — not a record of seventeen separate publish events.

## [Unreleased]

### Added
- **`list_flows` takes an optional `board_id`.** One board's transition map and routes, in the
  same shape as the full answer (one entry under `boards`); an unknown id is refused. Without
  it the answer still carries every board and grows with the store.
- **One keyed HTTP server serves every tool surface, each at its own path.** `/mcp` is the
  full surface, `/mcp-lite` the worker surface (31 tools), `/mcp-planner` the planner surface
  (worker + `create_card`, `declare_checks`, `add_relation`) — one process, one backend stack,
  the same key guard in front of all three. A surface narrows what a client is shown; the
  key's grant stays what it may do. `--http` now refuses `--surface`, which applies to stdio.
- **The worker and planner instructions carry the full rules a worker can break.** The checks
  rules (a `blocked` result needs the attempted `$ ` command, never record a cheaper check)
  and the asking rules (questions go in the work report's `questions[]`, `severity`
  block/warn/info, `block` refused in an auto-clear lane, `list_work` does not surface
  attention) are shared verbatim with the full text. The worker surface gained `get_board`,
  `list_boards` and `list_flows`.
- **Attachments: links and files in one list.** `add_attachment(card_id, url=… | file_path=…, title?)`,
  `remove_attachment(card_id, attachment_id)` and `read_attachment(card_id, attachment_id, max_chars?)`
  over MCP; `POST /api/cards/{id}/attachments` (link), `POST …/attachments/upload` (multipart file),
  `DELETE …/attachments/{att}`, `GET …/attachments/{att}` (download) and `GET …/attachments/{att}/text`
  over REST. A stored file keeps a `url` to its download route, so existing link entries and file
  entries read the same way; `file` carries name, size, content type, sha256 and whether a text
  rendition exists. PDFs (`pdftotext`, falling back to `pypdf`), plain text and Markdown get one,
  cut at 100 000 characters by default (`KANBAN_PRO_ATTACHMENT_TEXT_MAX`). Uploads are capped at
  25 MiB (`KANBAN_PRO_ATTACHMENT_MAX_BYTES`). `file_path` reads only under
  `KANBAN_PRO_ATTACHMENT_ROOTS`. Files live in `kanban-attachments/` beside the db. New capability
  `ATTACHMENTS_FILES`; new events `attachment.added` / `attachment.removed`. The board's card
  dialog (Spec tab) and situation page (Links block) list, add, upload (button or drop) and remove
  both kinds. `create_card` accepts link entries only; files are added after. `copy_card` shares
  a stored file with the copy.

### Fixed
- Model prices carry their own cache read and cache write rates per model, instead of deriving both from the input rate at a fixed 10% / 125%. Those factors are right for Opus 5, Sonnet 5 and Haiku and wrong for the models whose cache reads are cheaper than a tenth of input, so Claude Opus 5.5 and Claude Fable were being overcharged in every report. `KANBAN_MODEL_PRICES` accepts `[substring, input, output, cache_read, cache_write]`; a legacy 3-element entry keeps the old derived rates.
- Claude Opus 5.5 is priced as itself rather than falling through the `opus` substring into Opus 5's rates, which overstated it by about 39%.

### Added
- Spend now separates the three kinds of prompt token — `fresh_tokens`, `cached_tokens` and the new `cache_write_tokens` — per run, per role and per card, and the board's spend cell shows the cached share as a percentage. A cache write is priced at 125% of the input rate; it used to be counted as ordinary input, because `prompt_tokens` is the whole prompt and only the cached half was being subtracted.
- `kanban-pro-spend` (also `python -m kanban_pro.core.spend`): where the model budget went over a window, by role — runs, the cards behind them, the fresh/cached/written split with the cache hit rate, output, list-price cost and model hours. The per-card view answers what a card cost; this answers which role is spending.
- Named routes: `board.routes` + `set_route`, a card follows one via `ext["kanban_pro.route"]`; enforced on `move_card`, reported by `list_transitions.route`, shown and set on the board page.

- `board.ext["human_gates"]` is enforced, not only drawn: on a card resting in a gate column,
  `clear_attention` and `answer_work_report_question` are refused for a non-human actor, and a
  gate-named check is recorded by nobody but a human. `board.ext["human_gates_relay"]` names the
  actors allowed to close a gate on the person's behalf. See docs/configuration.md.

### Added

- **A human's answer can hold a role off the card — and the board enforces it.** A decision a person recorded on a card used to be prose: on 2026-09-01 Jan answered a card's q3 "drop review, hand me the rest", the orchestrator filed it as a comment, and the next morning another agent session set the assignee back to `reviewer` and re-dispatched it — a day of runs and eleven messages, because nothing *refused* the reassignment. `ext["kanban_pro.hold"]` (`{roles, by, reason, at}`) is that answer as a mechanism. `answer_work_report_question(…, hold_roles=["reviewer"])` writes it in the same call as the answer, with the question and its text as the reason. From then on an agent's `update_card` assigning a held role, a `finish_card(handoff)` to it, and a `claim_card` as it are all refused — below every interface, in `core/protected.py` beside the checks and work-report guards — with a message that says who set the hold, since when, and why. An agent may add roles to a hold and never remove one; only a `human:*` actor lifts it, and a human assigning a held role lifts that role, because the assignment is the decision. The REST answer endpoint takes `hold_roles` too; `get_card` shows the hold in `ext`.

- **A third tool surface: `--surface planner`.** The worker loop plus exactly what a role that *specifies* work needs to mint it — `create_card`, `declare_checks`, `add_relation` — and nothing that edits boards, columns or flows. It exists because the board models a human sign-off (an estimate approval) as checks on the build card, and the role that knows the estimate was the one role that could not record it: it fell back to a free-form question and the cost got folded into a plain go/no-go. The planner declares the contract first and assigns last, and still records no check results. `--print-config` with this surface prints a spawn command carrying `--surface planner` (there is no `-lite`-style alias), so a copied registration cannot silently start a full server.

- **A second board layout: the Tasks view** (`Lanes | Tasks` toggle in the header, deep-linkable
  as `#view=tasks`). The same snapshot transposed from lane-major to family-major: one card per
  task (parent + its subcards indented beneath, titles deduped to what they add), sorted by
  urgency. Each task leads with a **derived verdict** (needs you · blocked · stalled · running ·
  waiting · verified · done — attention outranks a live claim outranks lane position, so a card
  wearing a BLOCK flag in the `running` lane reads *blocked*) and **one next-step line** — the
  open question's own text, a human gate's wording, a failing check, the worker's handoff, or a
  drafted customer reply waiting to be sent. Cards glow in their verdict's hue, subcards roll up
  as lane-colored cells on the parent, a live claim rides the card as the working-agent
  animation, and rows carry copy-id and text selection never triggers the card dialog.
- **Chat with verde, on the board** — one persistent conversation per card (session pinned in
  `ext["verde.chat"]`, held in verde's own opencode store) plus a board-wide thread. A
  collapsible dock beside the Tasks view (per-row 💬 buttons target it; the task being discussed
  is highlighted), and a Chat tab in the card dialog. New endpoints
  `GET/POST /api/verde/chat/{key}`; the chat component is vendored and served locally
  (`/vendor/deep-chat.js`) — the board never loads UI assets from the internet.
- **The blocked lane confesses what it cannot hold** — a `+N elsewhere` badge on its header
  counts this board's cards that are block-flagged or waiting on an answer while parked in
  another lane, which is why the dashboard's "blocked" number exceeds the lane's.
- **Search across every board** — one field in the board header (`/` or Ctrl/⌘-K) finds a card
  on any board this connection can see, without opening each one. Ranked, not filtered: an id or
  ticket key beats a title, which beats a mention in the spec, so Enter opens the top hit.
  Arrows move, Esc backs out; opening a hit switches to that card's board first. Archived cards
  stay out of the way unless nothing live matches, and a miss says how many cards on how many
  boards were actually searched. A board-scoped connection searches only its own boards.
  New endpoint: `GET /api/search?q=…`.

### Fixed

- **`add_comment` takes `card_id` and `body` directly.** It used to accept only a wrapped
  `comment={card_id, author, body}` object while its own description named the three fields
  flat — so a caller that believed the description was refused, and a smaller model reading
  the schema fell back to `comment="<the text>"`, a bare string naming no card. Across verde's
  session logs that cost **123 refused calls**, 100 of them that string; one signals worker
  retried 13 times and its bug write-up never reached the board. `author` now defaults to the
  connection's actor, a plain string in `comment` is read as the body, and passing both shapes
  at once is refused rather than silently resolved. **The wrapped form still works** — no
  caller needs changing.
- **A work_report list item may be a plain string, and no longer needs an id you invented.**
  `{"findings": ["…", "…"]}` is accepted and stored as `{"id": …, "text": "…"}`; an item with
  no `id` gets one derived from its content, so re-sending the same item updates its row
  instead of appending a copy. Supply your own `id` when you mean to revise an item later.
  Singleton sections (`about`, `verdict`, `handoff`, `reproduction`) now really do accept a
  plain string, which `WORK_REPORT_SCHEMA` has advertised all along and `finish_card` alone
  refused. Deep argument shapes are where smaller models fail hardest: one worker emitted
  JSON whose keys were re-quoted inside their own values, was refused for a missing item id,
  and retried the identical broken call 210 times before it was killed.
- **A work_report section name carrying its own quotes is understood.** The same models emit
  the key as `'"findings"'`, which was refused with *unknown work_report section `'"findings"'`;
  expected one of [..., `'findings'`, ...]* — an error naming the right answer in its own list
  while the caller cannot see what differs. One run read that message 189 times across 53
  minutes and re-sent the identical key every time. Quotes are stripped; a genuinely unknown
  section is still refused, and `'"_v"'` is still reserved.

## [0.11.1] - 2026-08-06

### Fixed

- **The documented install path was broken by MCP SDK 2.0.** `mcp` was required as
  `>=1.28.1` with no upper bound. SDK v2 (2026-07-28) rebuilt the protocol layer and removed
  `mcp.server.fastmcp` — the import this server is built on — so `uvx --from git+…`, which
  resolves from package metadata and never sees `uv.lock`, installed 2.x and died with
  `ModuleNotFoundError: No module named 'mcp.server.fastmcp'`. Now pinned `>=1.28.1,<2`.

## [0.11.0] - 2026-08-06

Authentication and per-board access control: one server can serve every agent, and neither identity nor scope is anything a client declares about itself.

### Added

- **`finish_card` — end a turn in one call, or not at all.** A worker ending its turn made
  eight-plus independent, non-atomic writes (a `record_work_report` per section, a
  `record_check_result` per check, `update_card`, `move_card`, `release_claim`), and any
  subset could land. A partial handoff was a legal board state, and one card burned five
  dispatches on it: every section written, attention cleared, and the assignee never changed,
  so the next dispatch re-ran the same role. `finish_card` takes the whole ending — report,
  check results, assignee, lane, claim — and applies it as one operation.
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

### Changed

- **mypy strict passes.** The interfaces annotated their backend as the PORT
  (`ports.KanbanBackend`), but no interface talks to an adapter — they talk to the assembled
  core stack, so every legitimate `transitions` / `force=` / `idempotency_key=` call was a
  type error. New `core.CoreBackend` names that surface: the port widened by what the stack
  guarantees. Widening the port itself would have been wrong — a Jira adapter has no business
  implementing claims or dedupe.

## [0.10.0] - 2026-08-05

### Changed

- **A `blocked` check must name the command that was blocked.** `blocked` is the most
  expensive status on the board — the only one that ends the pipeline and spends a person —
  and it was doing the work of "I didn't try": a card recorded two checks blocked with
  *"No docker compose stack running"* while its transcript contained no matching command, and
  the stack was down exactly as the card already said. Every prompt in the harness forbade
  this in capitals; a rule an agent can talk itself out of is deterred only after the fact.
  So it moved into the write path — `record_check_result` and `finish_card` share a validator
  that refuses a `blocked` result whose evidence has no line beginning `$ `. `skipped` and
  `failed` are untouched: one is an admission, the other a red result, and neither claims an
  attempt nobody made.
- **The card panel is one reading column.** It had grown three nested column systems, and on
  a real blocked card the head took 400 of the panel's 1128px before any content. Spec gets
  its own tab, Discussion splits into Comments and Activity, and everything reference-shaped
  lives in one rail that belongs to the report tab. Move-to becomes the card's lane flow:
  the path so far from the change-log, what the server will accept from *this* lane, and
  refused lanes behind a deliberate select because forcing is stamped `forced: true` forever.
- **The activity list groups by lease and stops rendering storage echoes.** A work-report
  section lives in the card's `ext` and a check result in its `checks`, so every such write
  logged a second `card.updated` row milliseconds later — on real cards, 50 events were 29
  and 200 were 131. Those twins are dropped when a real write by the same actor sits within
  3s of them; what survives says `bookkeeping` and names the `ext` sub-keys it touched.

### Fixed

- You can type a paragraph into an answer box. The field lost focus every couple of seconds
  and took the draft with it — the panel re-renders on every change-feed event and rebuilt its
  sections with `innerHTML`, so an agent working the card wiped the box under you.

## [0.9.0] - 2026-07-22

### Added

- **A card can say "watch me" — `ext.context_watch`.** The board becomes the registry a
  context-watcher reads, instead of a list kept somewhere else. Off is the *absence* of the
  flag rather than a stored `false`, so a card nobody has touched and a card explicitly
  switched off read identically and the consumer needs one rule.
- **The card's own text is editable.** The panel could act on everything *around* a card —
  move, comment, answer, clear attention — but the two fields that say what the card IS were
  read-only, so fixing a title or a spec meant leaving for the MCP. Title and description are
  now edited in place, and the panel is two columns: what the card says, and what it is.

### Changed

- **A worker log is tagged by voice.** The parser knew only the older `[called ` / `Tool
  result` markers, so every line of the dispatcher's current format fell through to a plain
  line — the agent's reasoning rendered exactly like the tool chatter around it, and the whole
  log read as one grey wall. On a live 189-line log that is now 86 `assistant`, 54 `tool_use`
  and 58 machinery lines.

## [0.8.0] - 2026-07-18

The audit release. A guard that lives in one consumer is not a guard.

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


- **The write guards moved below every interface.** `docs/audit-2026-07-18.md` reviewed what
  this project claims to be; all 167 tests passed while every finding in it was true, because
  a suite asserts the paths someone thought of. The load-bearing one: a guard living in one
  consumer is not a guard — the checks and work-report write guards sat where a second
  interface could walk around them, and one did.
- **`/rpc` is the service surface, and the only write path.** One endpoint, one method name,
  one round trip, with the allowlist derived from the MCP tool registry rather than
  hand-written — so a name that was never registered as a tool is not callable, and the list
  cannot drift from the real surface. The surface is the SERVICE, not the port: `declare_checks`
  is get→mutate→save, and exposed as port primitives it would be two round trips with a
  read-modify-write race spanning the network.

## [0.7.1] - 2026-07-18

### Changed

- **One status vocabulary, one pill, everywhere.** The same word rendered as a flat grey chip
  in one section and a coloured leading pill in another, so `complete` and `blocked` looked
  identical within a section and nothing alike between them.
- **Every work-report item is stamped, and the stamp survives age.** Findings, plan, checks,
  needs, questions and the analysis log carry when they were written and by whom — read from
  the change-log, never from an `at` field an agent writes about itself. The report is current
  truth; the change-log is the audit trail, and a self-reported timestamp would put an agent's
  unverifiable claim about its own history into the layer that exists not to have any.
- **Liveness is a property of each session, not of the claim.** A card can have several
  sessions at once — the worker, plus the engineer called in on an attention flag — and the
  picker could only say "live" about the worker. `GET /api/cards/{id}/sessions` reports each
  one with its own liveness, from the log's mtime.

### Fixed

- The rotating agent verb no longer shoves the dialog header around; the slot is sized by the
  role's longest phrase rather than by whichever word is showing.

## [0.7.0] - 2026-07-14

Checks: a card's verification contract, and the only card state that gates the flow.

### Added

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


- **`kanban-pro-mcp --install-skills [DIR]`** — copy the example agent skills
  (`kanban-orchestrator`, `kanban-worker`, `kanban-pro-work-reporting`) into a skills dir
  (default `~/.claude/skills`); never overwrites an existing one. Surfaced by
  `--print-config claude`.

### Changed

- **A Checklist gates nothing, and is no longer described as a "definition of done."** That
  wording invited the reading that ticking the boxes meant the card was verified. `done` on a
  checklist item is a note the ticker wrote about itself; verification that blocks a card is a
  **Check** (above), which may reference a checklist item via `checklist_item_id`.
- **The work report's `checks` section is narrative only** and no gate reads it. It predates
  `Card.checks[]` and still works, so existing writers don't break.

## [0.6.0] - 2026-07-13

### Added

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

### Changed

- **Card ids are minted by the store, not by the caller.** `Card.id` now defaults to `""`
  — "mint me one" — and `create_card` fills it in the shape the card's board asks for.
  Pinning an id still works (migration preserves the source's ids); the MCP/HTTP surface is
  unchanged, since `id` was already optional there.
- **`create_card` refuses an id that already exists** (`Conflict`) instead of silently
  overwriting that card — the guard that makes short random ids safe. Re-importing over
  existing cards is now explicit: `create_card(card, overwrite=True)`, which is what
  `kanban-pro-migrate` uses to stay a re-runnable upsert.

## [0.5.0] - 2026-07-10

### Changed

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

## [0.4.0] - 2026-07-10

First public release.

### Added

- **Orientation instructions** in the MCP `initialize` result, so a connecting agent
  learns the board's rules (claim before touching, archive-first deletes, audited
  `force`) before its first call rather than after its first rejected one.
- `docs/configuration.md`, `llms.txt`, `CONTRIBUTING.md`.

### Fixed

- The web board no longer freezes on writes from another process. A closed `EventSource`
  (server restart, laptop sleep, dropped connection) was never replaced; the stream now
  reconnects with backoff, refreshes on regaining focus or connectivity, and the server
  emits an idle heartbeat so a dead connection surfaces instead of hanging silent.

### Security

- Licensed **AGPL-3.0-only** as of 2026-07-10 (previously unlicensed, i.e. all rights
  reserved). If you distribute a modified version, or run one as a service others can
  reach, you must publish your source.

## [0.3.0] - 2026-07-09

### Added

- **Structured work reports** — `record_work_report` upserts sections (`about`, `plan`,
  `findings`, `needs`, `analysis_log`, `checks`, `verdict`, `handoff`, `questions`) by
  item id, emitting a `work_report.updated` event. `answer_work_report_question` resolves
  a question and mirrors the answer as a comment. This is the handoff contract between
  one agent and the next.

## [0.2.1] - 2026-07-06

### Fixed

- The `done` lane sorts by recency rather than creation order.

## [0.2.0] - 2026-07-06

### Added

- **`wait_changes(since)` — long-poll the change feed.** Returns as soon as events exist after
  the cursor (instantly for writes through this server), or empty after a timeout. Push
  semantics without a polling loop; `since=-1` probes the current cursor without replaying.
- **Rich card detail** in the UI and over HTTP: the activity timeline, relations, the legal
  moves for the board you are looking at, the attention flag, and a link to the worker's log.
  Card tiles carry the attention flag, priority, id scheme and age.

### Fixed

- `move_card` validates that the destination column belongs to the destination board.

## [0.1.0] - 2026-07-05

The first working system, end to end.

### Added

- **MCP server** over stdio — 41 tools and 9 `kanban://` resources. No daemon, no port;
  your harness spawns it. `--print-config claude|codex|opencode|hermes` prints the
  registration snippet.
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

### Changed

- **`apply_patch` no longer round-trips values through `model_dump()`, and deep-copies them.**
  `model_copy(update=…)` re-validates nothing and copies nothing: a dumped model-typed field (the
  new `CardPatch.checks`) landed in the entity as plain **dicts**, and the entity then held a
  **reference** to the caller's list — mutating the patch afterwards silently mutated the stored
  card. Both are fixed for every list/dict field, not just `checks`; scalars are unaffected.

## [0.0.2] - 2026-07-04

### Added

- **The first two adapters behind one port**: an in-memory reference implementation and the
  native SQLite store that became the default backend.
- `docs/methods.md` — every canonical operation and how it projects onto MCP.

## [0.0.1] - 2026-07-03

### Added

- **The canonical model and the port.** Pydantic domain models (board, column, card,
  comment, relation, placement) and the `KanbanBackend` Protocol every adapter implements —
  the only types that cross the boundary.
- **The design rulings Q1–Q17**, recorded in SPEC.md rather than discovered later: the
  augmenting-proxy shape, archive-first deletion, link-only attachments, checklists and
  subtasks via relations, idempotency, one active profile per run, and the push surface.

## Known limitations

Stated plainly, because the docs used to imply otherwise — this list describes the CURRENT release, not any one below.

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

[Unreleased]: https://github.com/galvani/kanban-pro/compare/v0.11.1...HEAD
[0.11.1]: https://github.com/galvani/kanban-pro/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/galvani/kanban-pro/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/galvani/kanban-pro/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/galvani/kanban-pro/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/galvani/kanban-pro/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/galvani/kanban-pro/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/galvani/kanban-pro/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/galvani/kanban-pro/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/galvani/kanban-pro/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/galvani/kanban-pro/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/galvani/kanban-pro/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/galvani/kanban-pro/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/galvani/kanban-pro/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/galvani/kanban-pro/compare/v0.0.2...v0.1.0
[0.0.2]: https://github.com/galvani/kanban-pro/compare/v0.0.1...v0.0.2
[0.0.1]: https://github.com/galvani/kanban-pro/releases/tag/v0.0.1
