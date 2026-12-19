# Plan — rest mode: "Good night" / "Good morning" + a scheduler

Status: **PROPOSED — awaiting sign-off.** Nothing here has been executed. Design settled
with Jan in conversation 2026-07-18; this doc is the hand-off for the engineer to plan
the build.

## What was asked

> "i need a good night button and good morning button and scheduler"

Refined in conversation to:

- **Good night** — stop *new* agent work on the board; **let running work drain
  gracefully** (in-flight cards finish, no lease-yanking, no kill).
- **Good morning** — resume normal dispatch.
- **Scheduler** — do the above automatically on a daily clock (e.g. sleep 23:00, wake
  07:00), with the buttons as manual overrides.

## Can kanban-pro manage this alone? — Yes.

The feature only needs to control one thing: *can a new card start being worked?* In this
system there is exactly one mandatory gate for that — **`claim_card`**. The protocol is
claim-first (the MCP server's own instructions: *"claim before you touch anything; the
lease is atomic; if it fails, another agent owns it"*), `list_work` hides leased cards,
and nothing may legitimately start a card without the lease. That gate lives in
`RecordingBackend` (`core/recording.py`), which **every** connection passes through — UI,
dispatcher, and every agent.

So a sleeping board that (a) returns an empty `list_work` and (b) refuses `claim_card`
means **no new work can start, no matter who asks**, while **running work drains** because
existing leases and `heartbeat_claim` are left untouched. That is the whole feature,
enforced by the board itself. The board cannot `kill -9` a detached process — and "let
running gracefully" says we explicitly don't want that — so nothing here needs the
dispatcher for correctness.

## The dispatcher-thrash concern, and the design that defuses it

Failure mode raised in review: a push-based dispatcher that already picked a card and
hammers `claim_card` on it could bounce off the refusal every poll cycle.

- A dispatcher driving off **`list_work`** (the documented entry point) sees an **empty
  queue** and simply idles — no thrash. This is the intended path.
- The thrash only appears if the dispatcher bypasses `list_work` and retries specific
  cards. It is poll-rate bounded (not a hot loop), but the *dangerous* version is a naive
  dispatcher that **counts each bounce as a card failure** and exhausts a card's
  retry/fix-cycle budget overnight — marking good cards dead by morning.

Design that defuses it, baked in from the start:

1. **`claim_card` on a sleeping board fails with a distinct, typed `board_resting`
   error** carrying the wake time (`"asleep until 07:00"`) — **not** the generic
   "already claimed by another." That one distinction lets a consumer tell "back off
   until morning" apart from "I lost the race for this card."
2. **The refusal is not a card-level event.** Nothing enters the change-log as a card
   outcome, so no retry/fix-cycle counter moves. A back-off signal must never be
   mis-recorded as a failure.
3. **The board publishes the wake time** in `board.ext` (readable via `get_board`), so a
   dispatcher can sleep *precisely until* `wake_at` instead of polling into a wall.

Net: the board manages the guarantee on its own, and also hands the dispatcher exactly
what it needs to pause cleanly. A dispatcher that honors `board_resting` backs off; one
that doesn't, in the worst case, wastes a few spawns per cycle but — as long as it does
not treat a typed `board_resting` as a card failure — corrupts nothing.

## State model (per board, in `board.ext`)

Key: `board.ext["kanban_pro.rest"]`.

```jsonc
{
  "schedule": {                 // null ⇒ no recurring schedule
    "sleep_at": "23:00",        // local wall-clock, HH:MM
    "wake_at":  "07:00",
    "tz":       "Europe/Prague",// IANA; default = server localtime
    "enabled":  true
  },
  "override": {                 // null ⇒ follow the schedule (or awake if none)
    "state": "asleep",          // "asleep" | "awake"
    "until": "2026-07-19T07:00:00+02:00", // when the override auto-expires; null = hold
    "by":    "human:jan",
    "since": "2026-07-18T21:04:00+02:00"
  }
}
```

Per-board (Jan's setup is effectively one board; the buttons act on the viewed board).
It rides the existing `ext` shallow-merge patch semantics — no schema migration.

## Effective state — `core/rest.py`

One pure helper, no daemon:

```
effective_state(board, now) -> RestStatus{ asleep: bool, wake_at: datetime|None, reason }
```

- `base` = the scheduled state at `now` (inside `[sleep_at, wake_at)` in `tz` ⇒ asleep;
  no schedule or disabled ⇒ awake). Handle the wrap-past-midnight window.
- If `override` is present and not expired (`until is None or now < until`) ⇒ `override.state`
  wins over `base`.
- **Buttons set an override that holds until the schedule next disagrees.** "Good night"
  ⇒ `override.state = asleep`, `until = next wake_at` (or `null` if no schedule) — so it
  auto-wakes in the morning. "Good morning" ⇒ `awake`, `until = next sleep_at`. This is
  the thermostat "hold" pattern and is why **no cron/daemon is needed**: the state is a
  pure function of clock + stored config, computed at each read.

`wake_at` in `RestStatus` is the concrete timestamp the board is asleep until (for the
typed error and the dispatcher back-off).

## Enforcement — `core/recording.py` (the single choke point)

- **`claim_card`** — if the card's board is asleep, raise `Conflict`/typed
  `board_resting` carrying `wake_at`, **before** taking the lease. Do **not** `_record`
  anything (no card event → no retry burn).
- **`list_work`** — skip cards whose board is asleep (they're not "workable" right now).
  Keep it cheap: compute `effective_state` once per board in the existing per-board loop.
- **`heartbeat_claim` — untouched.** This is what makes running work drain gracefully.
- **`release_claim` — untouched.** In-flight cards release normally as they finish.

Add a `board_resting` error type in `ports/` with an HTTP status mapping in the API's
`_STATUS` table (409 or a dedicated 425 "Too Early" — engineer's call).

## Surface

**API (`api/__init__.py`)** — for the UI buttons + scheduler:

| Method | Route | Does |
| --- | --- | --- |
| `POST` | `/api/boards/{id}/rest/sleep` | Good night — set asleep override |
| `POST` | `/api/boards/{id}/rest/wake` | Good morning — set awake override |
| `POST` | `/api/boards/{id}/rest/auto` | Clear override — follow schedule |
| `PUT`  | `/api/boards/{id}/rest/schedule` | Set `{sleep_at, wake_at, tz, enabled}` |
| `GET`  | `/api/boards/{id}/rest` | Current `RestStatus` + stored config (banner + poll) |

**UI (`board.html`)** — a Good night / Good morning toggle, a small schedule editor
(two time inputs + tz + enable), and a persistent banner when asleep:
*"Board is sleeping 😴 — wakes 07:00"*. Reuse the existing fetch/router patterns.

**MCP tools (`mcp/__init__.py`)** — so orchestrator agents and any scheduler can drive
it, and so the sleep state is legible to the dispatcher:

- `rest_board(board_id, action: "sleep"|"wake"|"auto")`
- `set_rest_schedule(board_id, sleep_at, wake_at, tz, enabled)`
- Current state is already reachable via `get_board` (it returns `ext`); optionally a
  thin `get_rest(board_id) -> RestStatus` for convenience.

**Change-log** — record `rest.slept` / `rest.woke` / `rest.scheduled` (board-level
events, carrying actor + wake time) so the UI banner and any notifier react. These are
board events, **never** card events.

## Dispatcher contract (optional polish, separate repo)

kanban-dispatcher, if/when updated, should: (1) read `get_board`/`get_rest`, and if
asleep, **pause its loop until `wake_at`** instead of polling; (2) treat a
`board_resting` claim error as **back-off, never a card failure**. Neither is required
for correctness — the board already guarantees no new work — they only save wasted
spawns and keep logs clean.

## Files to touch

- `kanban_pro/core/rest.py` — **new**: state model + `effective_state`.
- `kanban_pro/core/recording.py` — enforce in `claim_card` + `list_work`.
- `kanban_pro/ports/__init__.py` — `board_resting` error type.
- `kanban_pro/api/__init__.py` — 5 routes + `_STATUS` mapping.
- `kanban_pro/api/board.html` — buttons, schedule editor, banner.
- `kanban_pro/mcp/__init__.py` — `rest_board`, `set_rest_schedule` (+ optional `get_rest`).
- `.claude/skills` (kanban-worker) — teach the `board_resting` back-off (out-of-repo).
- Tests: `tests/` — effective_state windows (incl. midnight wrap + override expiry),
  claim refusal while asleep, `list_work` emptiness, heartbeat/release untouched.
- `JOURNAL.md` — dated entry on merge.

## Out of scope

- Force-killing detached/running agent processes — belongs to kanban-dispatcher, and
  "let running gracefully" says we don't want it here.
- A global (cross-board) switch — per-board is the model; revisit only if multiple live
  boards ever need one lever.

## Open decisions for the engineer

1. HTTP status for `board_resting` — 409 vs 425.
2. Default `tz` source — server localtime vs a config value vs required on the schedule.
3. Whether `list_work` should *hide* sleeping-board cards (proposed) or *return them
   marked non-claimable* (louder in the UI, more payload).
