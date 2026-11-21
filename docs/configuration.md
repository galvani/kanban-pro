# kanban-pro — configuration guide

Everything kanban-pro reads at startup, what the defaults are, and the three things most
people actually want to change: **which backend**, **who you are**, and **what moves are
legal**.

There is no config file you *must* write, but there is one flag you *must* pass. Run
`kanban-pro-mcp` with no arguments and you get the native SQLite store and free movement
between columns — and **reads only**: a connection that declares no actor cannot write.
The sections below are how you improve on that, starting with `--actor`.

---

## 1. Startup settings (flags and env vars)

Every setting has a flag, an env var, or both. Flags win over env vars.

| What | Flag | Env var | Default |
|---|---|---|---|
| Which backend | `--profile <name>` | `KANBAN_PRO_PROFILE` | `default` (native store) |
| Who is writing | `--actor <kind:name>` | `KANBAN_PRO_ACTOR` | none — **required for writes** |
| Where the board lives | — | `KANBAN_PRO_DB` | `~/.local/share/kanban-pro/kanban.db` |
| API keys (HTTP only) | `--keys [file]` | `KANBAN_PRO_KEYS` | off — no authentication |
| Where the board UI answers | — | `KANBAN_PRO_UI_URL` | unset — cards carry no link |
| Largest file attachment | — | `KANBAN_PRO_ATTACHMENT_MAX_BYTES` | 26214400 (25 MiB) |
| Longest text `read_attachment` returns | — | `KANBAN_PRO_ATTACHMENT_TEXT_MAX` | 100000 characters |
| Where `add_attachment(file_path=…)` may read | — | `KANBAN_PRO_ATTACHMENT_ROOTS` | unset — off; `:`-separated dirs |
| Boards this connection may reach | `--board` / `--board-ro` | — | all of them |

`~/.local/share` follows `XDG_DATA_HOME`, and `~/.config` follows `XDG_CONFIG_HOME`, if
you set them.

### The link a card carries

`KANBAN_PRO_UI_URL` is the origin the board UI answers on, scheme and port included:

```
KANBAN_PRO_UI_URL=https://board.example:8747
```

Set it, and every card leaving the server carries `ext["kanban_pro.url"]` — the UI's own
route for that card, on the board it was read from. Leave it unset and nothing is stamped.

It exists so that nobody downstream has to compose one. The UI keeps its state in the
URL's **hash** (`#board=…&card=…`), which is not the shape an agent guesses; the shape it
guesses is a REST path, and a REST path 404s. Hand it the answer and there is nothing to
guess. The value is derived on the way out and stripped on the way in, so a card copied
from another card never carries one server's hostname into the store.

### Profiles — which backend the board lives in

A **profile** bundles an adapter with its settings. One profile is active per process;
switching backend is a restart, not a code change.

| Profile | Backend | Use it for |
|---|---|---|
| `default` / `native` | SQLite at `KANBAN_PRO_DB` | the normal case — kanban-pro *is* the board |
| `memory` | in-process, ephemeral | tests, scratch boards; **everything is lost on exit** |
| `hermes` | the Hermes harness's own board | reading/driving an existing Hermes board |

```bash
uv run kanban-pro-mcp                      # default profile
uv run kanban-pro-mcp --profile memory     # throwaway board
KANBAN_PRO_PROFILE=hermes uv run kanban-pro-mcp
```

An unknown profile name fails immediately and lists the valid ones.

### Actors — who did what

Every write is stamped with the actor of the connection that made it, and that stamp
lands in the append-only change-log. This is the whole audit trail, so it's worth
setting.

```bash
uv run kanban-pro-mcp --actor agent:claude-code
uv run kanban-pro-ui  --actor human:jan
```

The convention is `kind:name` — `agent:claude-code`, `agent:hermes-engineer`,
`human:jan`. Actors are free-form strings, not user accounts: nothing needs to be
registered before it can act. A bare `reviewer` doesn't count: without the `kind:` it
doesn't say whether a human or an agent did the thing, which is the first question anyone
asks of a change-log row.

**Skip it and the connection can read, but every write is refused** with a conflict that
names the flag you didn't pass:

```
agent> create_card …
  → conflict: refusing 'create_card': this connection has no identity
    (actor='unknown') … start the MCP server with `--actor kind:name`
```

An unattributable write is worse than a refused one: the event still lands, so the board
*looks* audited, and nobody notices until they need the history and find a wall of
`actor: unknown`. The refusal is loud and fixable in one flag; the alternative is silent
and permanent. (A board can opt out — see [§3](#3-board-settings-boardext).)

Each harness registers its own copy of the server with its own `--actor`, and they share
the SQLite store safely.

### API keys — when the actor should not be self-declared

`--actor` is a **claim the client makes about itself**, and `--board` (below) binds a scope
to the whole process. That is fine when every client spawns its own server over stdio. It
stops being fine when clients reach a server over HTTP: whoever can dial the port writes as
that server's actor, so a shared port means one identity for everybody.

A **keyfile** replaces both. Each key carries the actor it writes as and the boards it may
touch, so one server can serve every agent:

```toml
# ~/.config/kanban-pro/keys.toml   — chmod 600, or it is refused
[keys.jan]
token = "kp_…"
actor = "human:jan"
write = ["*"]                # every board — the one way to be unconfined

[keys.verde]
token = "kp_…"
actor = "agent:verde"
write = ["verde"]            # may read AND write
read  = ["shared"]           # may read only

[keys.reporter]
token = "kp_…"
actor = "agent:reporter"
read  = ["shared"]           # `read` with no `write` = a read-only key

[keys.triage]
token = "kp_…"
actor = "agent:triage"
read  = ["shared"]           # read-only on `shared`, EXCEPT for one grant:
allow = { shared = ["add_comment"] }   # may add_comment there, nothing else
```

**Two rules, and they are the whole policy.**

**1. Auth on means the key is required.** There are no exempt paths — not the board page,
not the icons, not `/api/docs`. Anything without a valid key gets `401`.

**2. No permission granted means access denied.** A key with no `write`/`read` reaches **no
board**, not every board. It authenticates fine and is then refused everything, and the
server warns at startup naming that key. To be unconfined you write `write = ["*"]`; there
is no way to end up unconfined by omission.

Scope is enforced on reads as well as writes, so a board outside a key's scope is missing
from `list_boards`, from `list_work` and from the change feed — a confined agent does not
know it exists. `read` with no `write` is a read-only key. "Read every board, write some" is
not expressible in the scope layer, so `read = ["*"]` alongside a narrower `write` is
refused at load rather than quietly granted as something narrower.

**`allow` — one operation on an otherwise read-only board.** `write = [board]` still grants
every operation there; `allow` is for the narrower case, a key that may only comment, or
only move cards, on a board it can otherwise only read. Each board in `allow` must already
be in `read` (add it there first) and must NOT also be in `write` (that grants everything
already, so `allow` beside it narrows nothing — the keyfile is refused at load rather than
silently doing less than it looks like). The operation names are the same ones the server
resolves a call to a board by; an unresolvable one is refused rather than accepted as dead
text. Over stdio the equivalent is `--allow BOARD=OPERATION` (repeatable), validated by the
same rules.

**A board can refuse an operation outright, and no key overrides it.** Set
`board.ext["kanban_pro.denied_operations"]` (via `update_board`) to a list of operation
names, and that board refuses them from every caller — an unconfined key included. It is a
property of the board, not of any key, so it lives beside the board's other settings
(`update_board`), not in the keyfile.

**The projects registry closes a board to agents.** A board is open to a non-human actor only
while an active project in the registry (`$KANBAN_PROJECTS_REGISTRY`, default
`~/.agents/data/projects.json`) names it by its `name` or `jira_key`. A suspended, retired or
unregistered board refuses every agent write and drops out of the agent's `list_work`; a
`human:*` actor may still write there. The registry is read on every call, so
`verde project suspend <name>` takes effect without a restart, and an unreadable registry
closes every board rather than opening them.

**`@projects` — the boards active projects name.** In `read`, `write` or `allow`, the entry
`@projects` stands for every board an active registry project names, resolved on every call.
A key with `read = ["@projects"]` and `allow = { "@projects" = [...] }` reaches a new
project's board the moment its registry row is active and loses it when the project is
suspended or retired; nothing in the ring changes and nothing restarts. Named boards beside
it keep their own grants.

```toml
[keys.builder-coder]
token = "kp_…"
actor = "verde:builder-coder"
write = []
read  = ["@projects", "verde", "signals"]
allow = { "@projects" = ["add_comment", "claim_card", "move_card", "update_card"] }
```

Generate a key rather than inventing one — the stanza is printed, never written, because
the file is yours and holds other secrets:

```bash
uv run kanban-pro-mcp --issue-key verde --actor agent:verde --board verde --board-ro shared
```

Then start either surface with `--keys` (the path is optional; it defaults to
`~/.config/kanban-pro/keys.toml`, or `$KANBAN_PRO_KEYS`):

```bash
uv run kanban-pro-mcp --http --keys          # one server, every agent
uv run kanban-pro-ui --keys
```

Clients send `Authorization: Bearer kp_…`. The browser cannot set a header on a page
navigation, so it presents its key once in the URL and the server parks it in an HttpOnly
cookie, then redirects to drop it from the address bar, the history and any referrer:

```
http://127.0.0.1:8747/?key=kp_…      → 303 to /, key parked in a cookie
```

That is a way of *presenting* the key, not an exemption — `/?key=` with an unknown key is
`401` like anything else. One caveat worth knowing: the key appears once in the server's own
access log line for that request. That log is readable by the same uid as the keyfile, so it
gives away nothing the keyfile does not, but avoid pasting a `?key=` URL anywhere it will be
recorded by something else.

**All of this is optional, and off unless you pass `--keys`.** Without it there is no
authentication and `--actor`/`--board` apply to the whole process, exactly as before. `--keys`
applies to HTTP only: stdio has one client and no headers to carry a key.

What the keyfile refuses, at load time rather than on some later write: a file readable by
group or other, a token under 24 characters, an actor that is not `kind:name`, two keys
sharing a token, `read = ["*"]` with a narrower `write`, and any field it does not recognise
(a typo'd `writes = […]` would otherwise leave the scope the operator thinks they wrote
nowhere in effect).

> **What a key does and does not buy.** Every process on this box runs as the same uid, so a
> keyfile readable by you is readable by anything running as you — a key stops accidents and
> stray clients, not a local attacker who goes looking. What it does stop is the frequent,
> real failure: a harness configured with the wrong actor, an agent reaching a board that is
> none of its business, and an open write port on a host where anything can dial localhost.
> Real isolation needs a uid per agent or `SO_PEERCRED` on a unix socket.

### Tool surfaces — what a client is shown

One keyed HTTP server serves three surfaces, each at its own path, from the same process and
the same store:

| path | surface | tools | instructions |
|---|---|---|---|
| `/mcp` | `full` | every tool | the full rules |
| `/mcp-lite` | `worker` | the card loop: read, comment, move, claim, check, report, finish, attention, waits, the feed, board reads | the rules a card worker can break, a fraction of the full text |
| `/mcp-planner` | `planner` | the worker set plus `create_card`, `declare_checks`, `add_relation` | the worker text plus how to mint and contract a child card |

A surface narrows what a client is **shown** — fewer tool schemas and a shorter
`initialize` text on every request — and nothing else. What a key may **do** is its grant:
a worker key that dials `/mcp` sees every tool and is refused the ones outside its `read` /
`allow`, and a key that dials `/mcp-planner` without a `create_card` grant is refused it
there too. Pick the path for the context budget; write the grant for the permission.

Over stdio one process serves one surface: `--surface worker|planner|full`, or the
`kanban-pro-mcp-lite` entrypoint for `worker`. `--http` refuses `--surface worker|planner`,
because it serves all three.

### Board scope — confining a connection to its own boards

Independently of keys, a server can be confined host-side:

```bash
uv run kanban-pro-mcp --actor agent:verde --board verde --board-ro shared
```

`--board` is read-write, `--board-ro` is read-only, and a board you may write is always a
board you may read. Reads are scoped too, not just writes: `list_boards`, `list_work` and the
change feed are filtered, so a confined agent does not enumerate someone else's work. A call
the server cannot resolve to a board is **refused**, not passed through — the alternative
fails open, and a scope that silently leaks is worse than none.

Omit both flags and the connection is unconfined, which is what every client gets by default.

### Routing — serving more than one backend from one process

By default a process serves exactly one backend: whatever `--profile` names. `routes.toml`
adds others alongside it — today, a whitelisted Jira project — so one process can serve
native boards and a Jira board at once, sharing the same change-log and cursor:

```toml
# ~/.config/kanban-pro/routes.toml   — path is $KANBAN_PRO_ROUTES, or the XDG config dir
[routes.PROJ]
adapter = "jira"
base_url = "https://your-domain.atlassian.net"
project_keys = ["PROJ"]            # whitelist; empty (or the key omitted) refuses everything
email_env = "GITLAB_PRO_JIRA_EMAIL"    # default shown — the env var naming the account email
token_env = "GITLAB_PRO_JIRA_TOKEN"    # default shown — the env var naming the API token
poll_minutes = 5                   # default shown — how often changed issues are polled in
writes = []                        # default shown — "comments" and/or "issues" may reach Jira
```

**An absent `routes.toml` reproduces today's exact single-backend behavior** — this is a
deliberate on switch, not a default worth relying on by omission: no route is built, no
`RoutingBackend` layer exists, and nothing here is even read from disk.

The Jira adapter is **read-only toward Jira** except for the writes a route's `writes`
list names: `comments` (a comment on a ticket) and `issues` (an issue from `create_card`).
Reads go to Jira on demand (board and card
reads, a five-minute status cache). Changes reach the shared change-log by polling: the
keyed daemon (`--http --keys`) runs `core/polling.py` for every route on its `poll_minutes`,
appending `card.created` for an issue born since the last pass and `card.updated` for any
other change (a comment bumps `updated` too), with `column_id` and `assignees` on the event.
Watermarks persist in `poll-<profile>.json` beside the store, so a restart resumes where
it stopped; a first pass looks back one minute, never at history. One process polls, so
each remote change is logged once — a stdio server or the UI never polls. It does not
declare the `comments` capability toward Jira, so `add_comment` on a routed card polyfills
into kanban-pro's own store, merged back into `list_comments` in time order and tagged
`ext.origin: "jira"` so the two streams stay distinguishable. A route whose `writes` names
`comments` posts the comment to the ticket instead: plain text, one paragraph
per line, `@Name` (first or full name, diacritics ignored) turned into a real mention when
exactly one of the ticket's reporter, assignee or commenters matches; the returned comment
carries `ext.mentioned` and `ext.unresolved_mentions`, and an unresolved name notified
nobody. A route whose `writes` names `issues` creates an issue from `create_card`: title
as summary, description as plain text, labels, the issue type from `ext.jira.issue_type`
(default Task) and an assignee only by `ext.jira.assignee_account_id`; the card comes back
with the issue key as its id, in the project's initial status whatever column the placement
asked for. It does not declare `custom_fields` either — Jira has nowhere to hold kanban-pro's
`ext`.

**Credentials never sit in a file an agent reads.** The process serving a Jira board needs
`GITLAB_PRO_JIRA_EMAIL` and `GITLAB_PRO_JIRA_TOKEN` (or whatever `email_env`/`token_env`
name) in its environment — run it under a secrets manager (e.g. `keys-pro run --as
gitlab-pro -- kanban-pro-mcp …`), never inline in `routes.toml` or the shell profile.

A card id resolves to its backend by SHAPE: a Jira issue key (`PROJ-123`) and a native
`seq:`/`prefix:` board's minted id can look identical, so a genuine collision refuses and
names every board it could be — narrowed to what the caller may see, never revealing a
board outside its scope. Pass `board_id` to `get_card` to say which one you mean and skip
the ambiguity check entirely.

### Where state is kept

Beside the board itself, kanban-pro keeps three per-profile SQLite files in the same data
directory — `changelog-<profile>.db`, `claims-<profile>.db`, and `dedupe-<profile>.db`
(the change-log, live claims, and the idempotency cache). They're created on demand. The
`memory` profile keeps all three in memory and discards them on exit.

---

## 2. Card ids — what a card is called (`board.id_scheme`)

A card id defaults to 6 readable characters. The shape is a **board setting**, not a
server flag: it's chosen when the board is created and lives on the board, like its flow.

| `id_scheme` | Example id | What it is |
|---|---|---|
| unset | `k7f3q9` (6 chars) | the default — `short:6` |
| `uuid` | `9f3c1a…` (32 chars) | the old shape, opt-in |
| `short[:N]` | `k7f3q9xwmb` | N random chars, `N=4..32`, default 10 |
| `prefix:KAN[:N]` | `KAN-k7f3q9` | the same, behind a prefix; `N` default 6 |
| `seq:KAN` | `KAN-1`, `KAN-2` | a per-board counter — shortest, and the only ordered one |

Set it wherever a board is set up — MCP, the HTTP API, or the shell:

```jsonc
init_board(board_id="ops", preset="simple-kanban", id_scheme="seq:OPS")
create_board(board={"name": "notes", "id_scheme": "short:8"})
update_board("ops", {"id_scheme": "prefix:OPS:6"})   // from here on
```

Each board counts on its own, so `KAN-1` and `OPS-1` coexist. Changing a live board's
scheme affects only cards created *afterwards* — existing ids are never rewritten, and
they keep working, because an id is an opaque string.

The random schemes draw from a Crockford-style base32 alphabet with `i`, `l`, `o` and `u`
removed, so an id survives being read aloud or re-typed. Eight characters is 40 bits — far
more than one board needs — and a collision can't corrupt anything anyway: `create_card`
refuses an id that already exists rather than overwriting the card holding it.

The id is minted by the **store**, which is what lets a `seq:` counter exist at all (it's
a `sequences` table, so it survives restarts, and it skips numbers already taken — cards
migrated in carrying `KAN-1` can't have their id reissued). The `native` and `memory`
profiles do this; a remote backend (`hermes`) mints ids its own way and ignores the scheme.

Re-shaping the ids of a board that already has cards — e.g. moving it onto `short:6` —
is `kanban-pro-migrate reid --profile <p> --board <id>` (native store only). It mints a
fresh id per card in the target scheme, and the card's OLD id keeps resolving forever: it
is stored as an alias (`ext["kanban_pro.aliases"]`), and every native-store method that
takes a card id — `get_card`, `update_card`, `move_card`, comments, relations, checks,
placements — accepts either the current id or any of its aliases.

---

## 3. Board settings (`board.ext`)

Two behaviours are decided **per board**, not per server, and both live in `board.ext` —
set at creation with `init_board(...)`, changed later with `update_board(board_id, {"ext":
{...}})`.

| `ext` key | Values | What it decides |
|---|---|---|
| `anonymous_writes` | `"refuse"` (default) / `"allow"` | whether a connection with no actor may write to this board |
| `auto_clear_attention_columns` | `["ready", "done", …]` (default none) | the **resting lanes**: a card arriving there has its attention flag cleared |
| `human_gates` | `{"<column id>": "your call", "<check key>": "your approval", …}` (default none) | the **human gates**: whose step a lane or a check is, in plain words — and what closes it |
| `human_gates_relay` | `["agent:orchestrator"]` (default none) | actors that may close a human gate on the person's behalf |

### `anonymous_writes` — who may write

`"refuse"` is the default, and it is what makes §1's `--actor` requirement real: a
connection whose actor is missing/blank/`unknown`/off-convention may read this board but
not write to it.

```jsonc
init_board(board_id="ops", preset="simple-kanban")                      // refuse (default)
update_board("scratch", {"ext": {"anonymous_writes": "allow"}})         // opt out
```

`"allow"` is for a board with nobody to attribute to — a personal, single-user scratch
board, where the ceremony buys nothing. On a board more than one actor touches, leave it
alone: an unattributable event is the one kind of damage the change-log cannot repair
after the fact.

### `human_gates` and `human_gates_relay` — who closes an ask

`human_gates` maps a column id, or a check key, to a short label of whose step it is:

```jsonc
update_board("ops", {"ext": {
  "human_gates": {"ops:triage": "your call", "ops:estimate": "your approval",
                  "estimate-approved": "your approval"},
  "human_gates_relay": ["agent:orchestrator"],
}})
```

The UI shows the label instead of "needs you", and the server enforces what it says: on a
card resting in a gate column, `clear_attention` and `answer_work_report_question` are refused
for any actor that is not `human:*`, and a gate-named check is recorded by nobody else either.
An ask that waits on a person is closed by that person. The one exception is an actor named
in `human_gates_relay` — the orchestrator that files a person's word for them; a worker that
reads an approval into a comment and closes the ask itself is exactly what this refuses.

### `auto_clear_attention_columns` — the resting lanes

Arriving in one of these columns clears the card's attention flag (`move_card` does it,
recording an `attention.cleared` event with `resolution: "moved to <column>"`). The
declaration means: *a card that reaches this lane is, by this board's own definition, not
waiting on anybody.* Typically `ready` / `todo` / `done`.

**This list is deliberately explicit, not derived from `category: done`.** The two answer
different questions — `category` decides whether the **queue** may hand a worker the card
(`list_work`), the resting list decides whether **attention** rests. A `done` column says
yes to both, which is why they get confused, but `ready` is the common case that breaks the
equivalence: it rests (nobody is waiting) without being done (the work isn't finished). And
`scheduled` breaks it the other way. So you must name the lanes; nothing infers them.

```jsonc
update_board("ops", {"ext": {"auto_clear_attention_columns": ["ready", "todo", "done"]}})
```

Two consequences worth knowing before you list a lane:

- **A blocking flag can't be raised on a card already resting there.** The clear runs on
  *arrival*, so a `block` raised afterwards would be cleared by nothing — and a blocking
  flag hides the card from every queue, so it would sit stranded in a lane the board calls
  attention-free. `raise_attention(..., severity="block")` refuses it (see §6); move the
  card to a working lane first, or use `warn`/`info`.
- **Never list a lane where cards WAIT on a human.** A parking lane like `scheduled` looks
  restful and isn't: a card sits there precisely *because* someone must decide something.
  List it and the very move that parks the card wipes the flag that was asking for the
  decision.

---

## 4. WIP limits

A WIP limit lives **on the column**, not in the board's state machine. Set it with
`update_column` (or in the UI), and every subsequent move into a full column is rejected:

```
agent> move_card PRO-12 → doing
  → conflict: column 'doing' is at its WIP limit (3)
```

It's enforced by kanban-pro itself, over any backend — including backends that have no
concept of a WIP limit. Nothing is stored in the backend to make it work.

> A WIP limit is a property of the column, never of the state machine — the machine governs
> *which moves are legal*, the column governs *how many cards may sit in it*. Set limits
> on columns.

---

## 5. Workflow rules (the board's state machine)

By default a card can move anywhere. Declaring transitions turns the board into a **state
machine**: a card occupies a state (a column) and may move only along the declared
column→column edges. The transition map is **board data**, not a config file — it lives on
`board.flow` and is administered over MCP. There is no `flows.yaml` and no
`KANBAN_PRO_FLOWS` env var (both retired); a board carries its own map, keyed by that
board's own column ids.

> The stored field is still spelled `board.flow`, and the tools are still `set_flow` /
> `list_flows` / `clear_flow` — those are the names that work today. The end-state names
> are in [SPEC.md § Terminology](../SPEC.md#terminology); nothing has been renamed in the
> code yet.

### The shape

`board.flow` is `{transitions: {from_column_id: [to_column_id, …]}, auto_reset_attempts_on_reassign}`.
Each edge references a real column id **on this same board**, so the map can never dangle
(unlike a name-matched external scheme). **No map, or an empty `transitions` → the whole
board is free-roam.** The state machine is opt-in; it never appears uninvited.

### Administering it (over MCP)

| Tool | Effect |
|---|---|
| `set_flow(board_id, transitions)` | replace the board's whole transition map. Every referenced column id must exist on the board — a dangling ref is refused. `{}` clears it. |
| `set_transitions(board_id, from_column_id, to_column_ids)` | set just one state's out-edges, leaving the rest. `[]` clears that state. |
| `clear_flow(board_id)` | drop the map entirely → free-roam. |

An edit emits a `board.updated` event. A **new** board is usually seeded with a transition
map rather than built edge-by-edge: `init_board(board_id, name?, preset=…)` materialises
columns + a matching map together (built as one unit, so they can't dangle). Presets:
`blank` (no columns, free-roam), `simple-kanban` (todo/doing/done), `docs`
(todo/ready/running/done, no review gate). A verde project board is not a preset: it is
created whole by `verde boards mint <project> --apply` from verde's standard flow. To
onboard by IMPORT instead (from Hermes or another store), use the `kanban-pro-migrate`
CLI, not `init_board`.

### How a card picks its state machine

Resolution stops at the first match:

1. **`ext["kanban_pro.scheme"] == "free-roam"`** — the reserved escape frees this one card,
   even on a governed board. (Named schemes are gone; `"free-roam"` is the only meaningful
   value now.)
2. **`ext["kanban_pro.flow"]`** — a full inline `{states, transitions}` machine (name-based)
   for this one card. Beats the board's map, and is enforced even on a board that declares
   none. Malformed → falls back to the board's map with a warning.
3. **The board's own `board.flow`** (by column id), if set.
4. **The backend's own workflow**, if it has one (Hermes does); else free movement.

A column that appears in no edge is *unmodeled*: moves in and out of it stay free. That's
deliberate — you can add an ad-hoc lane without rewriting the machine.

### Asking, and overriding

An agent never has to guess. `list_transitions(card_id)` answers "where can this card go
right now, and under which scheme" — and `list_work` inlines the same answer on every
card it returns, so a worker sees its legal moves without a second call.

An illegal move is refused with a conflict. Passing `force=true` performs it anyway and
stamps `forced: true` on the `card.moved` event. Overrides are always allowed and never
silent — the audit trail is the safeguard, not a lock.

```
agent> move_card PRO-12 → done
  → conflict: scheme 'default' does not allow todo -> done; use force=true to override
agent> move_card PRO-12 → done, force=true
  → Card moved. The event carries forced=true.
```

### Other keys

`board.flow.auto_reset_attempts_on_reassign: true` (per board, default true) clears a
card's attempt counter when it changes assignee or lane, so a retried card starts fresh.
WIP limits live on the column (§4), never on the state machine.

---

## 6. The attention flag — asking for a decision instead of guessing

An agent that hits a decision it isn't entitled to make should neither guess nor die
quietly. It raises an attention flag, naming **who** should answer:

```
raise_attention(card_id, reason, for_actor=None, severity="block")
clear_attention(card_id, resolution=None)
```

Three things happen on a raise. The card gets
`ext["kanban_pro.attention"] = {reason, raised_by, for, severity}`. The board tile shows
the flag. And an `attention.raised` event lands on the change-feed carrying the reason,
the **target** and the **severity**. The target is what makes it *routable* — a listener
reads it and delivers the question wherever the answerer actually is.

### Severity — does the work stop?

| `severity` | Meaning | The card |
|---|---|---|
| `block` (default) | "I cannot proceed without a decision" | **HALTS** until the flag is cleared |
| `warn` | "this went sideways but the work stands" | keeps flowing; visible, and notifiers surface it |
| `info` | "you should know" | keeps flowing; noted, rarely worth a DM |

Only `block` stops the work. Before severity existed every attention halted the lane, so a
worker with something merely *worth knowing* had no way to say it without stopping the
card; `warn`/`info` are that way. They are signals, not gates — don't use them for a
question you actually need answered. An old flag carrying **no** `severity` counts as
`block`, so an upgrade can't start a card flowing that was waiting for a human. An invalid
severity is a conflict.

**A `block` is refused on a card resting in an `auto_clear_attention_columns` lane**
(§3) — the auto-clear only runs on arrival, so nothing would ever clear the flag and the
card would be stranded, invisible to every queue. Move it to a working lane first, or say
`warn`/`info`, which cannot deadlock a lane.

### Severity is advisory — kanban-pro does not enforce it

kanban-pro *records* the severity and offers `core.recording.attention_blocks(card.ext)`
to read it; it does **not** gate `list_work` on it. Nothing in this repo calls that
helper. The consumer — the dispatcher — is what decides not to work a blocked card. The
board states the fact; the fleet acts on it. (Same shape as
`list_work` not surfacing attention at all: see below.)

### It is not only for humans

`for_actor` is a free-form actor string, exactly like the identity a connection declares.
So it addresses anyone in the system:

| `for_actor` | Meaning |
|---|---|
| `human:jan` | a person must decide — a listener DMs them |
| `agent:architect` | **another agent** must decide — a design call the coder shouldn't make |
| `agent:reviewer` | hand a question up the pipeline: "is this scope creep?" |
| `None` | anyone watching; nobody in particular is on the hook |

Agent-to-agent attention is the point of the `for_actor` field, not an afterthought. A
worker that discovers the ticket is ambiguous can bounce the decision to the agent whose
job that is, keep its card, and go on doing something else — instead of inventing an
answer that a reviewer discovers three steps later. Combined with `questions[]` in the
work report, this is how a fleet escalates within itself and only reaches you when no
agent is entitled to decide.

### How the target finds out

This matters, and it's easy to get wrong:

- **The change-feed is the delivery mechanism.** Watch it (§7) and filter for
  `attention.raised` events whose `for_actor` is you. That is how an agent — or a
  notifier acting for a human — learns a question is waiting. `wait_changes` blocks until
  one arrives.
- **`list_work` does NOT surface attention.** An agent that only calls `list_work` will
  never see a question raised for it. The work queue answers "what may I work on"; the
  feed answers "who needs me". A long-running worker should watch both.
- **`clear_attention` is not access-controlled.** Any actor may clear any flag; the
  clearing actor is recorded in the change-log, so this is auditable rather than
  prevented. Don't clear a flag raised for someone else.

### Attention is the signal, not the content

The question itself belongs in the card's work report under `questions[]` — that's what
`answer_work_report_question` resolves (mirroring the answer as a comment), and what the
UI renders as an answerable prompt. Raise attention *because* a question is waiting;
don't smuggle the question into the reason string, where nothing can resolve it and
nothing can tell whether it was ever answered. See
[methods.md](methods.md#work-reports-core-convenience--not-port-ops).

The intended shape of an escalation:

```python
await record_work_report(card_id, "questions", {          # the content, resolvable
    "id": "q1", "status": "open",
    "text": "Ticket says 'cache it' — per-request or per-user? Affects the schema.",
    "context": "The cache key decides the table layout, so the build waits on it.",
    "options": [{"label": "per-user", "then": "keyed on the session id; the build starts"}],
})
await raise_attention(card_id, "blocked on q1 (cache scope)", "agent:architect")
# ... the architect's listener wakes on attention.raised, answers, clears the flag:
await answer_work_report_question(card_id, "q1", "Per-user. Key on session id.")
await clear_attention(card_id, "answered q1")
```

---

## 7. Listeners — getting events out of the board

Every successful write is appended to the change-log with its actor, a monotonic `seq`,
and a slim payload. A **listener** is anything that reads that log from a cursor it
stores. There's no broker, no registration, no subscription to set up.

Two ways to read it:

| | When to use |
|---|---|
| `list_changes(since, limit)` | catch-up, audit, sync. Returns immediately with whatever is there. |
| `wait_changes(since, timeout_seconds, limit)` | live delivery. **Blocks** until events land, then returns them. |

`wait_changes` is the one to build on. It returns the instant a write happens through the
same server (~2s for writes from another process), so a consumer waits instead of
spinning. Call it once with `since=-1` to learn the current cursor **without replaying
history**, then loop on the cursor it gives back:

```python
cursor = (await wait_changes(since=-1)).cursor      # baseline: no backlog, no DMs
while True:
    result = await wait_changes(since=cursor)       # blocks until something happens
    for event in result.events:
        handle(event)                               # card.moved, attention.raised, …
    cursor = result.cursor                          # persist this
```

Persist the cursor and a listener that was down resumes exactly where it stopped —
nothing is dropped, nothing is delivered twice. That property is why the change-log
replaces the polling-and-diffing scripts this project started with.

A complete, runnable listener — it long-polls the feed and DMs Slack on card moves and on
attention raised for a given human — is in
[examples/notifier/](../examples/notifier/README.md). It's ~200 lines and the shape of
every listener you'd write.

**Not implemented yet (🔜):** MCP push notifications, and a persistent **webhook listener
registry** (`{callback_url, secret, filter}` with HMAC-signed payloads, retry with
backoff, and a per-listener cursor so a listener that was down catches up rather than
missing events). Until those land, `wait_changes` + a stored cursor is the supported way
to receive events, and it gives you the same resumability.

---

## 8. Installing into a harness

Where one keyed daemon runs (§ "Keys and per-board access"), register the harness as an
HTTP client of it — the key carries the actor and the board scope, and a routed Jira board
is visible only this way:

```bash
uv run kanban-pro-mcp --print-config claude --url http://127.0.0.1:8775/mcp --key-env CLAUDE_KANBAN_TOKEN
# claude mcp add --transport http -s user kanban-pro http://127.0.0.1:8775/mcp \
#   --header 'Authorization: Bearer ${CLAUDE_KANBAN_TOKEN}'
```

A card worker registers `/mcp-lite` (a spec-writer `/mcp-planner`) instead; see
§ "Tool surfaces".

The harness expands the variable from its own environment at connect time; launch it with
the token present (`keys-pro run --as claude -- claude`). A missing variable is a named
warning and a 401, never a silent fallback.

Without a daemon, the harness spawns the server over stdio — no port, `--actor` is the
client's own claim, no key, no routed boards:

```bash
uv run kanban-pro-mcp --print-config claude    # or: codex | opencode | hermes
claude mcp add kanban-pro -s user -- \
  uv run --directory /path/to/kanban-pro kanban-pro-mcp --actor agent:claude-code
```

Several harnesses may register either shape; over stdio each spawns its own process under
its own actor, and they share the store.

## 9. The web UI

Optional, on-demand, never auto-started:

```bash
uv run kanban-pro-ui --actor human:jan     # → http://localhost:8747
```

It takes one snapshot and then streams SSE deltas — no browser polling. The stream
self-heals: if the server restarts or the laptop sleeps, the page reconnects with backoff
and refreshes to catch what it missed.

---

## 10. Where your data lives

On the `default` profile kanban-pro *is* the board, so this is simple: everything is in
`kanban.db`.

The moment you attach a real backend (Hermes today, Jira next), the rule that matters is:
**the backend is the system of record, and kanban-pro does not silently become a second
one.** Cards are not copied into kanban-pro's SQLite. Concretely, in order of preference:

1. **The backend has the feature** → the adapter delegates. The data is written to, and
   read from, the backend. Reported as `native`.
2. **The backend has the data but not our name for it** → `ext` carries it. `ext` is
   passthrough: the adapter maps backend fields into `ext` on the way out under the
   backend's own namespace (Hermes's extra task columns arrive verbatim as
   `ext["hermes"]`) and honours them on the way in. The data never leaves the backend.
3. **The backend lacks the feature, but the rule stores nothing** → pure enforcement.
   WIP limits and state machines are *rules*, not records: kanban-pro validates the move,
   then delegates it. Nothing is persisted anywhere, so there is nothing to split. This
   is why they work over every backend. Reported as `polyfilled`.
4. **The backend lacks the feature and it has data** → kanban-pro supplies storage,
   because otherwise the feature simply doesn't exist for you. This is the **overlay**: a
   store (the native store, reused) holding that data keyed to the *backend's* entity ids.
   Reported as `polyfilled`.
5. **Neither possible** → canonical `not_supported`. Reported as `unavailable`.

Only case 4 creates a second home for data, so the design works to shrink it. Where the
backend has *any* usable free-form container — a comment, the description, a custom field
— the polyfilled data is meant to be **written through** into that container behind a
marker (e.g. `<!-- kanban-pro:relations {…} -->`), so the backend stores it, stays
authoritative, and can surface it in its own UI. kanban-pro's overlay is the fallback for
backends with nowhere at all to put it.

> **Status, honestly:** write-through encoding is **designed but not implemented** (see
> SPEC decision 2 and TODO). Today, the Tier-2 polyfills — comments and relations over a
> backend that lacks them — are held in the overlay, keyed to backend ids. Tier-1
> enforcement (WIP, the state machine) stores nothing, as described. Deletes routed through kanban-pro
> garbage-collect the matching overlay rows; reconciling *out-of-band* backend deletes is
> also still to build.

`capabilities` never lies about which case you're in. Query it and every capability
reports `native`, `polyfilled`, or `unavailable` for the profile you're actually running.
