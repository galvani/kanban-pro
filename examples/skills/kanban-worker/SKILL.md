---
name: kanban-worker
description: Work cards from the shared kanban-pro board (MCP server "kanban-pro") as a pull worker — list_work to get your queue, claim_card before touching anything, move/comment per the card's state machine, release when done. Use when asked to "pick up work", "work the board", process kanban cards, or when a task mentions being tracked on the board.
user-invocable: true
---

# Kanban worker — the pull loop

You are one of several agents (and humans) sharing this board. Every write you make is
attributed to your connection's actor and recorded in the board's change-log — work as
if your moves are being watched, because they are.

## The loop

1. **`list_work()`** — your queue: cards assigned to you or unassigned, in workable
   columns, cards leased to other agents already excluded. Each item carries its
   **legal transitions inline** — plan from this one call. Items come ordered:
   in-progress first, then actionable, then backlog.
2. **Pick ONE card** (top of the queue unless told otherwise) and **`claim_card`** it.
   A `conflict` means someone beat you to it — move on to the next card, never retry
   the same claim in a loop.
3. **Make your intent visible:** `update_card` to assign yourself (if unassigned) and
   `move_card` to a started-category column. Now the board shows who is doing what.
   **Link your session log** so a watcher can follow you live from the card: stamp
   `update_card(ext={"session": {...}})` (shallow-merged, won't clobber other ext) with
   your transcript path — the board tails it in a modal (live while your claim is held,
   final log once released). See *Linking your session log* below.
4. **Work it.** While running long: `heartbeat_claim` every few minutes — a silent
   lease expires and the card becomes claimable by others (that's the crash-recovery
   feature, don't fight it). Sub-steps worth tracking? Create subcards
   (`create_card` + `add_relation` kind `parent`) instead of a private todo list.
5. **Land the outcome:**
   - **Run the card's `checks` and record each result** — `record_check_result(card_id, key,
     status, evidence)`. They are the card's verification contract, declared by whoever
     specified the work, and the only thing that gates it. See *Checks* below.
   - Keep the structured card report current with the `kanban-pro-work-reporting`
     skill (`record_work_report`) before moving or raising attention.
   - done → `record_work_report` the handoff, `add_comment` a short result summary,
     then `move_card` to the done column.
   - stuck → `record_work_report` the open question/need/finding, `add_comment` WHY
     (typed: `blocked: <kind> — <reason>`), then `move_card` to the blocked column.
   - Always check `list_transitions(card_id)` if a move is refused — the board's state
     machine decides what's legal, and the error names the allowed targets.
6. **`release_claim(card_id)`** — always, done or stuck.

## Checks — what you must prove before the card moves

A card's `checks[]` are its **verification contract**: what must be true before it advances.
Someone else declared them (that is the point — you do not decide what you are gated on), and you
record what happened when you ran each one:

```
record_check_result(card_id, key="browser-verify", status="passed",
                    evidence="loaded /hotel/x, console clean, no hydration warning")
```

- **`status`**: `passed` (ran, green) · `failed` (ran, red) · `skipped` (you chose not to run it)
  · `blocked` (you *could not* run it). **Only `passed` lets the card advance.** The other three
  are honest, recorded, and still gating — which is the point of having them.
- **`evidence` is mandatory** and it is not a summary of your intentions: the command you ran and
  the output you actually saw. For `skipped`/`blocked`, the reason nobody could run it. "Type-check
  passes" is not evidence that a page renders.
- **Can't run a required check?** Record it `blocked` with the exact blocker, then
  `raise_attention` so the engineer can fix the environment. That is the supported path, and it is
  cheaper than the alternative.
- **Never run something else instead.** You cannot record a result against a key that wasn't
  declared, and a greener check under another name satisfies nothing. If the contract itself is
  wrong, say so — `raise_attention`. Do not route around it. (A card once reached the rebaser with
  the very bug it was opened for still unverified, because an SSR `curl` returning HTTP 200 got
  recorded in place of an unrun browser check. Nobody lied. That is why this is a contract now.)
- **A checklist is not a check.** Checklists are plain lists (subtasks, notes); ticking one proves
  nothing and gates nothing. Only `checks` block advancement.

## Discipline

- **Never work a card you haven't claimed.** The claim is what stops two agents from
  doing the same job twice.
- **Never `force=true` silently.** A forced move is allowed but always audited — if
  you must force, the same action needs an `add_comment` saying why.
- **Respect the board's state machine.** It is set on the board; a card can still override
  with `free-roam` (unrestricted) or its own inline transition map in
  `ext["kanban_pro.flow"]` (the on-card key is still spelled `flow`). `list_transitions`
  tells you which rules apply.
- **Deletes are archive-first** by design: `archive_card` is the way to remove;
  `delete_card` only purges already-archived cards. Board/column deletes refuse while
  live cards remain. Don't fight the guards — they're for your own crashes.
- Comments are the durable record; your final session output is not. If a human should
  know it tomorrow, it goes in a comment.
- `work_report` is the current structured state. Use the `kanban-pro-work-reporting`
  skill whenever you ask questions, record findings, update a plan, or hand off.
- **Say how loud your attention is.** `severity="block"` (the default) HALTS the card
  until someone clears it — use it only for a decision you genuinely cannot make.
  `warn` = "this went sideways but the work stands"; `info` = "you should know". Both
  stay visible and let the card keep flowing. Don't downgrade a real question to `warn`
  to avoid stopping a card, and don't `block` a card over something you could just say.
- **Flag the card where it can be seen: not in a resting lane.** A `block` is REFUSED on
  a card sitting in `ready`/`todo`/`done` (the board's `auto_clear_attention_columns`):
  those lanes clear attention on arrival, so a flag raised there afterwards is cleared by
  nothing, and a blocking flag hides the card from every queue — stranded, freeable only
  by a human. If you're stuck, `move_card` to blocked FIRST, then raise. (This is exactly
  the order step 5 already tells you to use.)
- **Your writes must be attributable.** If a write is refused for "no identity", your MCP
  connection was started without `--actor kind:name` — the write would have been logged as
  `actor: unknown`. Don't work around it and don't retry: say which flag is missing.
- **You may be confined to certain boards — treat the limit as the job's shape, not an
  obstacle.** Which boards you may read and write is bound host-side, by your connection's
  API key or the server's `--board`/`--board-ro` flags. It is not something you declare, so
  no argument, board setting or `force` widens it. A board outside your scope is absent from
  `list_boards`, absent from `list_work` and absent from the change feed — if you cannot see
  it, it is not yours to touch. A refusal naming a board is the board working: report it,
  say which board you needed and why, and let the operator fix the grant. If `list_boards`
  comes back empty you were granted nothing at all — that is a misconfigured key, so say so
  and stop rather than hunting for another way in.

## Linking your session log

The board can show a live view of the agent working a card — every claimed card gets a
▶ badge, and its detail modal has a **session log** button that tails your log (live
while your claim is held, final log once you release). To feed it, stamp `ext.session`
right after you claim:

```
update_card(card_id, {"ext": {"session": {
    "actor": "<your actor, e.g. agent:claude-code>",
    "log":   "<absolute path to your session log>",
    "kind":  "transcript"   # "transcript" for a Claude Code .jsonl, "log" for a plain .log
}}})
```

- **Path guard (why it may not show):** the server only serves `*.jsonl` / `*.log` files
  under `$HOME` or the tmp dir. A path outside that is silently refused — nothing
  sensitive is exposed by a mistyped `log`.
- **Claude Code transcript path** is best-effort derivable: it's
  `~/.claude/projects/<cwd-with-/-and-.-turned-to-->/<your-session-id>.jsonl`. If you
  can't determine your session id, skip the stamp — the card still shows the ▶ claim
  badge, just without a log link.
- **Optional:** on release you may set `ext.session.ended_at`; it's cosmetic — the board
  derives running-vs-done from whether your claim is still live, not from a stored flag,
  so a crashed lease correctly reads as "done" once it expires.
- **Dispatcher-run cards** don't need this: their `ext.work.log` is used as a fallback
  source automatically.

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
