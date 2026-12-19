"""A card's bill comes from the model proxy's log, per run and per role, priced at list rates."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from kanban_pro.core import spend

_SCHEMA = (
    "CREATE TABLE requests (id INTEGER PRIMARY KEY, ts TEXT, client_id TEXT, resolved_model TEXT, "
    "backend TEXT, prompt_tokens INTEGER, cached_tokens INTEGER, completion_tokens INTEGER, "
    "duration_ms INTEGER, messages_raw TEXT)"
)


def _history(path: Path, rows: list[tuple[object, ...]]) -> None:
    db = sqlite3.connect(path)
    db.execute(_SCHEMA)
    db.executemany(
        "INSERT INTO requests(ts, client_id, resolved_model, backend, prompt_tokens, "
        "cached_tokens, completion_tokens, duration_ms) VALUES (?,?,?,?,?,?,?,?)",
        rows,
    )
    db.commit()
    db.close()


@pytest.fixture
def history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "history.db"
    _history(
        path,
        [
            (
                "2026-09-18T09:00:00Z",
                "verde/reviewer#c1#1",
                "claude-max-opus-5",
                "claude",
                1_000_000,
                900_000,
                10_000,
                60_000,
            ),
            (
                "2026-09-18T09:05:00Z",
                "verde/reviewer#c1#1",
                "claude-max-opus-5",
                "claude",
                1_000_000,
                1_000_000,
                0,
                30_000,
            ),
            (
                "2026-09-18T10:00:00Z",
                "verde/reviewer#c1#2",
                "claude2-pro-opus-5",
                "claude2",
                500_000,
                0,
                20_000,
                10_000,
            ),
            (
                "2026-09-18T11:00:00Z",
                "verde/builder-coder#c1#1",
                "qwen3-coder",
                "llamacpp",
                2_000_000,
                0,
                50_000,
                120_000,
            ),
            (
                "2026-09-18T12:00:00Z",
                "verde/scribe#c1#1",
                "deepseek-v4-flash",
                "deepseek",
                100_000,
                0,
                1_000,
                5_000,
            ),
            (
                "2026-09-18T12:00:00Z",
                "verde/reviewer#c10#1",
                "claude-max-opus-5",
                "claude",
                9_000_000,
                0,
                0,
                1,
            ),
            (
                "2026-09-18T12:00:00Z",
                "verde/reviewer#cx1#1",
                "claude-max-opus-5",
                "claude",
                9_000_000,
                0,
                0,
                1,
            ),
        ],
    )
    monkeypatch.setenv(spend.HISTORY_ENV, str(path))
    return path


def test_card_spend_sums_per_run_and_role_and_prices_at_list(history: Path) -> None:
    s = spend.card_spend("c1")
    assert s.source == str(history)
    assert [r.client_id for r in s.runs] == [
        "verde/reviewer#c1#1",
        "verde/reviewer#c1#2",
        "verde/builder-coder#c1#1",
        "verde/scribe#c1#1",
    ]
    r1 = s.runs[0]
    assert (r1.role, r1.attempt, r1.requests) == ("reviewer", 1, 2)
    assert (r1.fresh_tokens, r1.cached_tokens, r1.completion_tokens) == (100_000, 1_900_000, 10_000)
    # 0.1M fresh at $5 + 1.9M cached at $0.5 + 0.01M out at $25
    assert r1.cost_usd == pytest.approx(0.5 + 0.95 + 0.25)
    assert s.runs[2].cost_usd == 0.0  # local backend
    assert s.runs[3].cost_usd is None and s.unpriced == ["deepseek-v4-flash"]
    reviewer = next(x for x in s.by_role if x.role == "reviewer")
    assert (reviewer.runs, reviewer.requests) == (2, 3)
    assert reviewer.cost_usd == pytest.approx(1.7 + (0.5 * 5 + 0.02 * 25))
    assert s.tokens == sum(
        r.fresh_tokens + r.cached_tokens + r.cache_write_tokens + r.completion_tokens
        for r in s.runs
    )
    assert s.cost_usd == pytest.approx(reviewer.cost_usd)
    assert s.model_ms == 225_000


def test_card_id_match_is_exact_not_prefix_or_wildcard(history: Path) -> None:
    assert [r.client_id for r in spend.card_spend("c10").runs] == ["verde/reviewer#c10#1"]
    assert spend.card_spend("c_1").runs == []  # `_` is not a LIKE wildcard here


def test_missing_history_and_never_ran_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: Path
) -> None:
    assert spend.spend_brief("nobody") is None
    brief = spend.spend_brief("c1")
    assert brief is not None and brief.runs == 4 and brief.cost_usd is not None
    monkeypatch.setenv(spend.HISTORY_ENV, str(tmp_path / "missing.db"))
    s = spend.card_spend("c1")
    assert s.source is None and s.runs == [] and s.cost_usd is None
    assert spend.spend_brief("c1") is None


def test_older_history_without_token_columns_still_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, ts TEXT, client_id TEXT)")
    db.execute(
        "INSERT INTO requests(ts, client_id) VALUES ('2026-09-18T09:00:00Z', 'verde/reviewer#c1#3')"
    )
    db.commit()
    db.close()
    monkeypatch.setenv(spend.HISTORY_ENV, str(path))
    s = spend.card_spend("c1")
    assert len(s.runs) == 1 and s.runs[0].requests == 1 and s.tokens == 0 and s.cost_usd is None


def test_prices_override_and_split() -> None:
    long_id = "verde/builder-coder#437f162c9e974074b32b2e05d3b1b20d#1"
    assert spend.split_client_id(long_id) == ("builder-coder", 1)
    assert spend.split_client_id("jay") == ("jay", None)
    assert spend.price_for("claude-sonnet-5", "claude") == (2.0, 10.0, 0.20, 2.5)
    assert spend.price_for("claude-sonnet-4-6", None) == (3.0, 15.0, 0.30, 3.75)
    assert spend.price_for("anything", "vllm") == (0.0, 0.0, 0.0, 0.0)
    assert spend.price_for("deepseek-v4-flash", "deepseek") is None


def test_opus_5_5_is_priced_apart_from_opus() -> None:
    """Opus 5.5 must not fall through to the general `opus` needle — it is a cheaper,
    distinct model and pricing it as Opus 5 overstates its cost."""
    assert spend.price_for("claude-max-opus-5-5", "anthropic") == (4.0, 20.0, 0.20, 5.0)
    assert spend.price_for("claude2-pro-opus-5-5", "anthropic") == (4.0, 20.0, 0.20, 5.0)
    assert spend.price_for("claude-max-opus-5", "anthropic") == (5.0, 25.0, 0.50, 6.25)


def test_progress_measures_the_higher_of_time_and_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    ext = {"work_report": {"estimate": {"effort": {"total_min": 60}}}}
    p = spend.progress(3 * 3600 * 1000, 40.0, ext)
    assert (p.pct, p.by, p.estimate_min, p.estimated) == (300, "model time", 60, True)
    p = spend.progress(10 * 60 * 1000, 60.0, ext)
    assert (p.pct, p.by) == (400, "cost")
    summed = {"work_report": {"estimate": {"effort": {"prepare_min": 20, "chain_min": 40}}}}
    assert spend.estimate_minutes(summed) == (60, True)
    monkeypatch.setenv(spend.DEFAULT_ESTIMATE_ENV, "120")
    p = spend.progress(60 * 60 * 1000, None, {})
    assert (p.pct, p.estimate_min, p.estimated) == (50, 120, False)


def test_board_spend_rows_only_cards_that_ran(history: Path) -> None:
    ext = {"work_report": {"estimate": {"effort": {"total_min": 60}}}}
    rows = spend.board_spend([("c1", ext), ("nobody", {}), ("c10", {})])
    assert set(rows) == {"c1", "c10"}
    assert rows["c1"].runs == 4 and rows["c1"].progress.estimated is True
    assert rows["c10"].progress.estimated is False
    brief = spend.spend_brief("c1", ext)
    assert brief is not None and brief.pct == rows["c1"].progress.pct


def test_a_history_without_the_cache_write_column_still_reads(history: Path) -> None:
    """model-pro grew `cache_write_tokens` after these rows were written, and an older
    history must answer rather than fail — every written token simply reads as zero."""
    s = spend.card_spend("c1")
    assert [r.cache_write_tokens for r in s.runs] == [0, 0, 0, 0]
    assert s.cache_write_tokens == 0


def test_written_tokens_are_their_own_line_and_cost_more_than_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`prompt_tokens` is the whole prompt — cached + written + fresh — so a run that
    re-warms its prefix used to have every written token priced as ordinary input. A cache
    write is 125% of the input rate, and it is the line that tells a long loop from a
    thrashing one."""
    path = tmp_path / "history.db"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE requests (id INTEGER PRIMARY KEY, ts TEXT, client_id TEXT, "
        "resolved_model TEXT, backend TEXT, prompt_tokens INTEGER, cached_tokens INTEGER, "
        "cache_write_tokens INTEGER, completion_tokens INTEGER, duration_ms INTEGER)"
    )
    db.execute(
        "INSERT INTO requests(ts, client_id, resolved_model, backend, prompt_tokens, "
        "cached_tokens, cache_write_tokens, completion_tokens, duration_ms) "
        "VALUES ('2026-09-20T09:00:00Z', 'verde/reviewer#c9#1', 'claude-max-opus-5', "
        "'anthropic', 1000000, 600000, 300000, 10000, 1000)"
    )
    db.commit()
    db.close()
    monkeypatch.setenv(spend.HISTORY_ENV, str(path))
    s = spend.card_spend("c9")
    run = s.runs[0]
    assert (run.fresh_tokens, run.cached_tokens, run.cache_write_tokens) == (
        100_000,
        600_000,
        300_000,
    )
    # 0.1M fresh at $5 + 0.6M cached at $0.5 + 0.3M written at $6.25 + 0.01M out at $25
    assert run.cost_usd == pytest.approx(0.5 + 0.3 + 1.875 + 0.25)
    assert s.tokens == 1_010_000


def test_the_role_window_rolls_a_window_up_per_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-card view answers what a card cost; this one answers where the budget goes.
    A role's runs and the cards behind them are counted apart — ten runs on one card and one
    run on ten cards are different problems."""
    path = tmp_path / "history.db"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE requests (id INTEGER PRIMARY KEY, ts TEXT, client_id TEXT, "
        "resolved_model TEXT, backend TEXT, prompt_tokens INTEGER, cached_tokens INTEGER, "
        "cache_write_tokens INTEGER, completion_tokens INTEGER, duration_ms INTEGER)"
    )
    rows = [
        ("verde/reviewer#c1#1", 1_000_000, 900_000, 50_000, 10_000),
        ("verde/reviewer#c1#2", 1_000_000, 900_000, 50_000, 10_000),
        ("verde/reviewer#c2#1", 1_000_000, 900_000, 50_000, 10_000),
        ("verde/", 100_000, 90_000, 5_000, 1_000),
    ]
    db.executemany(
        "INSERT INTO requests(ts, client_id, resolved_model, backend, prompt_tokens, "
        "cached_tokens, cache_write_tokens, completion_tokens, duration_ms) "
        "VALUES (datetime('now','-1 day'),?,'claude-max-opus-5','anthropic',?,?,?,?,1000)",
        rows,
    )
    db.execute(
        "INSERT INTO requests(ts, client_id, resolved_model, backend, prompt_tokens, "
        "cached_tokens, cache_write_tokens, completion_tokens, duration_ms) "
        "VALUES (datetime('now','-40 days'),'verde/reviewer#c9#1','claude-max-opus-5',"
        "'anthropic',9000000,9000000,0,0,1000)"
    )
    db.commit()
    db.close()
    monkeypatch.setenv(spend.HISTORY_ENV, str(path))
    window = spend.role_window(days=14)
    by = {r.role: r for r in window}
    rev = by["reviewer"]
    assert (rev.runs, rev.cards, rev.requests) == (3, 2, 3)
    assert (rev.cached_tokens, rev.cache_write_tokens) == (2_700_000, 150_000)
    assert rev.cache_pct == 90
    # The window is a window: the 40-day-old run is not in it.
    assert rev.fresh_tokens == 150_000
    # An app that names no role reads as the app, never as a blank row.
    assert "verde" in by and "" not in by
    assert window[0].role == "reviewer"  # heaviest first
