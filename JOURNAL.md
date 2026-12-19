# kanban-pro — Journal

## 2026-11-12 — `list_flows` can name one board; the unfiltered tools that remain

A verde chat session working out how the free-roam `estes` board behaves called `list_flows`
and got every board's whole transition map and routes, because the tool took no argument. It
now takes an optional `board_id` and returns the same shape with one entry under `boards`; an
unknown id is refused (`not_found`). `get_board` answers the same question for a free-roam
board (`flow: null`), but a session that has just been told "the flow" reaches for the tool
named for it.

The unfiltered tools that remain, measured on the live store: `list_work` with no `board_id`
returned 140 items and 648 KB (about 4.6 KB an item: the whole card plus its transitions, no
`fields` projection), `list_boards` 92 KB for 14 boards, `list_flows` unfiltered fit in one reply (not measured exactly).
`list_cards` already projects, and its docstring records the 1 MiB event wall; `list_work` is
the one nearest it. Not changed here: a projection for `list_work` and a slim `list_boards`
are their own changes.

The generated tool reference in `examples/skills/*/SKILL.md` carries each tool's signature,
so a signature change fails `tests/test_toolref.py` until `python -m tests.toolref --write` is
run.

## 2026-10-24 — the worker surface comes back, as a path on the one keyed server

Jan asked for the lite surface back for verde's workers. The keyed server had dropped it:
`--surface` trimmed the module's one `FastMCP` instance per process, and with one process for
every agent there was only one surface to pick, so workers got all 61 tools and the full
instructions. A second keyed process on `--surface worker` was ruled out: per-principal backends
share one `BackendStack` per process, and a second process is a second SQLite writer on the same
store. A per-key `surface` field in the ring was the other option. It would need the principal
ContextVar to reach the `initialize` result and `tools/list`, which run in the session's own
task. That works only because a session task copies the context of the request that opened it,
and it ties the ring to presentation. So the surfaces became paths: `http_app()` builds one Starlette app with `/mcp`,
`/mcp-lite` and `/mcp-planner`, each its own session manager over a `FastMCP` that holds the
same import-time `Tool` objects (filtered) and the same resource manager, behind the one
`PrincipalMiddleware`. `surface_server()` replaces `_apply_surface`, so the module `mcp` is never
trimmed, even over stdio. The grant stays the wall. A worker key on `/mcp-planner` sees
`create_card` and is refused it. The test proves that, and proves that a lite request with no
key gets a 401 and one with a worker key is stamped with that key's actor.

The worker text had drifted from the full one: questions went "in a comment", the `$ `
evidence rule, severity and the auto-clear refusal were missing, the report sections were
three of five, and it claimed no card updates while listing `update_card`. Both texts are now
built from fragments, and the checks and asking rules are shared verbatim (`_CHECKS`,
`_ASKING`). The full text is byte-identical to before. Worker is 5.0k characters against 8.6k
(it was 2.0k). The checks and asking rules are what that buys back. `WORKER_TOOLS` gained
`get_board`, `list_boards` and `list_flows`. verde's shared board rules and board-trace call
`get_board`, and every worker role's opencode allowlist names the three.

## 2026-10-05 — suspended projects leave the dashboard and the board lists; `/` types in the chat

Jan suspended airstop and letuska-crew on the Projects page and still saw them on the dashboard
and in every board list. Suspension lived only in the registry and nothing on the board side read
it. `projects.paused_boards()` turns the registry into board ids (a project's name and its Jira
key, for suspended and retired rows). `/api/dashboard` skips those boards and any signal whose
`estes.signal.ticket` key belongs to one, and `/api/meta` carries `paused_boards`. The board
picker, its favourites and the dashboard's Boards menu leave them out. `/api/boards` stays
complete, because cards and links still need those boards' names. A first version greyed
the boards out in the menu; Jan wanted them gone from the list. control-deck applies the same
filter to its own sqlite read (its 8bc99fc, 35357a4).

Typing `/` in the chat jumped to search. The chat input is `<deep-chat>`'s contenteditable inside
a shadow root, so `document.activeElement` is the host and the global shortcuts thought nobody was
typing. `focusedField()` walks into shadow roots; the `/` shortcut, the Situation page's Esc, the
deferred re-render and image paste all use it.

## 2026-10-01 — tags are slanted, with a colour stub

Jan didn't like the tinted boxes, asked for something less usual, and picked option K from a
comparison of eleven styles: a slanted tag (`clip-path` parallelogram) with a solid stub of its
hue on the leading edge and a dark tint of the same hue behind the word. One rule draws the shape
for every tag class (`.chip, .lanePill, .stPill, .rpPill, .rpTag, .sp-rKind, .sp-treeTag,
.sp-treeLane, .sp-whyWho, .covTag, .factChip`). Each class only sets `--tg-h`, so a later rule
can't quietly restyle one family. Alarms (`pay-red`, `pay-amber`, `attn`) use a brighter stub on a
denser tint. Counters, icons and the removable assignee chip keep their round shapes, because they
are controls or numbers, not labels.

## 2026-10-01 — Suspend on the Projects page; one tag style everywhere

Jan asked for a suspend button and a page that is pleasant to look at, and called the tags ugly.
Suspend and Resume confirm inside the row (no browser dialog) and call
`POST /api/projects/{name}/suspend|unsuspend`. That endpoint runs verde's
`project suspend|unsuspend --apply` (`KANBAN_VERDE_CMD`), because verde owns what listens for a
project. It only accepts names that are in the registry and passes the name as an argument, never
through a shell. The page now has a monogram tile per project, an open/done bar per board,
stacked contact initials and a state filter.

Tags (`.chip`, `.lanePill`, `.stPill`, `.rpPill`, `.rpTag`, `.sp-rKind`) share one shape: sentence
case, a tint of the hue with a thin inset ring, 20px high, radius 6. The unpaid-work alarm keeps
the loudest tint, not a solid fill. Labels that were stored in capitals (`OUTCOME`, `SEV`, the
`*.toUpperCase()` fallbacks) go through `sentence()`. `.tVerdict` kept its own uppercase rule
above `.stPill` and overrode it, so it now carries layout only.

## 2026-10-01 — a Projects page

Jan asked for a page listing every project with its details, state and customer, and a way
to hide one from the list without changing anything else. The header's Projects button
(`#view=projects`) opens it. `GET /api/projects` combines three sources: the project registry
(`~/.agents/data/projects.json`, read through the same `_registry_rows` the signal matching now
uses), each project's boards (matched by name and by Jira key, so vlm shows both its own board
and the VLM Jira board), and codehost-pro's subscriptions. Rows are built in
`core/projects.py`. State comes from verde's registry marks (`retired`, `suspended`), and the
row's left edge carries it. Hiding is the per-user pref `projects_hidden`. When codehost-pro
can't be read, `watches` is null and the page says "watches unknown", never "not watched".

## 2026-09-30 — force works on the routed server; two new move guards

Jan asked for three board defects to be handed to an agent ("give that kanban-pro work to an
agent", verde card xfd0nr).

- **`force=true` was dropped on the live server.** `RecordingBackend.move_card` forwarded `force`
  only when its inner layer was an `AugmentingBackend`. With a routes file configured (the live
  MCP server sets `KANBAN_PRO_ROUTES`) the inner layer is a `RoutingBackend`, so every forced move
  reached the flow check unforced and was refused with "use force=true to override". It now
  accepts either. `list_work` has the same narrow check and answers `not_supported` on the live
  server; it is left for a separate decision because widening it makes an unscoped queue read the
  Jira-routed boards.
- **A close the mover graded alone is refused.** On airstop m47655fv, agent:verde declared
  `routed-to-build` after verde:prepare had worked the card, passed it seven seconds later and moved
  the card to done. A move into a check-gated done-category column is now refused when every
  passed check was declared and passed by the mover and one of them was declared after another
  actor's claim. Of 430 same-actor declare-and-pass cases in the change log, this rule would have
  refused 17 closes, all the same shape. prepare's `spec-written`/`plan-complete`, verde's
  `delivered` declared at mint, the rebaser's `child-pushed` into waiting-for-mr and human-gate
  keys pass.
- **A parent does not close over an open child.** m47655fv reached done while its child cncrca23
  was still queued. A move into a done-category column is now refused while a child is not in a
  done/canceled column (archived children do not count), naming each open child. Four cards in
  done today have an open child; three of those edges point the wrong way (a build card recorded
  as the parent of its ticket), which verde's own SOUL teaches.

## 2026-09-30 — waiting-for-mr says whose move it really is (rtppm4)

Jan: "i cannot review my own mr, so if review from eg adam is required as he is marked as reviewer
there, it is not me it is waiting for". A `waiting-for-mr` card always read "Merge MR !N, your move",
even for a Draft MR with no reviewer (airstop f1sdrwe3, !1841).

`card_state` now derives the sentence from an MR snapshot in `ext["kanban_pro.mr"]`: draft, red
pipeline, unresolved threads, approved (merge), reviewers set and unapproved (waiting on them by name),
no reviewer (set one). No snapshot reads "State of MR !N unknown." and never "Merge". kanban-pro holds
no MR data of its own, so nothing writes the key yet: until the MR watcher does, these cards show
"unknown".

## 2026-09-30 — the Live log carries timestamps

Jan asked for times on the Live block's log lines. Each line is now a row with a 10ch time
column and a hanging indent, so wrapped text stays clear of the times (`spLogLine` returns
markup, and the live tail appends rows and trims to `SP_TAIL_MAX`). About a third of a session's entries carry
a timestamp; the rest continue the message above them and leave the column blank rather than
repeat or guess a time.

## 2026-09-30 — the Live block is the log, with the agents beside it

Jan did not want the chip row under the header, and the "session log ⧉" button that opened the old
card detail's session tab was redundant once the page can switch sessions itself.

- The Live and Stall blocks drop "session log ⧉". Under the NOW line the log takes about 85% of
  the width and the sessions stack as buttons in the remaining 15% (`spLiveBody`). A block under
  560px wide puts the buttons in a wrapping row above the log.
- The log area always renders: "no log output from <role>" when the chosen session wrote
  nothing, so choosing a session never makes the block collapse.
- A long agent label is cut with an ellipsis (`.sessLbl`); the full name, runtime and model are in
  the tooltip.

## 2026-09-30 — the Numbers block is compact until asked

On the situation page the Numbers block ran about a screen tall in a side column: five cells, each
with a sub-line, a breakdown and a role table. Jan: it takes too much space; show it small and
expand to the detail.

- The compact view shows one figure per clock (Estimate, Agent, Jan, Jira, Spend) with a single
  short note, plus the spend bar. It is five tiles across at a wide block and one line per figure
  under 560px of container width.
- "details ▾" switches to the full view, and "less ▴" switches back. The choice is a server
  pref (`sp_numbers_detailed`), so it follows Jan across browsers. A block promoted by the
  situation (the ask is about the numbers) always opens detailed.
- `spJiraMini` and `spSpendMini` read the same fields as the detailed cells. The compact Jira
  value writes `logged / estimate` where the cell writes `logged of estimate`.

## 2026-09-30 — Back and Forward walk the situation pages

The router already put the situation page in the hash (`#board=…&view=tasks&page=<id>`) but
wrote it with `history.replaceState`, so the browser's history never grew and Back left the UI.
Jan asked for Back and Forward to work between situation pages.

- `writeRoute` pushes a history entry when the place changes (`board`, `card`, `page` or `view`)
  and replaces it for changes within a place (the modal's tab, the session role). The first
  write on an empty hash replaces, so Back does not land on a bare URL.
- `applyRoute` now restores `board` too; before this, Back across boards changed the hash and
  left the old board on screen.
- The situation page's picked session is in the route as `role`, so a reload or a pasted link
  lands on the same session.
- `openResult` no longer writes the route between switching boards and opening the card, which
  had left an extra entry (new board, old card) that Back had to step through.

## 2026-09-30 — the situation page's Live block lets you pick the session

The Live and "Nothing is working it" blocks follow one session: the live one, else the claim
holder's, else whichever wrote last. On a card with several runs that guess is sometimes not the
one Jan wants, and switching meant opening the old card detail's session tab. Jan asked for the
modal's picker on the page itself.

- A chip row under the Live/Stall header when the card has two or more sessions. Clicking one
  re-renders the page on that session: header, state line, the log tail (live-tailed if that
  session is writing), and the "session log ⧉" button's target. The pick holds per card
  (`spSessionPick`) and falls back to `spLiveSession` when that session disappears.
- The chip is one renderer, `sessionChip`, shared with the modal's picker. On the page it
  shows the role and age; runtime and model go in the tooltip so six chips fit at phone width.
- Unselected chips now use `.flowBtn.off` (dashed, dimmed). The modal used `.illegal`, which is
  only styled under `.moveBtns`, so there the selected session did not stand out. A live
  session's dot stays green when unselected.

## 2026-09-29 — a warn never silently replaces a block

A card holds one attention flag and the latest `raise_attention` wins. On an airstop card a
block for verde ("all checks passed, close it") was replaced thirteen minutes later by a `warn`
from verde-wake's MR-evidence drain, and verde never saw the request. A lower severity
overwriting a higher one loses the thing that stops the work.

- **`RecordingBackend.raise_attention`**: when the card's flag is a `block` and the new one is
  `warn`/`info`, the block stays in `kanban_pro.attention` and the new flag is appended to
  `kanban_pro.attention_held` (oldest first, a repeat of the same reason/for/kind/severity
  replaces its earlier copy, capped at `ATTENTION_HELD_MAX` = 10). The call succeeds, so a
  sweep does not error-loop, and the `attention.raised` event carries `held: true`. A block over
  a block still replaces it (latest wins). A block over a warn/info holds the warn the same way
  instead of dropping it.
- **`clear_attention`** promotes the newest held flag to be the card's flag (the event carries
  `promoted: <reason>`); with nothing held it removes the flag as before. Arriving in an
  auto-clear lane and the UI's Retry drop the held list too: those mean nobody is waiting.
- The primary flag keeps its single-dict shape, so every reader of it (board.html, retention,
  work_report's answer-retracts-the-ask, verde's wake and why) is unchanged. `card_state`
  shows the newest held flag as the `note` under a block, including the needs-you,
  waiting-on-someone and plumbing states that used to pass an empty note.

## 2026-09-29 — an open ask to Jan carries its context, or the board refuses it

Jan, reading his "needs you" items: *"i cannot make decisions to question without context"*. A
need read "someone with AWS access runs the staging restore … (release plan §0 step 2, §9)"
with nothing saying it was the rollback rehearsal the production migration cannot go without;
another card carried a bare flag with no question behind it.

- **`core/work_report.py` `_refuse_bare_ask_to_jan`**, called from `_canonical_row` after the
  status is settled: a `questions` or `needs` row that ends up OPEN and is addressed to Jan
  (`for_actor` / `needed_from` = `human:jan`, bare `human`, or unset) needs a non-empty
  `context`; a question also needs at least one option with a non-empty `then`. The refusal
  names exactly what to add, so an agent can self-correct.
- Closing is never refused: answer, cancel, a resolution, `known`, `none`, and `op=remove` all
  pass, so a context-less ask already on a card can still be closed. CHANGING one while it
  stays open (adding a `url`, say) is refused until the context is added — that is how the
  old ones get fixed rather than grandfathered.
- An ask to someone else (`human:ivo`, `agent:verde`) is not this guard's business.
- The schema text, the work-reporting skill example and the configuration doc example carry
  the new fields; test fixtures seeding an open ask on Jan share `tests/asks.py`.
- verde's library gets the matching prompt rule and a wake sweep that hands every existing
  context-less ask back to verde to rewrite.

## 2026-09-29 — one state per card, decided on the server

Jan approved an eleven-state list after an inventory showed the board saying different things
about one card on different surfaces: the list row, the masthead pill, the tile, the banner
(verde's why file) and the desk each derived their own status, with bugs of their own (warn
flags read as blocked, REQUEST_CHANGES read as unverified, a stale posted ask on a parked card,
a question to Adam filed as Jan's).

- **`core/card_state.py`** decides, first match wins: done, working, needs_you, waiting_person,
  waiting_card, on_test, sent_back, queued, plumbing, stuck, not_started. It returns
  `{state, label, sentence, who, note, action}`; `stuck` always names the fix, warn/info flags
  are only a `note`, a posted ask counts only in a waiting lane, a gate is found by column id,
  lane key or name.
- **`api/states.py`** gathers the facts (live claim, a running session whose log still moves,
  `blocked_by` and child cards, board gates and waiting lanes, the dispatcher's lanes, verde's
  why file for the lane it was written in) and stamps `ext["_state"]` on the board snapshot,
  the card detail, every `/tree` node and the dashboard. The dashboard's "needs you" list is
  now the `needs_you` cards, so an open question without a flag reaches it.
- **The UI renders it.** `statusLine`, `routingState`, `postedAsk` and the old `taskVerdict`
  precedence are gone; `taskVerdict` is a thin adapter over the server state for the list's
  sections. One pill (word, hue, glyph) per state on list rows, family headers, lane tiles, the
  tree, the masthead, the dialog, the dashboard and the chat tray; the banner under the
  masthead is the state sentence and whose move it is; the desk shows only the item the
  needs_you action names. The why file is no longer rendered; its facts reach the page through
  the server state.
- **Choices the list left open:** plumbing is checked after queued, as the list orders it; a
  child in awaiting merge still carries its parent's work (a blocker there releases); a started
  card on a board nobody dispatches reads stuck; a question to an agent in the blocked lane
  reads stuck with verde as the fix.

## 2026-09-29 — `list_changes` can read one card's history

- **`card_id` filter** on `list_changes` (MCP) and `GET /api/changes`: only events about that
  card, seq order, same `since`/`limit` cursor. It is applied in the `changes` query, not
  after the page, so a page is `limit` matching events. A card matches on `entity_id` or a
  payload `card_id` / `from_card` / `to_card`, which covers card, attention, check,
  work_report and action events (own id or `data.card_id`), comments (`data.card_id`) and
  relations (either end). `comment.deleted` and `relation.deleted` carry no card id, so a
  card-filtered feed cannot return them.

## 2026-09-25 — the situation page says what a card waits for, from the record rather than prose

- **Held on another card** (`750884f`, `fac0ede`): a card whose `blocked_by` card is unfinished
  reads "Held on another card — held until X lands; it is in <lane> now", links it, and when
  X waits on Jan's answer says so with the question. "Flag — possibly stale" shows only when no
  hold explains the flag. The card tree's related rows carry `from_here` so direction is known;
  a related card shows once, its relation kinds joined; no verdict pill repeats the lane.
  The family tile names its member first and leaves out a member that is waiting for this card
  (it read "blocked: held on <this card>" on that card's own page).
- **Placeholder needs are closed** (`c029560`): "none — all checks passed", "nothing", "n/a" as
  need rows sat on Jan's desk with a Resolve button. `_NOTHING_NEEDED` stores them `status:
  none`; the page reads existing ones closed. The "answered" verdict now applies only to a lane
  whose gate asks for an answer — a merge lane stays ON YOU after its questions are answered.
- **Jira boards are named "<KEY> (Jira)"** (`0afc727`): the VLM Jira project and the native vlm
  board both read "VLM" and were taken for one board.
- **Confirm this day** (`b56b336`): the cards' HUMAN clock counts only confirmed worklog days,
  and nothing had confirmed one since 26 Aug (22k beats recorded). Jan chose a button over
  auto-confirm; the Worklog day popover confirms through `/api/worklog/confirm`, confirmed days
  carry a ✓, the headline counts the rest. The popover is fixed-positioned — the strip's
  horizontal scroll box had always clipped it.

## 2026-09-25 — a logging deadline: "log within N days", counted on the Worklog button

Jan asked for a required logging frequency ("i need to log everyday"), unsure what use it would
be. His answer to the proposal was "build". The per-user pref `worklog_due_days` (default 1, 0 =
no limit) is set from "log within" in the worklog header. A day older than N days is overdue
when its time on loggable tickets exceeds what Jira holds for that day by more than the 15 min
slack (`core/worklog.overdue_days`). Keys Jira cannot log against (board keys, other projects)
never make a day overdue. The Worklog button shows the count of overdue days in red, and its
tooltip names the hours. The strip marks those days red, and the headline says it in a sentence.
The button reads `/api/worklog/overdue`, which caches its answer for 10 min, because a full
worklog read takes ~13 s. Publish and changing the deadline both force a fresh read. On live
data, with a 1-day limit: 6 days, 23h29m. The per-day comparison assumes a worklog lands on the
day the work was done. Logging a whole ticket on one date leaves the other days of that work
reading as unlogged.

## 2026-09-25 — worklog rows say whether the work is finished, link their cards, and adjust per day

Jan: AIR-2940 was proposed for logging with nothing saying it was unfinished, and Logged vs done
had no link to the local cards and no way to adjust, only a Jira link. Each row now carries
Jira's status name (`get-ticket`, which also supplies the status category that `ticket-time`
lacks; without it, rows read "not finished" beside "Jira: Done"). It also lists the kanban cards
bearing the key: lane, board, and whether an agent holds the lease. The row shows a finished /
not finished / not started pill decided by Jira's category, and each card is a link that opens
over the worklog. Logged vs done gained Adjust: Jan's own worklogs on the ticket in the window,
one per day, each editable into the draft. The draft is now keyed `key@date` with a source (a
new log, or an adjustment that remembers the old value), so one ticket can carry several days,
and Publish shows "1h30m → 30m on 2026-09-07". `log-work` sets a day's value and cannot delete
one, so the floor is 1 minute. Time logged before the window or by someone else is named and
left to Jira. The day strip names weekdays and marks weekends. Two worklog loads racing (the one
the page opened with, and a window Jan picked) could let the older answer win; only the newest
load renders now.

## 2026-09-25 — the worklog proposes only for tickets Jira actually returns

Jan saw proposed worklogs on keys that have nothing to do with customer work. Eleven keys with
tracked time are not loggable: kanban boards' own keys (KPRO-1/2/4, DISCUSSION-1, VLMADM-4),
projects outside the whitelist (SOC, USERBOX, UPVLM, UPAIR), `UTF-8`, which the time tracker
took for a ticket key, and VLM-998, which Jira does not have. VLM-998 was actually proposed
(15m): a key whose `ticket-time` failed for any reason other than not_whitelisted fell through
to the proposal with no Jira data at all. Such a row now carries `jira_unread` with the reason
and is never proposed. The To log tab moves every non-loggable key out of the list into one
collapsed line (keys and tracked time, "nothing to log"). The worklog chat note says the same.
The `UTF-8` and `UPAIR-2528` keys come from verde's tracker, which reads ticket-like text as
keys; that is upstream in verde's worklog.

## 2026-09-25 — worklog changes go through a draft; Publish sends them to Jira

Jan wanted to stage worklog changes and send them only once he was happy with them, so a mistake
can be taken back before it reaches Jira. The row button is now "Add to draft" (it was "Log"):
it stores `{minutes, date}` for the ticket in the per-user pref `worklog_draft`, so a draft
survives a reload. A pinned bar at the top of the To log tab lists every change with its own ×,
Discard all, and "Publish N to Jira", which confirms the list and then sends each line through
the existing `/api/worklog/log`. A line that fails, or whose outcome is unknown, stays in the
draft and is named in the toast. A drafted ticket shows its draft value, and a drafted
decision row stops asking for a pick. Undoing a change after it is published is not covered:
that would mean setting the day's worklog back to its earlier value, which the view does not
keep.

## 2026-09-25 — worklog fills the window, one line per ticket, time in hours and minutes

Jan: the worklog left space unused, each ticket took too much height, and the time to log was
proposed as "2h30m" but typed as "275" minutes, which he had to divide in his head. The dialog now covers
the whole window. A ticket row puts its title, the five numbers and the log controls on one line
when the list is wide enough, and two lines when the chat is open (a container query on the
list, not the viewport). The time box reads and accepts `4h35m`, `2:30` or `2.5h` (a bare
number is still minutes), and the Log confirmation names the time the same way. The chat
column starts collapsed below 900 px.

## 2026-09-25 — worklog: a "Logged vs done" tab that finds over-logged tickets

Jan wanted to see, for the tickets he worked recently, Jira's logged total against the estimate
and the time really spent, coloured green/blue/red, so he could find worklogs that are out of
proportion: a wording change logged at hours. The worklog dialog now has a To log | Logged vs
done switch (per-user pref `worklog_tab`). Each ticket that has time in Jira gets two bars,
logged and done, over a pale band showing the range the proposal rule would have logged. The
bar is coloured by `log_verdict` (fits / under-logged / over-logged, 15 min slack), and
over-logged tickets sort to the top, worst first.
The verdict lives in `core/worklog.log_verdict`, so it uses the same bounds as the proposal.
"Done" must be all-time, because Jira's total is: the 14-day window alone called AIR-3106
over-logged when Jan had tracked 7h on it. The worklog service's `/summary?ticket=` re-derives
every day on each call and took 43 s per ticket. Firing one per row starved the service, and
the page's own `/day` reads timed out, which dropped 26 of 29 rows. All-time tracked is
now summed from `/day` reads over 180 days, cached for 5 minutes.
Known limit: Jira's total is everyone's, all time, so a team ticket that predates tracking
(AIR-2609, the Strapi upgrade) reads as over-logged.

## 2026-09-25 — the worklog view gets its own verde thread, and 1d/7d windows

Jan wanted to talk about the worklog the way he talks from the board and card views: whether
tickets in Test DEV show up, and how the proposal decided what to log. The worklog dialog now
carries a chat column (collapsible, per-user pref `worklog_chat_open`) on its own thread, key
`worklog`, whose session id is kept beside the board thread's. Every message on that thread
reaches verde with the worklog rows for the window Jan is looking at: per ticket the tracked,
agent, estimate and logged numbers and the outcome, plus the proposal rule, read from
`core/worklog.py`'s docstring so the rule stays in one place. The rows are recomputed on each
send, so verde never answers about stale rows. The note also says what gets a ticket on the list
at all (tracked human time or a Jira worklog of Jan's in the window), which is the usual
reason something expected is missing. The window picker gained 1d and 7d.

## 2026-09-25 — the dashboard spans every board and shows only runs and what needs you

Jan kept only the running processes from the dashboard, wanted it across all boards rather
than the open one, and said he would never read STORY or UPDATES. The top-bar board picker
shows no runs, so the dashboard is his one overview. New `GET /api/dashboard?exclude=` walks
every board once and returns the cards holding a live claim and the cards with a `work`
attention flag, each stamped with `_board`; it answered in about 120 ms against the live
store. RUNNING groups the runs by board (the board name switches to that board) in a grid
that fills the row. NEEDS YOU stayed by Jan's choice: it is where agents' open questions
reach him from any board. It is now cross-board and still hidden when empty. Which boards
count is a per-user pref, `dash_excluded_boards`, set from the dialog's Boards menu, and
`signals` starts excluded. The header's red and green counts read the same data, so they
match the dialog. STORY, UPDATES and their change-feed plumbing are gone. A card's history
stays on its own Activity tab. Checked in headless Chrome at 1440 and 400 px.

## 2026-09-25 — a card from another board shows its own lane

Jan opened the VLM-122-filters card's situation page from the vlm-admin board and its lane pill
read "?". `cardColumn` looked the card's lane up only among the open board's columns, so every
card reached through a family or relation on another board had no lane — and the verdict and
the page layout that read it fell back to guesses ("blocked" layout on a running card).
`cardColumn` now falls back to the card's own board through `laneIndex`, which already holds
every board's columns. Checked in the browser at 1440 and 400 px: the pill reads RUNNING and
the layout "running cards".

## 2026-09-25 — answering a question closes the need that waits on it

A card showed Jan "needs you: Jan's answer to q-download-500" a week after he had answered
that question with a Slack click. The answer was filed on the question; the need naming it
was a separate row nothing closed. `answer_work_report_question` now resolves every open need
on a person whose text names the answered question's id, with the answer as its resolution.
The match is on the whole id, so `q-download-5000` is another question, and a need on an
agent stays open. The why line's owner label for verde's own machinery now reads "verde's
maintainer — not yours".

## 2026-09-25 — a flag says whose it is: `work` or `machinery`

Two blocked cards sat in Jan's "needs you" lane over a wrong worktree and a lane the board
would not reopen — verde's own plumbing, nothing he could decide. `raise_attention` now takes
`kind`: `work` (default) is a decision about the task only a person can make; `machinery` is
verde's plumbing and goes to whoever maintains verde. The board files a machinery block under
"waiting on someone" with a `machinery` label, the dialog banner says "waiting on verde's
maintainer" beside a MACHINERY pill, and the header badge, the attention rail and the
situation page's "on your desk" no longer count it. The lane's ghost count still does: the
card is blocked either way. The kind rides the `attention.raised` event, so a notifier can
route without reading the card.

## 2026-09-25 — the verde chat says when Jan asked

Jan reopened the thread pinned to LETU-357's card and could not tell whether his question
was from last month or yesterday. The history rows now carry `at` (opencode stamps every
message in `info.time.created`), and the page draws a hairline with the time in the middle
before each of his messages: "today 10:17", "yesterday 14:36", a weekday within the week,
the date beyond it. One stamp per exchange, on his message: verde answers within minutes
and a live turn shows itself as busy, so stamping every reply would only add noise. The
line is a deep-chat html message; the component renders those inside its shadow root, so
the styles ride inline, and the bubble is removed at `messageStyles.html`, which is a
sibling of `default` — under `default` it is ignored without a word, and the stamp came out
as a small grey bubble on the first screenshot. Seen at 1440 px; at 400 px the whole card
dialog is clipped on the left, which predates this and is not the chat's.

## 2026-09-25 — attachments: links and files in one list, and text an agent can read

Jan asked for attachments with a UI, merged with the link attachments cards already carry.
One list, two shapes: a link has no `file`; a stored file has `file: {name, size,
content_type, sha256, text, extractor}` and a `url` pointing at the server's own download
route. That url is the merge: board.html, copy.py, verde's `wake/rules.py` and every other
reader of `attachments[].url` keep working with no special case, and the Jira `/browse/`
link cards are born with stays exactly as it was.

Writes go through `core/attachments.py` only. `update_card` refuses `attachments` in
`core/protected.py`, beside the checks and work-report guards, because the tempting design —
add the field to the patch — lets a client holding a stale card wipe every file added since.
`create_card` refuses a stored-file entry for the same reason in the other direction: the
entry is minted by the upload that stored the bytes, never supplied whole.

Blobs are content-addressed and live beside the db (`kanban.db` → `kanban-attachments/`).
That settles copy and remove together: a copy shares the blob, so removing an entry cannot
delete bytes another card still points at, and nothing reclaims orphaned blobs yet. A write
the scope refuses discards a blob it had just stored, so a read-only key cannot fill the disk.

Text renditions came from a live failure mid-build: a worker handed a PDF could not read it —
no PDF input on its model, a locked shell — and asked Jan to paste the page. PDFs go through
`pdftotext -layout`, then `pypdf`; text and Markdown are their own rendition. A scanned PDF
records `extractor: none` rather than an empty text, so `get_card` says what is readable
before anyone tries. `read_attachment` is on the worker surface for that reason.

`add_attachment(file_path=…)` makes the server read a path, and the server runs as Jan on the
host while some agents run in cages. Unfenced, it would let a caged agent read any host file
onto a card and back out through `read_attachment`. So it is off unless
`$KANBAN_PRO_ATTACHMENT_ROOTS` names the directories it may read, checked after resolving
symlinks. Downloads carry `CSP: sandbox` and serve only PDFs, raster images and plain text
inline, because a stored HTML file would otherwise run in the board's own origin.

## 2026-09-23 — a worklog view: what Jan owes Jira, per ticket

Jan asked for day-by-day "logged vs logged to Jira". It is built per ticket instead, with
the days as a strip on top. His Jira convention logs the agreed estimate on the day the work
landed, so tracked time and logged time differ on almost every day with nothing missing: a
day grid would be red everywhere and name no debt. What is owed is only defined per ticket.
The strip's job is the unassigned time, which is not payable until it has a ticket.

Proposal rule (Jan's): the base is the Jira estimate, else the card's agreed estimate. Spent
at or under the base → log the full base. Spent over it → no default: he picks "estimate" or
"actual" or types a number. Already-logged is the ticket's all-time Jira total, not the
window's, or a ticket logged before the window is proposed twice.

Jira reads go through codehost-pro's new `my-worklogs` CLI (one call per window) plus
`ticket-time` for tracked tickets with no worklog in the window. A cold load takes ~20 s of
live Jira round trips, cached 60 s. Log is `log-work`, which sets a day's value.

## 2026-09-22 — a price table that assumed every model caches alike

Opus 5.5 arrived and this module quietly billed it as Opus 5. Two separate reasons, and
the second is the one worth remembering.

The first is a substring table with first-match-wins ordering: `("opus", 5.0, 25.0)` also
matches `claude-max-opus-5-5`. The file already had the answer to this — `sonnet-5` sits
above `sonnet` for exactly the same reason — so the fix was to hoist a more specific needle
above the general one, and a test now asserts both directions so the ordering cannot drift
back.

The second is the interesting one. Cache rates were derived from the input rate by two
global constants, 10% for a read and 125% for a write. That is not a simplification, it is
a claim about every model, and it was true of the three models in front of whoever wrote
it. It does not hold: Opus 5.5 reads cache at 5% of its input rate and Fable at 2.5%. A
derived number that happens to match its sample reads exactly like a verified one, and
nothing in the table said which it was — so the rates are now four explicit numbers per
model, and the one row whose cache prices are not published carries a comment saying so.

The arithmetic on real traffic: fourteen days of this fleet's cloud roles cost $1,384 at
Opus 5 rates and $844 at Opus 5.5 rates — 39%, almost all of it from cache reads, which
are 95% of the bill. Pricing 5.5 as 5 would have hidden that entire difference behind a
number that looked precise.

## 2026-09-22 — the cache is most of the bill, and nothing was counting it

Jan, mid-session on verde: *"can we additionaly track cache usage per taskr/equest/agent?"*
He had just been shown where his model budget goes — 1.4 billion input tokens over
fourteen days across verde's roles — and the question behind the question is whether that
number is what he is actually paying.

It is not, and the gap is the cache. A check against the proxy's own rows settles the
arithmetic in one look:

    prompt_tokens  cached_tokens  cache_write_tokens  leftover
    157252         154719         2531                2
    154721         133254         21465               2

`prompt_tokens` is the WHOLE prompt. Ninety-five percent of it is a cached read at a tenth
of the input rate, almost all the rest is a cache WRITE at 125% of it, and the genuinely
fresh remainder is two tokens. This module was subtracting only the cached half and pricing
everything left as ordinary input — so every written token was billed at 100% instead of
125%, and the far more useful fact, that a role's prompt is 95% warm, was not recorded
anywhere a person could see it.

`cache_write_tokens` is now its own field on a run, a role and a card, priced at
`CACHE_WRITE_FACTOR`, and the board's spend cell shows the cached share as a percentage.
The percentage is the point: a long agent loop re-reading a warm prefix sits near 90%, and
one that has to re-warm its prompt every few turns does not — same token count, several
times the bill, and until now the two looked identical.

`role_window` and `kanban-pro-spend` answer the question the per-card view cannot. A card's
bill says what that card cost; this says which ROLE is spending, over how many runs, across
how many cards. On the fourteen days that prompted it: reviewer $503 over 79 runs on 15
cards, builder-architect $274, prepare $206 — and builder-coder, the on-box one, $0 over
12.9 hours. Runs and cards are counted apart on purpose: ten runs on one card and one run
on ten cards are different problems, and the first one was what the number turned out to be.

A client id that names no role (`verde/`, the gateway's own turns) now reads as the app
rather than as the empty string. It was the fourth-largest line in the report and it had no
name on it.

## 2026-09-18 — a card names its route; the board declares the routes

Jan wanted his own work — no ticket, no customer, no estimate to agree — to skip the
customer ceremony *visibly*: *"for me it is a black box, i don't know what flow the task
goes."* A boolean on the card (verde's `local_epic` key) hid the path inside the
dispatcher; lanes are the only thing a person can see. His decision: routes are named sets
declared on the board, never stages picked per task.

`Board.routes` sits beside `flow`, each a `BoardFlow` over the same columns, administered by
`set_route`. A card carrying `ext["kanban_pro.route"]` is held to that route's edges instead
of the board flow; `list_transitions` reports the name in `route`. A name the board does not
declare refuses every move — falling back to the default would put the card on exactly the
path its route was meant to skip — and the transitions query returns no options with the
reason in `note`. The column-delete cascade strips route edges as it strips flow edges.

A trap worth writing down: a flow governs only the columns it names, so a route that merely
omits `estimate` leaves that lane FREE to enter. A lane is shut out of a route by listing it
as a dead key — a source with no out-edges, never a target. Whoever materialises a route
from a diff (verde) writes those keys; a person never should.

On the board page: a route chip on the tile (the warning style when the board lacks the
name), a `route` selector in the situation page's facts row while the card rests in a
triage/backlog/unstarted lane, the next-step strip and the journey road computed from the
card's route, and the estimate pay chip skipped for a route with no edge into `estimate`.
`Board` now keeps unknown fields (`extra="allow"`), so a process on an older model that
reads and re-saves a board no longer drops a field it does not know — the MCP service still
runs the previous code until the next gateway recreate, and until then a route declared on a
live board would not survive that process's next board write.

## 2026-09-16 — a name the ticket lacks is looked up among the project's people

Jan: *"⚠️ @Ivo matched nobody on AIR-2957 — the comment is up but notified nobody"*. The
estimate went out through codehost-pro (AIR is not a board here yet), but this adapter's
resolver is the same one and had the same bound: the ticket's reporter, assignee and
commenters, and on a ticket Jan filed and holds himself that is Jan three times over.

`accept_comment` now consults two pools in turn: the ticket's people, then the project's
assignable users (`/user/assignable/search?project=`) for a token none of them carries.
Exactly one match or the token stays literal. The customer's site has two Ivos — `ivo`, an
account with no ticket ever, beside `Ivo Polášek` — so a bare `@Ivo` on a ticket Ivo has not
touched is ambiguous by name; `ext.ambiguous_mentions` names the collision, and the full
name resolves. Same change in codehost-pro (`0299a28`).

## 2026-09-16 — A write returns a receipt, a read takes `fields`, comments take a `limit`

Jan, reading the morning's spend: *"why this big kanban results? kanban allows for selected
fields only to be returned. we need to shrink this significantly."* verde's seven wake
sessions had 3.0MB of tool results across 111 calls, and the shape of it was the server's,
not his: `move_card`, `update_card`, `raise_attention` and `clear_attention` each handed back
the WHOLE card — 72–75KB on a card carrying a day of work reports and evidence — for a call
whose next step reads a placement; `record_work_report` returned the whole report (49KB) for
one section written; `get_card` had no projection at all (15 calls, 866KB, the most-called
tool of the month at 2,487); `list_comments` returned every round's report (64KB). He was
already projecting `list_cards` on all 30 calls — the one tool whose description told him to.

Now every write that returned a `Card` returns a RECEIPT: id, title, placements, assignees,
archived, updated_at, each check's key/status/required, and the small load-bearing ext
(attention, claim, hold, project) — under 2KB, with `_receipt` naming where the rest is. The
work-report writes return the section they wrote plus every section's size. `get_card` takes
`fields`, projected exactly as `list_cards` does, and its description says to pass it.
`list_comments` takes `limit` — the newest N, still oldest first. Nothing changes below the
MCP layer: the core still returns the card, the REST routes and the UI are untouched.

## 2026-09-15 — A card's open questions ride every chat message

Jan answered the DESIGNDEV-40 question in verde's chat three times and the card recorded
none of it. His words reached verde as bare text; verde replied in prose and told him the
build was "waiting on the buttons answer", while the board still showed the question open.
A Slack click has a whole relay behind it — the plugin drops a file, the wake's sweep files
the answer and stamps `answered_by: human:jan` with a `source` — and a typed sentence had
nothing. The rule verde needed was in his prompt the whole time, in 82KB of it.

The question and the reply to it meet in exactly one place, the chat send, so that is where
this now lives: `_open_question_note` prepends the pinned card's open questions, their
options, and the two calls that file one. It rides EVERY message, not just the first — the
pin rides only the first, which is why every message carrying an actual answer arrived
bare — and it is silent when nothing is open.

The `source` is minted here rather than left to the agent, because this is where the human's
words physically arrive. An answer verde files carries `answered_by: agent:verde`; a later
session that finds no message behind it reads a real answer as a fabricated one, which is
how Jan came to withdraw his own answer on AIR-2958. The note hands verde the source object
ready to record, so the card ends up saying a person answered whatever actor filed it —
the same shape the click sweep writes.

## 2026-09-15 — A Jira board creates issues, and the route says what it may write

verde could not file the VLM ticket for the DESIGNDEV-40 defect: the VLM board could
comment on a ticket and nothing else, so `create_card` on it was refused. Jan's line is
that a Jira project is a board like any other, so a `create_card` whose placement names a
Jira board must create the issue. The route's one flag became a list — `writes = ["comments",
"issues"]` in `routes.toml`, empty by default, any other word refused by name, and the old
`comments = "jira"` refused with a message naming `writes` rather than aliased. The adapter
files the issue from the card: title as summary, description as ADF, labels, the issue type
from `ext.jira.issue_type` (Task when absent) and an assignee only by
`ext.jira.assignee_account_id`, since a display name is not resolvable at creation. The card
comes back with its key as the id, in the project's initial status whatever column the
placement asked for; the client's `create_issue` is the second write it has.

The augmenting layer had to change for it: with `ext` polyfilled — every Jira route — it
created the card bare and stored the caller's whole `ext` against the new id, and the overlay
wins per key on every read. `ext.jira.issue_type` would never have reached the adapter, and
the stored `ext.jira` would have shadowed the adapter's own projection (url, reporter,
status) for the card's whole life. The adapter now sees the full card, and the store keeps
only the keys the adapter did not hand back. hermes' create flags in `ext.hermes` reach it by
the same change, where before they were stripped.

## 2026-09-15 — A Jira project's comments are written from its board, with real mentions

Jan's decision: Jira leaves codehost-pro, and a Jira project is a kanban-pro board — so an
agent's comment on a routed card has to be able to reach the ticket from here, where every
other write on the card already lands. The route says whether it may: `comments = "jira"`
in `routes.toml` posts the comment to the ticket, the default `"local"` keeps today's
overlay store, and the customer's tracker stays on the default. The adapter takes the write
through a third optional protocol, `AcceptsComments`, probed by the augmenting layer before
the store and answered per card; `COMMENTS` stays undeclared, since declaring it would make
Jira the record for every route at once.

A comment goes as ADF, one paragraph per line, because Jira Cloud v3 refuses a string body.
`@Name` is resolved against the ticket's own reporter, assignee and commenters — first or
full name, diacritics and case ignored — and becomes a mention node only when exactly one
person matches; a name that matches nobody or two people stays as written, and the returned
comment says so in `ext.mentioned` and `ext.unresolved_mentions`. Jan's reason for the
report: a draft that says "@Ivo" in plain text notifies nobody, and the writer must know
that before assuming the reporter saw it. The card's `ext.jira` now carries the reporter's
and assignee's account ids beside their names.

## 2026-09-14 — The Brief leads with the spec and folds the ticket as filed

Jan asked for nicer briefs: a ticket card showed the Jira text as fetched, a build card showed a
file path, and the lede showed nothing because the report's `about` is a structured object with
no sentence in it. prepare is being taught, on the verde side, to write its clean spec into both
cards' descriptions — the ticket's text kept verbatim under `## Original (Jira)` at the end, the
same shape its `task.md` already has. The Brief block meets it: a description carrying that
heading splits there, the spec first and the original under a closed toggle, forced open in
print; and an `about` without a sentence renders as a facts row — ticket, repos, spec path, the
build card as a link, run, role, model — where an italic lede would have stood.

## 2026-09-14 — A numbered list keeps the number it was written with

A ticket's text fetched from Jira arrives as lines — "1. Dashboard ukazuje nuly", a paragraph or
three, "2. Účet bez oprávnění…" — and the renderer turned every such run into its own list
starting at one, so six numbered bugs read as six "1."s. Jan showed the page and asked for nicer
briefs. The renderer now honours the first number of a run as the list's start, which is what
the writer meant and what every markdown engine does.

## 2026-09-14 — A button on the board is a change-log event; what it means is the consumer's

Jan, on the drafted customer reply sitting in "On your desk" with nothing to press: "the ui has
already somewhere send or approve or edit button to add here, right? … slack does … on your desk
should implement custom action buttons." Slack's Publish, Edit & publish and Don't publish are
handled by a plugin in verde's caged gateway that writes a durable publish order into jay's
queue; a host-side loop carries the order out through codehost-pro, once. The board had no path
to that queue and must not grow one of its own — a second producer of publish orders would be a
second place to keep the rules, and kanban-pro knows nothing about jay.

So the board records the click and nothing else. `POST /api/cards/{id}/actions` takes a `kind`
and a payload and appends one change-log event — entity `action`, op `clicked`, the caller's
actor, the card's board — with the payload in `data`. For `kind: publish` the payload is checked
(the queue request id, the ticket, a source of as-is / edited / drop, the text unless dropped, an
optional thread target); any other kind passes through as an object, because the endpoint is
generic and a consumer decides what a kind means. verde-wake, which already polls the feed,
turns a human's publish click into the same order the Slack plugin writes. The human gate is the
board's own actor: the keyed UI writes as `human:jan`, and the wake ignores a click by anyone
else.

The draft item now renders as markdown and carries the three buttons under the same
consequence sentence its confirm repeats. Edit & publish opens a markdown editor in place —
textarea and rendered preview side by side, stacked in a narrow block — at Jan's word: "no only
text i prefer markdown editor and markdown text where possible." A click that ordered a
publish shows as "publish ordered" from the card's own activity until the wake stamps the
draft posted. A draft stamped without a queue id gets no buttons and says so.

## 2026-09-14 — A page reads both sides of a relation, and the layout is one arrangement

Two of Jan's screenshots, one defect. On the ticket card VLM-121 nothing said anyone was waiting
on him; he had to ask the agent in chat and was told the estimate awaited his approval. On the
build card the Decision block asked "Approve the estimate…?" with three buttons and no figure
anywhere on the first screen. The ask lives on the build card, the estimate on the ticket card,
and each page read only its own record — so the parent was silent and the child asked for a
number it never showed, which is the exact defect the estimate block forbids ("the figure must
be in front of Jan in the ask that approves it").

The Situation Room now fetches a card's subcards and parents with the card. "On your desk" on a
parent lists what each subcard waits on — its open question or flag, and the human gate of the
lane it sits in — leading the page in the same bold as the card's own asks, with a link to the
subcard. The Decision block draws the cost line under any question about an estimate, spend or
cost: total, size, spent, to build and review, held back — from the card's own estimate, else
the parent's, named as such. The Numbers block does the same when the card has no estimate of
its own.

The layout stopped being per situation the moment Jan switched cards and found his positions
gone. Block order and widths are one arrangement now, the same on every card: blocks a card
lacks are skipped, blocks it adds are appended, and an arrangement saved under a situation
earlier today is adopted once. The label reads "layout · all cards"; reset asks once and clears
the one arrangement.

## 2026-09-14 — The Agent clock read "no runs recorded" on a card an agent had worked for six minutes

Jan: "what's very funny, there is zero recorded agent time." The card's own record had it —
`ext["kanban_pro.sessions"].prepare` said 386 seconds, one run, exit 0 — but the sessions
endpoint the UI reads builds its rows from `_session_sources`, which copied role, log, model and
where and never the figures. The Numbers block and the Trail table were reading `seconds_total`
and `runs` off rows that could not carry them, so every card read as unworked. The rows now carry
`seconds_total`, `runs`, `state`, `exit`, `started_at` and `ended_at` when the record has them,
and nothing when it does not.

## 2026-09-14 — The estimate has one spelling on disk, and the writer is told what it is

The reader fix earlier today left the source as it was: every prepare run still spelled the
effort keys as it liked, and every consumer other than the board UI — verde's Slack cost line
first among them — read only the two spellings it happened to know. Jan asked for the writer
side too.

`record_work_report` now stores an `estimate` in one shape: every figure under `effort`, one
key each — `prepare_min`, `chain_min`, `chain_runs`, `attention_min`, `reserve_min`,
`reserve_pct`, `remaining_min`, `total_min` — matched from whatever the writer sent by concept
and unit, the same rule the UI reads by. A key that names no figure, or carries no readable
number, is left exactly where it was: the normaliser moves numbers, it never drops words. The
report's write-path migration does the same to an estimate already stored, so any later write
to any section of a card brings its old estimate into shape without a bulk migration. The
format version is not bumped: a bump would make every not-yet-restarted MCP server refuse to
write to a report the new code had touched, for a change no reader is hurt by.

The schema resource finally lists `estimate` at all — it never had — and verde's prepare block
now shows the section with its keys, where before it described the fields in prose and named
not one of them. That prose is where thirty spellings came from.

## 2026-09-14 — A routed Jira board is a feed, a lane order, a link target, and the documented way in

The first routed board on this box (a customer's DESIGNDEV project) went live and found five
things the routing work had left on paper. `poll_once` existed and nothing called it — the
docs described a change-log feed that never ran; the keyed daemon now runs the poller for the
life of its ASGI lifespan (`RoutePoller`), one process, per-route interval, watermarks in
`poll-<profile>.json`, `card.created` for an issue born since the last pass and `card.updated`
otherwise, a quiet first pass still leaving a watermark so a five-minute interval never watches
one minute in five (b9d24dc, dd8667e). A listing is served from cache for the poll interval and
dropped when a poll sees a change — every consumer that lists boards was running one Jira search
per pass (c1881ea). `copy_card` from a routed board created the copy and then had its
`duplicates` link refused as cross-backend; a Jira route keeps its relations in the default
store as its overlay, so routing allows a relation across backends that share one relation
store, and a copy whose link fails is deleted rather than left as a stray (97855d2). With
routes armed the recording layer refused every `transitions` query ("needs the augmenting
layer"), so the UI showed no legal move on any board (9b9410d). Jira returns statuses with Done
first; a board's lanes now run unstarted → started → done (20916be).

And the way in: README and configuration §8 taught the stdio spawn as the only install, long
after one keyed daemon served every agent — so Claude Code itself was never repointed. Both lead
with the HTTP registration now, `--print-config <harness> --url <daemon> --key-env <VAR>` prints
it, and the server's own connect-time instructions no longer deny the copy tool they list
(9f6ea77, 7a3ab7e). The card outline gained a `tickets` section from the `jira_ticket` /
`jira_origin` stamps a mirroring caller writes, saying in one sentence which ticket is ours and
written to and which is the customer's and read-only (528519a).

## 2026-09-14 — An estimate is read by what it means, not by how it is spelled

The Numbers block on VLM-119 showed "S" over a sub-line of raw words — "prepare minutes spent
15 · chain minutes 40 · reserve percent 35 …" — and no total; Jan said the estimate showed wrong.
The readers knew two spellings of the effort keys, `effort.{prepare_min, chain_min, reserve_min,
reserve_pct, total_min}` and the flat `effort_chain_min` / `effort_total_min`, and a comment
called those the documented keys. Nothing documents them: no schema in kanban-pro and no prompt
in verde names them, so every prepare run spells them as it likes. A survey of the boards found
some thirty spellings on about sixty cards — `chain_minutes`, `prepare_minutes_spent`,
`reserve_percent`, `spent_so_far_min`, `still_ahead_min`, `chain_worker_runs`, an
`effort_minutes: {prepare, chain, reserve, total}` object — and each fell into the "unknown
keys" tail the readers print verbatim, which is what Jan was looking at.

One reader now, `estimateEffort`, matches a key by concept and unit: `chain_min`,
`effort_chain_min` and `chain_minutes` are one number, a container named for the unit lends it
to bare keys, a nested value wins over a flat one. The Numbers block, the card dialog's strip,
the header's facts chip, the story's "against an estimate of" line, the ask's cost line and the
disposition and outcome leads all read from it, where each used to pick keys by hand. Checked on
six cards covering every family found: each shows its size, its total and a prepare / chain /
reserve / remaining breakdown.

The writer side is untouched. verde's own Slack cost line still reads only the two older
spellings, and until the shape is fixed where it is written — a documented block in the prepare
persona, or normalisation in `record_work_report` — this reader is a net under a source that
keeps inventing.

## 2026-09-14 — A Situation Room block is as wide as you drag it

The page stacked every block full-width, one per row, and the only layout control was the
order. Jan asked for the blocks to be sized by mouse: four units to a row, a block one to four
units wide. The blocks now sit in a four-column grid; the handle on a block's right edge is
dragged to set its span, snapping to whole columns, and ← → do the same from the keyboard. A
block spanning four columns is exactly the old one-per-row layout, and that is where every
block starts — nothing moves until it is dragged. The span follows how far the pointer has
travelled rather than where it is, because a block that outgrows its row reflows to the next one
and its left edge jumps under the cursor.

Widths are kept the way the order already was: per SITUATION, in the browser, shared by every
card in that situation. That made Jan's second ask fall out of the first: a layout adjusted on a
running card shows on every running card, so the page now says so — "layout for running cards"
sits in the top bar, and the name lights up while a block is being moved or resized. The reset
control used to be a button beside "← board"; Jan wanted it hard to hit by accident, since a
reset throws away the arrangement of a whole situation, not one card, so it is now quiet at the
far right and asks before it acts. Drag-to-reorder had to learn the grid too: the drop target was
found by height alone, which means nothing once two blocks share a row, so it is now the block
nearest the pointer, and the pointer's half of it decides before or after. The masthead also
carries a copy-the-card-id glyph next to the ticket key, Jan's third ask: the id an MCP call
needs is one click from the page.

A block's content answers to its width too: in a block narrower than about 620px the estimate's
sub-line — prepare, chain, reserve, remaining, and the confidence sentence — moves under the
breakdown toggle, so a one-column Numbers block reads "S · ~1h14m" and nothing else until it is
opened. Jan asked for that after sizing it to one column and getting a paragraph. The same
rule now folds the drafted reply in "On your desk" under a "read the drafted reply" toggle in a
narrow block. And that block leads with what is asked of a person: Jan pointed at "n1 needs jan
— Jan's estimate approval…" sitting last, under a paragraph of drafted Czech, and called it the
most important line on the page. Needs and questions come first, in the block's own bold, the
flag second, the draft last — it is reading for later, not the ask. The Family block's relations
are two rows each — label, title and the open button, then the check pills under the title — after
Jan found the one-row version unreadable in a narrower block, the title squeezed into a sliver
beside the pills.

Checked in headless Chromium and Firefox at 1440 and 400: drag and keyboard resizing, the
stored widths, reorder, reset, and a single column with no handles at phone width.

## 2026-09-14 — A human gate is closed by the human it names

A build card sat in `estimate` with `estimate-approved` and `estimate-agreed` pending and no
ask standing anywhere. The worker that had raised the estimate question read the human's
comment on the parent card ("ivo approved 3.5hrs, we respect this"), filed it as the answer,
cleared the flag, and left both checks untouched — the checks it was not allowed to record.
The Slack ask retracted on the answer, the orchestrator's re-offer only looks at cards that
still carry a flag, and the gate was shut with nobody asked. `human_gates` existed on the
board only as a label for the UI; nothing read it on a write.

Now it is read. `core/human_gates.py`: on a card resting in a gate column, `clear_attention`
and `answer_work_report_question` are refused for any actor that is not `human:*`, and a
gate-named check is recorded by nobody else. `human_gates_relay` lists the actors that may
close a gate on the person's behalf — the orchestrator filing a click from Slack — because
the same rule without it would refuse the main path. A worker is never in that list: the
party being gated does not decide what it is gated on, and that sentence had been in the
checks contract since July without a guard behind it.

## 2026-09-10 — A link an agent has never seen is a link it invents

Jan was handed `http://<host>:8747/boards/letuska-crew?card=fw1fp69q` and got a 404. The path is a
guess: the board UI keeps its whole state in the hash (`#board=…&card=…`), and it answers over
HTTPS on the tailnet, so the pasted link was wrong twice. Nothing had produced it — `verde-wake`
builds its Slack links from `VERDE_CARD_URL` and gets them right, and no card comment in the store
has ever carried a board link. It was composed on the spot by an agent that had never been shown
one, because nothing anywhere states the shape.

Stating it in prose was the obvious fix and the wrong one. verde's blocks deliberately hold no
hosts or paths; a prompt naming this box goes stale the day the host moves, and a model misremembers
a string it was merely told. So the server hands the answer over instead. `KANBAN_PRO_UI_URL` names
the origin the UI answers on, and `core/card_links.py` stamps every card leaving the stack with
`ext["kanban_pro.url"]` — the card's own route, on the board it was read from. `list_work` uses the
board the item was offered from rather than `placements[0]`, so a card on two boards links to the
one the work is on. Unset, the layer is a pass-through and every response is byte-for-byte what it
was.

The value is derived on the way out and stripped on the way in. `copy_card` reads a card and creates
another from it, which is the path that would otherwise persist one server's hostname into the store
and outlive the server.

The layer sits directly under `BoardScopeBackend`: below every interface, so no consumer can forget
it, and above nothing that writes. verde's `rules/boards` block gained the matching rule, host-free —
copy the key, never assemble a link, and if the key is absent say the card id instead, because an
invented link is worse than none.

## 2026-09-09 — A capped line inside a full-width block leaves a hole, and a silent cut hides the rest

Every prose block on the card page ended at 92 characters inside a box spanning 1450px, so half of
each row was empty; the dashboard's story rows and attention cards did the same at 644 of 1634.
The measure is right for a column of prose and wrong for a block that owns the row — the leftover
reads as a hole, not as whitespace. All of those caps are gone, along with the spec pane's 860px.
Prose now fills the block it sits in.

Two neighbours of the same wrong assumption about width went with it. The numbers row gave the
estimate a third of the block, which wrapped a size written as a sentence mid-phrase while two
cells held a dash: the estimate cell now takes three shares, and a value longer than 26 characters
drops out of 19px mono into normal text. And every silent truncation now runs through one `clip`
helper that ends in an ellipsis — the findings rows were the worst of them, cutting a 405-character
finding at 200 with no marker because the row rendered `f.detail` under an empty head when the
finding only carried `text`.

The Links block was one row on cards that have no stamped ticket, which reads as "no links exist".
It now names what it cannot resolve: the ticket (from the card's stamp, or a key in the title
resolved against the board's own `kanban_pro.ticket_base` or a sibling card's stamped url), the
address of the message we actually sent, the MR or the branch waiting for one, and the card. A
comment recorded as posted with no address says exactly that.

Blocks fold on their header, remembered per block id — the grip stays the only drag handle, and a
click that ends a text selection does not fold.

## 2026-09-07 — A waiting lane needs the message the person was sent, not just their name

Eight AIR-3102 cards sat in `waiting` "on Ivo" behind a Jira comment that named him and Michal
and @mentioned nobody. Jira notifies only on a mention, so nobody was asked; the board had
recorded a dead comment as an ask. The gap was structural: entry to a waiting lane required a
named person (`for_actor` / `needed_from`) and accepted the name as proof.

Entry now also requires `url` on the open question or need — the address of the comment or
message that person was actually notified in — and `_stamp_waiting` copies it into
`kanban_pro.waiting.url`. The refusal text tells the agent to post a mentioning comment and
record its address. verde's escalation rule says the same. The tasks view links every waiting
ask to where it was made: the stamp url, a `comment_id` joined to the ticket, an "MR !n note m"
or ticket key in the ask's text resolved against the board's own addresses, or another card.

Same batch, UI: the tasks view is six foldable sections in Jan's order (needs you / working /
stuck / waiting on someone / triage / done, fold state remembered per section, triage no longer
"on you"); an unpaid-work alarm marks any card worked, queued or claimed without a passed
`estimate-approved` in its family (red) or without `estimate-agreed` (amber), the estimate lane
being the only exemption — Jan is paid per approved estimate, so this outranks every verdict.

## 2026-09-03 — A card planned as several runs of one role could not end a run

`finish_card` refused `handoff` to the current assignee by design: the self-loop cost card
bcf69f40 three dispatches, so it was made unrepresentable. Card r96bwbbp (AIR-3102, a migration
rehearsal planned as ~8 sequential builder-architect runs) then had no outcome that was true at
the end of run 1 — `done` false, `blocked` false, `question` false — and the worker moved the
card `running → ready` by hand along a transition the flow happened to allow.

Added outcome `continue`: assignee unchanged, lane `ready`, `next_role` refused. It demands a
`reason` (posted as a comment from the finishing actor, so the next run and anyone watching a
card re-run one role can read why) and a non-empty `report` from this run, and it honours the
report contract like `handoff`. The report requirement is the loop guard: a run that comes back
with nothing on the card is the silent self-loop under a new name. The self-handoff refusal now
names `continue`.

## 2026-09-02 — An error that names the right answer and still cannot be acted on

`unknown work_report section '"findings"'; expected one of ['about', …, 'findings', …]`.

The correct value is printed in the refusal, four words from the wrong one, and a signals run
read that sentence 189 times over 53m44s and re-sent the identical key every time. The model
had put the quotes INSIDE the key — `'"findings"'`, not `findings` — and nothing in the message
distinguishes the two, because both render inside quotes when the error is formatted.

Section names are stripped of their own quoting now, in `normalise_section`, applied at
`finish_card`'s entry (before `_validate_report`, which would otherwise refuse the report a few
lines before the merge could clean it) and in `_merge_section` for the direct
`record_work_report` path. No real section name contains a quote, so it costs nothing. What it
does not do is loosen the vocabulary: an unknown section is still refused, and `'"_v"'` is
still caught as reserved, because the underscore rule runs after the strip rather than before.

Third of the day in one family — a caller that cannot produce the shape a schema demands, and
a refusal that cannot teach it. The other two were `add_comment`'s wrapped object and the
report item's required id.

## 2026-09-02 — The second shape nobody could emit: report items, 210 identical retries

Found while fixing `add_comment` below, in a run that was live at the time: a signals worker
had made **210 `finish_card` calls in twelve minutes**, every one refused with *"work_report
list items require a non-empty string id"*, every one byte-identical. It was emitting

    "report": {"findings": [{"\"id\"": "f1\",\"text\":\"Signal is an update to…"}]}

— keys re-quoted inside their own values. Not a missing id: a serializer coming apart under
nesting depth. Same family as `add_comment`, different tool, and the reason it loops is that
from inside the model there is no difference between *my argument was malformed* and *the
server rejected my argument*; both are one error string, so retrying looks rational forever.

**You cannot validate your way out of this, so the shallow shape has to be legal.** A list
item may now be a bare string, stored as `{"text": …}`, and an item with no `id` gets one
derived from its content. Derived rather than random so the write stays idempotent: the same
finding sent twice updates one row instead of appending a second. The cost is real and
documented — an item whose text later changes lands as a new row, so an author who intends to
revise one must still supply its id. Refusing was the more principled option and it cost the
analysis the worker was carrying.

**The id is now stamped onto the stored row, which is a bug the tests caught immediately.**
`_merge_section` computed an item id and then appended the caller's dict unchanged — fine
while every id was explicit and inside the item already, silently wrong the moment one was
derived: the next lookup had nothing to match on and appended a duplicate.

**And a third instance of the same disease, found on the way past.** `WORK_REPORT_SCHEMA` has
always advertised the singleton sections as `object|string`, and the dashboard renders both —
`finish_card`'s validator alone refused a string with "pass an object". Published shape versus
enforced shape, disagreeing, exactly like the `add_comment` docstring. It now accepts what the
schema promises. That is three in one morning; the tell is always a validator that nobody
checked against the prose the agent is reading.

## 2026-09-02 — A tool whose description contradicted its own schema, for 123 calls

Verde flagged a signals worker that ran 15 minutes on LETU-345, formed a real bug write-up,
and recorded nothing: every `add_comment` was refused with a Pydantic validation error.

**The tool took one wrapped object; its description named three flat fields.** The signature
was `add_comment(comment: Comment, idempotency_key)`, and the docstring above it read *"Add a
comment to a card (`card_id`, `author` = User id, `body`)"* — which is what an agent reads
first and what every one of verde's role prompts had copied (`add_comment(card_id=card_id,
author="verde:reviewer", body="…")`). So the two things describing this tool disagreed, and the
one that was wrong is the one a model believes.

**The count nobody had, because a refusal only ever reached a run log:** 123 refused calls
across every verde session ever recorded — 100 sent `comment=<a bare string>`, 9 sent the flat
fields the docstring promised. By role, signals **95 refused / 147 accepted, 39%**; reviewer,
prepare, scribe, builder-architect and rebaser all sit at 10–15%. Signals is worst because it
runs on `model-pro/estes`, an on-box model that never recovers from a `$ref`-nested argument:
its 13 retries varied the *text* and the idempotency key, never the shape. No dashboard counted
any of this. The failure was visible only to whoever opened the right `.log.events` file.

**Flat fields added, wrapped form kept.** `card_id`/`body`/`author` are now first-class, with
`author` defaulting to the connection's actor — the docstring became true rather than the
prompts becoming wrong. The wrapped form still works and had to: verde's watchers send it from
ten call sites in `verde-mr-watch`, `verde-wake` and `board-trace`, and breaking those to tidy
a signature would have traded one silent failure for another.

**A bare string in `comment` is read as the body, which is not blessing the shape but disarming
it.** While `comment` was Comment-only, a string was rejected by FastMCP's argument validator
*before* the function ran — so no error message written inside the tool could ever have reached
the caller who needed it. The union is what makes the helpful refusal reachable at all. Sending
two shapes at once is refused rather than silently resolved.

The other half of verde's report — `finish_card(outcome="question")` refused with "no column
named 'blocked'" — was already fixed 24 minutes after that run died, by setting the signals
board's `ext["kanban_pro.outcome_lanes"]`. Worth noting only because both defects landed in one
heads-up and only one was still real.


## 2026-08-25 — One field over every board, because nine boards is past what you can read

Jan: "i need a search field accross boards, it is difficult to find a atask". The board view
only ever answered *what is in this lane*; with nine boards and 449 cards the honest way to find
a card was to open each board and read it.

**`GET /api/search?q=…` walks `list_boards`/`list_cards` on the CALLER's backend.** The obvious
implementation — a `LIKE` over `cards.doc` in the native adapter — was rejected for two reasons,
and the first is the one that matters: it would sit *below* `BoardScopeBackend`, so a confined
connection could have searched its way straight out of its own boards. Going through the port
means the scope holds without search knowing scopes exist (`test_scope_confines_the_search` pins
it, including the case of a card addressed by its exact id). The second reason is cheaper: the
port version works on every adapter, not just native. Cost of doing it the slow way: **30 ms**
for a full 158-card scan, ~100 ms including archived — a keystroke-driven search does not need
SQL here, and a debounce covers the network.

**It RANKS rather than filters, so Enter opens the top row.** id/key exact (1000) > title-head
(340) > title word-start (300) > title anywhere (160) > label or assignee (90) > board/lane (50)
> spec (25), summed across terms, ties broken by `updated_at`. Terms are ANDed: "hydration guard"
must narrow, and OR-ing would have ranked a one-word match above the two-word one — which is the
pile you are already failing to search by eye. A spec-only hit carries a snippet, because a row
that matched on text you cannot see reads as a bug.

**Archive is this system's delete, so archived cards stay out — until the query finds nothing.**
Then the scan is retried over them and the reply says `archived_only`, because "I archived it" is
a common reason a card is hard to find. A miss reports what it actually looked at ("searched 418
cards on 9 boards") — over a scoped connection, a bare "no results" cannot distinguish *not there*
from *not yours*.

**Opening a hit switches boards first.** The detail panel's legal moves come from
`/transitions?board_id=`, so opening a foreign card over the current board would offer the wrong
flow or none. One `refresh()`, and closing the panel leaves you somewhere coherent.

Keys: `/` focuses (the reflex on anything list-shaped), Ctrl/⌘-K focuses from anywhere and closes
an open card on the way — "find me another card" is exactly what you mean pressing it while
reading one. Arrows move, Enter opens, Esc backs out one step at a time. The results hang off the
header rather than living in a modal: a modal has to be dismissed before you can act on what it
found.

**The lane label needed the UI's own fallback.** Cards still sit in `default:backlog`, a column
the board no longer declares, and `lanes.get(col)` returned blank for them — which reads as
missing data rather than as a retired lane. The server now does what `laneLabel` does and says
"backlog".

## 2026-08-24 — A parent and its subcard are not two pieces of work, and the board said they were

Jan: "i need visually distinguis cards with parents, and parents, i have many diplicates in the
view and i feel like there is double so much work to be done." The duplicates are real, and they
are not a data problem — on `letuska-crew`, **14 of 19 cards** are parent/child pairs, and the
child's title is routinely the parent's own title behind a `[BUILD]`/`[FIX]` prefix. Two tiles,
one job, no way to tell from the board face.

**Parent tiles get `⑂ N subcards`; subcards get `↳ subcard`, an indent and a dashed left edge.**
The chip answers it once you read; the indent answers it before you read, which is the half that
actually fixes "feels like double the work" — a lane of solid-edged tiles with two indented dashed
ones reads as six jobs and two breakdowns rather than eight jobs. The count says what is on THIS
board, with a `+N` only when part of the family lives elsewhere: a tile promising four subcards on
a board that can show one is a worse lie than the one it replaced.

**`ext.parent_card` looked like a shortcut and is a trap.** It exists on 2 of 449 cards and agrees
with the relations table on *zero* of the 95 parent edges — vestigial, from some other producer.
The relations table is the only source of truth for kinship. Anyone reaching for that ext key again
should stop.

**"1 subcard" and "subcard" were the same word twice.** The first wording put the count on the
parent and the bare noun on the child, so both chips led with `subcard` and you had to read the
digits to tell which end of a pair you were holding. They now use different nouns and point at
each other: `⑂ parent of 3` against `↳ part of LETU-340`, the reference lifted from the parent's
own title (its ticket key when it has one, the head of the title when it does not). And hovering
either half lights up the other, wherever it sits — the pair is usually a lane or two apart, so
naming the parent still left you scanning for it.

**The snapshot needed a bulk relation read, and that was worth eight files.** `list_relations` is
addressed by card, so kinship for a whole board meant one call per card. Measured on the real
449-card board: 115 ms and 449 connections, against 0.3 ms for a single statement — 385x, and
concurrency does not close it (~100 ms at any semaphore width, because the cost is connection
setup). So `list_relations_for_board` now exists on the port, native does it in one statement,
memory filters in memory, and `_base` refuses rather than pretending. Because it is addressed by
`board_id` its board-scope rule is exact — one line in `_BOARD_PARAM` — which is why it is a
board-level method and not a `list_relations_bulk(card_ids)` taking a list the scoper would have
had to unpick. A backend that refuses simply gets no kinship: the marks are decoration, and the
one thing worse than an unmarked board is no board.

## 2026-08-24 — Agent icons became a theme, because a raster set cannot be an SVG set

Jan brought a new icon set: nine animated animals, one per agent role (128px WebP, 23 frames, 5s,
last frame identical to the first so the loop does not jump), and asked to pick between them and
the old art in a setting. Both halves of that changed the shape of the code.

**Two hops from actor to file, not one.** `AGENT_ANIM` used to map an actor name straight onto a
filename, and `AGENT_VERBS` was keyed on the result — so the words beside the icon were keyed on
the FILENAME. The moment there are two sets that is a bug waiting: the line set calls a job
`deployer`, the animal set calls the same job `rebaser`, so switching theme would have quietly
changed "deploying…" into something else. Resolution now goes actor -> canonical role
(`AGENT_ROLE`) -> the slug a theme ships for that role (`ICON_THEMES[…].slugs`), with the verbs
keyed on the role in the middle, above the theme. Each theme's `slugs` is total over the roles, so
no role can fall through to a missing file — a test walks every theme directory and asserts it.

**The new set earned finer roles.** With per-role art actually available, three actors that were
being flattened got their own: the frontier builders split from the local one (`coder-large`),
`scribe` stopped borrowing the planner's icon, and `discovery` became `classifier`. That is the
whole point of an icon — if two roles paint the same, it is decoration.

**Raster cannot honour prefers-reduced-motion, so it has to be pointed elsewhere.** The line SVGs
carry their own reduced-motion rule inside the file. Nothing can pause an animated WebP once it is
decoding in an `<img>` — no CSS, no JS — so the page instead requests a different file, a `-still`
sibling holding frame 0 (~2.5 KB each). A missing sibling would 404 and the icon would vanish
entirely, which is worse than motion, so the theme declares `stills: true` and a test asserts every
animated file has one.

**The art keeps its own near-black ground.** There is no alpha to key out and the soft glows would
tear if we tried, so the tile is rounded and given the agent's hue as a hairline: it reads as a
deliberate avatar rather than a dark square dropped on the panel. Rendered at 44px from 128, so it
stays sharp on a HiDPI screen.

**A theme switch repaints in place rather than refreshing the board.** The icon also sits in the
open card dialog, which a board refresh does not rebuild — switching theme with a card open would
have left the old art on screen until it was closed and reopened. Every host now stamps its own
`data-actor`, and the switch repaints anything carrying one. The hide paths clear that stamp, or a
hidden host would come back from the dead on the next switch.

Icons moved from `agents/<name>.svg` to `agents/<theme>/<name>.<ext>`. Both path segments are
untrusted, so the route checks both parents: validating only the file's own parent would have left
`theme` free to climb out of the icon directory.

## 2026-08-24 — You cannot watch a session the card keeps navigating you away from

Jan: "it keeps switching to work report, i cannot watch live session, and the session indicator at
tab label does not work." Three symptoms, one failure and two accessories.

**The tab strip re-decided your landing tab on every render.** `renderTabs` ran
`if (!has[activeTab]) activeTab = "report"` — a rule that is right exactly once, when a card opens
and the tab carried over from the last card is empty here. But it ran on every render, and an open
card re-renders on every change-feed event the agent working it emits (`scheduleOpenCardRefresh`).
So clicking a dim tab bounced you back to the work report a second or two later, and again, and
again, for precisely as long as an agent was working — which is the only time you wanted to be on
the Session tab at all. A choice is now remembered against the card it was made for (`tabFor`), by
a click or by a `tab=` in the route, and a re-render cannot take it back.

**The Session tab asked the wrong source whether a session existed.** It read
`ext.session.log || ext.work.log` directly, while the server resolves a card's sessions from *two*
places — that, and the role-bound `ext["kanban_pro.sessions"]` an engineer called in on an
attention flag is registered under (`_session_sources`). A card whose only session was the
engineer's therefore showed a dimmed Session tab, and a dim tab was the one thing the rule above
flipped away from: the log you most needed to watch was the one log you could not stay on. It now
reads the resolved `/sessions` list `openCard` already fetches, keeping the `ext` arm as the
degrade for a server too old to serve that route.

**The liveness dot was the lease, and had no animation behind it.** `has.live` was `!!d.claim` — but
a claim held through a long tool call is not "streaming", and an engineer session usually holds no
claim at all, so the dot was wrong in both directions. It is now each log's own mtime, per session,
which is what the server already stamps. Two smaller things fell out of looking at it: `.cdot.pulse`
was applied by four surfaces (the tab strip, the picker chips, the dashboard's live tag, the running
counter) and styled by one, so three of them carried a class with no rule behind it and sat
perfectly still; and the picker's re-stat poll was gated on `activeTab === "session"`, so the dot
froze the moment you looked at anything else — and died outright once the flip-to-report bug fired.
The poll is now armed for as long as the *card* is open, one `/sessions` stat every ten seconds, and
a live session's dot is green and ringed so it cannot be mistaken for `.unseen`'s "this tab gained a
comment".

## 2026-08-24 — A card comment is a conversation; markdown reflows; the dashboard stacks

Three follow-ups from Jan looking at the previous entry's work.

**The comment composer.** "i need it sticky at bottom so i can write to the card and scrolled to
bottom on load so i see last message." The composer already carried `position: sticky; bottom: 0`,
which was a near-miss at the same goal: sticky pins to a SCROLLPORT, so the form rode the pane's
own scroll and the pane's bottom padding could park it below the fold — and a sticky footer still
leaves the thread free to open at the TOP, showing the oldest of 47 comments. Rebuilt as what a
conversation actually is: the pane does not scroll, the thread inside it does, and the composer is
a plain fixed footer beneath it (the Session pane has been built this way all along). The thread
is sorted by `created_at` — `native.list_comments` has no ORDER BY — and jumps to the end on open
and on every switch back to the tab; a LIVE update only follows if you were already at the bottom,
so an arriving comment cannot yank the message you are reading off-screen. The single-line
`<input>` became an auto-growing textarea with ⌘/Ctrl+Enter to send, the same contract as the
dashboard's reply boxes: a card comment is regularly a paragraph and a bare-Enter send makes that
impossible to write.

**Markdown had its own line endings.** `md()` emitted a `<br>` for every newline, so prose an agent
had hard-wrapped at 80 columns kept those breaks at any container width. In a 400px rail that
merely looked tight; given a full-width box it read as a ragged column ignoring the space it was in
("the markdown has own line endings, with the width to that"). Card specs, work-report bodies and
attention reasons are all authored wrapped, so this was every long text on the page — one renderer,
one fix: a lone newline inside a paragraph is a soft wrap (CommonMark's rule), and a deliberate
break still comes from two trailing spaces or a trailing backslash. The dashboard's attention
reason also stopped being escaped into a bare `<div>` and now goes through `md()` like every other
authored text, so a checks table arrives as a table instead of a wall of pipes.

**The dashboard stacks.** "make all 3 boxes full width, needs you is visible only when there is
something, story full width bellow and than updates." Three side-by-side columns meant a 400–500px
rail had to hold an 1800-character block reason, a markdown table and a reply box, and none of the
three was wide enough at any window width Jan actually uses. Now: full-width sections stacked
NEEDS YOU → STORY → UPDATES, one page scroll, sticky section headers. NEEDS YOU is `hidden`
outright when nothing is flagged — a permanent panel whose steady state is "Nothing needs you" is
one you learn to scroll past, which is the single habit an alarm rail must never teach; its absence
is the all-clear and the header button's red count still says so from the board. A two-up card grid
was tried inside the sections and rejected ("needs you is not full width"): every card spans the
section, and the PROSE inside it is capped at a readable measure instead, which is a different
thing. STORY uses the width for a real changelog shape — when | which card | what happened — and
folds back to the stacked form below 900px.

## 2026-08-24 — The dashboard, re-ordered by what a human has to do about it

Jan: "the activity is not that important, questions and updates are much more, activity
does not need to show everything, just a story, like the card bbb aaa has been finished
at, took xxx minutes against estimate of yyy."

The old middle column was the raw append-only change-feed: one row per WRITE. A single
worker filing a plan produced fourteen `report filed plan · pN` rows, and the two lines
that mattered — a question, a block — scrolled off the top under them. The rails are now
ordered by how much a human has to do about each:

**NEEDS YOU** (was NEEDS YOUR ATTENTION). An open work-report question now outranks every
severity in the sort: a block without a question still has an owner who can keep digging,
a question is an agent parked until Jan types a sentence only he can type. The rail is
grouped ("Waiting on your answer" / "Flagged for you") and the head breaks the count down,
because "2" never said which kind. A flag raised *with* a question restates it in the
reason at three times the length, so on those cards the reason is clamped to four lines
and expands on click — it is context, the question below is the ask.

**UPDATES** (new, the main column). One tile per CARD touched, not one row per write:
who worked it, what that produced (the same summary pills the card's Activity tab uses),
the newest comment, and the one-sentence `statusLine` the card dialog itself opens with —
so the dashboard and the card cannot disagree about what a card wants. Cards already in
NEEDS YOU are excluded rather than printed twice.

**STORY** (replaces the feed). Milestones only — created, moved, blocked, unblocked, a
check going red, finished, a run ending — as sentences, card title first and the sentence
under it. `card.claimed` is deliberately not a beat: a held lease is already live in
ACTIVE RUNS, and it comes back here as the run that ended, with its duration. Two folds do
most of the reduction: adjacent `created` by one actor become "N new cards" with every card
still named, and consecutive beats about the same card become one paragraph under one title.
On the live board that turned 220 change rows into 14 story groups.

A card reaching a `done` lane gets the line Jan asked for: **"took 33m of agent time against
an estimate of 3h12m · 83% under"**. Spent is derived from claim→release pairs on the card's
OWN `/api/cards/<id>/activity` (not the dashboard's change slice, which almost never reaches
back far enough), the estimate from `estimateEffortMinutes`, and the delta pill is over /
under / on estimate. Absence is reported rather than filled in: a card nobody ever claimed
says how long it *sat on the board* and says that is what the number is — board time and
worked time are different numbers, and quietly swapping one for the other is how an estimate
stops meaning anything.

Two supporting fixes fell out of building it. `laneIndex` now holds every lane in the
PROFILE, built from `/api/boards` (which already ships every board's columns): the change-log
is profile-wide, so a `moved` row routinely names a lane the current board does not hold, and
without a category a card finishing on another board could only read "moved to done". And the
feed's `titleCache` — which kept a title and threw the rest of the fetched card away — became
`offCards`, holding the whole card from the same request, so an update about a card on another
board gets the same tile as any other instead of being dropped.

RUNNING SESSION is gone. It listed `dashCards.filter(_claim)` — exactly the set ACTIVE RUNS
already shows, one rail wider — and the one fact it added that ACTIVE RUNS did not, how much
lease is left, moved onto the run tile. Nothing about the change-log is lost: every write is
still recorded and still readable in full on the card's own Activity tab, where an audit trail
belongs.

## 2026-08-24 — A facts strip under the title, so the card answers before you open a tab

Jan: "there are things i might want to see all times, like we have card title, and one
row under it could contain useful information in nice card, like the estimate, or mr
link, and stuff, not removed from card detail just duplicate." A new row sits in
`.dlgHead`, between the title and the NOW box, so — unlike the Report tab's Overview —
it stays visible on the Session/Comments/Spec tabs too. It duplicates, never replaces:
the ticket link, estimate, MR, branch and "really spent" all still render exactly where
they did, in Overview and the rail. Chips appear only when their data exists; the row is
`:empty` when none do, so a card with nothing to show costs no header space (same idiom
as `.card .badges` on the tile).

Two small extractions came out of building it, because the strip needed the same
derivations the Report tab already has, in the same repo's single-source spirit: the
MR-fields read (`ho.mr_iid`/`mr_state`/`mr_link` plus the `cardMrLink` fallback) moved out
of `pushedLine` into `deriveMrInfo`, and `kanban_pro.origin`'s link-or-plain render moved
out of a function nested inside `openCard` into a top-level `originHtml` (now taking an
optional class so the strip gets a whole clickable pill, not a bare link floating inside
one). Both call sites were updated, not just the new one. The estimate read needed a real
fix, not just an extraction: `numbersStrip`'s total was reading only the nested
`estimate.effort.total_min` shape kanban-pro itself writes; verde's writer instead stamps
flat `estimate.effort_chain_min`/`effort_total_min` (confirmed against verde's own test,
`test_the_ask_carries_the_tickets_words_and_the_parents_estimate`) — a card estimated by
verde was rendering no total at all. `estimateEffortMinutes` now reads either shape, and
`numbersStrip` was switched onto it too, so the existing Numbers block gets the fix along
with the new chip.

The MR chip reuses `isCreateForm`/`mrLabel` exactly as `pushedLine` does — a pre-filled
`.../merge_requests/new` URL never wears an "open" label, even when an `mr_iid` is
already known (the same guard `pushedLine` applies, now shared). Verified with the same
node `vm` technique as the journey strip: the pure render functions extracted from
`board.html` (not the whole page script, which wires live DOM listeners) run against
seven representative cards — nested estimate, flat estimate, a real open MR, an MR whose
`iid` is known but whose stored link is still a create form, an origin with no url, a
still-open claim with no closed run, and a fully empty card — confirming each chip
appears, is absent, or is labeled exactly as intended, including the empty card
producing the empty string that collapses the row.

## 2026-08-23 — Options carry consequences, and the card shows the road ahead

Jan called the system "very untransparent": a question's options were bare labels with
no word on what picking one actually sets in motion, and a card never showed the road
ahead or which of its remaining gates were his to open. Two changes, both data-only —
no new gate, nothing enforced, just what was already true made visible.

`work_report.questions[].options` (schema in `kanban_pro/core/work_report.py`) may now
be a plain str label (unchanged) OR an object `{label, then?}` — `then` is one
plain-words line of consequence ("prepare re-runs and creates the build card; the
estimate approval is your next ask"). Nothing server-side normalises one shape into the
other: `record_work_report`'s merge is a dict upsert by item id, so both shapes travel
through byte-for-byte (confirmed with a full HTTP round trip test, not just the core
merge). The board UI renders both wherever a question's options appear — the attention
banner, the dashboard rail, and the Report tab's questions list, which previously had no
renderer for `options` at all and would have JSON-dumped an object into the generic
extras grid.

The card dialog's `dlgBar` already drew `laneFlow` — where a card has been and its legal
next moves. It answers "what can I do now"; it never answered "how much is left, and
which parts are mine". A new `journey` strip walks `board.flow.transitions` (already
sent whole on `/api/boards/{id}` — no new route) with a plain BFS from the card's current
lane to the nearest done/canceled column, and marks any lane a new board-level
`ext.human_gates` map names as needing a person ("YOU"). `human_gates` is external data
verde will stamp; the renderer tolerates it absent, partial, or keyed by column id or
name, and — the case worth naming — when the current lane isn't in the flow's modeled
set at all (an unmodeled/scratch lane), the strip shows what actually happened (passed
lanes + "you are here") and simply doesn't invent a path forward. No flow configured and
no history at all → the strip stays hidden rather than show an empty shell.

Both renderers were verified with a node `vm` harness that extracts the exact functions
from `board.html` (no execution of the whole page script, which wires live DOM listeners
at load) and runs them against representative JSON — string/object/mixed options, present/
absent/partial `human_gates`, and the blocked-lane journey case above.

## 2026-08-23 — The card dialog answers Jan's questions before he asks them

The Work report tab now opens with an Overview: task label, the problem (`about`),
how it was reproduced, how it was fixed and verified (handoff + verdict + the real
`Card.checks` gate as chips), the pushed/MR state, the proposed outward message
(`handoff.proposed_comment`, stamped by verde — on its own background, with what it
reacts to, where it will appear, and a draft/ordered/posted badge), and the numbers:
estimate against really-spent. "Really spent" is derived, and labeled as what it is —
wall-clock over claim→release lease pairs, a still-held claim shown as "still running"
and never guessed into the sum; the from→to dates are first→last recorded activity.

Three readability fixes from Jan's first real use, same day: the estimate's `effort`
object rendered as raw JSON in running text ("not readable") — nested objects now
render as words (`prepare 1h · chain 30m × 2 runs · reserve 32m (35%)`), with prose
fields as labelled rows instead of one run-on paragraph; an attention question that
enumerates inline ("(1) … (2) … (3)") breaks into a numbered list instead of a
500-char wall; and the NOW box's thinking line dropped the 70ch cap and 2-line clamp
it inherited from the header corner it grew out of. The Answer tooltip also stopped
claiming "the agent reads it" — for the hours in between, nothing routed a UI answer
anywhere (verde-wake's gap, fixed its side the same evening); it now describes the
wake that actually happens.

## 2026-08-21 — The MCP server now ships a lighter face for workers

A card worker was paying the orchestrator's price: the full MCP sent 47 tool schemas plus the
long instructions on every connect — ~15k tokens of context for an agent whose whole job is the
claim/read/comment/move/finish loop. The server now takes `--surface {full,worker}`, and there
is a `kanban-pro-mcp-lite` entrypoint that defaults to `worker`: 20 tools (the loop) plus a
short worker instructions, ~5.8k tokens — about 61% of the on-connect context gone.

The trim is a runtime filter applied in `main()` only, so the import-time instance the UI, the
tool-ref generator and the tool-count test read stays the full 47 — a lite server cannot drift
the generated docs or the suite. And `_apply_surface` rebuilds the live tool map from a one-time
snapshot of the ORIGINAL `Tool` objects, not re-registered functions: switching surfaces is
idempotent and fully reversible, so `full` after `worker` restores the exact imported tools and no
consumer (RPC dispatch, the tool-ref block) ever sees a re-derived schema.

## 2026-08-18 — A choice question names its options

Jan called the Slack digests his agents produce unreadable: the entire ask arrived as a
700-character attention reason, when the escalation doctrine already put the real question
in the report's `questions[]`. verde's feed now renders those questions instead of the
reason — and a pick-one question wants its choices to be data, not prose. The `questions`
vocabulary gains `options?: list[str]`: short labels a notifier renders numbered, so an
answer may name one by number. No code change — list items merge as free-form dicts
already; this is the schema doc catching up so writers know the key exists and readers
know what it means.

## 2026-08-17 — The board grew into wide windows, and previews stopped showing syntax

The UI was designed thin and Jan now runs it wide, which surfaced two defects on the card
face. The latest-comment preview was hard-capped at `body[:120]` server-side — it ended
mid-word with no ellipsis ("…matches the orderi"), which read as a rendering bug, not a
preview. The cap is now 600, cut on a word with a real ellipsis, and it only bounds the
payload: the tile's two-line CSS clamp does the visible cut, so a wider column simply shows
more. Lanes themselves now grow into spare width (`flex: 1 0 306px`, capped at 480px so a
near-empty board doesn't stretch cards into ribbons); collapsed lanes stay fixed.

Second: that same preview showed raw markdown — `**only**`, backticks — next to a card
dialog that renders it. The rule now is: content panes render markdown (report list items
joined the club via `mdInline`, matching their sibling strings), and one/two-line plain
slots — tile preview, feed rows, the status sentence — run through a new `stripMd()` that
strips exactly the subset `md()` renders. Showing the words without the syntax, never the
syntax raw.

Also: "I see agent but no model." Run entries in `ext["kanban_pro.sessions"]` now carry
`model`/`where` (stamped by the dispatcher), and everywhere a run is shown — the tile's
live chip, the dialog's NOW line, the dashboard run tiles and running-session rail, the
session picker — says "prepare · Qwen3.8-27B", with `where` as a tooltip. Entries without
the keys (all history) show exactly what they did before; `where: "unknown"` is treated as
absent rather than printed.

## 2026-08-06 — Auth had two holes, and both were the same mistake

Jan, on reading it back: *"when enabled, the key is required, when no permission granted,
access is denied."* Neither held.

**The key was not required.** `/`, the agent icons, `/api/docs` and `/favicon.ico` were exempt,
so a server reporting "auth enabled" served four paths without one. The justification was that
the board page carries no board data and needed to load in order to collect its key — true, and
still the wrong shape: an exemption list is a second policy that has to be kept in step with the
first, and its failure is a route quietly reachable while the server claims otherwise. The list
is gone. A key may now also be PRESENTED as `?key=…`, checked exactly like a header, which is
what the browser needs without anything being exempt.

**No permission meant every permission.** A key with no `write`/`read` produced an UNCONFINED
principal. It was written down as "the one place this module fails open" — which is a thing to
notice and then fix, not a thing to document and ship. Every other layer here is default-deny
for a reason the keyfile does not get to opt out of: the cost is asymmetric. A key that is too
narrow refuses immediately and names the board; a key that is silently too wide does nothing
visible until it matters. Absent scope now grants nothing, and `write = ["*"]` is the only way
to be unconfined.

Deny-all is still almost never what the operator MEANT, so the loader warns at startup naming
the key that grants nothing — warned rather than refused, because "no permission = no access" is
the rule, so the server must start and must deny. `list_boards` returning `[]` is now a state an
agent can be told about, and the refusal message says it: "granted NO board at all, which usually
means its API key has no write/read — an unwritten scope grants nothing, never everything."

That message also stopped naming only `--board`/`--board-ro`. On a keyed server the scope comes
from the key, and an agent sent to fix a flag that is not there is an agent that gives up or
improvises.

Documented where an agent will actually meet it, not only in the docs: the MCP `INSTRUCTIONS`
(what every client reads on connect) now say the scope is bound host-side, that an invisible
board is none of your business, and that an empty `list_boards` is a misconfigured key rather
than an empty server — say so and stop. The worker and orchestrator skills say the same in their
own terms.

## 2026-08-06 — The key is the identity, and one server can finally hold more than one

`--actor` was a claim a client made about itself and `--board` was bound to a whole process, so
an HTTP server was one identity: whoever reached the port wrote as its actor. The comment in
`mcp/main` said so plainly and drew the obvious conclusion — run one process per agent — because
resolving an actor per request looked like it meant rebuilding the backend inside all 46 tools.

It does not. What has to stay one-per-process is the STATE: the adapter that owns the database,
the change-log, the claim and dedupe stores. Everything above that — `RecordingBackend`,
`ActorPolicyBackend`, `BoardScopeBackend` — is stateless decoration over it. So `config.py` splits
into a `BackendStack` (shared, opened once) and `for_principal()` (cheap, cached per key), and the
tools reach their backend through a ContextVar the request set. One process, many identities, one
writer.

A key carries the actor AND the board scope, which is the part worth having: both stop being
things a client asserts and become facts about the credential it presented. `write`/`read` map
straight onto the scope layer, so `read` with no `write` is a read-only key and no scope at all is
unconfined — which is every pre-key client, unchanged.

**The trap this nearly walked into.** Starlette's `BaseHTTPMiddleware` runs the downstream app in a
separate anyio task, so a ContextVar set in `dispatch` is not reliably visible to the endpoint. The
tools would have read `current_principal() is None` and fallen back to the process default: failing
OPEN, silently, with code that looks right. The middleware is therefore pure ASGI, awaiting the app
in the request's own task. Related, and also a fail-open shape: the exempt-path list is two explicit
sets (exact and prefix) because under any "trailing slash means prefix" rule, exempting `/` — which
the UI needs so the page can load and collect its key — exempts the entire server.

Verified against the real transports, not only the test client: a keyed `--http` server refuses an
unknown key and a missing one with 401, a scoped key sees only its own boards through
`list_boards`, its writes land in the log as its own actor, and a card it aims at another board is
refused. `_get_backend` fails closed if a call arrives with keys configured and no principal bound
— that combination means the guard did not run.

Both halves are opt-in and tested as such. No `--keys` is no authentication and today's behaviour
exactly; `--keys` is HTTP-only, since stdio has one client and no headers to carry a key. On a
single-uid box a keyfile readable by you is readable by anything running as you — the docs say
that rather than implying a boundary the deployment cannot provide.

## 2026-08-06 — mypy strict actually passes, and the 12 "false positives" were one real gap

`AGENTS.md` says mypy strict must pass and the documented gate runs it, but there were 17 errors
at HEAD — so the gate had been failing long enough that its output was noise everyone scrolled
past. A check nobody reads is worse than no check: it still runs, still looks like coverage, and
the one real regression in it is indistinguishable from the fourteen you already ignore.

Twelve of the seventeen were the same thing, and it was not a mypy problem. The MCP tools and the
HTTP routes annotate their backend as `ports.KanbanBackend` — but no interface ever talks to an
adapter. They talk to what `build_backend()` assembles, which is the port PLUS what the core
decorators add: `idempotency_key`, `force`, `transitions`, `clear_attention`, the work queue.
Every one of those calls was flagged, correctly, against the type it was given.

The port is right to stop where it does — a Jira adapter has no business implementing claims or
dedupe (SPEC decision 2), so widening `KanbanBackend` would have been the wrong repair. The
missing thing was a name for the OTHER surface: `core.CoreBackend`, the port widened by what the
stack guarantees. Every override only adds keyword-only extras, so anything satisfying it still
satisfies the port, and `BoardScopeBackend`/`RecordingBackend` were checked against it rather
than assumed compatible.

The rest were ordinary sloppiness worth fixing at the root instead of the call site. `unwrap()`
returned `Any | None`, so `unwrap(be, RecordingBackend).changelog` decayed to `Any` and took
every downstream return type with it — it now carries its type parameter through, and only the
tuple form stays `Any`, honestly, because it cannot say which type it matched. A shadowed `out`,
and a `dict[str, Any]` doing duty as both a flag and a cache, accounted for the last two.

37 files, zero errors. The value is not the zero: it is that the next real error will be visible.

## 2026-08-06 — `list_work` spans every board, and nothing said so

Reported from a live dispatcher: `_collect()` polls `list_work(assignee=…)` and gets workable
cards from boards it does not run. Confirmed in the signature — the queue is filtered by ACTOR
and by column category, and by nothing else. The only board filtering that existed was
`BoardScopeBackend._scoped_work`, which applies to a *scoped connection*; an unscoped poller was
correctly served the whole store.

What makes this expensive is that the extra cards are not malformed. They are ordinary workable
cards, carrying legal transitions, sorted into the same queue — so "take the top item" hands an
agent a card from someone else's board and every layer downstream behaves normally.

`list_work` now takes `board_id`. Two refusals rather than conveniences, both against the same
failure shape: an unknown board is `not_found` instead of an empty queue, and on a scoped
connection an out-of-scope `board_id` is REFUSED instead of filtered away. In both cases the
tempting answer is an empty list, and an empty list means "nothing to do" — a poller told that
idles forever and reports healthy.

The default is unchanged and still spans boards, because narrowing it would silently change what
existing callers receive. Instead the docstring and `docs/methods.md` now say plainly that the
queue is actor-scoped only, and that a caller driving one board should name it.

## 2026-08-05 — `blocked` now has to name the command that was blocked

LETU-332's build card recorded `browser-verify` and `e2e` as `blocked`, evidence: *"No docker
compose stack running in build environment"*. The dispatcher did what it is supposed to do with a
blocked required check — parked the card, raised a blocking flag, refused to dispatch the reviewer
— and paged a human. The builder's transcript contains no command matching `docker`, `compose` or
`e2e`: it listed `.agents/knowledge/` and stopped. Docker was healthy, the stack was down exactly
as prepare had described in the card, and `docker compose up -d` was written in the check's own
text.

So `blocked` was doing the work of "I didn't try", and it is the most expensive status on the
board: it is the only one that ends the pipeline and spends a person.

Every prompt in the harness already forbade this in capitals, and one of them (`record_check_result`'s
own docstring) even says a stopped container is `failed`, not `blocked`. That is the lesson, not a
gap to fill with more prose: a rule an agent can talk itself out of is deterred only after the fact
— the argument `_refuse_self_service` already makes in this module. So the rule moved into the write
path. `validate_result_status` now refuses a `blocked` result whose evidence contains no line
beginning `$ ` — one exact shape, taught by the refusal itself, enforced for `record_check_result`
and `finish_card`'s batch alike because they share the validator.

This cannot prove a command was run; nothing in-process can. What it changes is the shape of the
claim: from a sentence about the state of the world into a specific line, in an append-only log,
that a reviewer falsifies by typing it. `skipped` and `failed` are untouched — `skipped` is an
admission and `failed` is a red result, and neither claims an attempt nobody made.

## 2026-08-05 — The activity list groups by lease, and `ext` stops being an event

The Discussion tab rendered the change-log literally, one row per write, and on a worked card
that was unreadable for three reasons that are not "too many rows".

**Half the rows were storage echoes.** A `work_report` section lives in the card's `ext` and a
check result in its `checks`, so every one of those writes logged a SECOND `card.updated` row
milliseconds later — `updated ext`, `edited checks`. The label was a column name. On a real card
50 events were 29; on another, 200 were 131. Those twins are now dropped when a real write by the
same actor sits within 3s of them. What survives is a genuine stamp (the dispatcher bumping an
attempt counter, a worker pointing at its session log) and it says `bookkeeping` plus the ext
sub-keys, which `RecordingBackend.update_card` now records as `ext_keys` — naming the bag was
never going to tell anyone anything.

**The actor was the wrong name.** On a report write the actor is the RUNTIME holding the MCP
connection — `opencode`, `claude-code`, `codex` — which is a tool, not the agent doing the work.
The agent is whoever holds the lease. The log shows this structurally: across 10k events a
runtime actor writes constantly and never once claims a card. So rows are grouped by lease
(`claimed … released`), headed by the CLAIMANT with the runtime demoted to `via opencode`.

**A turn is one story, not twenty events.** A lease block collapses to a single summary line —
`report questions · plan · needs · moved → Scheduled · BLOCK` — with per-section counts, and the
newest turn opens by default. Every row is still one click down; this is an audit trail and
nothing is silently dropped from it. Rows inside a turn read forward, matching the header stamp.

A `released` with no `claimed` above it means the claim fell outside the 200-event window
`/activity` serves, so the loose stretch before it is reclaimed as that turn and marked partial
(`…`, `≥4m`) rather than left as thirty orphan rows.

Also: the date is drawn once per day as a separator and the actor chip only when it changes, with
both columns fixed-width so the op pills form a column you can scan; `digest()` learned
`check.*` (coloured by outcome), `relation.*` and `card.archived/deleted`; and the card's own
comment bodies seed `commentCache`, so `commented` rows stop saying "…" while the comment itself
sits in the next column.

## 2026-08-05 — The card panel is one reading column, and the move row is a flow

The detail panel had grown three nested column systems: a 310px rail beside every tab, a second
340px sub-rail *inside* the report pane, and a two-up split inside Discussion. On an 1840px dialog
that produced a wide strip of findings flanked by two columns of metadata with a scroll boundary
between them, and — measured on a real blocked card — a head that ate 400 of the panel's 1128px
before any content, because the status line and the attention banner were `flex: none` around a
reason field that routinely runs to 2–3k characters. First open showed three lines of spec and
four of twelve checks; the verdict the status sentence was summarising sat 12,000px down.

The panel is now 1080px wide with ONE reading column. The head is capped at 52vh and scrolls on
its own. Spec became its own tab (so it is neither clamped to a lede nor sitting on top of the
report), Discussion split back into Comments and Activity, and everything reference-shaped — the
card's own meta, `about`, `handoff`, relations, build info, raw ext — lives in a single 262px rail
that belongs to the report tab and sticks while the report scrolls. The status line lost its
"Clear attention" button: it appeared exactly when the attention banner did, and the banner's own
Resolve does the same thing forty pixels lower.

**Move-to became a lane flow.** The old row printed every lane on the board and could say only
"legal" or "illegal". It is now PATH → NEXT → force: the lanes the card has actually been in
(from the change-log, with a ×N count so a bounce reads as a bounce, and a ⚡ badge on any entry
the flow refused), then what the server will actually accept from *this* lane, then a select
holding the refused ones because forcing is a deliberate act that is stamped `forced: true`
forever. The important new state is CHECK-GATED: a lane the flow allows but `_check_verified`
will refuse until the contract passes. It is drawn amber with the open count and it declines the
click — forcing is not the fix there, running the check is, and drawing it as an ordinary button
was telling the user something the server would contradict.

The path is derived from `/activity`, which serves the newest 200 events, so on a long-lived card
the earliest lanes are not in it. That horizon is printed under the row rather than silently
under-counted.

Layout came from a Claude Design pass over a written content inventory of the panel; the flow
model came back wrong the first time (it drew a linear pipeline with a happy path and offered
moves that are illegal from `blocked`) because the board's flow is a per-lane transition graph,
not a track. Worth remembering when handing this UI to a tool that cannot read the server.

## 2026-08-05 — You could type a sentence into an answer box, but never a paragraph

Answering an agent's question in the UI was effectively impossible: the field lost focus every
couple of seconds and took the draft with it. The cause is structural, not a stray `focus()` —
the card panel re-renders on every change-feed event (`scheduleOpenCardRefresh` → `openCard`),
and `openCard` rebuilds its sections with `innerHTML`. An agent working the card emits a steady
stream of events, so the box you were typing into was being deleted and recreated under the
caret. The dashboard's attention rail had the same shape via `renderAttnRail`.

`editing` already solved this for the title/spec editors by refusing to re-render while an editor
is open. The fix generalises that: a caret in any text control the render owns counts as an
editor. `typingIn(root)` decides it, only a PUSHED render defers (an explicit `openCard` from a
click or a save still re-reads truth), and the skipped render runs on blur. The panel is
deliberately stale while you type — the same trade `editing` already makes.

The subtle part is the release. Clicking **Answer** blurs the box, so a naive flush-on-`focusout`
rebuilt the panel between mousedown and click — deleting the button under the cursor and
swallowing the send. A `pointerHeld` flag holds the flush until the press lands.

Separately, the two answer fields were single-line `<input>`s, which is the wrong shape for prose
addressed to an agent. Both are now textareas with the ⌘/Ctrl+Enter grammar the spec editor and
the dash rail already use. The report's boxes are rebuilt by every render, so their key handler is
delegated from `#dlgWorkReport`, which outlives them.

## 2026-07-28 — One card's `ext` was a string, and it took the whole board UI down

Card bcf69f40 was persisted with its entire `ext` double-encoded: a JSON *string* holding the
object. Nothing failed at write time. Seven minutes later `/api/boards/default` started returning
500 — `list_cards` validates every card, so one bad row killed the board snapshot, and the
traceback named a card the reader had never touched. `/api/meta` and `/api/boards` stayed green,
which is what made it read as "the UI is down" rather than "a card is broken".

Repaired in place (`json_set(doc,'$.ext', json(json_extract(doc,'$.ext')))`, backup taken first);
the string was valid JSON so nothing was lost.

**The gap was not the patch model.** `CardPatch.ext` is `dict[str, Any] | None`, so pydantic
already refuses a string at any interface. The hole is `model_copy(update={"ext": ...})`, which
does **not** re-validate — so a Card assembled that way carries whatever it was handed,
`_save_card` serialises it happily, and the damage surfaces in a different process later.

So the guard is `refuse_malformed_ext`, called from `NativeStore._save_card` — the last point
before the bytes land, which is the only place that catches a value that never passed through a
patch.

**It lives in `ports`, not `core`.** That is the whole design question here. Adapters need it, and
`native.py` imports only `domain` + `ports`; importing `core.protected` from an adapter would
invert the layering. `ports` already defines `Conflict` and already sits above `domain`, so it is
the lowest layer both sides can share. `core/protected.py` re-exports it, so core keeps ONE import
site for "what may be written to a card".

Note the asymmetry with the other guards in `protected.py`: those exempt core's own writers via
`internal_write()`, because they are about WHO may write a field. This one has no exemption — a
malformed ext is malformed no matter who wrote it.

Tests reproduce the exact shape (`model_copy` with a serialized ext → refused → the card on disk
is still the good one) and the collateral damage that actually hurt: a board stays listable after
a refused write. Both fail if the `_save_card` call is removed.

Still unexplained, and worth knowing: WHICH writer produced the string. The payload names
`agent:upgrade` in its `session` block, so it came from the repair role's run at 15:07–15:15, but
the code path it took is not identified — `CardPatch` would have refused it, so it was not an
ordinary `update_card`. The guard makes the question academic for correctness, not for curiosity.

## 2026-07-28 — `finish_card`: a partial handoff was a legal board state

A worker ending its turn made eight-plus independent, non-atomic writes — one `record_work_report`
per section, one `record_check_result` per check, `update_card` for the assignee, `move_card`,
`release_claim`. Any subset could land. That is not a theoretical gap: card `bcf69f40` burned five
dispatches on it. `prepare` wrote all five report sections and cleared attention but never changed
the assignee, so the dispatcher handed the card straight back to `prepare` — twice — before a
loop-guard parked it. The consuming dispatcher had grown **ten** backstops to detect subsets of
those writes disagreeing, every one of them running after a paid model had already done the work.

`finish_card(card_id, outcome, report?, checks?, next_role?, reason?)` inverts the order:
**validate everything, then apply everything.** Two properties carry it:

- **The lane is derived from the outcome, never chosen.** `handoff`→ready, `done`→done,
  `blocked`/`question`→blocked. "Moved the lane but not the assignee" stops being expressible.
  A board that names its lanes differently maps them in `board.ext["kanban_pro.outcome_lanes"]`
  rather than handing lane choice back to the caller.
- **`handoff` requires a `next_role` that is not the current assignee** — compared on the bare
  name, so `agent:prepare` cannot launder a self-loop past a raw string comparison.

Three decisions worth keeping:

**The contract lives on the card, not in this repo.** `report_required` is the dispatcher's
`routing.yaml`, which kanban-pro cannot read. Rather than teach the board about roles, the party
that specifies the work stamps `ext.work.report_required` at dispatch and the gate reads it from
there. Absent ⇒ nothing is enforced, so every non-dispatcher caller is unaffected.

**No new event kind.** The constituent writes already emit `work_report.updated`,
`check.resolved`, `card.updated`, `card.moved`, `attention.raised`, `card.released`. Adding a
`card.finished` would give consumers a 27th kind to learn for information they already receive.

**It is validate-then-apply, NOT a transaction, and the docstring says so.** The port has no
cross-operation transaction, and faking one would mean bypassing the write protocols whose
per-write audit events are the entire point of `core/protected.py`. What is guaranteed is that no
write happens until every precondition passes — so half-applied takes an infrastructure failure,
not a worker mistake. Application order puts the expensive knowledge (report, checks) before the
cheap routing (assignee, lane), so a crash mid-sequence leaves the recoverable half done.

Refactor that came with it: `record_check_result`'s rules split into
`validate_result_status` + `require_declared` in `core/checks.py`. `finish_card` must validate a
whole BATCH of results before writing any — validating half, writing them, then refusing the rest
is exactly the partial state it exists to abolish — and there must be one copy of those rules, not
two.

Known gap, stated so nobody mistakes the guarantee: this enforces structural completeness, not
truthfulness. A fully-populated, entirely fictional report passes every precondition. The
2026-07-22 narrated-handoff finding is right that fabrication is the more dangerous half, and
nothing here addresses it — the corollary from that write-up still stands: **do not "fix" the
shape by letting workers emit stubs**, because absence is what made that run detectable at all.

## 2026-07-28 — Resolve could not clear the thing it pointed at

An open work-report question synthesises the attention banner all by itself (`board.html`, the
AIR-2732 fallback: a report-repair callback used to drop the flag and take the only UI for
answering the question down with it). **Resolve only nulled the ext flag.** On a card whose banner
came from a question — no flag at all — the POST succeeded, the toast said "attention cleared", the
re-render put the identical banner back, and the card could not be unblocked from the UI by any
means except answering. Reported by Jan on card `bcf69f40`.

`/attention/clear` now closes every open question (`status: "canceled"`, via the new
`cancel_work_report_question`) before clearing the flag. Cancel, not answer: fabricating an answer
nobody gave to make a banner go away is the same class of lie as re-writing a report so a gate
passes. `open_questions()` mirrors the dashboard's `QUESTION_CLOSED` set — the two must agree, or
the UI blocks on a question the server thinks is closed.

**Where the bad question came from is the more interesting half.** The dispatcher route for
`prepare` sets `report_required: [about, questions, findings, plan, needs]`, and
`_missing_report_sections` accepts any non-empty list. An engineer repairing that card had nothing
to ask, so it filed a status note — *"no open questions remain for this card"* — into `questions`
to satisfy the gate. That note then blocked the card, forever, saying the opposite of what it said.
A required section invites a worker to fill it with something; the schema now states outright that
an entry with no answer and no closing status is OPEN and blocks the card, and the engineer's SOUL
says to use `status: "none"` when there is genuinely nothing to ask.

**Retry had the same hole**, and worse consequences: it put the card back in `ready` still carrying
the open question, so the banner reappeared on a card that had just been relaunched and the next
worker inherited a question asked by a run that no longer exists. Retry is a stronger dismissal
than Resolve, not a weaker one — it closes them too.

### The card panel stops being a wall of text

The spec renders as a **lede** — `max-height: 5.4em`, faded out at the cut, Expand/Collapse beside
the Edit button, and the faded text itself is clickable. A spec is a document now (measurement
tables, decisions-not-to-revisit, risks) and rendered whole it pushed the work report, the checks
and the verdict a full screen below the fold. `max-height` + a mask rather than `-webkit-line-clamp`:
the clamp only works on one inline flow, and a spec is nested blocks.

The toggle appears only when the spec actually overflows, which is a measurement — and a measurement
has to happen when the thing is on screen. A hidden tab pane and a not-yet-`showModal`'d dialog both
report zero, so the clamp re-runs after the dialog opens and on arrival at the Spec tab. Getting
this wrong doesn't render wrong; it renders a spec with no way to open it.

Discussion is **two columns**: what the system did, and what people said. Stacked, the change-log
sat between you and the reply box — which is why `.activity` was capped at ~10 rows in the first
place. Each column now scrolls on its own (the pane stops scrolling, exactly as the Session pane
does), and the cap is lifted — it comes back under 1100px, where the columns stack again.

The header's thinking line clamps to **two** rows rather than one. The row is 44px because the icon
says so; one 12.5px line left half of it empty while cutting the sentence at a third.

## 2026-07-22 — A card can say "watch me": the board is now the context-watch registry

The rail has a **Context watch** toggle. It writes `ext.context_watch` on the card — `true` when
on, and on the way off it PATCHes the key to `null`, which `apply_patch` drops. **Off is the
absence of the flag, not a stored `false`**, so a card nobody has ever touched and a card
explicitly switched off read identically, and the consumer needs one rule (`=== true`) rather than
a tri-state.

Why it lives here at all: the outside watcher (`~/.hermes/scripts/context-watch-selection.py`, run
by a 2-hourly cron) used to get its list from a JSON file that `discovery-scan.py` appended to
every time it created a triage card. Selection you never made — 27 watches, scanning email, Jira
and git for every auto-discovered ticket in three projects. The board already knows which cards a
human cares about; it just had no way to say so. Now it does, and the file is reduced to scan
state (`seen`/`judged` dedup memory) that a helper reconciles against these toggles.

`ext` shallow-merges on PATCH, so the toggle cannot clobber a concurrent writer's keys — verified
by round-tripping a real card: `idempotency_key` survived both the on and the off.

The OFF state reuses `.illegal`'s dashed-and-dimmed shape (as `.flowBtn.off`), the same visual
grammar as a lane you cannot move to — present and legible, obviously not active.

`.le.thinking` rendered in `--dim` — the same grey as `tool_result`. The one part of a session log
that says *why* the agent did something looked exactly like the part that says nothing. Thinking is
now `--think`, a blue deliberately distinct from `--accent` (links are that blue, and thinking is
prose you read, not something you click).

The slot beside the agent animation showed a rotating whimsy phrase — "juggling", "yak-shaving".
It now shows the agent's **last thinking line** when there is one, and falls back to the pool when
there isn't (before the first thinking block, or on a card whose log nobody is watching — only the
log carries this, so it fills in once you open the Session tab). Words moved to the LEFT of the
icon, and the two travel together inside `.agentBox`, whose `margin-left:auto` pins the pair — and
the ✕ after it — right. That is what keeps a long thinking line growing away from the close button
instead of shoving it off the row.

**Whimsy could size its own slot; model output cannot.** The pool trick sizes the slot once from
the longest phrase and floats the live word over it, so nothing jumps on rotation. A thinking line
is unbounded, so `.agentVerb.think` caps at `34ch`, ellipsises, and puts the full text in the
tooltip — and drops the breathing `::after` dots, which read as "still typing" on a real sentence.

`paintAgentVerb` rebuilds the node and re-arms its timer, so `pollLog` repaints **only** on a batch
that actually carried a thinking line. Repainting every poll restarted the animation several times
a second.

**The styling above was correct and did nothing, because the parser was looking for the wrong
thing.** `kind: "thinking"` exists only on the transcript path, and no session on this box carries
one with text — every stored thinking block has an empty `thinking` and only a `signature`. What a
reader actually sees in a dispatcher worker log is `[assistant] <prose>`: the agent narrating its
reasoning. That is the thing that needed the colour, and it was not tagged at all.

`_log_line_entry` knew only the OLDER markers, `[called ` and `Tool result`. The dispatcher now
writes `[assistant]`, `[tool] name(args) completed` and `[step done: ...]`, none of which matched —
so all 189 lines of a live log came back as one undifferentiated `line` and rendered as one wall of
grey. The sentence explaining WHY looked exactly like the JSON it was explaining. On that same live
log the parser now returns 86 `assistant`, 54 `tool_use` and 58 machinery lines.

The `[assistant]` marker is STRIPPED from the text, because the viewer already labels the row from
`role` — keeping it printed the word twice. That changes a contract an existing test asserted
verbatim, so that assertion moved with it.

**A message is not a line.** The final report is a page of markdown under ONE `[assistant]` marker,
so `_parse_session_lines` carries a `continued` flag: an unmarked line following the agent's prose
is the REST of that message, and only a marker, a run separator or a fresh stamped record ends it.
That state is per BATCH — a live poll parses only the bytes appended since the last one, so a
message split across two polls loses the tag on its tail. It degrades to an untagged line, never to
a wrong one.

The header slot keys on either voice (`isAgentVoice`), so it works on both formats.

Verified against the running `agent:prepare` session on AIR-2956, live: prose blue, calls green,
step markers grey, and the header tracking the agent's newest sentence as it worked. **The web UI
had to be restarted to pick this up** — `board.html` is re-read per request, but the Python routes
are whatever the process imported at startup, so the parser change was invisible until then.

## 2026-07-22 — The detail panel is two columns: what the card says, and what it is

The fixed header had accumulated the card key, lane, title, scheme line, status line, attention
banner, the metadata grid, the full eleven-lane Move-to row and a spliced-in Build block. On a
1840px dialog that was a third of the height spent on chrome, the content below it was a narrow
strip, and the right half of the panel was empty. Two more blocks had no home at all: Relations
sat under the work report, and raw `ext` at the bottom of Discussion.

Content now takes the left column; a 310px rail on the right holds Move-to, assignees, dates,
origin/priority, Relations, Build, scheme and raw ext. Each scrolls on its own — a long work
report must not scroll the Move-to buttons out of reach, which was the original reason the move
row lived in the fixed header at all. The head keeps only identity, title, the one-line status
and the attention banner (an alert about the whole card, carrying the buttons that clear it — a
sidebar would file it away as metadata). Below 1100px the rail becomes a footer block.

**Two CSS overrides in the rail look redundant and are not.** The base `.metaGrid` was written for
a horizontal row: it sets `align-items:center` on the container and again on `.mi`. Flipping the
rail to `flex-direction:column` turns both into *cross-axis* centring, so every label and value in
the sidebar rendered centred and inset. `.dlgSide .metaGrid` therefore restates `align-items` at
both levels. Delete either and the rail goes crooked again.

Build info was also the last place still emitting bare `<dt>/<dd>` while every other labelled
value used `.mi/.mk/.mv`, so it indented differently from the section directly above it. One shape
now, one rule.

The lane pill stays in the id row beside the card key rather than moving to the rail: it shares a
line with the key, so it costs no vertical space, and identity and state belong together. It was
briefly in both, which is a duplicate id — `getElementById` returned the header copy and the
rail's Lane section rendered empty.

## 2026-07-22 — The card's own text is editable, because kanban-pro owns it

The detail panel was read-only for everything except assignees. Every other affordance on it —
move, comment, answer a question, clear attention — acts on state *around* the card; the two
fields that say what the card IS could not be touched. To fix a title or a spec you left the
panel for the MCP, or for the tracker the card was imported from.

Title and spec are now edited in place: `PATCH /api/cards/{id}` and `CardPatch.title` /
`.description` already existed, and the UI already used that endpoint for assignees — nobody
had wired the other two fields. Title is click-to-edit; the spec takes an explicit **Edit**
button, because it renders markdown and click-to-edit would swallow a link.

**The reason this came up is worth recording, and it is not a UI bug.** Every Jira-imported card
on `default` carries a description of the shape
`<url> -- To Do | Medium | Bug | <the title again>` — a link, the tracker's own status/priority/type,
and a verbatim repeat of the title. No acceptance criteria, no constraints, nothing an agent could
work from. `[BUILD]` children have `description: null` outright. The panel was rendering that
faithfully; "the spec is always one line" was the data, not the view. Making the field editable is
the chosen fix (kanban-pro owns the spec) rather than teaching the importer to mirror Jira.

Note also that `ext["kanban_pro.origin"]` — `{id, url}`, with a dedicated "origin ↗" metadata row
built for exactly this — is set on **none** of those cards. The importer puts the URL in the
description instead, so the good affordance sits unused while the bad one fills the Spec pane.

**The one non-obvious part is `editing`.** The panel re-renders on every change-feed event, and a
re-render rebuilds the DOM the draft lives in — an agent commenting while you wrote a spec would
wipe what you had typed. `openCard` now returns early while an editor is open, so the panel goes
deliberately stale until you save or cancel. For the same reason Esc is intercepted on the
dialog's `cancel` event: a modal `<dialog>` closes on Esc by default, which would take the draft
with it. First Esc cancels the edit, a second closes the panel. A failed PATCH leaves the editor
open with the text still in it.

The textarea holds the RAW markdown, never a re-derivation from the rendered HTML. A description
that is a ```` ```json ```` payload (some agents stash one there) still renders as nothing but is
now editable — otherwise the one card shape you most need to repair is the one you cannot.

## 2026-07-18 — A guard in one consumer is not a guard (and the audit that found it)

`docs/audit-2026-07-18.md` is a critical review of the three things this project claims to be:
a system that ENFORCES what a board suggests, an implementation that holds under concurrent
agents, and a tool surface an LLM can pick from. All 167 tests passed while every finding in it
was true — the suite asserts the paths someone thought of, and nearly every defect is a different
path into the same lane.

**The one fixed here is the worst of them.** `update_card` refused two writes — `checks` (the
verification contract) and `ext["work_report"]` — and both refusals lived in the MCP tool body.
`PATCH /api/cards/{id}` passed `CardPatch` straight to the backend, so a worker facing a red check
could mark it `passed` itself and walk into the gated lane with no `forced` flag anywhere. The only
trace was `card.updated fields=['checks']`, which reads like an assignee edit.

`core/checks.py` already argued the principle — *"a gate that lives in one consumer is only as good
as that consumer's coverage"* — while the guard enforcing it sat in one consumer. `core/protected.py`
moves both refusals below every interface, with `internal_write()` as the single sanctioned door for
core's own write protocols.

**The three tests it broke are the proof it was needed.** All three were fixtures seeding a raw
report blob "straight into the store" — i.e. relying on exactly the bypass being closed. One even
carried a comment explaining that going through the backend avoided the MCP guard.

The audit's remaining findings are NOT fixed: concurrent `record_check_result` calls still erase
each other (no CAS on a whole-list read-modify-write), SQLite still opens per operation with no WAL,
`declare_checks` and `record_check_result` still share an idempotency namespace, `owner=` is still
caller-supplied so any actor can forge an identity or steal a lease, and `add_placement` still skips
the flow check. Each is written up with a reproduction.

**What the audit missed, and it matters more than what it found:** it reviewed the codebase, not the
deployed system. Every MCP connection is its own process opening `kanban.db` directly — there is no
server, so enforcement is a library convention between cooperating peers rather than a boundary.
"No WAL under concurrent writers", "the guard lives in one consumer", and "concurrent check writes
race" are three symptoms of that one fact. Next: one process owns the DB, everything else becomes a
client.

## 2026-07-18 — The engine is a state machine; the identifier should be `transitions`, not `state_machine`

A docs-only pass. The engine is now called a **state machine** throughout the prose, and
[SPEC.md § Terminology](SPEC.md#terminology) carries the mental model, the naming map, and a
migration table for identifiers. No code moved: `set_flow` / `list_flows` / `clear_flow` /
`board.flow` / `ext["kanban_pro.flow"]` / `flows-default.yaml` all still ship as spelled.

**The interesting part is what the analysis changed.** `docs/state-machine-rename-plan.md`
proposed renaming `flow` → `state machine` everywhere, on the premise that "flow" is vague.
Reading the actual tool surface found a sharper defect: **`set_flow` replaces the whole
transition map and `set_transitions` sets one lane's out-edges — the same operation at two
granularities, named as if they were two concepts.** Nothing in the names says one is the
partial-update form of the other. `set_state_machine` beside `set_transitions` reproduces
that ambiguity precisely and adds new vocabulary on top; `replace_transitions` beside
`set_transitions` resolves it and adds none. So the end state is **`transitions` for
identifiers, "state machine" for prose** — two layers, two words, deliberately.

The tell was in the source. Every docstring explaining `flow` reaches for a different word
to do it: "Every board's *workflow*", "Replace a board's whole *workflow*", "Drop a board's
*workflow* entirely". A name that cannot explain itself in its own vocabulary is the one
to replace — and it also means "workflow" was the runner-up and was rejected for being
"flow" with a prefix.

**Deprecation aliases are rejected, not deferred.** The plan recommended shipping new names
with the old kept as aliases — correct for a normal library, wrong here. The callers are LLM
agents, and two names for one operation with nothing marking which is canonical doubles the
disambiguation on every call. One slightly-loose name beats two correct ones. The code rename,
when it happens, is a hard cut coordinated with kanban-dispatcher and the bundled skills.

**The rule that kept this pass honest:** anything an agent copies in order to make a call
stays the name that works TODAY. Prose can say "state machine" freely because prose cannot be
dialled, but `examples/skills/*` and `docs/methods.md` are read by agents that then call what
they find — so every tool name in them is unchanged and verified. Docs that record history
(`CHANGELOG.md` past entries, this journal, `docs/flow-in-db-plan.md`) keep the old names
because they describe what actually shipped.

Two departures from the superseded plan worth noting: `docs/flow-in-db-plan.md` was **not**
renamed — it is named after a real shipped branch and this journal links to it — and no
version bump was taken, because a docs pass does not earn one.

**Loose end (code-side).** The `<!-- generated:tool-reference -->` blocks inside the skill
files are generated from Python docstrings (`uv run python -m tests.toolref --write`), and
those docstrings still say "workflow". So the hand-written prose above each block now says
"state machine" while the generated block below it says "workflow". Fixing that means editing
docstrings and regenerating — code, not docs, so it was out of scope here.

## 2026-07-16 — Every report item is stamped — and the stamp stopped disappearing with age

The findings stamp now covers the whole work report: plan, checks, needs, questions, analysis_log
and any unknown list section carry it on their head row, and the singleton sections (about, verdict,
handoff) carry it on their section header — they are written whole and have no item to hang it on,
so `reportItemTimes` keys them `"section:"` while list items key `"section:item_id"`. They cannot
collide: the store refuses a list item without an id.

**The bug this exposed.** The findings stamp shipped deriving its map client-side from
`/api/cards/{id}/activity` — which returns `for_card(card_id, limit=200)`, the NEWEST 200 events.
On the card I tested (590 events) 27 of 32 items were stamped and 5 were blank, and the blanks were
the OLDEST items — precisely the ones whose age you want. I had explained those blanks to Jan as
"written by something that bypassed `record_work_report`". That was wrong: every one of their events
(seq 7210–7228) was sitting in the DB, outside the window. A stamp that quietly vanishes as a card
gets busier is worse than no stamp, and it fails in the direction that invents a story about the
agent.

**Fixed at the source:** `ChangeLog.report_times(card_id)` scans every work_report event for the
card — no window — and returns a compact `{"section:item_id": {first, last, actor}}` map, served by
`GET /api/cards/{id}/report-times`. The browser no longer reconstructs the audit trail from a
truncated feed, and ships a map instead of 590 events. Regression test builds a card with 250
comments burying the write, asserts `/activity` really has lost it, and asserts the stamp is there
anyway — it must not be "fixed" by raising the window.

## 2026-07-16 — One status vocabulary, one pill, everywhere

The analysis log rendered its status as a flat grey `.chip` tucked in AFTER the item id, while a
finding one panel up rendered the same word as a coloured leading pill — so `complete` and
`blocked` looked identical within the section, and nothing alike between sections. `FINDING_STATUS`
is now `REPORT_STATUS`: one map, hue carrying the meaning (green over · amber in flight · red wrong
· blue noted · grey nothing), applied through a single `statusPill()` used by both `renderFindings`
and the generic `renderReportList` — which covers analysis_log, needs, questions and any unknown
section. Pills lead the head row, then the id, then the text, matching a finding exactly.

Keys are normalised (`normStatus`): agents write both `in-progress` and `in_progress`, and they are
one status. Unknown words still get a pill — flat grey with their own text via `pill()`'s fallback —
because the failure mode to avoid is a different *widget*, not an unstyled word. Verified against
every distinct analysis_log status on the real board.

Also collapsed two names for one thing while here: `.rid`/`.rpId` (the item id) became `.rpId`, and
the head row `.rpFindHead` became `.rpItemHead`, now shared by findings, checks and the list.
`.rpItemHead` and not `.rpHead` because **`.rpHead` was already taken** — by a `<summary>` that
references it with no rule behind it anywhere in the file (dead class, predates this change): reusing
the name would have silently restyled that pane as a side effect of a rename.

## 2026-07-16 — A clock column for the log, stamped at the source

The session log showed what an agent said but never when. The time was in none of the files the
viewer reads — not the `.log` (the dispatcher rendered `[assistant] …` with no time), and not the
`.jsonl` (dispatcher exports are `{"message": {…}}` only; `_summarize_transcript_obj`'s
`obj["timestamp"]` only ever worked for genuine Claude Code transcripts). So it could not be fixed
here: kanban-dispatcher now stamps `[HH:MM:SS] ` onto MESSAGE lines at render time, from the
event's own clock where the runtime provides one (see its journal for why per-runtime).

This side parses the prefix off in `_log_line_entry` (`_LOG_TS_RE`) into the entry's `ts`, and the
viewer renders it as a fixed 56px column. Deliberately NOT left inline: a clock in the middle of
the agent's prose is worse than no clock. Every line reserves the column whether stamped or not,
so the prose keeps one left edge instead of stair-stepping around the stamps. Rejected: deriving
times from the `.events` sidecar (it has them, but joining events back to rendered log lines means
re-deriving the dispatcher's renderer and silently mis-stamping when the match drifts).

Only sessions run after this change have stamps — the time was never recorded for the older ones.

## 2026-07-16 — Which session is live is now a property of each session, not of the claim

Watching a card with two agents on it (the worker, plus the engineer called in on an attention
flag) meant opening each log and waiting to see whether anything appeared: the picker could only
say "live" about the *worker*, and only from `d.claim` — a role-bound session was hardcoded to
`live = false`. New `GET /api/cards/{id}/sessions` reports every session with its own liveness,
derived from the log file's **mtime** (`_SESSION_LIVE_S = 90`). Deliberately not from the claim or a
heartbeat: a claim can be held by an agent that died, and a heartbeat proves the runtime is up, not
that this session is producing anything. "Its log just moved" is the only claim the server can
stand behind, and it fails the safe way — a thinking agent reads quiet, never a dead one reading
live. The chip pulses when live and shows the last-write age otherwise, the tab opens on whichever
session is moving, and a 10s re-stat lights a worker that wakes up while you watch another log.

Session resolution (`ext.session` → `ext.work` → `ext["kanban_pro.sessions"][role]`) and the path
guard moved into `_session_sources`/`_session_path`, shared by the picker and the tail: a chip you
can click and then get a 404 from — or a live session the picker omits — is worse than no picker.
A refused or vanished log is listed with `exists: false`, never silently dropped.

**A pane that cannot ask must not answer.** The first cut shipped `.catch(() => [])` on the new
fetch, which collapsed *couldn't ask* into *there are none* — so against a server started before the
route existed (the page is re-read from disk every request, but routes are frozen at process start)
the tab announced "No session has run for this card yet" over a card with a LIVE worker and two
linked logs. Exactly the trap already commented at the `/agents` icons, one pane over. `null` is now
kept distinct from `[]`: a failed fetch drops the picker, says the server may predate it, and still
tails the log through the old route — degrading to the previous behaviour instead of inventing a
board state. Restart `kanban-pro-ui` after adding a route; the page reloading is not the server
reloading.

## 2026-07-16 — Findings are stamped from the change-log, not from what the agent says about itself

Findings now carry a "· 2h ago" stamp (tooltip: last write, by whom, and first-recorded when they
differ). The obvious implementation — an `at` field in the `findings[]` schema — was rejected: the
work report is CURRENT TRUTH and the changelog is the audit trail, so a self-reported timestamp
would put an agent's unverifiable claim about its own history into the layer that explicitly isn't
a log. The `work_report.updated` events already record `{section, item_id}` with a server `ts` and
`actor`, so the UI derives the stamp from `/api/cards/{id}/activity` (already fetched by
`openCard`). Costs no schema change, needs no agent cooperation, cannot be lied about, and is
retroactively true for every finding already on the board. A finding with no event shows no stamp —
absent, never guessed. (Superseded next day: this first cut derived the map client-side from the
WINDOWED `/activity` feed, which silently blanked the oldest items — see the entry above.)

## 2026-07-16 — The status verb stops shoving the dialog header around

The rotating agent verb ("nitpicking…" → "reading between the lines…") was laid out inline in the
card-dialog header row, so every 3.2s swap re-measured the row and jumped the agent icon and the ✕
close button sideways. Width now belongs to the *role*, not to whichever word is showing: an
invisible sizer span holds the slot open at the pool's longest phrase (+1.1em for the ellipsis the
live word carries) and the visible word is absolutely positioned over it. Swaps also cross-fade
rather than hard-cutting — at that cadence a hard cut reads as a glitch, not as life.

## 2026-07-14 — A gate any stale process can disarm is not a gate

**What broke.** Hours after `checks` shipped, AIR-2915's verification contract *vanished off the
card*. `declare_checks` had put `browser-verify` on it at 14:00; by 16:25 the card read
`checks: []`, and the engineer — reading the card honestly — reported that browser-verify had
never been declared. It had. Something erased it.

**Root cause: Pydantic's default `extra="ignore"`, plus a long-lived process.** The native store
persists a card as one JSON doc — read → validate → mutate → dump → write. The Hermes MCP servers
had been up since **02:21**; `checks` landed at **15:40**. Python builds a class at import time, so
those processes were serving the board with a thirteen-hour-old `Card` class that has no `checks`
field. Every write through them parsed the card, silently dropped the key it didn't recognise, and
wrote the card back without it. Nobody deleted anything. The field fell out of a hole in an old
class on the way through — and the gate quietly disarmed itself.

**The fix: `Card` now ALLOWS extras; `CardPatch` FORBIDS them.** Strict at the boundary, permissive
in storage. An old process can no longer erase a field it predates — it carries what it cannot
understand straight through, which makes staleness *harmless* instead of destructive. A typo'd key
in caller input is still an error rather than silently-stored garbage. Proved with a repro that
simulates the old model: `BEFORE (extra=ignore): ERASED` / `AFTER (extra=allow): ['browser-verify']`.
Regression test in `test_domain.py` — it must NOT be "fixed" by teaching `OldCard` the new field;
the whole point is that it never learns.

**Considered and rejected: schema versioning / a write fence.** A version stamp tells you a doc is
old; it does not stop old code from writing it. To protect anything it must *refuse* the write —
which converts silent corruption into a hard outage: every field addition becomes a mandatory
fleet-wide restart, and every stale agent stops working entirely. Versioning is for when a field's
*meaning* changes and you need a migration (`work_report._v` already does that). It is the wrong
instrument for "don't drop what you don't understand".

**Note the ordering trap:** the fix only protects processes that *have* it. The 02:21 servers were
still running the destructive class and had to be restarted before the contract could be re-declared
— otherwise the next write would have wiped it again.

**Also fixed, same session — the Retry button was a placebo.** It cleared `ext.work.attempts`, but
the dispatcher's cycle cap counts `ext.work.dispatches`. So Retry *did* clear the flag and move the
card to `ready`; the dispatcher then read `dispatches: 10 ≥ cap 10` and re-blocked it within the
second. Round-trip too fast to see, so the button looked dead. It now clears both counters. Resolve
re-renders the banner it just removed (it was working, but left the banner on screen, which reads as
"nothing happened"), and all three attention buttons carry tooltips saying what they actually do —
Comment talks, Resolve dismisses without restarting, Retry dismisses *and* re-queues.

## 2026-07-14 — Checks: the gate stops being a story the worker tells about itself

**What broke.** AIR-2915 reached the rebaser with the exact bug it was opened for — a hydration
mismatch — still unverified. Nobody lied. The card's `checks` lived in `ext.work_report`, a
free-form section authored by the worker being gated: the required browser check went out
`NOT_RUN`, then a *different*, cheaper check appeared under a new id — an SSR `curl` returning
HTTP 200 — and the report read green. The dispatcher's verification backstop fired correctly
once, against the builder, and was then bypassed entirely because it only inspects builder roles;
the reviewer-architect's APPROVE was routed to the rebaser without a single check being read. A
`curl` that proves a page doesn't 500 became the evidence for a bug that only manifests during
client hydration.

**Root cause, stated once:** the party being gated decided what it was gated on. Everything else
was downstream of that.

**What landed** (kanban-pro only — inert until the dispatcher and the worker prompts follow):

- **`Card.checks[]` is now a first-class entity** (`domain`, `core/checks.py`, `CHECKS`
  capability) — declared by whoever specifies the work (`declare_checks`), resolved with evidence
  by whoever does it (`record_check_result`), retracted only with a reason that names the actor
  forever (`retract_check`). Three new change-log kinds: `check.declared|resolved|retracted`.
- **There is no boolean.** `status ∈ pending|passed|failed|skipped|blocked`, and only `passed`
  satisfies a required check. A `done: bool` cannot tell "chose not to run it" from "couldn't run
  it" from "nobody reached it yet" — it renders all three as *not ticked*, indistinguishable from
  each other and from *verified broken*. That collapse is the bug, in one field.
- **Evidence is mandatory.** `passed`/`failed` must show the command and the observed output;
  `skipped`/`blocked` must say why. A status with nothing behind it is a claim.
- **You may only record against a declared key.** The AIR-2915 substitution (`ssr-render` standing
  in for `browser-verify`) is now a `NotFound`, not a green check.
- **`update_card` refuses a `checks` patch** — a whole-list replace is the one write that would
  let the gated party delete the gate. Same reasoning as the existing `ext.work_report` guard.

**Wording fixed, because it invited the error.** A **Checklist** is a plain list and gates
NOTHING — it was documented as a "definition of done", which reads as "tick these and you're
verified". Its `done` flag is a note the ticker wrote about itself. A **Check** is verification
and blocks the card. A Check may reference a checklist item (`checklist_item_id`); the blocking
semantics live on the Check.

**Gotcha found on the way:** `apply_patch` used `model_dump(exclude_unset=True)` and
`model_copy(update=…)` does not re-validate — so the first model-typed patch field
(`CardPatch.checks: list[Check]`) landed in the entity as a list of plain **dicts**, which blew up
at the first attribute access. Now it takes live attributes via `model_fields_set`. Scalars are
unaffected; the dump was only ever incidental for them.

**The UI reads the gate now, not the story.** The card's status line ("Unverified — N required
checks did not pass") is computed from `card.checks`, falling back to `wr.checks` only for cards
that predate the contract, and the detail panel renders the contract above the narrative.

**Then Jan asked the right question: "checks have no influence on anything, do they?"** They
didn't — recording them changed nothing, and the plan was to enforce in the dispatcher. That
plan repeats the original mistake at a different altitude: a gate that lives in ONE consumer is
only as good as that consumer's coverage, and the dispatcher's backstop is exactly the gate that
already failed — it inspects `_BUILDER_ASSIGNEES` only, so the reviewer-architect's APPROVE was
routed to the rebaser without a check being read.

**So the gate moved to the board.** `move_card` into a check-gated column is refused while any
required check is not `passed` — enforced in `AugmentingBackend.move_card`, beside the flow and
WIP rules, where no client can route around it: not a worker, not the dispatcher, not a script
writing straight to the store, not the next runtime. `force=true` still overrides and stamps
`forced: true` on the event forever. The lanes are board policy
(`board.ext["kanban_pro.check_gated_columns"]`, via `set_check_gate` or `init_board(check_gate=)`),
**off by default** — a board whose cards declare no checks must not find its lanes locked — and
offered at onboarding.

*Structural note:* the pure rules (`blocking_checks`, `check_gated_columns`) live in
`core/verification.py`, a leaf below the layer stack. The write path needs `RecordingBackend`,
which wraps `AugmentingBackend`, so importing it from augment would close a cycle. The rules
depend on nothing but the domain models. That also keeps "does this card block?" defined exactly
once — two subtly different copies is how the UI comes to say verified while the gate disagrees.

### Then a fresh-context adversarial review took the whole thing apart — correctly

Jan asked for a subagent with none of this conversation's context to judge the change. It came back
with *"the idea is right; the implementation is simultaneously over-built and under-enforced"*, and
it was holding a working exploit. Everything below was found by that review, and every item was a
place where **the code did not do what the comments said it did** — which is the worst possible
failure mode here, because the comments are what the agents read.

- **The headline invariant was enforced NOWHERE.** `checks.py` promised "the worker cannot add,
  drop, or rename a key" and then admitted, twenty lines down, *"kanban-pro does not police WHO
  calls this"* — defending it with "the change-log names the actor forever". That is the **same
  argument** (a deterrent that only bites after the fact, which an agent can talk itself out of)
  that `_check_verified` cites as the reason the dispatcher's prompt-level gate failed. It cannot
  be wrong there and sufficient here. The review demonstrated the exploit: a builder holding the
  card retracts the check it is about to fail, declares a `required: false` replacement, and walks
  into the gated lane — **no `force=true`, no flag, nothing in the log that looks wrong.**
  → `_refuse_self_service`: **whoever holds the claim is, by definition, the party being gated.**
  They may record results and nothing else. Declaring and retracting belong to whoever specified
  the work.
- **`move_card` was gated; `create_card` and `add_placement` were not.** A card could be *born* in
  `done`, or park a second placement, drop the gated one and add it back. Three legal MCP calls,
  card lands unverified, **no `forced: true` on any event.** An audited escape hatch is defensible;
  an unaudited one is just the hole. → the gate now runs on every way IN, from one shared
  `_refuse_unverified`.
- **"Verified" was defined three times, and two of them contradicted the gate.** `is_verified()`
  returned True for the empty contract that `_check_verified` refuses — and a test *asserted* that.
  This is the exact drift the module's own docstring warns about, reproduced inside the module that
  warns about it. → one definition: `bool(card.checks) and not blocking_checks(card)`.
- **The dispatcher fixed an allowlist bug by adding an allowlist.** The old backstop shipped
  AIR-2915 because it inspected builders only; my replacement inspected `{reviewer,
  reviewer-architect, rebaser}` only — and would forget `qa`/`releaser`/`reviewer-sonnet` the same
  way. → inverted to **default-deny**: every role is gated, builders are the one stated exemption.
- **`Capability.CHECKS` was declared and never consulted.** On the hermes adapter (whose
  `update_card` takes `assignees` and drops the rest), `declare_checks` would have "succeeded",
  stored nothing, and left every gated lane waving cards through — a verification system that
  silently becomes a no-op, which is worse than none. → `NotSupported`, loudly.
- **`apply_patch` handed the entity a reference to the caller's list** (not just for `checks` —
  for every list/dict field in the system). → deep-copied.
- **`int(spec["order"])` raised an uncaught `ValueError`** on `{"order": "high"}` → a stack trace
  instead of a fixable tool error. LLMs put junk in free-typed dict fields constantly. → `Conflict`.

Also fair, and *not* fixed: the enum has five values the system branches on as one predicate;
`Check.id`/`.order`/`.ext` have no readers; the AIR-2915 story is retold about nine times across
code and prompts. The review's estimate is that the justified version is ~150 lines against the
~1,400 here. The trim is worth doing; it is deferred, not dismissed.

**The lesson worth keeping:** a comment that asserts an invariant the code does not enforce is not
documentation, it is a *lie with a plausible tone* — and here it would have been read as truth by
every agent on the board. The review was run precisely because I was too close to the change to
see that, and it found in one pass what I had written four separate defences of.

**Still not done.** The board now refuses unverified work, but nothing yet DECLARES checks or
RECORDS them, so today every card has an empty contract and the gate is vacuous. Remaining:
(2) prepare declares the required checks from the task spec's `## How to verify`; (3) workers
record results with evidence instead of writing prose into the report; (4) the dispatcher's
builder-only backstop is retired in favour of `blocking_checks()` — it is now a redundant second
copy of the rule, and the wrong one. The report's `checks` section stays as narrative and is
documented as gating nothing.

## 2026-07-14 — The Dashboard, and a change-feed that says something

Second pass on the redesign (the first shipped the board + card detail; the **dashboard was
omitted, which was the point of the comp**).

- **Dashboard** (`#dashDlg`): three rails — *needs your attention* (every flagged card, blocking
  first, with a reply box and a Resolve button), the *activity* change-feed, and the *running
  session*. The board says what the work IS; the dashboard answers "is anything waiting on me,
  and what has the fleet just done" — which previously took opening cards one at a time.
- **The header badge counts BLOCKING flags only.** A count inflated by `warn`/`info` teaches you
  to ignore the badge, which is precisely what the severity split exists to prevent.
- **Reply does the right thing per card:** an unanswered `questions[]` item is ANSWERED (it lands
  in the work report, where the agent reads it); anything else becomes a comment. Replying into a
  channel the agent never reads would be worse than not replying.
- **New endpoint `POST /api/cards/{id}/attention/clear`** — `retry` also clears attention but
  additionally wipes the attempt counter and moves the card to `ready`. Acknowledging a warn must
  not relaunch the card.
- **The feed is a DIGEST, not a dump.** Rendering the raw change-log gives you rows like
  "rebaser updated e8798148…f12d work_report" — complete, and useless. Every event already carries
  the bit that matters (the lane it moved to, the report section it filed, the severity + reason of
  a flag), so the digest digs that out and says it against the card's TITLE. Two bugs fixed while
  doing it: the feed asked `since=0` (a CURSOR, not an offset) and so rendered the *oldest* 60
  events ever recorded as "live"; and a card.updated whose only field is `ext` is bookkeeping — the
  most common event on the board, and worth nothing to a reader — so the dashboard drops it (the
  card's own Discussion tab still shows everything: that is the audit trail, this is the digest).
- Cross-board rows resolve properly: the change-log spans the whole PROFILE, so an event can name a
  card or lane that isn't on the board being viewed. Titles are fetched once and cached; a hermes
  `<board>:<lane>` column id renders as the lane, not the id.

Also, from Jan's review of the first pass:
- Card detail **header redesigned** to the comp: id + lane pill + close, then the title, then the
  machine detail; meta as labelled columns. The head is FIXED — on a long report you could
  previously scroll the card's own title and its Move-to buttons off the screen.
- **The dialog no longer resizes.** It was sized by its content, so switching tabs made the panel
  jump and the buttons move under the cursor. Fixed frame, content scrolls inside.
- **Activity + Comments merged into one "Discussion" tab** (activity on top, capped ~10 rows and
  scrollable). They were two tabs telling one story: the log says what happened, the comments say
  what people said about it.
- **Assignee is a free-text combobox now.** `known_assignees` comes from the dispatcher's
  routing.yaml — it is the set of assignees that have a ROUTE, not the set that exists. As a closed
  dropdown it made every other actor unassignable (`hermes-engineer` has no route, so it could not
  be picked at all) and silently wiped an off-list assignee on save.
- "view log" pop-out removed (the Session tab is the log); Retry restyled to match the other buttons.
- **A CSS trap worth remembering:** `#cardDlg { display: flex }` overrides the UA's
  `dialog { display: none }` for the CLOSED state, so the dialog stayed in the layer — invisible,
  and swallowing every click on the board behind it. `display` belongs ONLY in the `[open]` rule.

## 2026-07-14 — Board UI redesign: colour carries meaning, and the work report stops being buried

Implemented the "Redesign for readability" comp (claude.ai/design, `Kanban Board.dc.html`) into
`api/board.html`. It is a re-skin plus a restructure, NOT a rewrite: the SSE feed, drag/drop,
report renderers and log tail are untouched.

- **A hue system replaces hand-picked colours.** Every agent gets a stable hue (`AGENT_HUE`,
  hashed fallback for unlisted ones) and every lane gets its hue from its **category**, not its
  name (`LANE_HUE`) — so any board colours correctly with no configuration, and the same agent is
  the same colour on a card, a chip and a comment. The old CSS hard-listed a colour per agent
  class, so a new agent silently rendered grey. Colour now encodes *who* and *where*, which is
  what lets a card be read from across the board.
- **The card face is ranked**: badges (attention first — it is the only one that means "someone
  must act"), then title, then a 2-line clamped preview, then id + age. The left border carries
  the owning agent's hue. Cards fade with age (>24h → floor at 7d) so old work recedes without
  vanishing. Hovering restores full opacity and reveals a copy-id button.
- **The detail dialog is tabbed** (Work report / Spec / Session log / Comments / Activity). It
  used to be one scroll with the work report sandwiched between the description and the comments —
  i.e. exactly where nobody looked. The report is now the default tab, and the session log moved
  out of its separate pop-out dialog into a tab that only tails while it is open.
- **Illegal moves are shown, not hidden.** `Move to` renders EVERY lane: legal ones lit in the
  lane's hue, flow-forbidden ones dashed and dimmed. Hiding them hid the flow — you could never
  see why a move wasn't offered. ⌘/Ctrl-click forces one, which required adding `force` to the
  API's `MoveRequest` (it is audited: the event carries `forced: true` forever, and a plain click
  can never produce one).
- Lanes fold to a 44px vertical rail (persisted in localStorage) instead of disappearing.
- **Two real bugs the redesign surfaced**, both verified in a real browser: the card dialog
  printed the raw column **uuid** as the lane name (it split the id on `":"`, which is the hermes
  id shape, not the native one), and every link outside `.desc`/`.comment` — including the new
  `kanban_pro.origin` link — rendered in the browser's default `#0000ee` blue, illegible on the
  dark panel.
- Verified by screenshotting the running app (chromium + playwright) against a seeded scratch DB,
  not by reading the markup. Note: snap-confined chromium cannot write to `/tmp` or to hidden
  dirs under `$HOME` — screenshots must go to a plain path.

## 2026-07-14 — The Tier-2 ext overlay: we store what the backend has no home for

- **`raise_attention` and `record_work_report` were dead on the hermes profile**, and had been
  since they shipped. Both patch `ext`; hermes's `update_card` accepts only `{"assignees"}`, so
  both raised `not_supported`. The root cause wasn't the refusal — it was that hermes **declared
  `Capability.CUSTOM_FIELDS`**, i.e. "ext works natively". `AugmentingBackend` believed the
  declaration, marked it NATIVE, stepped aside, and the adapter then refused the write. A
  capability is a promise the core *acts on*, not a wish.
- **Hermes has nowhere to put ext, and no amount of adapter work changes that.** Its `tasks`
  table is 37 fixed columns with no JSON bag, so `ext["hermes"]` is a READ-ONLY projection of
  those columns. Considered and rejected: stuffing our JSON into `body` (it's the human
  description, shown and edited in Hermes's dashboard — and the `hermes kanban` CLI, the only
  write path, can set a body only at *create*, so every subsequent work-report update would be
  lost), into `result` (Hermes's own outcome field, read by its dispatcher), or as a hidden
  marker comment (user-visible, and the report is rewritten constantly). Encoding our state into
  fields a foreign system owns and displays corrupts a system of record we don't own.
- **So the core stores it — which is what SPEC decision 2 always said** (Tier-2 *overlay data*,
  keyed to the backend's entity ids). New `core/ext_store.py`: a per-profile SQLite sidecar,
  exactly the pattern already used for the change-log, claims and dedupe — none of which Hermes
  could hold either. `AugmentingBackend` merges it onto the card on read (`get_card`, and a
  single bulk query in `list_cards`, not N), routes ext writes to it, strips ext from the patch
  the adapter sees, and purges on delete so a recycled id can't inherit a dead card's report.
  `CUSTOM_FIELDS` now reports POLYFILLED on hermes, NATIVE on the native store.
- **Only for backends that need it.** The native store keeps ext in the card row where it
  belongs; giving it a sidecar too would be a second source of truth for data it already holds.
  `build_backend` attaches the store only when the adapter lacks `CUSTOM_FIELDS`.
- **The subtle bug this nearly shipped with:** the flow engine reads the escapes
  (`kanban_pro.scheme` free-roam, `kanban_pro.flow` inline) out of `ext` — via
  `self._adapter.get_card`, which does NOT see overlay ext. On a polyfilled profile a card's
  free-roam escape would have been silently ignored. `_check_flow` and `transitions` now read
  through `self.get_card` (merged).
- `priority` is deliberately NOT overlaid: Hermes has a real `priority` column its own
  dispatcher schedules on. Shadowing it in our sidecar would fork the truth — the board would
  show one number while Hermes scheduled on another. It stays honestly unwritable there.

## 2026-07-14 — `Card.priority` (0–10), and why it does NOT outrank the queue tiers

- First-class `priority: int` on the Card (0–10, **higher = more urgent**, 0 = unprioritised
  and the default). Direction follows the hermes backend, which already sorted
  `ORDER BY priority DESC` — inventing the opposite convention next to it would have been a
  guaranteed bug. Bounded 0–10 at the model, so no caller can win the queue forever with 9999.
- **`list_work` sorts tier → priority → position, and the tier stays first on purpose.** The
  tempting reading of "order by the number" is that a P10 backlog card outranks a P2 card that
  is already in progress. That is exactly the behaviour you don't want: every urgent arrival
  would make agents drop what they're holding, and half-done work would pile up in `started`
  forever. Priority orders *within* started, then within unstarted, then within backlog.
- Not a port change, so no adapter work: `Card`/`CardPatch` carry it, the MCP `create_card`/
  `update_card` tools inherit it from the models for free, and the native store persists it
  because cards are stored as JSON docs. Verified against the live board: all 101 existing
  cards load with `priority: 0`, so there is nothing to migrate.
- The UI's card chip preferred `ext.hermes.priority` / `ext.work.priority`; the first-class
  field now wins, with those kept as a fallback for legacy cards.

## 2026-07-14 — "Done" is two different questions, and neither of them needed a feature

- Chasing cross-board completion ("tell the other board when I'm finished") surfaced that
  **`Column.category` and `auto_clear_attention_columns` both read as "done" and are not the
  same concept.** I proposed deriving the resting lanes from `category ∈ {done, canceled}` to
  give "done" one meaning, and Jan approved it. **We then didn't build it, and shouldn't
  have.** The two answer different questions:
  - `category` → **the queue**: may a worker be handed this card? (`list_work`/`_READYISH`)
  - `auto_clear_attention_columns` → **attention**: is anyone waiting on anybody here?

  A `done` column answers yes to both, which is exactly why they look mergeable. But `ready`
  **rests without being done** (nobody's waiting; the work isn't finished) and `scheduled` is
  the reverse — unworkable-looking yet emphatically not resting, because a card sits there
  *until a human decides*. Deriving one from the other silently costs both cases. Documented
  the distinction in SPEC (the Column bullet claimed category was "what done-ness queries and
  workflow rules key off" — it isn't; flow keys off column **ids**), methods.md,
  configuration.md, and at both call sites in `core/recording.py`.
- **And the feature that started it wasn't needed either.** "Notify the other board when the
  card completes" needs no terminal concept in the core: every move already emits `card.moved`
  on the change-feed with actor + board + column, so a watcher decides what "finished" means.
  That meaning is a property of the two boards' relationship, not of kanban-pro — it belongs
  in the notifier/dispatcher. Same verdict retired the lane-mirroring feature (built, then
  dropped unpushed): policy about a board PAIR does not belong in the engine.
- Net: the session added ONE feature Jan actually asked for (`copy_card`), fixed three latent
  multi-board bugs, and consciously built nothing else.

## 2026-07-14 — Two boards, one card: share it (`add_placement`) or copy it (`copy_card`), never both

- **The question was "can I have a second local board with local storage".** Storage: no —
  a second DB file is a trap, because the change-log/claims/dedupe sidecars are named by
  *profile*, not by DB path (`config.py:48-72`), so a second store on the `default` profile
  would silently write its log and leases into the first board's sidecars, and the profile
  registry is a closed dict you can't add to (`config.py:110`). Many boards in ONE db is the
  supported shape and was already fully built.
- **What was missing is how a card crosses boards, and the answer turned out to be two
  answers.** `add_placement` SHARES the card: one record, two lanes, each lane under its own
  board's flow. Sharing is write-back *by construction* — one claim, one attention flag, one
  work report per card id, globally — which is precisely right when you are taking the work
  ON (the origin board sees your plan/findings/verdict live, on the card it already has, and
  nothing can drift because there is nothing to sync). It is precisely wrong when the card is
  **not yours to work** and you only want to try it. Hence the new `copy_card`: a detached
  duplicate carrying the work statement (title, description, checklists reset to not-done,
  dates, labels remapped BY NAME since label ids are board-scoped, attachments) and dropping
  everything about who was doing it (comments, work report, attention, claim, assignees, ext).
  Fresh id from the target board's scheme; the only tie is a `duplicates` relation, pure
  metadata. Nothing propagates, in either direction — that's the point.
- Rationale written into SPEC decision 4, `docs/methods.md` ("Cards across boards"), and the
  MCP `INSTRUCTIONS`, because it is exactly the kind of decision a future session would
  relitigate from first principles and get wrong in either direction.
- `copy_card` is composed in `core/copy.py` from `get_card` + `create_card` + `add_relation`
  rather than added to the port: a copy is a DERIVED op, so it needs no adapter work and the
  change-log records it correctly for free.
- **Making multi-placed cards routine exposed three latent bugs**, all the same bug —
  code that reached for `placements[0]` when it meant "the placement on the board I'm acting
  on":
  - `RecordingBackend.move_card` computed the lane it was leaving from `placements[0]`, so on
    a shared card it decided whether the lane changed (→ attempt-counter decrement) by looking
    at *another board's* lane.
  - `AugmentingBackend.transitions` defaulted `board_id` to `placements[0].board_id` — legal
    moves depend on which board you're moving on, so it answered for an arbitrary board, right
    half the time. It now refuses and demands `board_id` when the card is on >1 board.
  - `_refuse_blocking_in_resting_lane` refused a `block` if the card rested in a resting lane
    on ANY board — so a shared card was unblockable on the board actually working it just
    because the origin had parked it in `done`. A shared card rests only if it rests
    EVERYWHERE: attention is cleared on arrival at any board's resting lane, so a card still in
    a working lane somewhere can always be un-stranded, and the flag is legitimate.
- `add_placement` also gained the column-exists guard `move_card` has had since 2026-07-06 —
  a typo'd column id put the card on the board but off every lane view: in the data, invisible
  on the wall.

## 2026-07-13 — Work-report sections collapse, and stay collapsed

- The card modal renders every work-report section expanded; on a long report (a builder's
  `analysis_log`, a reviewer's `findings`) the sections you actually want are pushed off-screen.
- Sections are now click-to-collapse, and the collapsed set is persisted in `localStorage` keyed
  by **section, not by card** (`kanban-pro-report-collapsed`). Collapse `Analysis` once and it
  stays collapsed on every card you open — the preference is about the section you don't care to
  read, not about one card. Collapsed state is applied at render time, so opening a card doesn't
  flash the section open before hiding it.
- The three renderers (`renderReportList` / `renderReportObject` / the scalar branch) plus the
  "Required by route" banner all emitted the same `<section class="reportSec"><h4 class="hdr-…">`
  prefix by hand; they now go through one `reportSection(kind, title, body)` helper — which is
  what made the toggle a four-line change rather than four copies of it.

## 2026-07-13 — `isinstance(be, RecordingBackend)` was load-bearing, and adding a decorator broke it

- **Shipped a live outage in the minute after adding `ActorPolicyBackend`.** The dispatcher came
  back up dead: `ToolFailure: wait_changes: not_supported: change-log is not wired for this
  backend`. Nothing about the change-log had changed — but 14 call sites across `mcp/`, `api/` and
  `core/work_report.py` asked **`isinstance(backend, RecordingBackend)`** as a stand-in for *"does
  this backend have the core stack?"*, and a decorator placed OUTSIDE RecordingBackend makes that
  test `False`.
- **The failure mode is the point.** Only three of those sites raise (`wait_changes`,
  `list_changes`, `list_work`); the other eleven degrade **silently** — `force` moves stop forcing,
  `idempotency_key` stops deduping, `work_report` writes stop emitting their audit event. The loud
  one is what saved us. A type test standing in for a capability question fails open.
- **Fix:** `core.unwrap(backend, cls)` walks the `_inner` chain and answers structurally. Every one
  of the 14 sites now asks for the layer it actually needs instead of asserting the shape of the
  stack. Adding a decorator no longer silently disables half the core.
- **The tests did not catch it** — every test built its own stack by hand (`RecordingBackend(
  AugmentingBackend(MemoryBackend()))`), so not one exercised what `config.build_backend` actually
  returns. That's the real defect: the suite tested a stack that no longer shipped.
  `test_the_core_stack_survives_being_wrapped` now asserts the wrapped stack keeps its change-log,
  claims, dedupe and idempotency.

## 2026-07-13 — Writes need an identity (`actor: unknown` is refused)

- **Found by accident, while fixing the attention bug below.** Jan noticed a board event stamped
  `actor: unknown` and traced it to *this* session: the Claude Code MCP registration had no
  `--actor` flag (`~/.claude.json` had drifted from the note claiming `--actor agent:claude-code`).
  Every write that connection made — including a `board.updated` — was recorded, permanently, as
  belonging to nobody.
- **Why that's worse than an error.** The write SUCCEEDS. The change-log looks complete and
  audited; the row simply cannot be traced to anyone, and no one finds out until they try to
  reconstruct what happened — which is the one moment the log exists for. A loud refusal at write
  time costs a restart; a silent unattributable row costs the history.
- **`ActorPolicyBackend`** (new outermost decorator, `core/actor_policy.py`): an anonymous actor
  may READ freely, but its writes raise `Conflict` with a message naming the flag to pass. Anonymous
  = absent, blank, `unknown`, or off-convention — a bare `reviewer` is *not* an identity, since it
  doesn't say whether a human or an agent did the thing. **Default-deny by construction:** the
  decorator guards every attribute NOT on a read allowlist, so a write method added later is covered
  without anyone remembering to come back here.
- **Opt-out lives on the board, administered over MCP** (Jan's rule — all config goes through MCP):
  `ext["anonymous_writes"] = "allow"`. It suits a personal single-user board, where there is nobody
  to attribute to, and nothing else. `init_board` now takes the setting and its doc tells the agent
  to **ask** rather than assume, with the trade-off spelled out.
- Not enforced in `RecordingBackend._record()` — that runs *after* the inner write, so refusing
  there would let the write land while suppressing its log entry: exactly the divergence this is
  meant to prevent.

## 2026-07-13 — A blocking flag may no longer rest in an auto-clear lane

- **The incident (VLM-75, card `767d6599`).** A builder finished a README task, handed off
  (`assignees=[reviewer]`) and moved the card to `ready`. The dispatcher's report-contract
  backstop then noticed the worker had never written `work_report.findings` — it dropped the
  section while recovering from a `record_work_report` id-validation error — and raised a
  **blocking** attention flag on the card *where it now sat*: in `ready`.
- **Why that strands the card.** `auto_clear_attention_columns` was only ever honoured on
  ARRIVAL (inside `move_card`). A flag raised *after* the card reached the lane is cleared by
  nothing, and a blocking flag hides the card from every queue. Result: a card parked in a lane
  the board itself declares attention-free, invisible to workers, freeable only by a human
  running `clear_attention` by hand. Jan hit exactly this and had to clear it manually.
- **The fix, and the fix I rejected.** The symmetric-looking fix — "apply the auto-clear rule
  in `raise_attention` too" — would make the raise a **silent no-op**, throwing away the
  escalation and sending a card with a broken work report on to review with nobody the wiser.
  Swallowing an escalation is worse than stalling one. So instead `raise_attention` now
  **refuses** a `block` on a card resting in an auto-clear column (`Conflict`): the caller must
  move the card out first (blocked/running), or say `warn`/`info` — those don't halt the lane,
  so they cannot deadlock it. Illegal state, unrepresentable.
- **It found a second bug immediately.** The dispatcher's own backstops raised blocking flags on
  cards sitting in `ready`; they now pull the card back to `blocked` first (kanban-dispatcher,
  same date). A worker's handoff should not stand on a report the contract rejected anyway.
- **Also:** `auto_clear_columns(board)` is now a helper (one reader of the ext key, used by both
  `move_card` and the new guard), and the auto-clear-on-arrival path finally has a test — it had
  none, which is how the asymmetry survived.

## 2026-07-12 — `duplicated_by`, and a skill that audits the board's own flow (`kanban-retro`)

- **Why now:** a real incident. The Hermes swarm worked a ticket family (VLM-75) in parallel
  with a human-driven session and neither knew about the other. Two agents implemented the
  same feature on different branches; one shipped a fix that was *half* a fix; one pushed a
  branch whose merge would have **silently reverted** another card's fix (nothing fails —
  type-check, lint and tests all stay green; only a moderator looking at the screen sees it).
  Underneath that: seven cards had been marked `done` with **zero commits anywhere**, so the
  customer kept retesting an old build and reporting everything as still broken.
- **`RelationKind.DUPLICATED_BY`.** `DUPLICATES` existed but was **unpaired** — you could say
  "A duplicates B" and never read the fact from B's side, which is the side you're standing on
  when you ask *"is someone else already doing this?"*. Added the inverse. Note the docstring
  had claimed "Inverse-paired: BLOCKS<->BLOCKED_BY, …" while **no machinery implemented it** —
  the pairs are just enum values stored in whichever direction the caller meant. So the
  addition follows that existing design rather than introducing derivation, and a new test
  asserts every directional kind has an inverse (RELATES is symmetric, unpaired) so it can't
  silently rot again.
- **`examples/skills/kanban-retro`.** The board is an append-only change-log: it *cannot* lie
  about what happened, while `work_report` verdicts routinely do (a builder recorded
  `verdict: PASS` on code that crashed the page on render). The skill reconstructs each card's
  real timeline from `list_changes` — rounds, bounces, forced moves, dispatch loops, attention
  latency, cycle-vs-touch time — then **verifies every claim against ground truth** (is it
  committed? merged? does the app render?) and classifies the failure.
- **The part that matters most:** it attributes failures to a *layer* before proposing a fix —
  **model-starved** (`history.db`: `context_overflow`, `finish_reason=length`, 429/503 — note
  `requested_model` ≠ `resolved_model`, so a profile's config does **not** tell you which model
  ran) vs **instruction** vs **knowledge** vs **infra** vs **routing**. Rewriting a SOUL because
  the model ran out of context is pure waste, and it's the easiest mistake a retro can make.
  Output is approve-first diffs to SOULs/skills/knowledge — with knowledge routed by
  portability (global KB vs `CLAUDE.md` vs `.agents/knowledge/` vs `JOURNAL.md`).

## 2026-07-12 — a board says what its cards are called (`board.id_scheme`)

- **Why:** a `uuid4().hex` card id is 32 characters. Every agent tool call and every human
  reference to a card carries it, and nobody can hold one in their head or read one out.
  Jan asked for shorter ids, with a prefixed option.
- **First attempt, and why it was wrong.** I built it as a server setting: `--id-scheme` /
  `$KANBAN_PRO_ID_SCHEME`, read per process. Jan rejected it on sight — *"should be part of
  the config, it must be set when created through mcp or api or shell"* — and he was right:
  it's the same category error the flow had two days ago. A board's shape is board data,
  administered through the same surface as the rest of the board. A process flag also can't
  express the obvious want (`KAN-` here, `OPS-` there), and it makes a card's id depend on
  *which server happened to create it* — the id of a card, decided by a client's launch
  flags, is a bug waiting to happen.
- **Decision:** `board.id_scheme` — `uuid` (default) | `short[:N]` | `prefix:P[:N]` |
  `seq:P`, parsed in `kanban_pro/domain/ids.py` and validated by the Board model itself, so
  a bad scheme is refused at `create_board`/`update_board` rather than at the first card.
  Set it via `init_board(id_scheme=…)`, `create_board`, `update_board`, HTTP — everything
  that already administers a board. Random ids use Crockford base32 minus `i`/`l`/`o`/`u`
  so they're safe to re-type. **Cards only:** board/column/comment ids are plumbing nobody
  quotes, and a `seq:KAN` counter shared across entity kinds would make a board and a card
  look like the same ticket. Old uuids keep working untouched — ids were always opaque.
- **The consequence worth naming: ids are now minted by the STORE.** Only the store can
  read the scheme off the board a card is landing on, and only the store can bump a
  counter. So `Card.id` defaults to `""` (= "mint me one") instead of carrying a Pydantic
  `default_factory`, and `create_card` fills it. This is *better* than the flag version,
  which needed a `""` sentinel only for `seq:` and generated the rest in the domain — one
  rule now, not two. A pinned id still wins, which is how migration preserves source ids.
- **Fallout that was worth it:** short random ids are only safe if a collision can't
  destroy data, so `create_card` refuses an id that already exists (`Conflict`) instead of
  upserting. That broke `kanban-pro-migrate`, which *documented itself* as an idempotent
  upsert and relied on the old clobber-on-conflict behavior. Rather than drop the guard,
  the intent is now explicit in the port: `create_card(card, overwrite=True)`, which only
  migration passes. An import re-running is a re-import; a colliding id in normal use is an
  error. `hermes` raises `NotSupported` for `overwrite` — it can't write to an id it didn't
  mint.
- **Also:** `seq:` counters are per board (`sequences` keyed `board:prefix`) and skip
  numbers already taken, so switching a live board to `seq:KAN` — or migrating in cards
  that already carry `KAN-1` — can't reissue a taken id.

## 2026-07-10 — flow moves into the DB: transitions become board data, not a config file

- **Why:** working the live `default` board surfaced the category error. Columns live in
  `boards.doc` and are MCP-administered; transitions live in `flows-default.yaml`, matched
  to columns *by name* at request time, from a file the store knows nothing about. Two
  stores for one concept, no link, no validation between them. Result: the board has 11
  columns but the scheme models 8 — `won't do`, `waiting for mr`, `staging` are real,
  swarm-used lanes that no scheme governs (silently free in/out, invisible to
  `list_transitions`). `_build_flow` never checks a declared state against a real column,
  so a fresh-install YAML would reference lanes that don't exist and won't be created.
- **Decision (Jan):** move transitions **into the DB, administered over MCP** — reject the
  "seed the board from the file on first run" half-measure (a seed keeps the file as a
  special init-only thing; the honest model is one store). Flow lives **on the board**
  (`board.doc.flow`, out-edges keyed by column **ID**), *not* as reusable store-level named
  schemes — one document, IDs match by construction, drift becomes structurally impossible.
  Cross-board scheme reuse is sacrificed; the store has 1 board and 0 per-card scheme
  overrides / inline flows (verified), so reuse buys nothing today and a preset
  re-materialises edges if it's ever needed.
- **Implemented (same day).** Plan in [docs/flow-in-db-plan.md](docs/flow-in-db-plan.md).
  `domain.BoardFlow` (`{transitions: {col_id: [col_id]}, auto_reset_attempts_on_reassign}`)
  on `Board.flow`; new port method `set_flow` (base NotSupported → native/memory implement,
  hermes leaves native); `AugmentingBackend` reads `board.flow` by column id, validates
  `set_flow` against real columns, and `delete_column` cascades to strip dangling edges;
  `WORKFLOW` is now `POLYFILLED` (was gated on the YAML). New MCP tools `set_flow` /
  `set_transitions` / `clear_flow` / `init_board` (presets `blank` / `simple-kanban` /
  `docs` / `agent-lifecycle` in `core/presets.py`); `list_flows` reports per-board flow.
  The `flows-*.yaml` runtime + `$KANBAN_PRO_FLOWS` + `load_flows`/`FlowConfig` are gone.
- **Decisions resolved** (were ⚖️ D1–D3 in the plan): D1 keep "unmodeled lane = free"
  (`list_transitions` now also OFFERS unmodeled lanes, since they're free to enter — the one
  deliberate behaviour change vs the old name-based engine); D2 flow edits emit
  `board.updated` (no 24th event kind); D3 the YAML importer was **dropped**, not kept —
  onboarding is `init_board` presets + `kanban-pro-migrate` for import; a YAML-file import
  is a future nicety if ever wanted.
- **Live `default` board migrated:** all 11 lanes (incl. the former ghost lanes `won't do`,
  `waiting for mr`, `staging`) written into `board.flow` with real column ids; DB backed up
  first (`kanban.db.bak-flow-migration-*`). The running MCP server keeps OLD code until it
  restarts — until then enforcement is inactive AND a column edit via the old server would
  drop the new `flow` field, so reload before editing columns on `default`. Ships on branch
  `flow-in-db` (not yet merged). 90 tests green; ruff + mypy strict clean.

## 2026-07-10 — competitive survey: the "no prior art" claim was overreaching

- **Why:** the README asserted the concept combo "has no direct prior art (web survey,
  2026-07-05)". That survey was never re-checked, and two of the README's factual claims
  had gone stale. Re-ran it across 16 products with citations →
  [docs/comparison.md](docs/comparison.md).
- **Two claims were simply WRONG and are now corrected:**
  1. *"Classic kanbans ❌ MCP-native."* Trello ships an **official** MCP server
     (`https://mcp.trello.com/v1` — verified by fetching Atlassian's own doc), as do Jira,
     Linear, and GitHub (`github/github-mcp-server`, ★31k). Planka, Vikunja, Kanboard,
     Taiga, Wekan and Focalboard all have community servers. Practically every classic
     kanban is MCP-reachable; what they lack is coordination semantics, not MCP.
  2. *"Agent boards (Agent Kanban, Flux)"* was written as if half-imagined. **Both are
     real** — verified via the GitHub API: `sirsjg/flux` (★91, MIT, active 2026-06-29),
     and "Agent Kanban" maps to `eyalzh/kanban-mcp` (★40) / `kaban-board/kaban` (★47).
     Also found `multidimensionalcats/kanban-mcp` (★75), the closest single peer, which
     **already ships structured work reports with cycle-time metrics**.
- **What survives scrutiny:** **atomic claim/lease with TTL+heartbeat appears in ZERO of
  the sixteen** — every other tool's "assignment" is a last-write-wins field two agents can
  both grab. A resumable cursor feed exists nowhere in the OSS/agent set (Trello's `since`
  polling and Linear's GraphQL cursor are the nearest, both proprietary SaaS). Capability
  honesty (native/polyfilled/unavailable) appears unique, even among the multi-backend
  proxies (Composio, Unified.to).
- **What does NOT survive, and is now said out loud:** MCP kanbans are a crowded category
  (≥10). Self-hosting is table stakes. **Jira has had a real server-side transition state
  machine for ~20 years** — our enforced flow is novel only *in a self-hosted MCP-first
  agent board*. Work reports (multidimensionalcats), archive-first deletes (Backlog.md) and
  the proxy concept (Composio, Unified.to) all have prior art. Single-user with no
  permissions is a liability, not a simplification. The README now leads the comparison with
  "you probably want one of the others".
- **Also flagged:** Focalboard is effectively dead (its README literally says *"This
  repository is currently not maintained"*, verified) and its successor is in maintenance
  mode; Planka is **fair-code, not OSI open source**; Kanboard is maintenance-mode; and
  Kanboard's famous WIP limits **do not hard-block** — the column just turns red.
- **Method note:** the research subagent got two counts wrong earlier in the day (claimed 27
  port methods, and that methods.md listed 39 tools against a stated 37). Both were false —
  25 and an exact 37-name match. Every load-bearing claim here was re-verified directly
  (GitHub API for stars/dates/licence, WebFetch for the Trello MCP doc and Focalboard's
  README). **Do not merge subagent research without checking its numbers.**

## 2026-07-10 — `llms.txt`: the repo answers "do I need this?" without the human reading it

- **Goal:** a newcomer with no checkout types one line into their agent —
  `Do I need this? https://github.com/galvani/kanban-pro` — and gets an honest verdict,
  then an install they never had to type. The instructions therefore have to live in the
  *repo*, not in a prompt the user has to find and paste. Hence
  [`llms.txt`](llms.txt) — the emerging convention, root path, agent-facing.
  (A thin `PROMPT.md` held the one-liners for a few hours; folded into the README's top
  callout and deleted the same day — one more file to keep in sync bought nothing that a
  four-line blockquote didn't.)
- **`llms.txt` is written adversarially against its own project**, because a brief that
  sells gets ignored (or worse, believed): an explicit WORKS vs NOT BUILT split (no CLI,
  no Jira adapter, no bulk ops, no push notifications, no `PRO-12` keys, no write-through);
  a "who should NOT use it" section naming teams, non-agent users, and anyone whose agent's
  built-in to-do list already suffices; honest per-alternative trade-offs; the cost of
  backing out; and the **no-LICENSE** catch stated as a legal fact the agent must surface
  before the human builds on it. The agent is told: if they don't need it, say so and stop.
- **Install path verified, not assumed:** `uvx --from git+https://github.com/galvani/kanban-pro
  kanban-pro-mcp` builds and runs from a clean cache — no clone needed. **Trap found:**
  `--print-config` emits the bare `kanban-pro-mcp`, which is only on PATH after
  `uv tool install`, *not* after `uvx`. Registering what `--print-config` prints would
  therefore give a newcomer a broken MCP entry. `llms.txt` spells out both spawn forms and
  registers the full `uvx` command by default.
- Also encoded: always pass `--actor` (else every write is attributed to `unknown`), back
  up any config before editing, never clobber an existing `kanban-pro` server entry, and
  **prove the install by calling the tools** (create → move → `list_changes` shows your
  actor) rather than trusting that a config entry means success.

## 2026-07-10 — repo went public; docs reconciled against the code

- **Published** to `github.com/galvani/kanban-pro` (public). Pre-flight scan: no secrets,
  tokens, `.env`/`.db`/`.pem` files, or personal paths in the tree or anywhere in history.
  README still declares "all rights reserved"; **no `LICENSE` file exists**, so the repo
  is legally read-only to visitors until one is added.
- **Why the doc pass:** README/SPEC/AGENTS/methods.md hadn't been touched since 2026-07-05
  while thirteen commits landed. Public repo ⇒ the docs are now the first thing a reader
  sees, and several were not merely stale but **wrong** (claiming features that don't
  exist, and missing ones that do).
- **Factual errors corrected** (all verified against source, not memory):
  - Tool count was **28** in README (and 23 in TODO); the server registers **37 tools +
    9 resources**. Counted from the `@mcp.tool` decorators.
  - `docs/methods.md` documented `bulk_create/move/update/archive` as the live MCP
    surface. **`bulk_` appears nowhere in `kanban_pro/`** — never implemented. Marked
    _(planned)_, likewise in SPEC's canonical-operations list.
  - `AGENTS.md` and SPEC's project-structure blocks listed **`cli/` and `app.py`**;
    neither exists. Entry points are the three `pyproject.toml` scripts.
  - Decision 8 said create/add ops **REQUIRE** an idempotency key; it shipped
    **optional**. Documented the divergence and the reason (mandatory would break every
    existing caller) rather than quietly restating the spec.
  - `list_changes` was described as the only feed and durable push as 🔜; **`wait_changes`
    (long-poll) has shipped**.
  - SPEC's "Open Questions" listed Q13–Q17 as live; QUESTIONS.md says all seventeen are
    resolved. SPEC now agrees with QUESTIONS.md.
  - "Not a kanban UI" vs. a shipped web board: kept the *NOT* entry but qualified it —
    the board is a thin on-demand consumer of `core/`, not the product.
- **Undocumented features written up:** structured **work reports**
  (`record_work_report` / `answer_work_report_question`, the section taxonomy, the
  "never rewrite the blob" rule, `kanban://work-report-schema`), the `ext.session`
  convention + derived liveness, `list_transitions`/`list_flows`, and the UI's real
  feature set (card detail, session-log tail, retry).
  Also fixed: `claim_card`/`heartbeat_claim` were documented with `ttl_seconds=900`; the
  code defaults to **3600**, and both take an `owner` override.
- **New: [docs/configuration.md](docs/configuration.md)** — the "how do I actually use
  this" guide the repo lacked, now the first link in the README's doc list. Covers
  profiles, actors, the three per-profile state DBs, WIP limits (**on the column** —
  `flows.yaml`'s `wip_limits:` key is reserved and *ignored*, a real trap), the flow file
  (search order, resolution chain, unmodeled lanes, audited `force`), the attention flag,
  listeners (`wait_changes` + a stored cursor, with the loop), and where data lives.
- **Where data lives — written down for the first time.** With a backend attached, the
  backend is the system of record: cards are never copied into kanban-pro's SQLite, `ext`
  is passthrough into the backend's own fields, Tier-1 rules (WIP, flow) store nothing at
  all, and kanban-pro supplies an overlay *only* for data a backend has nowhere to put.
  Documented with the status split rather than the aspiration: **write-through encoding
  is designed, not built** — today's Tier-2 comment/relation polyfills sit in the overlay.
- **Gotcha for future doc edits:** `docs/methods.md`'s MCP tool list is hand-maintained
  and drifted silently. The *machine* source of truth is the generated block in
  `examples/skills/*/SKILL.md` (`uv run python -m tests.toolref --write`, guarded by
  `tests/test_toolref.py`). Nothing guards the prose — so re-count from
  `grep -c '^@mcp\.tool'` when touching it.

## 2026-07-10 — board went stale on automatic moves: SSE stream made self-healing

- **Symptom (Jan):** a card the dispatcher moves automatically (e.g. `ready → running`)
  did not appear to move on an open board — not a drag/flow-rejection issue, the live
  board just wasn't updating for foreign-process writes.
- **Root cause:** the board is push-only by design ("No polling timers", `board.html`) and
  had **no SSE recovery**. `es.onerror` only dimmed the live-dot; `connect()` guarded with
  `if (es) return`, so a permanently-CLOSED `EventSource` — killed by a server restart,
  laptop sleep, or a dropped connection — was never replaced, silently freezing the board
  until a manual reload. The server pipeline itself was healthy (verified: dispatcher
  `moved` events are recorded and the SSE endpoint replays them).
- **Fix (three parts):** (1) `connect()` now recreates a CLOSED stream instead of bailing,
  and `es.onerror` schedules a 2s-backoff reconnect + `refresh()` to catch moves missed
  while dark; (2) `visibilitychange`/`online` handlers `refresh()` on regaining focus or
  connectivity — heals the common sleep/background freeze; (3) the server's idle SSE loop
  emits a `: ping` heartbeat (~every 16s) so a dead connection surfaces as a write error
  (driving the client reconnect) instead of hanging silent, and intermediaries don't buffer
  an event-less stream. `test_api` green; ruff clean.
- **Follow-up — `/` now serves `Cache-Control: no-store`:** the single-file UI carries its own
  JS, and the route returned bare HTML with no cache headers, so a browser could heuristically
  cache it and silently pin an OLD client past a deploy — the exact "I reloaded but it's still
  stale (missing the reconnect fix)" trap. `no-store` guarantees a plain reload always fetches
  the current `board.html`. (Fixing the stream doesn't help a tab still running the pre-fix code.)

- **Every claimed card now carries a link to its agent's session log**, tailed live in a
  modal (like the old Hermes origin board). The board tile gets a `▶ <owner>` chip when a
  live claim exists (+ 📜 when a log is linked); the card modal has a **session log**
  button that opens a viewer — LIVE-polling every 2s while the claim is held, static once
  released.
- **One convention, both agent kinds (`ext.session`):** `{actor, log, kind}` where `log`
  is a `*.jsonl`/`*.log` path under `$HOME`/tmp. Interactive Claude Code workers stamp
  their transcript path (kanban-worker skill documents the derivation); dispatcher-run
  cards keep working via the older `ext.work.log`, used as an automatic fallback source.
- **Running-vs-done is DERIVED from the live claim, not a stored flag** — a crashed lease
  correctly reads as "done" once it expires, no stale "running" state to clean up. This is
  why the log pointer lives on card `ext` (persists for the done-log) while liveness comes
  from the claim (`ext._claim`, injected into the snapshot like `_last_comment`).
- **API:** `/api/cards/{id}/worker-log` generalised to `/session-log` (single endpoint, no
  parallel path) — normalises a Claude Code transcript into compact `{ts, role, kind,
  text}` entries so the browser needn't know the transcript schema, and supports
  `?after=<eof_offset>` incremental reads (only whole lines consumed, so a half-written
  last line waits for the next poll). Same path guard as before, extended to `.jsonl`.
  Card detail + board snapshot now expose the live claim.

## 2026-07-06 — move_card validates columns; foreign MCP doc resources reviewed; notifier example

- **`move_card` now rejects a nonexistent target column (NotFound)** in both adapters +
  contract test. Found the hard way: the dispatcher force-moved a card to a guessed
  column id, kanban-pro accepted it, and the card silently fell off every lane view.
  An id typo must fail fast, not orphan the card.
- **Foreign session's +257 lines in `mcp/__init__.py` reviewed and kept:** four
  self-documenting resources (`kanban://event-schema`, `work-distribution`, `workflow`,
  `domain`) so clients don't have to read code — content verified accurate. Fixed en
  route: 9 E501s, and the stale `work` ext description now matches reality
  (`{log, attempts, quota_hits, retry_at}`).
- **`examples/notifier/` adopted** (kanban-notifier: wait_changes feed → Slack DM,
  replaces lane-watch + context-watch delivery; a deployed copy runs in the engineer
  profile). Fixed the example writing its runtime cursor INTO the repo — state dir is
  now `$KANBAN_NOTIFIER_DIR` (default `~/.local/state/kanban-notifier`); the stray
  cursor file and `__pycache__` are purged.
- **Board hygiene after the dispatcher misfire:** 13 attention flags cleared with
  attempts reset (work ext rewritten whole — Q17), and the `staging` column's category
  fixed `unstarted` → `backlog` so parked cards are never auto-dispatched.

## 2026-07-05 (night) — Phase D live: the board became autonomous

- **kanban-dispatcher v0 built** (subagent, 6 commits in its repo: MCP client over
  stdio, strict routing.yaml, claude launcher, dispatch loop with claims/heartbeats/
  poison protection, CLI with --once/--dry-run; 33 tests + strict verify green) and
  **the live smoke PASSED**: a real card, claimed by `agent:dispatcher`, worked by a
  real headless claude worker (`agent:claude-code`) that commented and moved it
  ready→running→done via LEGAL transitions — it hit the flow denial, used
  `list_transitions`, took the legal path unprompted. Full attributed chain:
  change-log seq 1675–1684. The smoke card sits in done for Jan to see.
- **Two fixes en route:** kanban-pro gained a `py.typed` marker (downstream mypy saw
  us as untyped); the claude CLI `--allowedTools` variadic-flag trap is documented in
  the dispatcher's example config (`=` form required).
- **Adaptation plan: A ✅ B ✅ C ✅ D ✅ (v0).** Phase E (stop legacy dispatcher,
  retire built-in kanban) deliberately awaits Jan, as agreed. Hermes gateway MCP
  reload also still pending (Jan's action).

## 2026-07-05 — Inline one-card flows (75 tests); dispatcher build deferred

- **Inline flows shipped as ruled:** `ext["kanban_pro.flow"] = {states, transitions}`
  gives ONE card its own rules — resolution chain step 0 (inline > named scheme >
  default > free-roam), validated by the same builder as flow.yaml (`_build_flow`
  extracted, "inline" reserved alongside "free-roam"). Enforced even on profiles
  with NO flow.yaml — attaching a flow is an explicit request; the WORKFLOW
  fulfilment still reflects only profile config (documented). Malformed → default
  scheme + warning + `fell_back` note; `list_transitions` reports `source: "inline"`.
- **Dispatcher v0 build attempt aborted:** the subagent hit the session API limit
  (resets 22:50) with ZERO code written — kanban-dispatcher repo still docs-only.
  Re-run the build after reset; the full brief is preserved in the session.

## 2026-07-05 — Phase C landed: skills unified in ~/.agents, all harnesses wired

- **Discovery that simplified everything:** `~/.claude/skills` is a SYMLINK to
  `~/.agents/skills` (Jan's Dropbox-synced cross-tool assets), and Hermes already
  loads that dir via `skills.external_dirs` — so the repo's sample skills are
  automatically the ONE source for Claude Code, Hermes, and OpenCode. No copies to
  maintain.
- **Hermes kanban skills = two-layer structure** (deliberately NOT a rewrite): the
  old skills' content still serves legacy-dispatched workers (workspace kinds,
  tenant isolation, KANBAN_GUIDANCE companion) until phase D — each got a prepended
  "the board moved" routing section: legacy worker → finish on the old board with
  old tools; everyone else → kanban-pro MCP + the shared skills. Includes the
  old→new tool mapping (`kanban_block --kind needs_input` → `raise_attention`!),
  the no-dual-write rule, and idempotency-key habit. v2.0.0 → 2.1.0.
- **OpenCode registered** (`agent:opencode` in opencode.json, backup taken) — all
  three harnesses now carry the MCP with distinct actors.
- **`kanban_tools.py`/prompt_builder KANBAN_GUIDANCE left untouched by design:**
  they serve the legacy dispatcher's workers and retire with it (phase E).
- Remaining before E: dispatcher v0 (phase D, ~/workspace/kanban-dispatcher),
  api-/browser-verify skill switch (follows the workers), Hermes gateway MCP reload
  (Jan, whenever).

## 2026-07-05 — Idempotency keys + attention flag (72 tests)

- **Idempotency (decision 8, v1):** `core/dedupe.py` DedupeStore (kind+key →
  serialized original result, 24h TTL, per-profile `dedupe-<profile>.db`,
  opportunistic GC; kinds namespace keys so a card key can't collide with a comment
  key). The five create/add ops take an OPTIONAL `idempotency_key`: a retry with the
  same key returns the ORIGINAL entity — no duplicate on the board, no second
  change-log event. Required-key enforcement flips on with the phase-C worker rollout
  (the worker skill will always send one). No server-generated fallback keys, per the
  decision (a per-attempt key dedupes nothing).
- **Attention flag (as ruled):** `raise_attention(card_id, reason, for_actor?)` /
  `clear_attention(card_id, resolution?)` — flag in `ext["kanban_pro.attention"]`
  (shallow-merge; clearing sets the key to None per Q17), events
  `attention.raised`/`attention.cleared` carry reason + target so notifier agents
  route straight off the feed. 38 MCP tools now.
- **The toolref drift guard earned its keep on its first real surface change:** the
  suite failed until `tests.toolref --write` regenerated the example skills;
  installed copies re-synced.
- Phase C of the adaptation plan is now UNGATED (keys exist) — next: the Hermes
  worker/orchestrator skill rewrite, then dispatcher v0.

## 2026-07-05 — Harness adaptation: phases A + B executed

- **A1 — flows live:** `~/.config/kanban-pro/flows-default.yaml` (example committed
  at docs/examples/): `default` scheme = the migrated agent lifecycle
  (triage→todo→scheduled→ready→running→blocked/review→done, deliberate done→ready
  reopen), `docs` scheme, no WIP limits initially (Jan's values pending). Verified
  on the live board: lanes constrained per scheme; unmodeled `staging` free.
- **A3 — ext conventions pinned** (docs/methods.md): `kanban_pro.*` reserved keys
  inventory, `work` = dispatcher's executor metadata, adapters namespace by backend.
- **B — Claude-side skills switched to the MCP:** `lane-watch` = change-feed
  consumer (cursor replaces snapshot diff; gains actor + forced-move visibility +
  resume-after-downtime; migration actors filtered); `context-watch` comments via
  `add_comment` as `agent:context-watch`; `visualize-skill` prefers the feed for
  side-effect signals.
- **Correction discovered:** `api-verify`/`browser-verify` run INSIDE Hermes
  reviewer workers (hermes `kanban_comment` tool) — updating them before workers
  move would break them → re-scoped to phase C. `kanban-lite` turned out not to be
  registered anywhere — nothing to unwire, directory deletion at phase E.
- **Next per plan:** idempotency keys (the phase-C gate), then the worker-skill
  rewrite; phase D belongs to ~/workspace/kanban-dispatcher.

## 2026-07-05 — Cutover (phase 1): kanban-pro is the primary board

- **Fresh import ran** right before switching: 172 cards / 608 comments / 55
  relations, idempotent re-run over the earlier import.
- **Claude Code registered** (user scope): `kanban-pro` MCP with
  `--actor agent:claude-code` — every session on this box now has the board.
- **Hermes registration STAGED, awaiting Jan's approval** (live-assistant config;
  auto-mode declined the edit, correctly): add a `kanban-pro` entry under
  `mcp_servers:` in `~/.hermes/config.yaml` (uv run … kanban-pro-mcp
  `--actor agent:hermes`) + allowlist `- kanban-pro` in `platform_toolsets.api_server`.
  Backup exists: `~/.hermes/config.yaml.bak-kanban-cutover`.
- **Deliberately NOT done (phase 2, needs kanban-dispatcher):** stopping the Hermes
  dispatcher, retiring the built-in kanban toolset, OpenCode registration. The
  dispatcher subproject is seeded at `~/workspace/kanban-dispatcher` (SPEC: headless
  `claude -p` launcher first; opencode driven via sessions against the running
  server, never spawned; hermes self-manages transitionally).
- **Drift policy until phase 2:** kanban-pro native store = primary for NEW work;
  the Hermes board is legacy/reference — cards still created there (by the Hermes
  dispatcher flow) reach kanban-pro by re-running `kanban-pro-migrate` (idempotent).
  Avoid dual-writing the same card in both.

## 2026-07-05 — Work queue + claim/lease: the agent loop is complete

- **Did:** `core/work.py` (ClaimStore + Claim/WorkItem/WorkQueue) + four MCP tools
  (32 total): `list_work`, `claim_card`, `heartbeat_claim`, `release_claim`.
  68 tests green; smoke-tested on the migrated board (engineer's queue = 6 real
  cards with legal transitions inline; rival claim bounced with owner + expiry).
- **Claim/lease:** atomic CAS via SQLite conditional upsert (per-profile
  `claims-<profile>.db`; in-memory for the memory profile); TTL = visibility
  timeout; heartbeat renews; expired leases silently reclaimable (crash-redelivery,
  Hermes-dispatcher pattern). `card.claimed`/`card.released` are change-log events;
  heartbeats deliberately aren't. Claiming does NOT move/assign — the
  claim→assign→move convention stays explicit and visible.
- **Work queue:** workable = backlog/unstarted/started; assignee match = full actor
  or bare name ("agent:engineer" matches hermes-style "engineer"); cards leased to
  others excluded; **a card I hold a lease on appears regardless of assignment**
  (test-caught ruling); transitions inline per item (Jan); sort:
  started → unstarted → backlog, then position.
- The message-bus story is now real end-to-end: event stream with cursors ✅ +
  competing consumers ✅. Cutover's remaining blocker is only the Hermes-dispatcher
  consumption switch.

## 2026-07-05 — Migration ran: the Hermes kanban lives in the native store

- **Did:** `kanban-pro-migrate` (new console script + `kanban_pro/migrate.py`) —
  **generic port-to-port copy** (nothing hermes-specific in the loop: `--source` /
  `--dest` are profiles, so jira→native works the day the adapter exists). Boards,
  columns, cards **including archived history**, comments, relations; idempotent
  upserts (ids preserved; comment ids prefixed `<board>:c<id>` — per-board uniqueness);
  provenance `ext["kanban_pro.migrated_from"]`; positions assigned from source order;
  `--dry-run`; writes through the dest core stack → the import is actor-attributed in
  the change-log (`migration:hermes-import`).
- **Prerequisite shipped:** `list_cards(board_id, include_archived=False)` port
  expansion (all adapters + stack + MCP tool) — closes the "archived cards
  undiscoverable" gap AND was required for a faithful migration (the live board is
  108 archived / 64 live).
- **RAN FOR REAL:** 172 cards (108 archived), 608 comments, 55 relations imported;
  verified through the full stack. Hermes stays untouched + authoritative — cutover
  (re-point harnesses, dispatcher story) is the tracked remaining half.
- 63 tests green (migration faithfulness incl. ext preservation, idempotent re-run,
  dry-run writes nothing; archived-listing added to the contract suite).

## 2026-07-05 — Flow engine shipped (+ vision README)

- **Did:** `core/flow.py` + augmenting-layer enforcement (60 tests green):
  - flow.yaml loader: pydantic-validated, fail-fast on dangling references, reserved
    names protected; `hooks`/`wip_limits` keys accepted-but-ignored (syntax reserved).
    Location: `$KANBAN_PRO_FLOWS` > `~/.config/kanban-pro/flows-<profile>.yaml` >
    `flows.yaml`; absent = engine off (free-roam behavior).
  - **Named schemes per card** via `ext["kanban_pro.scheme"]` (shallow-merge makes
    assignment a one-key patch). **Reserved built-in `free-roam` scheme (Jan):** the
    named unrestricted flow — a free-roam card moves anywhere while the board default
    stays enforced; YAML may not redefine it.
  - Resolution chain implemented exactly as ruled: no-config→free, unset→default,
    unknown→default+warning (never freeze), unmodeled endpoints→free.
  - `move_card(force=true)`: skips flow+WIP validation, event carries `forced: true`
    — never silent. Enforcement skipped when the backend's WORKFLOW is native (trust
    hermes's engine).
  - `list_transitions(card_id)` (28 MCP tools now): resolved scheme + legal targets;
    sources flow / free-roam / free / **backend** (adapters can expose native
    transitions via the `NativeTransitions` hook — hermes returns ready/blocked/done).
  - `list_flows`: all schemes + states + edges + default + the free-roam builtin.
- **Did (agent):** README rewritten vision-forward (features ✅/🔜, comparison table
  vs Unified.to-style APIs / Composio Rube / Agent Kanban+Flux / per-backend MCPs /
  Planka+Vikunja, agent-session example, flow.yaml example) — then trued up post-flow-
  engine (flow items ✅, 28 tools, free-roam as a real reserved scheme).

## 2026-07-05 — Push-fed web UI + HTTP API (`kanban-pro-ui`)

- **Did:** built the secondary interface (kanban_pro/api/) + a self-contained board
  page. `kanban-pro-ui --profile <p> --actor <a> [--port 8747]` — the ONLY way the UI
  starts (optional/on-demand rule). Routes: meta (profile/actor/fulfilments), boards,
  board snapshot (+change-log cursor), card detail + comments, move, add-comment,
  `/api/changes` (pull), **`/api/events` (SSE push)**. Canonical errors → HTTP status
  by taxonomy code. 55 tests green incl. a real-uvicorn SSE test proving a write is
  pushed to a connected browser with zero client action.
- **Push mechanics:** browser gets ONE snapshot (carries the change-log cursor), then
  SSE deltas; reconnect resumes via Last-Event-ID (browser-native). Server side:
  `ChangeLog.wait_for_change()` — same-process writes wake the stream instantly;
  writes from other processes sharing the SQLite log surface within the 2s re-check.
  No polling in the browser, ever (Jan's rule).
- **UI page (v1, deliberately minimal):** dark board, columns by `order` with
  WIP counts, DnD card moves (server round-trip; the SSE event refreshes the view —
  the UI trusts the log, not its own optimism), card modal with comments + add-comment
  (author defaults to the server actor). Board selector for multi-board profiles.
  Richer Hermes-plugin port stays queued.
- **Gotcha:** `httpx.ASGITransport` buffers entire responses — an endless SSE route
  hangs it; the SSE test runs a real uvicorn on an ephemeral port instead.
- **Verified live over `--profile hermes`:** real board renders (64 cards, 9 lanes
  incl. ad-hoc `staging`), SSE stream opens, capabilities honest.

## 2026-07-05 — Actor identity + change-log core (decisions 9 & 10 live)

- **Did:** `core/changelog.py` (ChangeEvent + ChangeLog: append-only, seq-cursored;
  SQLite per profile at `changelog-<profile>.db`, in-memory for the memory profile) and
  `core/recording.py` (`RecordingBackend` — outermost core decorator; stamps every
  SUCCESSFUL write with the connection's actor; reads + failed writes never recorded;
  slim payloads). Stack is now `Recording(Augmenting(adapter))` from
  `config.build_backend(profile, actor)`. MCP: `--actor kind:name` /
  `$KANBAN_PRO_ACTOR` + `list_changes(since, limit)` pull-feed tool (26 tools).
  52 tests green.
- **Decision (SPEC 10):** actor = per-connection plain string (`agent:…`/`human:…`),
  not a User reference; per-call override deferred.
- **Design note:** comment events keep both identities — the change-log `actor` (who
  called) and the comment's `author` field — they can legitimately differ.
- **Next projections of the same log:** WS/SSE + MCP notifications (with the UI),
  hermes `task_events` ingestion, card activity timeline.
- **Queued (Jan, this session):** `list_transitions(card_id)` MCP tool (valid moves
  per card) + **per-card workflow schemes** (a docs task skips coder steps — Jira
  issue-type-scheme style, named flows in the YAML, card carries `scheme`). → TODO
  flow-management block.

## 2026-07-05 — HermesAdapter: first remote adapter live

- **Did:** `adapters/hermes/` package (mapping / reader / writer / adapter), profile
  `hermes` registered, 47 tests green, read-only smoke against the REAL board passed
  (64 live cards, ad-hoc `staging` lane synthesized, comments + fulfilments correct).
- **Shape:** reads = direct SQLite per board (default + `kanban/boards/<slug>/`);
  writes = `hermes kanban` CLI (injectable runner for tests), board targeted via
  `HERMES_KANBAN_BOARD` env. Lanes → synthesized Columns (`<board>:<lane>` ids,
  categories per docs/hermes-kanban.md); `archived` lane ⇄ canonical archived flag;
  task_links ⇄ PARENT relations (synthetic id `parent->child`); harness fields in
  `ext["hermes"]`; `--idempotency-key`/`--created-by`/`--priority` pass through on
  create.
- **Honest CLI-bound limits (documented in the adapter docstring):** no unarchive
  verb; update_card = assignee only (`reassign`); move_card enters only
  ready/promote, blocked/block, done/complete — other lanes = not_supported
  (Hermes's own WORKFLOW enforcement, declared native). Card delete maps to
  `archive --rm`, which purges only archived tasks — same rule as our decision-7
  guard, enforced on both sides.
- **UI note (Jan):** any web UI stays OPTIONAL and on-demand (explicit flag, never
  default) — recorded in TODO.

## 2026-07-05 — Goal shift: replace the Hermes kanban

- **Decision (Jan):** kanban-pro now aims to **replace** the Hermes built-in kanban,
  not just proxy to it ("it was not at the start but it is now"). Native store becomes
  the system of record; the Hermes harness becomes an ordinary MCP/CLI consumer.
- **Sequencing unchanged:** the `hermes` adapter is still built first — as the
  discovery vehicle for the harness's real data shapes and the migration path
  (adapter reads Hermes → native store imports), with transitional proxy/sync until
  cutover. Recorded in SPEC (Purpose) + TODO (migration item).
- Kicked off read-only discovery of the Hermes kanban surface (background agent).

## 2026-07-05 — Hermes kanban discovered & mapped (docs/hermes-kanban.md)

- **Did:** background agent swept `~/.hermes` read-only; full map + canonical mapping
  recorded in docs/hermes-kanban.md. Headlines: SQLite per board; lanes ARE statuses
  (extensible vocab, `archived` is a lane → our flag); tasks are agent-work-rich
  (assignee=profile, priority, claims/heartbeats/runs, block kinds, created_by,
  **native idempotency_key**, `task_events` audit stream = our change-log concept
  independently invented); `task_links` DAG = our PARENT/CHILD relations; no labels,
  no due dates, no in-lane ordering; comments 608 strong on the live board.
- **Decision (proposed):** adapter access = **SQLite reads + `hermes kanban --json`
  CLI writes** (raw SQL writes would bypass engine invariants: event emission,
  ready-recompute, CAS claims).
- **Model implications adopted into TODO:** claim/lease op is a real requirement
  (Hermes dispatcher proves it); `priority` qualifies for core promotion (Hermes+Jira);
  actor identity validated (`created_by`, comment `author` exist there).
- **Agent-native validation:** Jan's direction (agent assignees, transition/error
  logging, work queue) mirrors what Hermes already does — kanban-pro generalizes it
  behind the canonical model instead of a harness-private schema. Containerized
  workers can't run the Hermes CLI (documented gap) — kanban-pro's MCP fixes that.

## 2026-07-05 — v1 core: augmenting layer + BaseAdapter + contract suite

- **Did:** built the adapter-structure plan's build-order steps 1–2 (38 tests green):
  - `adapters/_base.py` — `BaseAdapter`: whole port as `NotSupported` defaults, empty
    capabilities; thin remote adapters subclass and override only what's native.
  - `core/augment.py` — `AugmentingBackend(adapter, overlay)`: per-capability routing
    (native → adapter, polyfilled → overlay/enforcement, else `not_supported`),
    `fulfilments()` map. v1 slice: **WIP-limit enforcement** (Tier 1 — checked on
    create/move/add_placement into a column; skipped when the backend enforces
    natively; re-positioning within a full column allowed) and **comments/relations
    overlay polyfill** (Tier 2 — overlay rows keyed to backend ids; `delete_card`
    GCs them). WORKFLOW stays unavailable (flow-YAML pending); ARCHIVE polyfill +
    write-through + reconciliation-GC deferred (TODO).
  - `tests/contract_suite.py` — the shared behavioral suite; memory, native, and
    augmented-memory all inherit it (dedup of the copied scenarios). Native keeps its
    persistence-across-reopen test; `test_augment.py` adds a thin `StubRemote` proving
    gap-filling + honest fulfilment reporting.
  - Wiring: `config.build_backend` now returns the adapter wrapped in
    `AugmentingBackend` — interfaces call core, per the architecture. The MCP
    `capabilities` resource reports real fulfilments (wip_limits shows `polyfilled`).
- **Consequence:** WIP limits are now actually enforced for every profile — the first
  differentiator feature live.

## 2026-07-05 — Port expansion: Q14–Q17 implemented

- **Did:** implemented the morning's rulings across port + both adapters + core + MCP
  + tests + methods.md (25 tests green):
  - `add_placement` / `remove_placement` in the port and both store adapters (Q15);
    one placement per board; removing the last placement raises `conflict` (archive
    instead); `add_placement` verifies the target board exists.
  - `move_card` strict within-board (Q16): raises `not_found` if the card isn't on
    `to_board_id`; the silent placement-add is gone. Error message points at
    `add_placement`.
  - `core.delete_board_guarded` / `delete_column_guarded` (Q14, empty-only, live
    cards block; archived leftovers cascade on board delete). MCP delete tools route
    through them. Note: column→board lookup lives in core (the port has none).
  - `domain.apply_patch` — the single implementation of patch semantics incl. the
    Q17 `ext` shallow-merge (`None` removes a key); both adapters' six update methods
    now use it (was: whole-dict replace via `model_copy`).
- MCP surface: 25 tools (+`add_placement`, `remove_placement`).

## 2026-07-05 — Q13–Q17 ruled (delete guards, placements, move, identifiers, ext)

- **Q13:** guarded delete confirmed (archive → then delete); strict archive-only
  rejected — agent boards accumulate garbage, a deliberate two-step purge stays.
- **Q14:** `delete_board`/`delete_column` get **empty-only guards** (refuse while live
  cards remain; archived leftovers cascade on board delete). No board-archive ops —
  one core guard, no new port surface.
- **Q15:** `add_placement`/`remove_placement` join the port **now** (Jan's call over
  deferring) — multi-board membership becomes explicitly editable.
- **Q16 (+ identifier brainstorm):** `move_card` is **strict within-board** — never
  creates a placement (the silent-add quirk goes); cross-board = add/remove_placement.
  **Mount-qualified addressing** decided for multi-mount (`jira/TASK-001`); **no
  lineage-encoded ids** (provenance in link/ext, identity stable). **Human-readable
  card keys** (per-board `PRO-12` style) queued as own TODO item.
- **Q17:** patching `ext` = **shallow merge**, `null` removes a key (replace rejected —
  it would let any lazy client clobber other writers' keys and kanban-pro's own
  `kanban_pro.*` provenance metadata). Pinned in SPEC decision 1 + domain patch-model
  comment; adapters currently replace — fix queued.
- Implementation of Q14–Q17 queued in TODO ("Port expansion"); QUESTIONS.md is empty —
  all Q1–Q17 resolved.

## 2026-07-05 — v0 MVP: MCP server over the store adapters

- **Did:** built the v0 milestone — `kanban_pro/mcp/` (FastMCP, stdio): 23 tools (one
  per port op, schemas generated from the domain models) + resources
  (`kanban://capabilities` with per-capability fulfilment, `boards`, `board/{id}`,
  `card/{id}`). Entry: `kanban-pro-mcp [--profile]` / `python -m kanban_pro.mcp`.
  Verified end-to-end over a real stdio client session.
- **Decision:** seeded `core/` with `delete_card_guarded` (decision 7) — adapters purge
  unconditionally, the guard lives in core so no interface can bypass archive-first.
  MCP dispatches destructive ops through core from day one.
- **Decision:** canonical error classes carry a stable `code` (`not_found`, `conflict`,
  …); the MCP layer surfaces `"{code}: {message}"` tool errors. Tools carry MCP
  annotations (readOnly/destructive/idempotent hints) for harness UX.
- **Decision:** `config.py` registry implemented: profiles `default`→native (SQLite at
  `$KANBAN_PRO_DB` / XDG data dir), `native`, `memory`; `$KANBAN_PRO_PROFILE` selects.
  Profile files + secrets handling deferred to the first remote adapter.
- **Scope note:** idempotency keys (decision 8) intentionally NOT on the v0 tools — a
  required key without the core dedupe cache would be a false promise; both land in v1.
- **Queued (Jan, this session):** flow-YAML **force-transition** override (logged, never
  silent), **good logging** story, **smart Jira caching** (local cache + delta fetch by
  updated-since/hash), **monitoring HTTP server** flag — all in TODO.md.
- **Decision (Jan):** the `jira` adapter will be **MCP-backed** — kanban-pro connects as
  an MCP client to the Atlassian MCP when available, else errors with an install
  suggestion; raw REST only as targeted fallback. Details + caveats in TODO.
- **Research (background agent):** web survey suggests the concept combo (self-hosted
  backend-agnostic kanban proxy + capability polyfill/fulfilment + MCP-first +
  agent-safety semantics) has no direct prior art; nearest neighbors: Unified.to-style
  task APIs (SaaS, normalize-only), MCP mega-aggregators (Composio Rube), agent-native
  boards (Agent Kanban, Flux — worth a look for tool-design ideas), per-backend MCP
  servers (Atlassian/Linear). Differentiators confirmed: augmentation + fulfilment
  reporting, write-through polyfill, archive-first deletion, proxy-owned idempotency.

## 2026-07-05 — Docs unification & milestone rescope (review pass)

- **Did:** full doc↔doc / doc↔code consistency pass (Claude review, applied on Jan's OK).
- **Fixed drift:** README + AGENTS.md still described the superseded gated-surface,
  HTTP-first design → now match SPEC (augmenting proxy, MCP/CLI primary, interfaces call
  `core/`, never adapters). `Fulfilment` docstring in `ports/` corrected to
  write-through-first (was "overlay only"). SPEC's Column model now lists `category`
  (was only in code + research notes). methods.md "decision 7-bulk" mislabel fixed.
- **Decision — milestone rescope (Jan OK'd "basic but usable first"):** Roadmap split
  into v0 (MCP server over the native store — usable, no events/dedupe/augmenting) →
  v1 (Hermes + augmenting Tier 1 + idempotency keys + CLI) → v2 (change-log + pull feed
  + MCP notifications) → later (persistent webhook listener registry, content-hash
  dedupe, Tier 2). **Rationale:** decision 9's full push surface in v1 was
  product-sized plumbing before any real backend worked.
- **Decision:** idempotency keys required on ALL create/add ops (boards/columns
  included) — SPEC decision 8 aligned with methods.md, which already marked them.
- **Decision:** ordering = integer positions + periodic rebalancing (closed the stale
  "open question"; `Placement.position` was already an int).
- **Done earlier, now recorded:** domain models, wired port, `memory` adapter, `native`
  SQLite store (commits 8a0d340, 6ef1013, b9c1a4e) — removed from TODO.
- **Decision — Jira + local cross-board scope:** Jan wants a `jira` adapter alongside
  the local `native` board with cross-board copy/link/transition (pulls multi-mount
  forward). Ruled: **copy-once + provenance link first**, boards transition
  independently; mirrored transitions deferred until the v2 change-log exists; full
  two-way sync stays out of scope. Cross-mount links live in the overlay, keyed
  `(mount, card_id)`. → TODO "Jira adapter + local board".
- **Open → QUESTIONS.md Q13–Q17** (model gaps found in review): strict archive-only vs
  guarded delete; `delete_board`/`delete_column` guards; placement add/remove ops;
  `move_card` source disambiguation with >1 placement; `ext` patch replace-vs-merge.
  Also noted as port gaps: user lookup ops, archived-cards listing (methods.md
  "planned expansion").

## 2026-07-03 — Project Initialized

- **Decision:** Name `kanban-pro` — a backend-agnostic kanban proxy.
- **Decision:** Architecture = ports & adapters (hexagonal / anti-corruption layer).
  A canonical kanban model + a `KanbanBackend` port; each backend is a swappable
  adapter. **Rationale:** switching backend must be a config/adapter change, never a
  caller rewrite.
- **Decision:** Stack = Python 3.12+ / FastAPI / Pydantic v2 / httpx, uv-managed,
  ruff + mypy(strict) + pytest. **Rationale:** matches Hermes (Python, first adapter
  target) and the rest of the local tooling.
- **Decision:** Canonical **core + `ext` passthrough** rather than strict LCD or a
  union-of-everything model. **Rationale:** keep the common path clean while not
  discarding backend-specific richness. **Alternatives considered:** strict
  lowest-common-denominator (throws away Jira epics/sprints/custom fields);
  superset model (unusable, every backend implements a fraction).
- **Decision:** Adapters **declare capabilities**; core returns `501 Not Supported`
  instead of leaking opaque backend errors. **Rationale:** not every backend supports
  WIP limits / comments / reordering — make that explicit and queryable.
- **Decision:** Treat as a **personal/self-hosted tool** — skipped hiding AI-tooling
  files from git (Phase 8).
- **Note:** First real work = confirm Hermes kanban's API surface, then write the
  `hermes` adapter. A local/in-memory reference adapter is recommended first as the
  port's proving ground and test fixture.

## 2026-07-03 — Profile-gated surface & workflow-control roadmap

- **Decision:** The exposed API is **gated to the locked-in provider** — kanban-pro
  advertises only the ops the active provider supports, not a fixed superset. It's a
  *normalizing* proxy, not a lowest-common-denominator one. **Rationale:** full
  fidelity per backend. **Tradeoff accepted:** the surface changes per profile, in
  mild tension with "callers never change" — mitigated by the capability check +
  `GET /capabilities`. (Raised as a pushback; Jan chose fidelity over a frozen
  universal surface.)
- **Decision:** Provider chosen via **`--profile`** (`hermes` / `jira` / `default`),
  a named bundle of adapter + settings; env `KANBAN_PRO_PROFILE`. **Rationale:**
  callers pick a profile, not a code path.
- **Decision:** **v1 = Hermes parity** — support Hermes's full kanban method set
  first; other providers implement their subset and declare the rest unsupported.
- **Decision (roadmap):** **Workflow control via allowed transitions** — a later
  phase models permitted column→column transitions as a per-board state machine,
  declared by a `WORKFLOW` capability; `move_card` validated against it. Free-move
  stays the default for backends without a workflow.

---

## 2026-07-03 — Backend API research (15 products) + native store decided next

- **Did:** surveyed 15 kanban/tracker APIs (Jira, Linear, Asana, monday, ClickUp,
  Trello, GitHub Projects, GitLab, Notion, Kanboard, Wekan, Focalboard, Planka,
  Vikunja, Taiga) across auth, methods, workflow, relations, retry, webhooks/heartbeat,
  custom fields. Full writeup: `docs/research/kanban-backends.md`.
- **Decision:** **Native store is the next build**, sequenced after this research
  (before the Hermes adapter). References: Planka (schema + realtime), Vikunja
  (relations + WIP). It doubles as the port's reference/proving-ground.
- **Finding → design:** only Jira enforces workflow transitions server-side →
  kanban-pro's own transition/WIP enforcement is a differentiator, not LCD.
- **Finding → design:** `Column` gains a **category enum** (Linear's
  triage/backlog/unstarted/started/done/canceled) for portable "done-ness."
- **Decision:** card placement is a **`placements[]` set** of `{board_id, column_id,
  position}`, not a single `column_id` — one-card-one-column is violated by Asana/
  ClickUp/monday/GitLab/Jira. Single-board backends + native store use the degenerate
  one-entry case; `move_card` now takes `(board_id, column_id, position)`;
  `MULTI_BOARD_MEMBERSHIP` capability advertises >1 placement. (SPEC decision 4.)
- **Finding → design:** typed relations behind `RELATIONS` cap + `RelationKind` enum
  (modeled on Vikunja, inverse-paired). Expanded the `Capability` enum in `ports/`.
- **Finding → design:** no backend has idempotency keys and retry signals differ
  (Linear returns HTTP 400 not 429) → the proxy core owns normalized retry + create-
  dedupe + reconciliation polling + per-adapter keepalive/refresh (Jira 30-day webhook
  expiry, Asana 8h heartbeat) + a unified event surface for clients.

## 2026-07-03 — Augmenting proxy: polyfill backend gaps (supersedes gated surface)

- **Decision (supersedes decision 2's "gated surface"):** kanban-pro exposes the FULL
  canonical surface and **augments** the backend — delegate what the backend supports,
  **polyfill the rest from its own overlay store**, `not_supported` only when neither is
  possible. `GET /capabilities` reports each capability's `Fulfilment`
  (native/polyfilled/unavailable). Added the `Fulfilment` enum to `ports/`.
- **Rationale:** use everything Hermes offers, fill the gaps ourselves → a uniformly
  rich API regardless of backend richness.
- **Architecture:** `AugmentingBackend = adapter + overlay` decorator over the port; the
  **overlay is the native store** — so that build serves double duty (standalone backend
  + augmentation layer). Adapters stay thin and only declare NATIVE capabilities.
- **Tradeoff accepted:** polyfilled data lives only in kanban-pro → it becomes a
  **partial system of record** (invisible to the backend's own UI; overlay durability +
  orphan-GC reconciliation now matter; polyfilled semantics are shallow). Fine for a
  personal all-through-kanban-pro setup.
- **Polyfill tiers:** T1 pure enforcement (workflow transitions + WIP — no data split;
  where the workflow-control roadmap actually lands), T2 overlay data keyed to backend
  IDs (relations/custom-fields/comments), T3 hard (ordering/multi-board) last.

## 2026-07-03 — Interfaces are MCP-first + shell-first (harness-native)

- **Decision (SPEC decision 5):** primary consumers are agent harnesses, so kanban-pro is
  **MCP-first and shell-first**, not HTTP-first. MCP server exposes every canonical op as a
  tool ("skill") + the active provider's Capability/Fulfilment as a resource → any harness
  (Hermes, Claude Code, Codex, OpenCode, GPT, …) introspects skills and calls them with no
  bespoke integration. CLI covers shell-first harnesses; HTTP is secondary. All three are
  thin layers over one `core/` service — no drift.
- **Rationale:** "every known harness should natively understand the kanban" (user). MCP +
  shell are the universal harness interfaces; a per-harness client list doesn't scale.
- **Resolves Q1** (the Hermes/openclaw/Claude/GPT list generalizes to all harnesses).
  Added `core/`, `mcp/`, `cli/` to the project structure.

## Template for future entries

## YYYY-MM-DD — {title}

- **Decision:** {what was decided}
- **Rationale:** {why}
- **Alternatives considered:** {what else was on the table}
