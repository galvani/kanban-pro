"""What Jan owes Jira: verde's worklog service (human time) reconciled against Jira's own
record (codehost-pro's CLI), per ticket, over a trailing window.

Two clocks, never blended: `worklog-pro` knows when a human was active on a ticket;
`codehost-pro` knows what Jira already has. Only `kind: "ticket"` time is payable — a
person tracked against a repo with no ticket, or against nothing at all, is shown for
honesty but never counted as owed. This module computes a PROPOSAL, never a claim of
what happened: the actual Jira write happens in `log_work`, on Jan's click.

Proposal rule (Jan's, overriding the naive max(estimate, tracked)):
  base = the Jira estimate if it has one, else our own card estimate, else nothing.
  tracked <= base            -> propose the full base (round up costs Jan nothing there).
  tracked >  base             -> no default: two options, "estimate" and "actual"
                                  (tracked, rounded up to 15), Jan must pick or type one.
  no base at all              -> propose tracked, rounded up to 15.
  Either way, subtract what Jira already has on the ticket (all time, everyone); <= 0
  means nothing is owed.

A ticket whose Jira summary opens with `[OTHER-KEY]` is Jan's copy of OTHER-KEY (the
customer's tracker is read-only): the two are one row under the copy, and the log goes there.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

WORKLOG_URL_ENV = "KANBAN_WORKLOG_URL"
WORKLOG_URL_DEFAULT = "http://127.0.0.1:8786"
CODEHOST_CLI_ENV = "KANBAN_CODEHOST_CLI"
CODEHOST_CLI_DEFAULT = str(
    Path.home() / "platform" / "codehost-pro" / ".venv" / "bin" / "codehost-pro"
)


class DayBucket(BaseModel):
    """One column of the day strip."""

    date: str
    ticket_minutes: int = 0
    unlogged_minutes: int = 0
    project_minutes: int = 0
    unattributed_minutes: int = 0
    logged_minutes: int = 0
    #: the worklog service holds an approval of this day's tiling — what the board's HUMAN
    #: clock counts; an unconfirmed day shows here and nowhere else
    confirmed: bool = False
    tickets: dict[str, int] = Field(default_factory=dict)
    projects: dict[str, int] = Field(default_factory=dict)


class DecisionOptions(BaseModel):
    """Tracked time ran past the estimate: Jan picks, nothing is proposed for him.

    Each side carries its TOTAL (the estimate itself, or tracked rounded up) and the DELTA
    that total would actually add once what's already logged is subtracted — a delta of 0
    means picking that option logs nothing (it renders as "keep <logged> (already logged)",
    never as a choice with a 0/near-0 label)."""

    estimate_total_minutes: int
    estimate_delta_minutes: int
    actual_total_minutes: int
    actual_delta_minutes: int
    logged_total_minutes: int
    date: str


class CardState(BaseModel):
    """A kanban card carrying the ticket's key: where its work stands on the board."""

    id: str
    board: str
    lane: str
    #: the lane's category (unstarted | started | done | canceled | ...)
    category: str
    #: an agent holds the card's lease right now
    running: bool = False
    #: no parent on its board: the ticket's own card, not a [BUILD]/[FIX] child
    root: bool = True
    #: its board is a customer work board (`kanban_pro.kind: customer`)
    customer: bool = False


class MyWorklog(BaseModel):
    """One day of Jan's own worklog on a ticket, as Jira holds it."""

    date: str
    minutes: int
    comment: str = ""


class TicketProposal(BaseModel):
    minutes: int
    date: str


class TicketRow(BaseModel):
    key: str
    site: str | None = None
    summary: str = ""
    url: str | None = None
    status_category: str | None = None
    jira_estimate_minutes: int | None = None
    our_estimate_minutes: int | None = None
    tracked_minutes: int = 0
    agent_minutes: int = 0
    over_estimate: bool = False
    jira_minutes_window: int = 0
    jira_minutes_total: int | None = None
    proposal: TicketProposal | None = None
    decision: DecisionOptions | None = None
    needs_decision: bool = False
    not_whitelisted: bool = False
    #: Jira returned nothing for a whitelisted key (not_found, unavailable, ...): not loggable
    jira_unread: str | None = None
    #: Jira's status name ("In Progress", "Test DEV"); `status_category` is its bucket
    jira_status: str | None = None
    cards: list[CardState] = Field(default_factory=list)
    #: Jan's worklogs on this ticket inside the window, one per day — what an adjustment edits
    my_worklogs: list[MyWorklog] = Field(default_factory=list)
    fully_logged: bool = False
    mirrors: list[str] = Field(default_factory=list)
    #: Jan's human time on the ticket since tracking began, confirmed or not — what the audit
    #: tab's "done" bar shows, and what `jan_logged_minutes` is judged against
    tracked_all_minutes: int | None = None
    #: Jan's OWN Jira worklogs on this ticket dated on/after tracking start — never someone
    #: else's, never anything logged before tracking existed. The audit tab's "logged" bar.
    jan_logged_minutes: int = 0
    #: Jan logged this ticket in Jira before tracking began, so tracked time here cannot be
    #: judged against an estimate for it
    started_before_tracking: bool = False
    #: matches | logged_more | logged_less | not_tracked | before_tracking; None while Jira
    #: is unread or nothing is logged or tracked at all
    log_verdict: str | None = None
    log_low_minutes: int | None = None
    log_high_minutes: int | None = None
    #: the day Jan chose not to log what the ticket had then; None when he never did
    skipped_on: str | None = None
    #: nothing tracked since that choice, so nothing is proposed
    skipped: bool = False


class OverdueDay(BaseModel):
    """A day whose ticket time is still not in Jira past Jan's logging deadline."""

    date: str
    minutes: int


class WorklogSummary(BaseModel):
    days_requested: int
    since: str
    until: str
    owed_minutes: int
    needs_decision_count: int
    tracked_ticket_minutes: int
    logged_minutes: int
    days: list[DayBucket]
    tickets: list[TicketRow]
    #: set when codehost-pro's `my-worklogs` itself refused (not_whitelisted | invalid_window |
    #: unavailable) — every ticket row still degrades gracefully, this is only for a banner.
    jira_error: str | None = None
    #: the earliest day with any tracked minute, across every ticket; None until something has
    #: ever been tracked. What the audit tab judges "logged" and "done" against, on both sides.
    tracking_start: str | None = None
    #: the deadline these were judged by (days after the work); 0 = no deadline set
    due_days: int = 0
    overdue: list[OverdueDay] = Field(default_factory=list)


_MIRROR_RE = re.compile(r"^\s*\[([A-Z][A-Z0-9]+-\d+)\]")


def mirror_pairs(summaries: Mapping[str, str]) -> dict[str, str]:
    """original key -> the key of the ticket that mirrors it, read off `[KEY] ...` summaries."""
    pairs: dict[str, str] = {}
    for key, summary in summaries.items():
        m = _MIRROR_RE.match(summary or "")
        if m and m.group(1) != key:
            pairs[m.group(1)] = key
    return pairs


def round_up_15(minutes: float) -> int:
    if minutes <= 0:
        return 0
    return int(math.ceil(minutes / 15.0)) * 15


def _fetch_day(worklog_url: str, day: str) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(f"{worklog_url}/day?date={day}", timeout=1.0) as resp:
            data: dict[str, Any] = json.loads(resp.read().decode())
            return data
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


def confirm_day(worklog_url: str, day: str) -> dict[str, Any]:
    """Approve `day`'s derived tiling on the worklog service. Raises on any failure."""
    req = urllib.request.Request(
        f"{worklog_url}/confirm",
        data=json.dumps({"date": day}).encode(),
        headers={"content-type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        data: dict[str, Any] = json.loads(resp.read().decode())
        return data


#: how far back "since tracking began" reaches — the worklog service is younger than this
ALL_TIME_DAYS = 180
_ALL_TIME_TTL_S = 300.0
_all_time_cache: dict[str, tuple[float, dict[str, int]]] = {}


_all_time_days_cache: dict[str, tuple[float, list[DayBucket]]] = {}


async def all_time_day_buckets(worklog_url: str) -> list[DayBucket]:
    """The last ALL_TIME_DAYS of day buckets, oldest first, cached on the same TTL as
    `tracked_all_time`. What `tracking_start` and `tracked_all_time` are both derived from."""
    hit = _all_time_days_cache.get(worklog_url)
    if hit and time.monotonic() - hit[0] < _ALL_TIME_TTL_S:
        return hit[1]
    dates = window_dates(ALL_TIME_DAYS)
    days = build_days(dates, await fetch_days(worklog_url, dates))
    _all_time_days_cache[worklog_url] = (time.monotonic(), days)
    return days


async def tracked_all_time(worklog_url: str) -> dict[str, int]:
    """Jan's tracked minutes per ticket over the last ALL_TIME_DAYS, confirmed or not. Read
    day by day: the service's per-ticket summary re-derives every day on each call and takes
    tens of seconds, a day read takes milliseconds."""
    hit = _all_time_cache.get(worklog_url)
    if hit and time.monotonic() - hit[0] < _ALL_TIME_TTL_S:
        return hit[1]
    days = await all_time_day_buckets(worklog_url)
    totals = {k: minutes for k, (minutes, _) in tracked_by_ticket(days).items()}
    _all_time_cache[worklog_url] = (time.monotonic(), totals)
    return totals


def tracking_start(day_buckets: Sequence[DayBucket]) -> str | None:
    """The earliest day with any tracked minutes, given `day_buckets` oldest -> newest. None
    until something has ever been tracked."""
    for bucket in day_buckets:
        if bucket.tickets:
            return bucket.date
    return None


#: logged within this many minutes of the rule's bounds still fits — Jira rounds to quarters
LOG_SLACK_MINUTES = 15


def log_verdict(
    *,
    jira_estimate: int | None,
    our_estimate: int | None,
    tracked: int,
    jan_logged: int,
    logged_total: int | None,
    started_before_tracking: bool = False,
) -> tuple[str | None, int | None, int | None]:
    """-> (matches | logged_more | logged_less | not_tracked | before_tracking | None, low,
    high): Jan's OWN Jira worklogs since tracking began (`jan_logged`) against his own tracked
    time over the same period (`tracked`) — never Jira's everyone-all-time total, which is
    only `logged_total`'s job here: it says whether Jira was read at all.

    A ticket with nothing tracked here is never "over" or "under" — tracking cannot see
    meetings and overhead — and neither is one Jan started logging before tracking began:
    `started_before_tracking` takes both out of the estimate-range comparison entirely."""
    if logged_total is None:
        return None, None, None
    if tracked == 0:
        if jan_logged > 0 or logged_total > 0:
            return "not_tracked", None, None
        return None, None, None
    if started_before_tracking:
        return "before_tracking", None, None
    base = jira_estimate if jira_estimate else our_estimate
    if base is None:
        low = high = round_up_15(tracked)
    elif tracked <= base:
        low = high = base
    else:
        low, high = base, round_up_15(tracked)
    if jan_logged > high + LOG_SLACK_MINUTES:
        return "logged_more", low, high
    if jan_logged < low - LOG_SLACK_MINUTES:
        return "logged_less", low, high
    return "matches", low, high


async def fetch_days(worklog_url: str, days: list[str]) -> dict[str, dict[str, Any] | None]:
    results = await asyncio.gather(*(asyncio.to_thread(_fetch_day, worklog_url, d) for d in days))
    return dict(zip(days, results, strict=True))


async def run_codehost_cli(args: list[str]) -> tuple[int, str, str]:
    """Run the codehost-pro CLI — only the worklog WRITE (`log-work`) goes through it."""
    cli = os.environ.get(CODEHOST_CLI_ENV, CODEHOST_CLI_DEFAULT)
    try:
        proc = await asyncio.create_subprocess_exec(
            cli,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return 127, "", json.dumps({"error": "unavailable", "reason": "codehost-pro CLI not found"})
    out, err = await proc.communicate()
    return proc.returncode or 0, out.decode(), err.decode()


def _estimate_total_min(estimate: object) -> int | None:
    """`effort.total_min` off an already-canonicalized `work_report.estimate` (see
    `core.work_report.canonical_estimate`, applied at write time — this only reads)."""
    if not isinstance(estimate, Mapping):
        return None
    effort = estimate.get("effort")
    if not isinstance(effort, Mapping):
        return None
    total = effort.get("total_min")
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        return None
    return int(total)


def ticket_estimate_minutes(
    card_ext: Mapping[str, Any], parent_exts: Sequence[Mapping[str, Any]]
) -> int | None:
    """Our agreed estimate for a card, falling back to a parent's — same rule the situation
    page's `spEstimateSource` reads client-side."""
    own = _estimate_total_min(((card_ext or {}).get("work_report") or {}).get("estimate"))
    if own is not None:
        return own
    for parent in parent_exts:
        est = _estimate_total_min(((parent or {}).get("work_report") or {}).get("estimate"))
        if est is not None:
            return est
    return None


def agent_minutes_for_sessions(sessions: Sequence[Mapping[str, Any]]) -> int:
    total_s = 0.0
    for sess in sessions:
        secs = sess.get("seconds_total")
        if isinstance(secs, bool) or not isinstance(secs, (int, float)) or secs <= 0:
            continue
        total_s += float(secs)
    return int(total_s / 60.0)


def window_dates(days: int) -> list[str]:
    days = max(1, min(62, days))
    today = date.today()
    return [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]


def build_days(dates: list[str], raw_days: Mapping[str, dict[str, Any] | None]) -> list[DayBucket]:
    out: list[DayBucket] = []
    for d in dates:
        raw = raw_days.get(d)
        bucket = DayBucket(date=d, confirmed=bool(isinstance(raw, dict) and raw.get("confirmed")))
        for entry in (raw or {}).get("entries", []) if isinstance(raw, dict) else []:
            kind = entry.get("kind")
            minutes = entry.get("minutes")
            if isinstance(minutes, bool) or not isinstance(minutes, (int, float)):
                continue
            minutes = int(minutes)
            if kind == "gap" or minutes <= 0:
                continue
            if kind == "ticket":
                key = str(entry.get("ticket") or "")
                bucket.ticket_minutes += minutes
                if key:
                    bucket.tickets[key] = bucket.tickets.get(key, 0) + minutes
            elif kind == "project":
                proj = str(entry.get("project") or "unnamed")
                bucket.project_minutes += minutes
                bucket.projects[proj] = bucket.projects.get(proj, 0) + minutes
            elif kind == "unattributed":
                bucket.unattributed_minutes += minutes
        out.append(bucket)
    return out


def tracked_by_ticket(days: list[DayBucket]) -> dict[str, tuple[int, str]]:
    """ticket key -> (total tracked minutes in window, last date with time on it).

    `days` iterates oldest -> newest, so the last write for a key is its last active date.
    """
    out: dict[str, tuple[int, str]] = {}
    for bucket in days:
        for key, minutes in bucket.tickets.items():
            prev = out.get(key)
            total = (prev[0] if prev else 0) + minutes
            out[key] = (total, bucket.date)
    return out


def parse_my_worklogs(stdout: str) -> dict[str, Any]:
    try:
        data = json.loads(stdout)
    except ValueError:
        return {"rows": [], "tickets": [], "totals_by_day": {}}
    if not isinstance(data, dict):
        return {"rows": [], "tickets": [], "totals_by_day": {}}
    return data


def apply_logged_marker(days: list[DayBucket], totals_by_day: Mapping[str, Any]) -> None:
    for bucket in days:
        raw = totals_by_day.get(bucket.date)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            bucket.logged_minutes = int(raw)


def mark_unlogged_segment(days: list[DayBucket]) -> None:
    """The strip's highlighted segment: today's ticket-bound minutes not covered by today's
    Jira total — an approximation (a worklog need not land the same day it was worked), but
    the honest one available without a per-ticket-per-day ledger from Jira."""
    for bucket in days:
        bucket.unlogged_minutes = max(bucket.ticket_minutes - bucket.logged_minutes, 0)


def build_proposal(
    *,
    jira_estimate: int | None,
    our_estimate: int | None,
    tracked: int,
    already_logged: int,
    last_date: str,
) -> tuple[TicketProposal | None, DecisionOptions | None, bool]:
    """-> (proposal, decision, fully_logged). Exactly one of proposal/decision is set unless
    fully_logged, in which case both are None.

    `already_logged` is the TICKET'S OWN total — everyone, all time — not a window slice: the
    estimate is for the ticket as a whole, so a ticket logged out before this window opened
    must not be proposed again (callers fall back to Jan's in-window minutes only when Jira
    carries no ticket-wide total at all — see `api.worklog_summary`)."""
    base = jira_estimate if jira_estimate else our_estimate  # 0 means "Jira has none"
    if base is not None and tracked > base:
        actual_total = round_up_15(tracked)
        est_delta = max(base - already_logged, 0)
        actual_delta = max(actual_total - already_logged, 0)
        if est_delta <= 0 and actual_delta <= 0:
            return None, None, True
        decision = DecisionOptions(
            estimate_total_minutes=base,
            estimate_delta_minutes=est_delta,
            actual_total_minutes=actual_total,
            actual_delta_minutes=actual_delta,
            logged_total_minutes=already_logged,
            date=last_date,
        )
        return None, decision, False
    raw = base if base is not None else round_up_15(tracked)
    owed = max(raw - already_logged, 0)
    if owed <= 0:
        return None, None, True
    return TicketProposal(minutes=owed, date=last_date), None, False


def _m(minutes: int | None) -> str:
    return "none" if minutes is None else f"{minutes}m"


def chat_note(summary: WorklogSummary) -> str:
    """The worklog view as verde's worklog thread reads it: the rule, the window, one line per
    row with every number the proposal was built from. Rides every message, so the answer is
    about the rows on Jan's screen now, not the ones from the first message."""
    rule = (__doc__ or "").strip()
    lines = [
        f"[worklog view, {summary.since}..{summary.until} ({summary.days_requested}d): "
        f"owed {summary.owed_minutes}m, {summary.needs_decision_count} need a decision, "
        f"tracked on tickets {summary.tracked_ticket_minutes}m, logged {summary.logged_minutes}m"
        + (f"; Jira read failed: {summary.jira_error}" if summary.jira_error else ""),
        "",
        rule,
        "",
        "A ticket is listed only if Jan tracked human time on it in the window or Jira has a "
        "worklog of his on it in the window. Rows (tracked = Jan's human time from worklog-pro; "
        "jira = logged by everyone, all time; agent time is shown but never owed):",
    ]
    for t in summary.tickets:
        if t.not_whitelisted:
            state = "not whitelisted in codehost-pro, Jira unread"
        elif t.jira_unread:
            state = f"Jira returned nothing for this key ({t.jira_unread}), not loggable"
        elif t.skipped:
            state = f"Jan chose not to log it on {t.skipped_on}, nothing tracked since"
        elif t.fully_logged:
            state = "fully logged, nothing owed"
        elif t.decision:
            d = t.decision
            state = (
                f"needs Jan's pick: estimate {d.estimate_total_minutes}m "
                f"(+{d.estimate_delta_minutes}m) or actual {d.actual_total_minutes}m "
                f"(+{d.actual_delta_minutes}m), on {d.date}"
            )
        elif t.proposal:
            state = f"proposed {t.proposal.minutes}m on {t.proposal.date}" + (
                f" (only time since Jan chose not to log it on {t.skipped_on})"
                if t.skipped_on
                else ""
            )
        else:
            state = "nothing proposed"
        board = "; ".join(
            f"{c.board}:{c.lane}{' (agent on it)' if c.running else ''}" for c in t.cards
        )
        lines.append(
            f"- {t.key}{f' [{t.site}]' if t.site else ''} {t.summary[:80]!r}"
            f" jira_status={t.jira_status or '?'} ({t.status_category or '?'})"
            f"{f' cards={board}' if board else ''}"
            f" tracked={t.tracked_minutes}m agent={t.agent_minutes}m"
            f" jira_estimate={_m(t.jira_estimate_minutes)}"
            f" our_estimate={_m(t.our_estimate_minutes)}"
            f" jira_logged_total={_m(t.jira_minutes_total)} jan_in_window={t.jira_minutes_window}m"
            f"{f' mirrors={t.mirrors}' if t.mirrors else ''} -> {state}"
        )
    if not summary.tickets:
        lines.append("- (no rows)")
    lines.append("]")
    return "\n".join(lines)


SKIP_PREF = "worklog_skipped"

PUBLISHED_PREF = "worklog_published"
PUBLISHED_RETENTION_DAYS = 7


def next_published(
    current: Sequence[Mapping[str, Any]], entry: Mapping[str, Any], *, now: datetime
) -> list[dict[str, Any]]:
    """The `worklog_published` pref with `entry` appended and anything older than
    `PUBLISHED_RETENTION_DAYS` (by its `at`), or with an unparseable `at`, dropped."""
    cutoff = now - timedelta(days=PUBLISHED_RETENTION_DAYS)
    kept: list[dict[str, Any]] = []
    for row in current:
        try:
            at = datetime.fromisoformat(str(row.get("at") or ""))
        except ValueError:
            continue
        if at >= cutoff:
            kept.append(dict(row))
    kept.append(dict(entry))
    return kept


def apply_skip(row: TicketRow, skip: Mapping[str, Any], last_date: str) -> None:
    """Jan chose not to log what `row` had when he skipped it: only human time tracked since,
    less anything logged since, is proposed — and never through an estimate decision."""
    tracked_now = (
        row.tracked_all_minutes if row.tracked_all_minutes is not None else row.tracked_minutes
    )
    new = tracked_now - int(skip.get("tracked") or 0)
    logged_new = max((row.jira_minutes_total or 0) - int(skip.get("logged") or 0), 0)
    owed = round_up_15(new) - logged_new if new > 0 else 0
    row.skipped_on = str(skip.get("date") or "") or None
    row.decision = None
    row.needs_decision = False
    if owed > 0:
        row.proposal = TicketProposal(minutes=owed, date=last_date)
        row.fully_logged = False
    else:
        row.proposal = None
        row.skipped = True


def overdue_days(
    days: Sequence[DayBucket], loggable: set[str], due_days: int, today: date
) -> list[OverdueDay]:
    """Days older than `due_days` whose time on loggable tickets exceeds what Jira holds for that
    day by more than the slack. Keys Jira cannot log against never make a day overdue."""
    if due_days <= 0:
        return []
    out: list[OverdueDay] = []
    for bucket in days:
        if (today - date.fromisoformat(bucket.date)).days <= due_days:
            continue
        worked = sum(m for key, m in bucket.tickets.items() if key in loggable)
        missing = worked - bucket.logged_minutes
        if missing > LOG_SLACK_MINUTES:
            out.append(OverdueDay(date=bucket.date, minutes=missing))
    return out
