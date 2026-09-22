"""What a card has cost, read from model-pro's request history.

Every run on a card tags its model calls `<app>/<role>#<card>#<attempt>`, so a card's bill is
one query over the proxy's own log: live, per run, and including runs that were killed and
never wrote a report. Nothing is copied onto the card — the proxy is the recorder.

Cost is a LIST-PRICE EQUIVALENT: the API rates per million tokens, cache reads and cache
writes at their own per-model rates, local backends at zero. The Claude seats are
subscriptions with no per-token price, so for them the number says what the same calls
would cost on the API, not what was paid; their real budget is the session window.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

HISTORY_ENV = "KANBAN_MODEL_HISTORY"
HISTORY_DEFAULT = Path.home() / ".local" / "share" / "model-pro" / "history.db"
#: JSON list of `[substring, input, output, cache_read, cache_write]` (USD per million
#: tokens), first match wins. A 3-element `[substring, input, output]` entry still works —
#: its cache rates are derived at 10% / 125% of input, the old global-factor behaviour.
PRICES_ENV = "KANBAN_MODEL_PRICES"
DEFAULT_PRICES: list[tuple[str, float, float, float, float]] = [
    ("opus-5-5", 4.0, 20.0, 0.20, 5.0),
    ("fable", 10.0, 50.0, 0.25, 12.5),
    ("mythos", 10.0, 50.0, 0.25, 12.5),
    ("opus", 5.0, 25.0, 0.50, 6.25),
    ("sonnet-5", 2.0, 10.0, 0.20, 2.5),
    # Input/output verified; cache rates are not published and are kept at the old
    # factor-derived values (10% / 125% of input) so behaviour does not change.
    ("sonnet", 3.0, 15.0, 0.30, 3.75),
    ("haiku", 1.0, 5.0, 0.10, 1.25),
]
_LEGACY_CACHE_READ_FACTOR = 0.1
_LEGACY_CACHE_WRITE_FACTOR = 1.25
#: What one estimated hour may cost at list rates, and the estimate a card without one is
#: measured against — the same two defaults the dispatcher's spend gate uses.
USD_PER_HOUR_ENV = "KANBAN_SPEND_USD_PER_HOUR"
DEFAULT_ESTIMATE_ENV = "KANBAN_SPEND_DEFAULT_ESTIMATE_MIN"
_BOARD_TTL_SECONDS = 30.0
LOCAL_BACKENDS = frozenset({"llamacpp", "vllm", "tabbyapi"})
PRICED_AS = (
    "API list rates per million tokens, per model, including its cache read/write rates; "
    "local backends at 0"
)

_COLUMNS = (
    "client_id",
    "resolved_model",
    "backend",
    "prompt_tokens",
    "cached_tokens",
    "cache_write_tokens",
    "completion_tokens",
    "duration_ms",
    "ts",
)


class RunSpend(BaseModel):
    client_id: str
    role: str
    attempt: int | None
    model: str | None
    backend: str | None
    requests: int
    fresh_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    completion_tokens: int
    model_ms: int
    first: str | None
    last: str | None
    cost_usd: float | None


class RoleSpend(BaseModel):
    role: str
    runs: int
    requests: int
    fresh_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    completion_tokens: int
    model_ms: int
    cost_usd: float | None


class CardSpend(BaseModel):
    card_id: str
    source: str | None
    runs: list[RunSpend]
    by_role: list[RoleSpend]
    requests: int
    fresh_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    completion_tokens: int
    tokens: int
    model_ms: int
    cost_usd: float | None
    unpriced: list[str]
    priced_as: str = PRICED_AS
    progress: Progress | None = None


class Progress(BaseModel):
    """Spend against the card's estimate: model minutes against the estimated minutes and
    cost against those hours at the list rate; `pct` is the higher of the two, `by` names it."""

    pct: int
    by: str
    estimate_min: int
    estimated: bool
    usd_per_hour: float


class SpendBrief(BaseModel):
    """The one line `list_work` carries: enough to see a card that is eating its budget."""

    runs: int
    tokens: int
    cost_usd: float | None
    pct: int | None = None


class BoardSpendRow(BaseModel):
    runs: int
    tokens: int
    cost_usd: float | None
    model_ms: int
    progress: Progress


def history_path() -> Path:
    return Path(os.environ.get(HISTORY_ENV) or HISTORY_DEFAULT)


def prices() -> list[tuple[str, float, float, float, float]]:
    raw = os.environ.get(PRICES_ENV)
    if not raw:
        return DEFAULT_PRICES
    out = []
    for entry in json.loads(raw):
        needle, inp, o = str(entry[0]), float(entry[1]), float(entry[2])
        if len(entry) >= 5:
            out.append((needle, inp, o, float(entry[3]), float(entry[4])))
        else:
            out.append(
                (needle, inp, o, inp * _LEGACY_CACHE_READ_FACTOR, inp * _LEGACY_CACHE_WRITE_FACTOR)
            )
    return out


def price_for(model: str | None, backend: str | None) -> tuple[float, float, float, float] | None:
    """USD per million (input, output, cache read, cache write), `(0, 0, 0, 0)` for a local
    backend, None when unknown."""
    if backend in LOCAL_BACKENDS:
        return (0.0, 0.0, 0.0, 0.0)
    if not model:
        return None
    lowered = model.lower()
    for needle, inp, out, cache_read, cache_write in prices():
        if needle in lowered:
            return (inp, out, cache_read, cache_write)
    return None


def cost_usd(
    fresh: int,
    cached: int,
    completion: int,
    model: str | None,
    backend: str | None,
    written: int = 0,
) -> float | None:
    rate = price_for(model, backend)
    if rate is None:
        return None
    inp, out, cache_read, cache_write = rate
    return (
        fresh * inp + cached * cache_read + written * cache_write + completion * out
    ) / 1_000_000


def split_client_id(client_id: str) -> tuple[str, int | None]:
    """`verde/reviewer#a86hvg8t#10` → (`reviewer`, 10).

    An app that names no role (`verde/`, the gateway's own turns) reads as the app itself,
    never as the empty string — a blank row in a per-role report is the one line nobody can
    act on, and it was the fourth-largest.
    """
    if "#" not in client_id:
        app, _, role = client_id.partition("/")
        return role or app, None
    head, _, attempt = client_id.rpartition("#")
    app_role = head.rpartition("#")[0] or head
    role = app_role.split("/", 1)[1] if "/" in app_role else app_role
    return role, int(attempt) if attempt.isdigit() else None


def _like(card_id: str) -> str:
    escaped = card_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%#{escaped}#%"


def _rows(path: Path, card_id: str) -> list[tuple[Any, ...]]:
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)
    try:
        present = {str(r[1]) for r in db.execute("PRAGMA table_info(requests)")}
        if "client_id" not in present:
            return []
        col = {c: (c if c in present else "NULL") for c in _COLUMNS}
        return list(
            db.execute(
                "SELECT client_id, "
                f"{col['resolved_model']}, {col['backend']}, count(*), "
                f"coalesce(sum({col['prompt_tokens']}), 0), "
                f"coalesce(sum({col['cached_tokens']}), 0), "
                f"coalesce(sum({col['cache_write_tokens']}), 0), "
                f"coalesce(sum({col['completion_tokens']}), 0), "
                f"coalesce(sum({col['duration_ms']}), 0), "
                f"min({col['ts']}), max({col['ts']}) "
                "FROM requests WHERE client_id LIKE ? ESCAPE '\\' "
                f"GROUP BY client_id, {col['resolved_model']}, {col['backend']} "
                "ORDER BY min(id)",
                (_like(card_id),),
            )
        )
    finally:
        db.close()


def card_spend(card_id: str) -> CardSpend:
    path = history_path()
    empty = CardSpend(
        card_id=card_id,
        source=None,
        runs=[],
        by_role=[],
        requests=0,
        fresh_tokens=0,
        cached_tokens=0,
        cache_write_tokens=0,
        completion_tokens=0,
        tokens=0,
        model_ms=0,
        cost_usd=None,
        unpriced=[],
    )
    if not path.exists():
        return empty
    try:
        rows = _rows(path, card_id)
    except sqlite3.Error:
        return empty
    runs: list[RunSpend] = []
    for client_id, model, backend, n, prompt, cached, written, completion, ms, first, last in rows:
        role, attempt = split_client_id(str(client_id))
        written = int(written or 0)
        # `prompt_tokens` is the whole prompt: cached + written + fresh.
        fresh = max(int(prompt or 0) - int(cached or 0) - written, 0)
        model_s = str(model) if model else None
        backend_s = str(backend) if backend else None
        runs.append(
            RunSpend(
                client_id=str(client_id),
                role=role,
                attempt=attempt,
                model=model_s,
                backend=backend_s,
                requests=int(n or 0),
                fresh_tokens=fresh,
                cached_tokens=int(cached or 0),
                cache_write_tokens=written,
                completion_tokens=int(completion or 0),
                model_ms=int(ms or 0),
                first=str(first) if first else None,
                last=str(last) if last else None,
                cost_usd=cost_usd(
                    fresh,
                    int(cached or 0),
                    int(completion or 0),
                    model_s,
                    backend_s,
                    written=written,
                ),
            )
        )
    by_role: dict[str, RoleSpend] = {}
    attempts: dict[str, set[str]] = {}
    for r in runs:
        attempts.setdefault(r.role, set()).add(r.client_id)
        cur = by_role.get(r.role)
        if cur is None:
            by_role[r.role] = RoleSpend(
                role=r.role,
                runs=0,
                requests=r.requests,
                fresh_tokens=r.fresh_tokens,
                cached_tokens=r.cached_tokens,
                cache_write_tokens=r.cache_write_tokens,
                completion_tokens=r.completion_tokens,
                model_ms=r.model_ms,
                cost_usd=r.cost_usd,
            )
            continue
        cur.requests += r.requests
        cur.fresh_tokens += r.fresh_tokens
        cur.cached_tokens += r.cached_tokens
        cur.cache_write_tokens += r.cache_write_tokens
        cur.completion_tokens += r.completion_tokens
        cur.model_ms += r.model_ms
        if r.cost_usd is not None:
            cur.cost_usd = (cur.cost_usd or 0.0) + r.cost_usd
    for role, rs in by_role.items():
        rs.runs = len(attempts[role])
    priced = [r.cost_usd for r in runs if r.cost_usd is not None]
    unpriced = sorted({r.model or "?" for r in runs if r.cost_usd is None})
    fresh_t = sum(r.fresh_tokens for r in runs)
    cached_t = sum(r.cached_tokens for r in runs)
    written_t = sum(r.cache_write_tokens for r in runs)
    completion_t = sum(r.completion_tokens for r in runs)
    return CardSpend(
        card_id=card_id,
        source=str(path),
        runs=runs,
        by_role=list(by_role.values()),
        requests=sum(r.requests for r in runs),
        fresh_tokens=fresh_t,
        cached_tokens=cached_t,
        cache_write_tokens=written_t,
        completion_tokens=completion_t,
        tokens=fresh_t + cached_t + written_t + completion_t,
        model_ms=sum(r.model_ms for r in runs),
        cost_usd=sum(priced) if priced else None,
        unpriced=unpriced,
    )


def usd_per_hour() -> float:
    return float(os.environ.get(USD_PER_HOUR_ENV) or 15.0)


def default_estimate_min() -> int:
    return int(os.environ.get(DEFAULT_ESTIMATE_ENV) or 180)


def _positive(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


def estimate_minutes(ext: Any) -> tuple[int, bool]:
    """The minutes a card is measured against, and whether they are its own estimate."""
    report = (ext or {}).get("work_report") if isinstance(ext, dict) else None
    estimate = report.get("estimate") if isinstance(report, dict) else None
    effort = estimate.get("effort") if isinstance(estimate, dict) else None
    if isinstance(effort, dict):
        total = _positive(effort.get("total_min"))
        if total is not None:
            return int(total), True
        keys = ("prepare_min", "chain_min", "attention_min", "reserve_min")
        summed = sum(_positive(effort.get(k)) or 0.0 for k in keys)
        if summed > 0:
            return int(summed), True
    return default_estimate_min(), False


def progress(model_ms: int, cost: float | None, ext: Any) -> Progress:
    minutes, estimated = estimate_minutes(ext)
    rate = usd_per_hour()
    by_time = (model_ms / 60000.0) / minutes if minutes else 0.0
    by_cost = cost / (minutes / 60.0 * rate) if cost is not None and minutes and rate > 0 else 0.0
    pct, by = (by_time, "model time") if by_time >= by_cost else (by_cost, "cost")
    return Progress(
        pct=int(round(pct * 100)),
        by=by,
        estimate_min=minutes,
        estimated=estimated,
        usd_per_hour=rate,
    )


def card_spend_with_progress(card_id: str, ext: Any) -> CardSpend:
    spend = card_spend(card_id)
    if spend.runs:
        spend.progress = progress(spend.model_ms, spend.cost_usd, ext)
    return spend


def spend_brief(card_id: str, ext: Any = None) -> SpendBrief | None:
    """None when the history is absent or the card never made a model call."""
    spend = card_spend(card_id)
    if spend.source is None or not spend.runs:
        return None
    pct = progress(spend.model_ms, spend.cost_usd, ext).pct if ext is not None else None
    return SpendBrief(runs=len(spend.runs), tokens=spend.tokens, cost_usd=spend.cost_usd, pct=pct)


_board_cache: dict[str, tuple[float, CardSpend]] = {}


def board_spend(cards: Iterable[tuple[str, Any]]) -> dict[str, BoardSpendRow]:
    """Every card on a board that ever made a model call, one row each. Per-card reads are
    cheap but a board has dozens, so each card's answer is kept for a short while."""
    now = time.monotonic()
    out: dict[str, BoardSpendRow] = {}
    for card_id, ext in cards:
        hit = _board_cache.get(card_id)
        if hit is not None and now - hit[0] < _BOARD_TTL_SECONDS:
            spend = hit[1]
        else:
            spend = card_spend(card_id)
            _board_cache[card_id] = (now, spend)
        if spend.source is None or not spend.runs:
            continue
        out[card_id] = BoardSpendRow(
            runs=len(spend.runs),
            tokens=spend.tokens,
            cost_usd=spend.cost_usd,
            model_ms=spend.model_ms,
            progress=progress(spend.model_ms, spend.cost_usd, ext),
        )
    return out


__all__ = [
    "BoardSpendRow",
    "CardSpend",
    "Progress",
    "RoleSpend",
    "RunSpend",
    "SpendBrief",
    "board_spend",
    "card_spend",
    "card_spend_with_progress",
    "cost_usd",
    "estimate_minutes",
    "history_path",
    "price_for",
    "progress",
    "spend_brief",
    "split_client_id",
]


class RoleWindow(BaseModel):
    """One role's bill over a window, across every card it worked."""

    role: str
    runs: int
    cards: int
    requests: int
    fresh_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    completion_tokens: int
    model_ms: int
    cost_usd: float | None
    #: Cached share of the prompt tokens this role was billed for, or None when it sent none.
    #: The number that separates a long loop re-reading a warm prefix from one paying to
    #: re-warm it: a role that sits near 90% is working as designed, one down at 40% is not.
    cache_pct: int | None


def _window_rows(path: Path, days: float, app: str) -> list[tuple[Any, ...]]:
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    try:
        present = {str(r[1]) for r in db.execute("PRAGMA table_info(requests)")}
        if "client_id" not in present:
            return []
        col = {c: (c if c in present else "NULL") for c in _COLUMNS}
        return list(
            db.execute(
                "SELECT client_id, "
                f"{col['resolved_model']}, {col['backend']}, count(*), "
                f"coalesce(sum({col['prompt_tokens']}), 0), "
                f"coalesce(sum({col['cached_tokens']}), 0), "
                f"coalesce(sum({col['cache_write_tokens']}), 0), "
                f"coalesce(sum({col['completion_tokens']}), 0), "
                f"coalesce(sum({col['duration_ms']}), 0) "
                "FROM requests WHERE client_id LIKE ? "
                f"AND {col['ts']} > datetime('now', ?) "
                f"GROUP BY client_id, {col['resolved_model']}, {col['backend']}",
                (f"{app}/%", f"-{days} days"),
            )
        )
    finally:
        db.close()


def role_window(days: float = 14.0, app: str = "verde") -> list[RoleWindow]:
    """Every role's bill over the last `days`, heaviest first.

    The per-card view answers "what did this card cost"; this one answers the question that
    decides where the money goes — which ROLE is spending it, over how many runs, and how
    much of its prompt it is paying full price for. Both read the proxy's log; neither
    copies a number onto a card.
    """
    path = history_path()
    if not path.exists():
        return []
    try:
        rows = _window_rows(path, days, app)
    except sqlite3.Error:
        return []
    acc: dict[str, dict[str, Any]] = {}
    for client_id, model, backend, n, prompt, cached, written, completion, ms in rows:
        role, _ = split_client_id(str(client_id))
        written = int(written or 0)
        # `prompt_tokens` is the whole prompt: cached + written + fresh.
        fresh = max(int(prompt or 0) - int(cached or 0) - written, 0)
        price = cost_usd(
            fresh,
            int(cached or 0),
            int(completion or 0),
            str(model) if model else None,
            str(backend) if backend else None,
            written=written,
        )
        # A card id is the middle field of `<app>/<role>#<card>#<attempt>`; a client that
        # carries no card (a chat turn, a one-off) counts as a run and as no card.
        parts = str(client_id).split("#")
        a = acc.setdefault(
            role,
            {
                "runs": set(),
                "cards": set(),
                "requests": 0,
                "fresh": 0,
                "cached": 0,
                "written": 0,
                "out": 0,
                "ms": 0,
                "cost": None,
            },
        )
        a["runs"].add(str(client_id))
        if len(parts) >= 3:
            a["cards"].add(parts[1])
        a["requests"] += int(n or 0)
        a["fresh"] += fresh
        a["cached"] += int(cached or 0)
        a["written"] += written
        a["out"] += int(completion or 0)
        a["ms"] += int(ms or 0)
        if price is not None:
            a["cost"] = (a["cost"] or 0.0) + price
    out = []
    for role, a in acc.items():
        billed = a["fresh"] + a["cached"] + a["written"]
        out.append(
            RoleWindow(
                role=role,
                runs=len(a["runs"]),
                cards=len(a["cards"]),
                requests=a["requests"],
                fresh_tokens=a["fresh"],
                cached_tokens=a["cached"],
                cache_write_tokens=a["written"],
                completion_tokens=a["out"],
                model_ms=a["ms"],
                cost_usd=a["cost"],
                cache_pct=round(a["cached"] / billed * 100) if billed else None,
            )
        )
    out.sort(key=lambda r: (r.cost_usd or 0.0, r.fresh_tokens + r.cached_tokens), reverse=True)
    return out


def main(argv: list[str] | None = None) -> int:
    """`python -m kanban_pro.core.spend` — where the model budget went, by role."""
    import argparse

    ap = argparse.ArgumentParser(description=main.__doc__)
    ap.add_argument("--days", type=float, default=14.0)
    ap.add_argument("--app", default="verde", help="the client-id prefix to report on")
    a = ap.parse_args(argv)
    rows = role_window(a.days, a.app)
    if not rows:
        print(f"no {a.app} requests in {history_path()} over {a.days:g} days")
        return 1

    def m(n: int) -> str:
        return f"{n / 1e6:.1f}M"

    print(
        f"{'role':20}{'runs':>5}{'cards':>6}{'reqs':>7}{'fresh':>9}{'cached':>9}"
        f"{'hit':>5}{'written':>9}{'out':>8}{'$list':>9}{'model-h':>9}"
    )
    for r in rows:
        hit = f"{r.cache_pct}%" if r.cache_pct is not None else "—"
        usd = f"${r.cost_usd:.0f}" if r.cost_usd is not None else "—"
        print(
            f"{r.role:20}{r.runs:5}{r.cards:6}{r.requests:7}{m(r.fresh_tokens):>9}"
            f"{m(r.cached_tokens):>9}{hit:>5}{m(r.cache_write_tokens):>9}"
            f"{m(r.completion_tokens):>8}{usd:>9}{r.model_ms / 3.6e6:9.1f}"
        )
    total = sum(r.cost_usd or 0.0 for r in rows)
    print(f"\n{a.days:g} days, {PRICED_AS}. Total ${total:.0f}.")
    return 0


if __name__ == "__main__":  # pragma: no cover — the report is a script, not a library path
    raise SystemExit(main())
