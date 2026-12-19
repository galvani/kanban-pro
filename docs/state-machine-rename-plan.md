# Plan — rename "flow" → "state machine" (terminology + code + docs)

Status: **SUPERSEDED 2026-07-18.** The docs half is done; the code half was replaced by a
better target. Kept as the record of how the decision was reached — do not execute it as
written.

**What changed.** This plan's premise was that "flow" is too vague and should become "state
machine" everywhere. Analysis of the actual tool surface found a sharper defect: `set_flow`
(replace the whole map) and `set_transitions` (set one lane's out-edges) are the same
operation at two granularities, named as if they were different concepts. Renaming to
`set_state_machine` preserves that ambiguity and only adds words. The agreed end state
instead uses **`transitions`** for identifiers and keeps **"state machine"** for prose.
See [SPEC.md § Terminology](../SPEC.md#terminology) for the decision and the migration table.

Three further departures from this document:

- **Option 1 (deprecation aliases) is rejected**, not deferred. The consumers are LLM
  agents; two names for one operation with no canonical marker doubles disambiguation on
  every call. When the code lands it lands as a hard cut.
- **No `0.1.0` bump and no `v0.0.1` tag** were needed — the executed half is docs-only, and
  docs do not earn a version.
- **`docs/flow-in-db-plan.md` is NOT renamed** (this plan's docs list said to). It is named
  after a real shipped branch, `JOURNAL.md` links to it, and it is a historical record.

**Still open:** the code rename itself. Nothing in `kanban_pro/` has been touched.

## Why

kanban-pro is *presented* as a kanban board, but at the engine level it stopped being
kanban a while ago. A pure kanban board is a passive signalling surface: a card has no
"legal" destination, you drag anywhere. This system **enforces legal transitions**
(`list_transitions`, audited `force`), **gates advancement on `checks`**, and has an
external **dispatcher that routes work to agents by lane**. That is a *state machine +
a leased work-queue + a routing orchestrator + quality gates* — a workflow engine
wearing a kanban skin.

The trigger was concrete: the drag interaction hid the legal target lanes, so you
couldn't drop a card onto a state the machine allows. Fixing that only made sense once
we admitted the transitions — not the lanes — are the real structure. This rename makes
the code and docs say what the thing actually is.

The word "kanban" is **kept for the UI and the product name** — the shared, observable,
intervenable board is a genuine kanban property and worth the word. What changes is the
*engine* vocabulary: `flow` → `state machine`.

## Naming map

| Concept today | New term | Layer |
| --- | --- | --- |
| flow scheme | **state machine** | concept / prose |
| `class Flow`, `BoardFlow`, `flow.py` | `StateMachine`, `state_machine.py` | code (internal) |
| a board's `flow` field | `state_machine` | model / wire |
| column / lane | **state** (prose only; API field stays `column`) | prose |
| legal transition / edge | **transition** (kept — already accurate) | — |
| `checks` gating advancement | **gate** (prose; API stays `checks`) | prose |
| the dispatcher | **orchestrator** (prose, in the *dispatcher* repo) | prose |
| claim / heartbeat / lease | **work-queue lease w/ visibility timeout** (prose) | prose |

**Deliberately NOT renamed** (rename here is over-reach / pure churn / wire breakage):

- **`scheme`** (`resolved_scheme`, `SCHEME_EXT_KEY`, `ext["kanban_pro.scheme"]`). "Scheme"
  already reads as *"which state machine applies"*; it is not the word "flow".
- **The config filename** `~/.config/kanban-pro/flows-default.yaml` and the on-card key
  `ext["kanban_pro.flow"]` — renaming these strands existing user config and existing
  cards. Rename the Python identifiers; keep the on-disk / on-card keys (or migrate — see
  Scope).

## Blast radius — three tiers

`flow` spans ~681 occurrences across three tiers with very different risk. Two of them
cross into **kanban-dispatcher**, a *separate project* that imports `TransitionInfo` and
calls `list_transitions` by literal string.

**Tier A — internal names (safe, no wire impact).** `core/flow.py`, `class Flow`,
`BoardFlow`, logger `"kanban_pro.flow"`, `.flowBtn` CSS class, local vars, docstrings,
comments. Pure local rename. The bulk of the hits.

**Tier B — persisted / wire data (breaking if renamed naively).**
- `Board.flow` field (`domain/__init__.py:263`) → serialized to DB + `/api/boards/{id}`.
- `ext["kanban_pro.flow"]` inline key (stored on cards).
- `TransitionInfo.resolved_scheme` / `source: "flow"|"free-roam"` string values —
  consumed by `board.html` and by kanban-dispatcher's `models.py`.

**Tier C — public MCP tool names (breaking across the ecosystem).** `list_flows`,
`set_flow`, `clear_flow` (`list_transitions`/`set_transitions` don't contain "flow"). The
dispatcher calls tools by string; the `kanban-worker` / `kanban-orchestrator` /
`kanban-retro` skills name them in prose; the user's own `~/.claude/CLAUDE.box.md`
documents `list_flows` / `set_flow`.

## Scope — THE decision to confirm

The blocking choice is how far the rename reaches into the public/wire surface shared
with the dispatcher and the skills.

- **Option 1 — Additive / back-compat (recommended for a LIVE system).** Rename all
  internals + docs. Add new state-machine-named tools; keep `list_flows`/`set_flow`/
  `clear_flow` as **deprecated aliases**. Keep persisted keys, `resolved_scheme`, and the
  config filename. **Zero downtime** — the running dispatcher and skills keep working and
  migrate on their own schedule. Semver: a pre-1.0 **minor** (`0.1.0`); alias removal is a
  later minor. Chosen because there is live work on the board right now (a reviewer is
  mid-run) and a hard break stops the dispatcher until it is updated in lockstep.

- **Option 2 — Hard rename, coordinated.** Rename everything incl. tool names + wire keys;
  DB migration for `ext` keys; config-file rename with fallback; update kanban-dispatcher
  in the same window. Cleanest end-state, no alias cruft — but a breaking cut that stops
  the dispatcher mid-flight until both repos + skills land together. Still `0.1.0` pre-1.0.

- **Option 3 — Docs + internals only.** Rename the concept in internals and ALL docs, but
  leave the public tool names and every wire key exactly as-is (stable API). Least churn,
  but the surface agents see keeps the word "flow" — terminology only half-changed.

**Recommendation: Option 1.** Live system → no-downtime path wins; pre-1.0 lets us drop
the aliases cheaply in a follow-up once the dispatcher and skills are updated.

## Versioning & tagging

- Project is at **`0.0.1`, pre-1.0.0, with no tags**. Under semver + this repo's own
  CHANGELOG policy, breaking the tool surface pre-1.0 does **not** require a major bump.
  The correct bump for this rename is **`0.1.0`** (minor), NOT 1.0.0. 1.0.0 would falsely
  promise API stability the tool surface isn't ready to give.
- **Restore point:** tag the current baseline **`v0.0.1`** *before* the rename. This is
  also the project's first tag.
- The uncommitted drag/ghost-lane change should be **committed first** so `v0.0.1` is a
  clean, meaningful checkpoint (finished, separate feature — not rename work).

## Cross-project coordination (kanban-dispatcher)

Separate repo (`~/workspace/kanban-dispatcher`). Shared contract: `TransitionInfo`
(imported), `list_transitions` (called by string), the `card.moved` event, `ext` keys.
- Under Option 1, kanban-dispatcher needs **no immediate change** — old aliases keep it
  running; it adopts the new names on its own schedule as its **own commit in that repo**.
- A matching terminology note (dispatcher = **orchestrator** over kanban-pro's state
  machine) goes in the dispatcher's `SPEC.md`/`README.md` — again, its own change.

## Docs to write / change (kanban-pro)

- New **Terminology / mental-model** section in `SPEC.md` — the "kanban board UI over a
  state-machine + leased work-queue + gates" framing and the naming table above.
- Concept find-and-replace across `README.md`, `docs/methods.md`, `docs/configuration.md`,
  `docs/internals.md`, `AGENTS.md`.
- Rename `docs/flow-in-db-plan.md` → `docs/state-machine-in-db-plan.md`.
- Dated `JOURNAL.md` entry (the reasoning, the kanban-vs-workflow framing, why `scheme`
  and the config filename were kept) + a `CHANGELOG.md` `0.1.0` entry.
- Rename `tests/test_flow.py` → `tests/test_state_machine.py`.

## Execution sequence (once scope is confirmed)

1. Commit the drag/ghost-lane change (separate, finished).
2. Tag `v0.0.1` on that commit — the restore point.
3. Tier A internal rename: `flow.py` → `state_machine.py`, `class Flow`/`BoardFlow` →
   `StateMachine`, logger, vars, comments. Run tests green.
4. Tier C (Option 1): add new tool names; register old ones as deprecated aliases.
5. Tier B: rename the Python `Board.flow` identifier while keeping the serialized key
   backward-compatible (alias on (de)serialization); leave `scheme`/`ext` keys as-is.
6. Docs pass (section above).
7. Bump `pyproject.toml` → `0.1.0`; CHANGELOG + JOURNAL entries.
8. Full test run + lint/format changed files. Manual smoke of the board UI + one dispatch.
9. kanban-dispatcher terminology note — separate commit in that repo.

## Rollback

`git reset --hard v0.0.1` returns to the pre-rename baseline; the tag is the safety net.

## Open decisions

1. **Scope** — Option 1 / 2 / 3 (recommended: 1).
2. **Version label** — confirm `0.1.0` (recommended) vs your "major" 1.0.0.
3. **OK to commit the uncommitted drag change** before tagging `v0.0.1`?
