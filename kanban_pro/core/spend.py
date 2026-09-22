"""What a card has cost, read from model-pro's request history.

Every run on a card tags its model calls `<app>/<role>#<card>#<attempt>`, so a card's bill is
one query over the proxy's own log: live, per run, and including runs that were killed and
never wrote a report. Nothing is copied onto the card — the proxy is the recorder.

Cost is a LIST-PRICE EQUIVALENT: the API rates per million tokens, cached reads at a tenth of
the input rate, local backends at zero. The Claude seats are subscriptions with no per-token
price, so for them the number says what the same calls would cost on the API, not what was
paid; their real budget is the session window.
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
#: JSON list of `[substring, input_usd_per_million, output_usd_per_million]`, first match wins.
PRICES_ENV = "KANBAN_MODEL_PRICES"
DEFAULT_PRICES: list[tuple[str, float, float]] = [
    ("fable", 10.0, 50.0),
    ("mythos", 10.0, 50.0),
    ("opus", 5.0, 25.0),
    ("sonnet-5", 2.0, 10.0),
    ("sonnet", 3.0, 15.0),
    ("haiku", 1.0, 5.0),
]
CACHED_READ_FACTOR = 0.1
#: What one estimated hour may cost at list rates, and the estimate a card without one is
#: measured against — the same two defaults the dispatcher's spend gate uses.
USD_PER_HOUR_ENV = "KANBAN_SPEND_USD_PER_HOUR"
DEFAULT_ESTIMATE_ENV = "KANBAN_SPEND_DEFAULT_ESTIMATE_MIN"
_BOARD_TTL_SECONDS = 30.0
LOCAL_BACKENDS = frozenset({"llamacpp", "vllm", "tabbyapi"})
PRICED_AS = "API list rates per million tokens; cached reads at 10%; local backends at 0"

_COLUMNS = (
    "client_id",
    "resolved_model",
    "backend",
    "prompt_tokens",
    "cached_tokens",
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


def prices() -> list[tuple[str, float, float]]:
    raw = os.environ.get(PRICES_ENV)
    if not raw:
        return DEFAULT_PRICES
    return [(str(m), float(i), float(o)) for m, i, o in json.loads(raw)]


def price_for(model: str | None, backend: str | None) -> tuple[float, float] | None:
    """USD per million (input, output), `(0, 0)` for a local backend, None when unknown."""
    if backend in LOCAL_BACKENDS:
        return (0.0, 0.0)
    if not model:
        return None
    lowered = model.lower()
    for needle, inp, out in prices():
        if needle in lowered:
            return (inp, out)
    return None


def cost_usd(
    fresh: int, cached: int, completion: int, model: str | None, backend: str | None
) -> float | None:
    rate = price_for(model, backend)
    if rate is None:
        return None
    inp, out = rate
    return (fresh * inp + cached * inp * CACHED_READ_FACTOR + completion * out) / 1_000_000


def split_client_id(client_id: str) -> tuple[str, int | None]:
    """`verde/reviewer#a86hvg8t#10` → (`reviewer`, 10)."""
    if "#" not in client_id:
        return client_id.split("/", 1)[-1], None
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
    for client_id, model, backend, n, prompt, cached, completion, ms, first, last in rows:
        role, attempt = split_client_id(str(client_id))
        fresh = max(int(prompt or 0) - int(cached or 0), 0)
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
                completion_tokens=int(completion or 0),
                model_ms=int(ms or 0),
                first=str(first) if first else None,
                last=str(last) if last else None,
                cost_usd=cost_usd(
                    fresh, int(cached or 0), int(completion or 0), model_s, backend_s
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
                completion_tokens=r.completion_tokens,
                model_ms=r.model_ms,
                cost_usd=r.cost_usd,
            )
            continue
        cur.requests += r.requests
        cur.fresh_tokens += r.fresh_tokens
        cur.cached_tokens += r.cached_tokens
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
    completion_t = sum(r.completion_tokens for r in runs)
    return CardSpend(
        card_id=card_id,
        source=str(path),
        runs=runs,
        by_role=list(by_role.values()),
        requests=sum(r.requests for r in runs),
        fresh_tokens=fresh_t,
        cached_tokens=cached_t,
        completion_tokens=completion_t,
        tokens=fresh_t + cached_t + completion_t,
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
