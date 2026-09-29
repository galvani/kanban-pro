"""Direct Jira reads for the worklog view — kanban-pro's OWN `JiraClient`s, one per
`routes.toml` site, in place of shelling out to codehost-pro's CLI on every page load.
Read-only: nothing here ever calls `add_worklog` — a real Jira write is still
`worklog_log`'s `log-work` CLI call, in `core/worklog.py`.

Three calls, matching what `api.worklog_summary` needs:
- `cached_my_worklogs(date_from, date_to)` — one JQL search per site
  (`build_worklog_jql`) plus one paginated worklog read per hit ticket: this identity's
  own worklogs across every whitelisted project in the window.
- `cached_ticket_lookup(key)` — summary, time tracking and status for one ticket, from
  whichever site's whitelist claims its project prefix.
- `invalidate()` — drops every cache, called after a real Jira write.

Every Jira round trip funnels through one bounded semaphore: concurrency, not
sequence, is what turns a ~30s cold load into a few seconds. Each `JiraClient` is kept
across calls (not rebuilt per request) so `myself()`'s cached accountId and the
underlying httpx connection are reused.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from kanban_pro.adapters.jira.client import JiraClient, JiraSite, adf_to_text, build_worklog_jql
from kanban_pro.config import load_jira_sites
from kanban_pro.ports import KanbanError

#: bounded concurrency across every Jira round trip this module makes
_CONCURRENCY = 8
#: long enough that a page reload costs nothing, short enough that a log-work or a
#: status change from elsewhere shows up within a coffee break
_TTL_S = 600.0

_clients: dict[str, JiraClient] = {}
_sem = asyncio.Semaphore(_CONCURRENCY)


def _client_for(site: JiraSite) -> JiraClient:
    hit = _clients.get(site.base_url)
    if hit is None:
        hit = JiraClient(site)
        _clients[site.base_url] = hit
    return hit


def site_label(site: JiraSite) -> str:
    """The short display name a site is known by — same convention as `Route.site`."""
    return site.base_url.split("//", 1)[-1].rstrip("/")


#: `load_jira_sites()` re-parses `routes.toml` on every call — cheap once, wasteful when
#: `cached_ticket_lookup` fans out over dozens of keys concurrently, so it is cached here
#: too, on the same TTL as everything else in this module.
_sites_cache: tuple[float, list[JiraSite]] | None = None


def _sites() -> list[JiraSite]:
    global _sites_cache
    now = time.monotonic()
    if _sites_cache is None or now - _sites_cache[0] >= _TTL_S:
        _sites_cache = (now, load_jira_sites())
    return _sites_cache[1]


def _site_for_key(key: str) -> JiraSite | None:
    project = key.split("-", 1)[0]
    for site in _sites():
        if project in site.project_keys:
            return site
    return None


def _worklog_day(raw: dict[str, Any], tz: str) -> str | None:
    """The local calendar day a worklog's `started` falls on, or None if unparsable."""
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo

    started = str(raw.get("started") or "")
    if len(started) >= 5 and started[-5] in "+-" and started[-3] != ":":
        started = started[:-2] + ":" + started[-2:]
    try:
        return _dt.fromisoformat(started).astimezone(ZoneInfo(tz)).date().isoformat()
    except ValueError:
        return None


async def _bounded(coro: Any) -> Any:
    async with _sem:
        return await coro


class _SiteReadFailed(RuntimeError):
    pass


_my_worklogs_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}


async def cached_my_worklogs(
    date_from: str, date_to: str, *, tz: str = "Europe/Prague", fresh: bool = False
) -> dict[str, Any]:
    """This identity's worklogs across every whitelisted Jira project, `date_from`..
    `date_to` inclusive. -> `{"rows": [...], "totals_by_day": {...}, "hit_keys": {key:
    site_label}}`, or `{"error": reason}` when Jira could not be read at all — never
    raises. `rows` entries: `key`, `site`, `date`, `minutes`, `worklog_id`, `comment`."""
    cache_key = (date_from, date_to)
    now = time.monotonic()
    if not fresh:
        hit = _my_worklogs_cache.get(cache_key)
        if hit and now - hit[0] < _TTL_S:
            return hit[1]
    result = await _fetch_my_worklogs(date_from, date_to, tz)
    if "error" not in result:
        _my_worklogs_cache[cache_key] = (now, result)
    return result


async def _fetch_my_worklogs(date_from: str, date_to: str, tz: str) -> dict[str, Any]:
    sites = [s for s in _sites() if s.project_keys]
    if not sites:
        return {"rows": [], "totals_by_day": {}, "hit_keys": {}}

    rows: list[dict[str, Any]] = []
    hit_keys: dict[str, str] = {}

    async def _one_ticket(client: JiraClient, label: str, key: str, account_id: str) -> None:
        worklogs = await _bounded(client.worklogs(key))
        mine = [
            w for w in worklogs if str((w.get("author") or {}).get("accountId") or "") == account_id
        ]
        in_window: list[tuple[str, dict[str, Any]]] = []
        for w in mine:
            day = _worklog_day(w, tz)
            if day is not None and date_from <= day <= date_to:
                in_window.append((day, w))
        if not in_window:
            return
        hit_keys[key] = label
        for day, w in in_window:
            rows.append(
                {
                    "key": key,
                    "site": label,
                    "date": day,
                    "minutes": int(w.get("timeSpentSeconds") or 0) // 60,
                    "worklog_id": str(w.get("id") or ""),
                    "comment": adf_to_text(w.get("comment")).strip(),
                }
            )

    async def _one_site(site: JiraSite) -> None:
        label = site_label(site)
        try:
            client = _client_for(site)
            jql = build_worklog_jql(site.project_keys, date_from, date_to)
            account_id = await client.myself()
            issues = await client.search(jql, fields="summary")
        except (KanbanError, ValueError, RuntimeError) as exc:
            raise _SiteReadFailed(f"{label}: {exc}") from exc
        keys = [str(i["key"]) for i in issues]
        await asyncio.gather(*(_one_ticket(client, label, k, account_id) for k in keys))

    try:
        await asyncio.gather(*(_one_site(s) for s in sites))
    except _SiteReadFailed as exc:
        return {"error": str(exc)}

    totals: dict[str, int] = {}
    for r in rows:
        totals[r["date"]] = totals.get(r["date"], 0) + r["minutes"]
    rows.sort(key=lambda r: (r["date"], r["key"], r["worklog_id"]))
    return {"rows": rows, "totals_by_day": dict(sorted(totals.items())), "hit_keys": hit_keys}


async def my_minutes_on(key: str, day: str, *, tz: str = "Europe/Prague") -> int | None:
    """Jan's minutes on `key` for local `day`, read live — what an ADD must build on, since
    `log-work` sets the day's value. None when Jira cannot be read for the key."""
    site = _site_for_key(key)
    if site is None:
        return None
    try:
        client = _client_for(site)
        account_id = await client.myself()
        worklogs = await client.worklogs(key)
    except (KanbanError, ValueError, RuntimeError):
        return None
    return sum(
        int(w.get("timeSpentSeconds") or 0) // 60
        for w in worklogs
        if str((w.get("author") or {}).get("accountId") or "") == account_id
        and _worklog_day(w, tz) == day
    )


_ticket_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}


async def cached_ticket_lookup(key: str, *, fresh: bool = False) -> dict[str, Any] | None:
    """Summary, time tracking and status for one ticket. ->
    `{"key", "site", "summary", "estimate_minutes", "logged_minutes", "remaining_minutes",
    "status", "status_category", "url"}`, or `None` when the key's project is not
    whitelisted by any configured site, or `{"not_found": True}` when the key's site
    knows no such ticket. Raises `KanbanError` (or `RuntimeError` for a config/creds
    problem) when the read itself failed — the caller decides how to report that."""
    now = time.monotonic()
    if not fresh:
        hit = _ticket_cache.get(key)
        if hit and now - hit[0] < _TTL_S:
            return hit[1]
    site = _site_for_key(key)
    if site is None:
        return None
    client = _client_for(site)
    raw = await _bounded(client.issue(key, fields="summary,status,timetracking"))
    if raw is None:
        result: dict[str, Any] | None = {"not_found": True}
    else:
        fields = raw.get("fields") or {}
        tt = fields.get("timetracking") or {}
        status = fields.get("status") or {}
        category = status.get("statusCategory") or {}
        result = {
            "key": key,
            "site": site_label(site),
            "summary": str(fields.get("summary") or ""),
            "estimate_minutes": int(tt.get("originalEstimateSeconds") or 0) // 60,
            "remaining_minutes": int(tt.get("remainingEstimateSeconds") or 0) // 60,
            "logged_minutes": int(tt.get("timeSpentSeconds") or 0) // 60,
            "status": str(status.get("name") or ""),
            "status_category": str(category.get("key") or ""),
            "url": f"{site.base_url.rstrip('/')}/browse/{key}",
        }
    _ticket_cache[key] = (now, result)
    return result


_ticket_time_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}


async def cached_ticket_time(
    key: str, *, tz: str = "Europe/Prague", fresh: bool = False
) -> dict[str, Any] | None:
    """`cached_ticket_lookup` plus Jan's own share of what is logged. ->
    the lookup's fields with `jan_logged_minutes` and `jan_days` (`[{"date", "minutes"}]`,
    oldest first), `None` off the whitelist, `{"not_found": True}` for an unknown key.
    Raises like `cached_ticket_lookup` when a read fails."""
    now = time.monotonic()
    if not fresh:
        hit = _ticket_time_cache.get(key)
        if hit and now - hit[0] < _TTL_S:
            return hit[1]
    ticket = await cached_ticket_lookup(key, fresh=fresh)
    if ticket is None or ticket.get("not_found"):
        return ticket
    site = _site_for_key(key)
    if site is None:
        return None
    client = _client_for(site)
    account_id = await _bounded(client.myself())
    worklogs = await _bounded(client.worklogs(key))
    days: dict[str, int] = {}
    for w in worklogs or []:
        if str((w.get("author") or {}).get("accountId") or "") != account_id:
            continue
        day = _worklog_day(w, tz)
        if day:
            days[day] = days.get(day, 0) + int(w.get("timeSpentSeconds") or 0) // 60
    result = {
        **ticket,
        "jan_logged_minutes": sum(days.values()),
        "jan_days": [{"date": d, "minutes": m} for d, m in sorted(days.items())],
    }
    _ticket_time_cache[key] = (now, result)
    return result


_copy_cache: dict[str, tuple[float, str | None]] = {}
_COPY_RE = re.compile(r"^\s*\[([A-Z][A-Z0-9]+-\d+)\]")


async def find_copies(keys: list[str], *, fresh: bool = False) -> dict[str, str]:
    """original key -> the ticket on ANOTHER site whose summary starts `[KEY]`: a customer
    ticket's copy in our own Jira, which is where its time is logged. Found by search, so a
    copy with no time of its own is still found."""
    now = time.monotonic()
    out: dict[str, str] = {}
    todo: list[str] = []
    for key in keys:
        hit = _copy_cache.get(key)
        if hit and not fresh and now - hit[0] < _TTL_S:
            if hit[1]:
                out[key] = hit[1]
        else:
            todo.append(key)
    if not todo:
        return out
    sites = [s for s in _sites() if s.project_keys]
    found: dict[str, str] = {}

    async def _search(site: JiraSite, batch: list[str]) -> None:
        text = " OR ".join(f'summary ~ "\\"{k}\\""' for k in batch)
        projects = ", ".join(site.project_keys)
        try:
            issues = await _bounded(
                _client_for(site).search(f"project in ({projects}) AND ({text})", fields="summary")
            )
        except (KanbanError, ValueError, RuntimeError):
            return
        for issue in issues:
            m = _COPY_RE.match(str((issue.get("fields") or {}).get("summary") or ""))
            if m and m.group(1) in batch and m.group(1) not in found:
                found[m.group(1)] = str(issue["key"])

    jobs = []
    for site in sites:
        mine = [k for k in todo if k.split("-", 1)[0] not in site.project_keys]
        jobs += [_search(site, mine[i : i + 20]) for i in range(0, len(mine), 20)]
    await asyncio.gather(*jobs)
    for key in todo:
        _copy_cache[key] = (now, found.get(key))
    return {**out, **found}


def invalidate() -> None:
    """Drop every cached read — called after a real Jira write (`worklog_log`)."""
    global _sites_cache
    _my_worklogs_cache.clear()
    _ticket_cache.clear()
    _ticket_time_cache.clear()
    _copy_cache.clear()
    _sites_cache = None


__all__ = [
    "cached_my_worklogs",
    "cached_ticket_lookup",
    "cached_ticket_time",
    "invalidate",
    "site_label",
]
