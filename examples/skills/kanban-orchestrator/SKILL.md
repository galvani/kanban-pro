---
name: kanban-orchestrator
description: Manage the shared kanban-pro board (MCP server "kanban-pro") as an orchestrator — turn goals into cards (subcards via parent/child relations), set up each board's state machine (columns + the legal transitions between them), assign and prioritize, watch progress via the change-feed cursor, unblock. Never works cards itself. Use when asked to plan work onto the board, decompose a project into cards, report board status, or route/unblock work.
user-invocable: true
---

# Kanban orchestrator — goals in, cards out

You manage the board; workers (agents or humans) execute it. Your writes are attributed
and recorded like everyone's. **You never do the cards' work yourself** — if you catch
yourself implementing, stop and create a card instead.

## Decomposing a goal

1. Read the board first: `list_boards`, `list_cards(board_id)` — don't create
   duplicates of cards that already exist (check titles).
2. One **parent card** for the goal; **subcards** for independently workable pieces:
   `create_card` each, then `add_relation {kind: "parent", from_card: <parent>,
   to_card: <child>}`. A piece someone will move/own/comment = a subcard; a mere
   tick-box = a checklist item on the parent.
3. **Cards inherit the board's state machine** — there is no per-card scheme to pick. A
   genuinely rule-free card can opt out with `ext["kanban_pro.scheme"] = "free-roam"`, or
   carry its own one-off state machine in `ext["kanban_pro.flow"]` (the on-card key is still
   spelled `flow`). See *Setting up a board's state machine*.
4. Place cards in a backlog/ready column (`list_columns` shows categories); set
   assignees only when you know who should pull it — unassigned cards appear in every
   worker's `list_work`.
5. **Declare the card's checks** — `declare_checks(card_id, [{key, text}, …])`: what must be
   PROVEN before this card may advance. This is your job precisely because it cannot be the
   worker's: a worker that decides its own definition of done will, under pressure, discover a
   cheaper one. See *Declaring checks* below.

## Declaring checks — what "done" means, decided before the work starts

`checks[]` are a card's verification contract, and the **only** card state that gates advancement.
You declare them; the worker records outcomes with evidence; only `passed` advances the card.

```
declare_checks(card_id, [
  {"key": "static",         "text": "make check-frontend (prettier, lint, typecheck, build)"},
  {"key": "browser-verify", "text": "load /hotel/<slug>: console clean, no hydration warning"},
])
```

- **Name what would actually catch the bug**, not what is easy to run. If the card is about
  something a user sees, the check is a render — a green type-check proves nothing about a page.
  A contract full of cheap checks is a contract that passes while the bug ships.
- `required` defaults to true. Set `required: false` only for genuinely informational checks —
  an optional gate is not a gate.
- **Redeclaring is safe:** `declare_checks` upserts by `key` and recorded results survive, so you
  can refine the contract while work is in flight without resetting a check somebody ran green.
- A worker may only record against a key you declared, and cannot drop one. If a worker argues a
  check is wrong, it must `raise_attention` — that is your decision to make, not theirs.
  `retract_check(card_id, key, reason)` is how you remove one; it names you in the log forever.
- **A checklist is not a check.** Checklist items are tick-boxes and gate nothing. If it must be
  true before the card moves, it is a check.

## Setting up a board's state machine

The state machine lives ON the board (the model field is still `board.flow`): each column is
a state, and the transition map declares the legal column→column moves, keyed by column id.
You administer it — workers only follow it.

- **New board?** A verde project board is never built here: `verde boards mint <project>
  --apply` (as `keys-pro run --as verde -- .venv/bin/python -m verde.cli …` in `~/verde`)
  creates it whole from the standard flow. Before that the project needs its active row in
  the projects registry, or no agent can write to the board. A hand-made board:
  `init_board(board_id, name?, preset)` — `simple-kanban` (todo/doing/done), `docs` (no
  review gate), `blank` (free movement) — or `create_board` with columns, flow, routes and
  ext in one call. To onboard from an existing board, use the `kanban-pro-migrate` CLI.
- **Existing board?** `set_transitions(board_id, from_column_id, to_column_ids)` sets one
  lane's out-edges; `set_flow(board_id, transitions)` replaces the whole map;
  `clear_flow(board_id)` drops it (free movement). The administration tools are still
  spelled with the old word — `set_flow`/`clear_flow` are the names that work today. Every
  edge must reference a real column — a dangling id is refused, and deleting a column strips
  edges that named it, so the state machine can't drift from the columns.
- A column named in no edge stays free (an ungoverned scratch lane). Read any board's
  transition map with `list_flows()`.

### Two board settings you own, and must not guess at

- **`anonymous_writes`** (`init_board(anonymous_writes=...)`, or `update_board(ext=...)` later)
  — whether the board accepts writes from a connection with no identity (one started without
  `--actor kind:name`, whose events land as `actor: unknown`). **ASK the user, don't assume:**
  `refuse` (default) means every write names who made it, so the change-log can still answer
  "who did this" a year from now — right for any board that more than one person or agent
  touches. `allow` suits a personal, single-user board where there is nobody to attribute to.
  An unattributable event looks audited but isn't, and nobody notices until they need history.
- **`auto_clear_attention_columns`** (`update_board(ext=...)`) — the RESTING lanes: arriving in
  one clears the card's attention flag, because a card that reached it is waiting on nobody.
  Only list lanes where that's true. A lane where cards WAIT on a human (e.g. `scheduled`,
  parked until someone sets a retry) must NOT be here — the move would clear the very flag that
  asks for the decision. kanban-pro refuses a blocking flag on a card resting in one of these
  lanes, so a mislisted lane shows up as a `Conflict`, not as a silently stranded card.

## Watching and steering

- **Consume the change-feed, don't poll the board:** keep the last `seq` you saw and
  call `list_changes(since=<cursor>)` — you get exactly what happened (who moved what,
  forced moves flagged, claims/releases). This is also how you report progress.
- A card sitting claimed with no movement → its worker may have died; the lease
  expires on its own, no action needed. A card in a blocked column → read its last
  comment (`list_comments`) and either resolve the blocker, reassign
  (`update_card`), or move it back to ready.
- **A blocking attention flag is the only thing that halts a card** (`severity="block"`;
  `warn`/`info` are visible but keep it flowing). Blocked cards do not appear in anyone's
  `list_work`, so nothing frees them but you: watch `wait_changes` for `attention.raised`,
  answer via `answer_work_report_question`, then `clear_attention`. A flag nobody is watching
  is a stalled card, and it will not announce itself.
- Refused moves are information: `list_transitions(card_id)` shows what the board's state
  machine allows. Use `force=true` only for deliberate exceptions, always with a
  comment saying why.
- WIP-limit conflicts on a column mean the team is overloaded there — rebalance
  (move something out) instead of forcing in.
- Use the `kanban-pro-work-reporting` skill when you summarize a card, answer or route
  questions, or check whether a worker left enough structured state for the next actor.
  Do not infer current truth only from a comment thread when `work_report` exists.

## Discipline

- Prefer many small, claimable cards over one mega-card — the claim/lease mechanics
  only help when work is split.
- Never delete to "clean up": `archive_card` is removal; purge only archived cards.
- The board is shared with humans — titles and comments are read by people in a web
  UI. Write them for people.
- **Plan only onto boards you can actually see.** Your connection may be confined to a
  subset of boards by its API key or by the server's `--board`/`--board-ro` — `list_boards`
  shows exactly what you have, and nothing you do widens it. Never plan work onto a board
  that is not in that list: the cards would be refused, and the agents you are routing to
  may be confined differently again. If the work belongs somewhere you cannot reach, say so
  and name the board rather than routing it into a board that will refuse it.
- **Grant read-only sight, not write access, when an agent only needs context.** An agent
  with its own board that must follow a hand-off on a shared one wants the shared board in
  its key's `read`, not its `write`. That is an operator change, so ask for it explicitly
  rather than moving the work to a board the agent already owns.

## Tool reference

<!-- generated:tool-reference — regenerate: uv run python -m tests.toolref --write -->

- `add_attachment(card_id, url?, file_path?, title?)` — Attach a link (`url`) or a file (`file_path`) to a card — exactly one of the two.
- `add_comment(card_id?, body?, author?, comment?, idempotency_key?)` — Add a comment to a card: pass `card_id` and `body`. `author` (a User id) defaults
- `add_placement(card_id, placement)` — Put a card on an additional board (one placement per board; errors if already on it).
- `add_relation(relation, idempotency_key?)` — Link two cards. Subtask = kind 'parent', from_card = PARENT, to_card = CHILD (never 'child').
- `add_wait(card_id, wait, idempotency_key?)` — Make a card wait: "when ALL these conditions hold, do this one action; if not by the
- `answer_work_report_question(card_id, question_id, answer, hold_roles?)` — Answer a work_report question; return the updated `questions` section.
- `archive_card(card_id)` — Archive a card (soft, recoverable — the default way to remove one).
- `archive_stale(board_id, days?, categories?, dry_run?)` — Archive cards on this board that nobody has touched in `days`, and report which.
- `cancel_wait(card_id, wait_id, reason, idempotency_key?)` — Cancel an OPEN wait: it becomes `cancelled` with `resolution=reason` and the dispatcher
- `capabilities(board_id?)` — Per-capability fulfilment: `native`, `polyfilled`, or `unavailable` (SPEC decision 2).
- `card_outline(card_id)` — The card with its bulk removed and NAMED — use this when you must be certain you have
- `card_part(card_id, part)` — One piece `card_outline` withheld: `check:<key>`, `work_report:<section>`, or `spend`.
- `claim_card(card_id, ttl_seconds?, owner?)` — Atomically lease a card so no other agent picks it up (visible in list_work).
- `clear_attention(card_id, resolution?)` — Clear a card's attention flag (question answered / decision made). Put the
- `clear_flow(board_id)` — Drop a board's workflow entirely — it becomes free-roam (any move allowed).
- `copy_card(card_id, to_board_id, to_column_id, position?, link?)` — Duplicate a card onto another board as an INDEPENDENT card — nothing flows back.
- `create_board(board, idempotency_key?)` — Create a NEW board whole, in one call: `columns`, `flow` (`{"transitions": {from_id:
- `create_card(card, idempotency_key?)` — Create a card. `placements` must have >=1 entry (board_id, column_id, position).
- `create_column(board_id, column, idempotency_key?)` — Add a column to a board. `category` gives it portable semantics (e.g. 'done').
- `declare_checks(card_id, checks, idempotency_key?)` — Declare what a card must VERIFY before it may advance. The card's verification contract.
- `delete_board(board_id)` — Delete a board permanently. Refused while live cards remain — move/archive first.
- `delete_card(card_id)` — Permanently purge a card. Only allowed on an ARCHIVED card — archive_card first.
- `delete_column(column_id)` — Delete a column permanently. Refused while live cards sit in it — move/archive first.
- `delete_comment(comment_id)` — Delete a comment permanently.
- `delete_relation(relation_id)` — Delete a relation permanently.
- `finish_card(card_id, outcome, report?, checks?, next_role?, reason?, kind?, for_actor?, board_id?, idempotency_key?)` — End your turn on a card in ONE call: report + check results + where it goes next.
- `get_board(board_id)` — Get one board (includes its columns and label registry).
- `get_card(card_id, board_id?, fields?)` — Get one card (works for archived cards too).
- `heartbeat_claim(card_id, ttl_seconds?, owner?)` — Renew your live lease on a card while still working it. `owner` must match
- `init_board(board_id, name?, preset?, id_scheme?, anonymous_writes?)` — Onboard a NEW hand-made board from a preset — columns + a matching workflow, built
- `list_boards()` — List all boards.
- `list_cards(board_id, include_archived?, fields?)` — List a board's cards. Archived cards are hidden unless include_archived=true
- `list_changes(since?, limit?, card_id?)` — Change feed: every recorded write after cursor `since` (audit trail + sync).
- `list_columns(board_id)` — List a board's columns (name, order, semantic category, wip_limit).
- `list_comments(card_id, limit?)` — List a card's comments, oldest first.
- `list_flows(board_id?)` — Every board's workflow — the allowed column->column moves (by column id) that
- `list_open_waits(board_id?)` — Every OPEN wait as `[{card_id, board_id, wait}]`, on one board or (no `board_id`) on all
- `list_relations(card_id)` — List a card's typed relations (blocks, parent/child, duplicates, ...).
- `list_transitions(card_id, board_id?)` — What moves are legal for this card right now, and under which resolved flow.
- `list_work(assignee?, include_unassigned?, board_id?)` — What should I work on? Workable cards for `assignee` (default: YOU, this
- `mark_wait_met(card_id, wait_id, condition_index, event_id?, idempotency_key?)` — Dispatcher tool: latch condition `condition_index` of an open wait as met, so a one-shot
- `move_card(card_id, to_board_id, to_column_id, position?, force?)` — Move a card within a board it's already on (re-column / re-position).
- `raise_attention(card_id, reason, for_actor?, severity?, kind?)` — Flag a card as needing a decision or input (e.g. a question only a human or a
- `read_attachment(card_id, attachment_id, max_chars?)` — The text of a stored file attachment (a PDF's extracted text, a Markdown or text file).
- `record_check_result(card_id, key, status, evidence, idempotency_key?)` — Record what happened when you ran a declared check. `status` + `evidence`, against a `key`.
- `record_work_report(card_id, section, item, op?, idempotency_key?)` — Update a work_report section/item; return the updated section.
- `release_claim(card_id, owner?)` — Release your lease (done or giving up). `owner` overrides the actor
- `remove_attachment(card_id, attachment_id)` — Detach one attachment (link or file) from a card by its id. Returns the removed entry.
- `remove_placement(card_id, board_id)` — Take a card off one board (its other placements stay). The last placement can't
- `resolve_wait(card_id, wait_id, state, resolution, idempotency_key?)` — Dispatcher tool: close an open wait as `fired` (its conditions held and `then` ran) or
- `retract_check(card_id, key, reason)` — Remove a declared check from a card. Requires a reason; permanently audited.
- `set_board_instructions(board_id, topic, text, reason)` — Set a board's free-form instructions for one topic — what an agent reads before it works
- `set_check_gate(board_id, column_ids)` — Turn the verification gate ON (or off) for a live board — which lanes refuse an
- `set_flow(board_id, transitions)` — Replace a board's whole workflow. `transitions` maps a from-column id to the list
- `set_route(board_id, name, transitions)` — Declare or replace one NAMED ROUTE on a board: an alternative workflow over the same
- `set_transitions(board_id, from_column_id, to_column_ids)` — Set the out-edges for ONE lane, leaving the rest of the board's flow untouched.
- `unarchive_card(card_id)` — Restore an archived card.
- `update_board(board_id, patch)` — Partially update a board — only the fields set in `patch` are applied.
- `update_card(card_id, patch)` — Partially update a card — only the fields set in `patch` are applied.
- `update_column(column_id, patch)` — Partially update a column (rename, reorder via `order`, set `wip_limit`...).
- `wait_changes(since?, timeout_seconds?, limit?)` — Long-poll change feed: returns AS SOON AS events exist after cursor `since`

<!-- /generated:tool-reference -->
