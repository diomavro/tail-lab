"""API tests for the Put Lab routes (``api/putlab_routes.py``), exercised
through the real HTTP path with a seeded in-memory-ish Delta store."""

from __future__ import annotations

import datetime as dt
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from tail_lab.api import deps, putlab_routes
from tail_lab.api.deps import get_lake_store
from tail_lab.api.main import app
from tail_lab.api.memo import RefreshingMemo, reset_all
from tail_lab.contracts.ohlcv import dataset_id
from tail_lab.contracts.options_expiry import dataset_id as options_expiry_dataset_id
from tail_lab.lake.store import BronzeSnapshot, DeltaLakeStore
from tail_lab.research.backtest.hedge_overlay import HedgeOverlayRun
from tail_lab.research.backtest.metric_screen import MetricScreenComparison
from tail_lab.research.backtest.signal_test import SignalTestResult
from tail_lab.research.backtest.walk_forward import (
    Evaluation,
    NameRecord,
    evaluate_screens,
)


def _seed_ohlcv(store: DeltaLakeStore, symbol: str, ingest_date: dt.date, n: int = 320) -> None:
    rng = np.random.default_rng(seed=11)
    closes = np.clip(100 + np.cumsum(rng.normal(0, 1.0, size=n)), 20, None)
    df = pd.DataFrame(
        {
            "symbol": symbol.upper(),
            "trade_date": pd.date_range(end=ingest_date, periods=n, freq="B"),
            "open": closes,
            "high": closes * 1.002,
            "low": closes * 0.998,
            "close": closes,
            "volume": np.full(n, 1_000_000, dtype=int),
            "adj_close": closes,
        }
    )
    store.write_bronze(dataset_id(symbol), ingest_date, df)


def _seed_vix(store: DeltaLakeStore, ingest_date: dt.date, n: int = 320) -> None:
    vix = 14 + 12 * (np.sin(np.linspace(0, 12, n)) + 1)  # oscillates across regimes
    dates = pd.date_range(end=ingest_date, periods=n, freq="B")
    store.write_bronze("vix", ingest_date, pd.DataFrame({"date": dates, "close": vix}))


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    store = DeltaLakeStore(tmp_path)
    today = dt.datetime.now(dt.UTC).date()
    _seed_ohlcv(store, "spy", today)
    _seed_vix(store, today)
    # The result caches are keyed by params + as_of only (not the store), so
    # empty them: one test's compute must not be served to another test's
    # (different) store, and the compute-path log assertions need a cache miss.
    reset_all()
    app.dependency_overrides[get_lake_store] = lambda: store
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_lake_store, None)


def test_backtest_returns_full_result(client: TestClient) -> None:
    resp = client.get(
        "/api/putlab/backtest",
        params={"asset": "spy", "notional": 1000, "moneyness_pct": 5, "tenor_weeks": 4, "years": 1},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["asset"] == "spy"
    assert body["n_cycles"] >= 1
    assert len(body["cycles"]) == body["n_cycles"]
    assert len(body["equity_curve"]) == body["n_cycles"] + 1  # one seed point + one per cycle
    assert isinstance(body["roi_on_premium"], float)
    assert body["total_premium"] == pytest.approx(body["n_cycles"] * 1000)
    # A cycle carries the premium it was filled at and its realized payoff.
    # `quote_basis` rides along so the mark-to-market lookup can find the same
    # contract again on a split-adjusted name (1.0 on the model path). `q` and
    # `q_source` are the dividend yield the roll was priced with and where it came
    # from -- this test lake has no Tiingo snapshot, so every roll says "unknown".
    first = body["cycles"][0]
    assert first["q"] == 0.0
    assert first["q_source"] == "unknown"
    assert body["q_source"] == "none"
    assert set(first) == {
        "q",
        "q_source",
        "t_years",
        "premium_floored",
        "entry_moneyness_pct",
        "entry_delta",
        "entry_date",
        "expiry_date",
        "spot",
        "strike",
        "sigma",
        "premium",
        "quote_basis",
        "contracts",
        "cost",
        "payoff",
        "net",
    }
    assert first["strike"] == pytest.approx(first["spot"] * 0.95)


def test_backtest_cites_its_snapshots_and_the_running_code(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """docs/STANDARDS.md: the Workspace's headline result carries the bronze
    snapshots it read -- the asset's own, then the SPY benchmark read for the
    hurdle (``research/backtest/benchmark.py``) -- and the deploy's code sha,
    in the payload."""
    from tail_lab.config import Settings

    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_ohlcv(store, "qqq", today)
    monkeypatch.setattr(putlab_routes, "get_settings", lambda: Settings(code_sha="abc1234"))
    params = {"notional": 1000, "moneyness_pct": 5, "tenor_weeks": 4, "years": 1}

    body = client.get("/api/putlab/backtest", params={"asset": "qqq", **params}).json()
    assert body["snapshot_ids"] == [
        store.bronze_snapshot_id(dataset_id("qqq"), today),
        store.bronze_snapshot_id(dataset_id("spy"), today),
    ]
    assert body["code_sha"] == "abc1234"
    # A cache hit serves the stamped result, not the engine's bare one.
    assert client.get("/api/putlab/backtest", params={"asset": "qqq", **params}).json() == body
    # SPY is its own benchmark: one read, cited once.
    spy = client.get("/api/putlab/backtest", params={"asset": "spy", **params}).json()
    assert spy["snapshot_ids"] == [store.bronze_snapshot_id(dataset_id("spy"), today)]


def test_backtest_without_a_benchmark_cites_only_the_asset(client: TestClient) -> None:
    """No SPY snapshot as of the date: no hurdle was read, so none is cited."""
    store = app.dependency_overrides[get_lake_store]()
    day = dt.datetime.now(dt.UTC).date() - dt.timedelta(days=30)
    _seed_ohlcv(store, "qqq", day)  # the fixture's spy snapshot is dated today
    body = client.get(
        "/api/putlab/backtest", params={"asset": "qqq", "years": 1, "as_of": day.isoformat()}
    ).json()
    assert body["benchmark_annualized"] is None
    assert body["snapshot_ids"] == [store.bronze_snapshot_id(dataset_id("qqq"), day)]


def test_backtest_404_unknown_asset(client: TestClient) -> None:
    resp = client.get("/api/putlab/backtest", params={"asset": "nope"})
    assert resp.status_code == 404


def test_backtest_second_call_served_from_cache(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repeat combo is memoized: the second identical call returns the cached
    result without recomputing (so preset re-clicks don't re-run the backtest)."""
    params = {"asset": "spy", "notional": 1000, "moneyness_pct": 5, "tenor_weeks": 4, "years": 1}
    first = client.get("/api/putlab/backtest", params=params)
    assert first.status_code == 200

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("compute_backtest_vs_benchmark called on a cache hit")

    monkeypatch.setattr(putlab_routes, "compute_backtest_vs_benchmark", _boom)
    second = client.get("/api/putlab/backtest", params=params)
    assert second.status_code == 200
    assert second.json() == first.json()


def test_sweep_second_call_served_from_cache(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    params = {"asset": "spy", "notional": 1000, "years": 1}
    first = client.get("/api/putlab/sweep", params=params)
    assert first.status_code == 200

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the grid was re-swept on a cache hit")

    monkeypatch.setattr(putlab_routes, "run_sweep", _boom)
    second = client.get("/api/putlab/sweep", params=params)
    assert second.status_code == 200
    assert second.json() == first.json()


def test_backtest_emits_structured_run_log(client: TestClient, caplog) -> None:
    """§f: a backtest logs its identity + params + headline outputs."""
    import logging

    with caplog.at_level(logging.INFO, logger="tail_lab.api.putlab"):
        client.get("/api/putlab/backtest", params={"asset": "spy", "years": 1})
    line = next(
        r.getMessage() for r in caplog.records if "event=putlab.backtest " in r.getMessage()
    )
    assert "asset=spy" in line
    assert "ohlcv_snapshot=" in line  # bronze snapshot id read
    assert "code_sha=" in line
    assert "n_cycles=" in line and "roi_on_premium=" in line  # headline outputs
    assert "benchmark_annualized=" in line  # the hurdle, from the research result


def test_backtest_miss_is_logged(client: TestClient, caplog) -> None:
    import logging

    with caplog.at_level(logging.INFO, logger="tail_lab.api.putlab"):
        client.get("/api/putlab/backtest", params={"asset": "nope"})
    assert any("event=putlab.backtest.miss" in r.getMessage() for r in caplog.records)


def test_backtest_rejects_bad_params(client: TestClient) -> None:
    # moneyness must be 0 < m < 100
    assert (
        client.get("/api/putlab/backtest", params={"asset": "spy", "moneyness_pct": 0}).status_code
        == 422
    )
    assert (
        client.get("/api/putlab/backtest", params={"asset": "spy", "notional": -5}).status_code
        == 422
    )


def test_sweep_returns_grid(client: TestClient) -> None:
    resp = client.get("/api/putlab/sweep", params={"asset": "spy", "notional": 1000, "years": 1})
    assert resp.status_code == 200
    body = resp.json()
    assert body["asset"] == "spy"
    assert len(body["cells"]) >= 1
    cell = body["cells"][0]
    assert set(cell) == {
        "moneyness_pct",
        "tenor_weeks",
        "roi_on_premium",
        "annualized_return",
        "n_cycles",
    }
    # Every cell that computed carries a real ROI and at least one roll.
    assert all(isinstance(c["roi_on_premium"], float) and c["n_cycles"] >= 1 for c in body["cells"])


def test_sweep_cell_annualizes_roi(client: TestClient) -> None:
    """Each cell's annualized_return is the geometric annualization of its total
    ROI over the lookback window (the helper the roll engine already uses)."""
    from tail_lab.research.backtest.put_roll import annualized_return

    resp = client.get("/api/putlab/sweep", params={"asset": "spy", "notional": 1000, "years": 2})
    body = resp.json()
    for c in body["cells"]:
        assert c["annualized_return"] == pytest.approx(annualized_return(c["roi_on_premium"], 2.0))


def test_sweep_benchmark_is_spy_buy_and_hold(client: TestClient) -> None:
    """The response carries the SPY buy-and-hold hurdle over the same window:
    last/first - 1 on the trailing round(years*252) closes, then annualized."""
    from tail_lab.research.backtest.put_roll import annualized_return, load_asof_series

    years = 1.0
    resp = client.get(
        "/api/putlab/sweep", params={"asset": "spy", "notional": 1000, "years": years}
    )
    body = resp.json()
    assert body["benchmark_symbol"] == "spy"
    store = app.dependency_overrides[get_lake_store]()
    prices, _ = load_asof_series(store, "spy", dt.datetime.now(dt.UTC).date())
    window = prices.iloc[-round(years * 252) :]
    total = float(window.iloc[-1]) / float(window.iloc[0]) - 1.0
    assert body["benchmark_total"] == pytest.approx(total)
    assert body["benchmark_annualized"] == pytest.approx(annualized_return(total, years))


def test_sweep_benchmark_none_when_spy_absent(tmp_path: Path) -> None:
    """When SPY history is missing, the benchmark fields degrade to None rather
    than failing the sweep (the asset itself still has data)."""
    store = DeltaLakeStore(tmp_path)
    today = dt.datetime.now(dt.UTC).date()
    _seed_ohlcv(store, "aapl", today)  # no SPY seeded
    app.dependency_overrides[get_lake_store] = lambda: store
    try:
        body = TestClient(app).get("/api/putlab/sweep", params={"asset": "aapl", "years": 1}).json()
    finally:
        app.dependency_overrides.pop(get_lake_store, None)
    assert body["benchmark_symbol"] == "spy"
    assert body["benchmark_annualized"] is None
    assert body["benchmark_total"] is None


def test_sweep_404_unknown_asset(client: TestClient) -> None:
    assert client.get("/api/putlab/sweep", params={"asset": "nope"}).status_code == 404


def test_regime_verdict_returns_breakdown(client: TestClient) -> None:
    resp = client.get(
        "/api/putlab/regime-verdict",
        params={
            "asset": "spy",
            "moneyness_pct": 5,
            "tenor_weeks": 4,
            "years": 1,
            "notional": 2500,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["asset"] == "spy"
    assert body["verdict"] in {"confirmed", "regime_only", "failed", "untested"}
    assert body["rule_hash"].startswith("h-")
    assert body["priced_from"] == "model"
    assert body["slices"]
    # Each slice names its ROI's denominator: the requested budget per roll.
    for s in body["slices"]:
        assert s["total_premium"] == pytest.approx(2500 * s["n_cycles"])
    slice0 = body["slices"][0]
    assert {
        "regime",
        "n_cycles",
        "total_premium",
        "roi_on_premium",
        "paid_off",
        "hit_rate",
        "biggest_payoff_mult",
    } == set(slice0)


def test_regime_verdict_404_unknown_asset(client: TestClient) -> None:
    assert client.get("/api/putlab/regime-verdict", params={"asset": "nope"}).status_code == 404


def test_portfolio_endpoint(client: TestClient) -> None:
    resp = client.post(
        "/api/putlab/portfolio",
        json={
            "legs": [{"asset": "spy", "moneyness_pct": 5, "tenor_weeks": 4, "weight": 1}],
            "notional": 10000,
            "years": 1,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_premium"] == pytest.approx(10000.0)
    assert body["legs"][0]["asset"] == "spy"
    assert body["equity_curve"]
    assert body["verdict"] in {"confirmed", "regime_only", "failed", "untested"}
    assert len(body["snapshot_ids"]) == 2  # spy + vix


def test_portfolio_empty_legs_422(client: TestClient) -> None:
    resp = client.post("/api/putlab/portfolio", json={"legs": [], "notional": 10000, "years": 1})
    assert resp.status_code == 422


def test_universe_lists_members(client: TestClient) -> None:
    resp = client.get("/api/putlab/universe")
    assert resp.status_code == 200
    members = resp.json()
    assert len(members) >= 30  # broadened universe
    spy = next(m for m in members if m["symbol"] == "SPY")
    assert spy["name"] == "S&P 500 (SPY)"
    assert spy["cadence"] in {"weekly", "monthly"}


def test_leaderboard_ranks_seeded_universe(client: TestClient) -> None:
    resp = client.get(
        "/api/putlab/leaderboard", params={"moneyness_pct": 5, "tenor_weeks": 4, "years": 1}
    )
    assert resp.status_code == 200
    body = resp.json()
    # Only spy has data in the fixture, so only it is ranked; the rest skip.
    assert [r["asset"] for r in body["ranked"]] == ["spy"]
    row = body["ranked"][0]
    assert row["spot"] > 0
    assert set(row) >= {"asset", "name", "spot", "roi_on_premium", "verdict", "hit_rate"}
    # docs/STANDARDS.md: a result without its snapshot id(s) and code SHA is
    # not trustworthy and should not be surfaced -- the screen (Dio's
    # standing north-star directive) now carries both in the payload, not
    # only the run log.
    assert body["code_sha"] == "unknown"  # honest local default, never None
    assert body["snapshot_ids"]  # VIX + spy's own OHLCV snapshot


def test_leaderboard_and_roll_schedule_share_one_screen(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The screen is minutes cold in production; a second read of the same
    question, from either route, must be served from the memo."""
    calls: list[float] = []
    real = putlab_routes.rank_universe

    def counted(*args: object, **kwargs: object) -> object:
        calls.append(1)
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(putlab_routes, "rank_universe", counted)
    params = {"moneyness_pct": 5, "tenor_weeks": 4, "years": 1}
    assert client.get("/api/putlab/leaderboard", params=params).status_code == 200
    assert client.get("/api/putlab/leaderboard", params=params).status_code == 200
    assert client.get("/api/putlab/roll-schedule", params=params).status_code == 200
    assert len(calls) == 1


def test_startup_warms_the_opening_ranking_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A deploy restarts with an empty memo; production (fly.toml) starts the
    daily warm at startup, on the routes' own store; tests and local runs do not."""
    import threading

    from tail_lab.api import main
    from tail_lab.config import Settings

    warmed: list[object] = []
    ran = threading.Event()

    def record(store: object) -> None:
        warmed.append(store)
        ran.set()

    store = DeltaLakeStore(tmp_path)
    monkeypatch.setattr(main, "warm_leaderboard_daily", record)
    monkeypatch.setattr(main, "get_lake_store", lambda: store)
    monkeypatch.setattr(main, "get_settings", lambda: Settings(warm_ranking=False))
    with TestClient(app):
        pass
    assert warmed == []
    monkeypatch.setattr(main, "get_settings", lambda: Settings(warm_ranking=True))
    with TestClient(app):
        assert ran.wait(5)
    assert warmed == [store]


def test_the_daily_warm_rewarms_just_after_each_utc_midnight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The as-of date is in the memo key, so each UTC day needs its own warm or
    its first visitor waits for the cold screen."""
    warms: list[object] = []
    sleeps: list[float] = []
    monkeypatch.setattr(
        putlab_routes, "warm_leaderboard", lambda store, *, now: warms.append(store)
    )
    # Two reads per round: the schedule is taken before the warm, the sleep
    # measured after it (an instant warm here, so both reads agree).
    clock = iter(
        [
            dt.datetime(2026, 10, 8, 15, 0, tzinfo=dt.UTC),
            dt.datetime(2026, 10, 8, 15, 0, tzinfo=dt.UTC),
            dt.datetime(2026, 10, 9, 0, 1, tzinfo=dt.UTC),
            dt.datetime(2026, 10, 9, 0, 1, tzinfo=dt.UTC),
        ]
    )
    store = DeltaLakeStore(Path("unused"))
    putlab_routes.warm_leaderboard_daily(
        store, now=lambda: next(clock), sleep=sleeps.append, rounds=2
    )
    assert warms == [store, store]
    # 15:00 -> 00:01 next day, then 00:01 -> 00:01 the day after.
    assert sleeps == [9 * 3600 + 60, 24 * 3600]


def test_the_daily_warm_dates_each_warm_by_its_own_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """One clock: the loop's ``now`` schedules the warms AND dates the keys
    they fill, so a test (or a skewed clock) cannot warm one day on another's
    schedule."""
    handed: list[object] = []
    monkeypatch.setattr(
        putlab_routes, "warm_leaderboard", lambda _store, *, now: handed.append(now)
    )

    def clock() -> dt.datetime:
        return dt.datetime(2026, 10, 8, 12, tzinfo=dt.UTC)

    putlab_routes.warm_leaderboard_daily(
        DeltaLakeStore(Path("unused")), now=clock, sleep=lambda _s: None, rounds=2
    )
    assert handed == [clock, clock]


def test_the_warm_defaults_to_the_apis_one_clock() -> None:
    import inspect

    for warm in (putlab_routes.warm_leaderboard, putlab_routes.warm_leaderboard_daily):
        assert inspect.signature(warm).parameters["now"].default is deps.get_now


def test_a_warm_that_crosses_midnight_neither_skips_a_day_nor_drifts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The warm now blocks for a whole screen. Scheduling from the clock read
    after it would skip the new day when the warm crosses midnight; sleeping
    from the read before it would wake later by the warm's length every day."""
    times = [dt.datetime(2026, 10, 8, 23, 50, tzinfo=dt.UTC)]

    def slow_warm(_store: object, *, now: object) -> None:
        times[0] = dt.datetime(2026, 10, 9, 0, 0, 30, tzinfo=dt.UTC)  # 10.5 min screen

    sleeps: list[float] = []
    monkeypatch.setattr(putlab_routes, "warm_leaderboard", slow_warm)
    putlab_routes.warm_leaderboard_daily(
        DeltaLakeStore(Path("unused")), now=lambda: times[0], sleep=sleeps.append, rounds=1
    )
    # The 00:01 warm of the day the screen ran into, 30 s after it finished --
    # not the day after (skipped day), not 11 min (drift from the pre-warm read).
    assert sleeps == [30.0]


def test_a_warm_that_ends_past_the_next_warm_does_not_kill_the_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A screen that runs past 00:01 leaves the next warm in the past: the
    sleep must clamp to zero, since ``time.sleep`` raises on a negative length
    and that would end the daily warm thread for the life of the process."""
    times = [dt.datetime(2026, 10, 8, 23, 50, tzinfo=dt.UTC)]

    def very_slow_warm(_store: object, *, now: object) -> None:
        times[0] = dt.datetime(2026, 10, 9, 0, 5, tzinfo=dt.UTC)

    sleeps: list[float] = []
    monkeypatch.setattr(putlab_routes, "warm_leaderboard", very_slow_warm)
    putlab_routes.warm_leaderboard_daily(
        DeltaLakeStore(Path("unused")), now=lambda: times[0], sleep=sleeps.append, rounds=1
    )
    assert sleeps == [0.0]


def test_the_warmed_bakeoff_is_the_one_the_workspace_asks_for() -> None:
    """The Workspace strip asks for STRIP_BAKEOFF (frontend types.ts); the
    server warms _WARM_BAKEOFF. If they drift, every page load runs a cold
    bake-off and nothing else fails, so this reads the client constant."""
    import re

    src = (
        Path(__file__).resolve().parents[1] / "frontend/src/components/putlab/types.ts"
    ).read_text()
    block = src[src.index("export const STRIP_BAKEOFF") :]
    block = block[: block.index("}")]
    # Each value up to its comma, whole: an expression ("4 + 1") must fail the
    # float() below rather than be read as its first token.
    fields = {k: v.strip() for k, v in re.findall(r"(\w+): ([^,\n]+),", block)}
    rule, tenor, years, top_k = putlab_routes._WARM_BAKEOFF
    assert fields["strike_rule"].startswith("'moneyness'")
    assert rule == putlab_routes.ByMoneyness(float(fields["moneyness_pct"]))
    assert (tenor, years, top_k) == (
        float(fields["tenor_weeks"]),
        float(fields["years"]),
        int(fields["top_k"]),
    )


def test_the_warmed_signal_test_is_the_one_the_workspace_strip_reads() -> None:
    """The strip asks for STRIP_SIGNAL_TEST (frontend types.ts); the server
    warms _WARM_SIGNAL_TEST. If they drift, every page load runs a cold
    walk-forward and nothing else fails, so this reads the client constant.
    Its fields are literals (``target_delta: 0.1``) so this can parse them."""
    import re

    src = (
        Path(__file__).resolve().parents[1] / "frontend/src/components/putlab/types.ts"
    ).read_text()
    block = src[src.index("export const STRIP_SIGNAL_TEST") :]
    block = block[: block.index("}")]
    # Each value up to its comma (or the closing brace), whole: an expression
    # ("4 + 1") must fail the float() below rather than be read as its first
    # token.
    fields = {k: v.strip() for k, v in re.findall(r"(\w+): ([^,\n]+)", block)}
    rule, tenor, years, top_k = putlab_routes._WARM_SIGNAL_TEST
    assert fields["strike_rule"].startswith("'delta'")
    assert rule == putlab_routes.ByDelta(float(fields["target_delta"]))
    assert (tenor, years, top_k) == (
        float(fields["tenor_weeks"]),
        float(fields["years"]),
        int(fields["top_k"]),
    )


def test_a_ranking_warm_that_crosses_midnight_warms_the_new_days_bakeoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The date is read again before each warm, so a warm that crosses
    midnight warms the day readers are about to ask for."""
    times = iter(dt.datetime(2026, 10, day, 23, 59, tzinfo=dt.UTC) for day in (8, 9, 10))
    calls: list[tuple[str, object]] = []
    _patch_warm_memos(monkeypatch, calls)
    putlab_routes.warm_leaderboard(DeltaLakeStore(Path("unused")), now=lambda: next(times))
    assert calls == [
        ("leaderboard.get", (5.0, 4.0, 4.0, "2026-10-08")),
        ("bakeoff.get", (putlab_routes.ByMoneyness(5.0), 4.0, 4.0, 5, "2026-10-09")),
        ("signal_test.warm", (putlab_routes.ByDelta(0.10), 4.0, 4.0, 5, "2026-10-10")),
    ]


def _patch_warm_memos(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[tuple[str, object]],
    *,
    leaderboard_get: Callable[[object, object], object] | None = None,
    bakeoff_get: Callable[[object, object], object] | None = None,
) -> None:
    """Record what ``warm_leaderboard`` asks of each memo, in order. Recorded,
    not asserted here: its broad excepts would swallow an assertion. A blocking
    ``get`` labelled as a visitor's miss shows up as ``<name>.get (miss)``."""

    def recorder(
        name: str, hook: Callable[[object, object], object] | None
    ) -> Callable[..., object]:
        def get(key: object, compute: object, *, miss_reason: str = "miss") -> object:
            calls.append((f"{name}.get" if miss_reason == "warm" else f"{name}.get (miss)", key))
            return hook(key, compute) if hook else None

        return get

    monkeypatch.setattr(
        putlab_routes._LEADERBOARD_CACHE, "get", recorder("leaderboard", leaderboard_get)
    )
    monkeypatch.setattr(putlab_routes._METRIC_SCREEN_CACHE, "get", recorder("bakeoff", bakeoff_get))
    monkeypatch.setattr(
        putlab_routes._SIGNAL_TEST_CACHE,
        "warm",
        lambda key, compute: calls.append(("signal_test.warm", key)),
    )


def test_warm_leaderboard_screens_the_workspace_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, object]] = []
    _patch_warm_memos(monkeypatch, calls)
    putlab_routes.warm_leaderboard(DeltaLakeStore(Path("unused")))
    today = dt.datetime.now(dt.UTC).date().isoformat()
    # PUTLAB_DEFAULT_CONTROLS in the frontend, and the route's query defaults;
    # then the Workspace's fixed bake-off line at the same screen, top 5; then
    # the signal test its strip reads (0.10 delta).
    assert calls == [
        ("leaderboard.get", (5.0, 4.0, 4.0, today)),
        ("bakeoff.get", (putlab_routes.ByMoneyness(5.0), 4.0, 4.0, 5, today)),
        ("signal_test.warm", (putlab_routes.ByDelta(0.10), 4.0, 4.0, 5, today)),
    ]


def test_each_warm_finishes_before_the_next_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ranking, then the bake-off, are screened in full and in turn:
    `_SCREEN_SLOT` is not fair, so a warm started while an earlier one still
    runs could take the slot first after every restart. A bake-off that ran
    in a spawned thread would let the signal-test warm start while it is
    still going."""
    calls: list[tuple[str, object]] = []
    release_ranking, release_bakeoff = threading.Event(), threading.Event()
    _patch_warm_memos(
        monkeypatch,
        calls,
        leaderboard_get=lambda _k, _c: release_ranking.wait(5),
        bakeoff_get=lambda _k, _c: release_bakeoff.wait(5),
    )
    worker = threading.Thread(
        target=putlab_routes.warm_leaderboard, args=(DeltaLakeStore(Path("unused")),)
    )
    worker.start()
    try:
        time.sleep(0.3)
        assert [c[0] for c in calls] == ["leaderboard.get"]
        release_ranking.set()
        time.sleep(0.3)
        assert [c[0] for c in calls] == ["leaderboard.get", "bakeoff.get"]
    finally:
        release_ranking.set()
        release_bakeoff.set()
        worker.join(5)
    assert [c[0] for c in calls] == ["leaderboard.get", "bakeoff.get", "signal_test.warm"]


def test_a_failed_ranking_warm_is_logged_and_the_later_warms_still_run(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A blocking ``get`` re-raises; uncaught, one failed screen would end the
    daily warm thread until the next deploy."""
    calls: list[tuple[str, object]] = []

    def boom(_key: object, _compute: object) -> object:
        raise LookupError("no VIX known")

    _patch_warm_memos(monkeypatch, calls, leaderboard_get=boom)
    with caplog.at_level("ERROR", logger="tail_lab.api.putlab"):
        putlab_routes.warm_leaderboard(DeltaLakeStore(Path("unused")))
    assert [c[0] for c in calls] == ["leaderboard.get", "bakeoff.get", "signal_test.warm"]
    assert "event=putlab.leaderboard_warm_failed" in caplog.text


def test_a_failed_bakeoff_warm_is_logged_the_signal_test_still_warms_and_the_loop_survives(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The bake-off warm now blocks, so it re-raises like the ranking's. The
    signal test must still warm, and the daily thread must reach its next
    round -- a dead thread means no warm until the next deploy."""
    calls: list[tuple[str, object]] = []

    def boom(_key: object, _compute: object) -> object:
        raise LookupError("no OHLCV known")

    _patch_warm_memos(monkeypatch, calls, bakeoff_get=boom)
    sleeps: list[float] = []
    with caplog.at_level("ERROR", logger="tail_lab.api.putlab"):
        putlab_routes.warm_leaderboard_daily(
            DeltaLakeStore(Path("unused")),
            now=lambda: dt.datetime(2026, 10, 8, 12, tzinfo=dt.UTC),
            sleep=sleeps.append,
            rounds=2,
        )
    assert [c[0] for c in calls] == ["leaderboard.get", "bakeoff.get", "signal_test.warm"] * 2
    assert len(sleeps) == 2
    assert caplog.text.count("event=putlab.bakeoff_warm_failed") == 2


def test_the_warm_computes_hold_the_screen_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """The warm must hand the memos the slot-guarded factories, not a compute
    of its own: an unguarded warm would screen alongside a visitor's."""
    computes: dict[str, Callable[[], object]] = {}
    monkeypatch.setattr(
        putlab_routes._LEADERBOARD_CACHE,
        "get",
        lambda key, compute, **_kw: computes.setdefault("leaderboard", compute),
    )
    monkeypatch.setattr(
        putlab_routes._METRIC_SCREEN_CACHE,
        "get",
        lambda key, compute, **_kw: computes.setdefault("bakeoff", compute),
    )
    monkeypatch.setattr(
        putlab_routes._SIGNAL_TEST_CACHE,
        "warm",
        lambda key, compute: computes.setdefault("signal_test", compute),
    )
    monkeypatch.setattr(putlab_routes, "rank_universe", lambda *a, **k: "ranked")
    monkeypatch.setattr(putlab_routes, "compare_metric_screens", lambda *a, **k: _fake_bakeoff())
    monkeypatch.setattr(putlab_routes, "walk_forward", lambda *a, **k: _fake_signal_result())
    putlab_routes.warm_leaderboard(DeltaLakeStore(Path("unused")))
    for name, compute in computes.items():
        done = threading.Event()
        with putlab_routes._SCREEN_SLOT:
            t = threading.Thread(target=lambda c=compute, d=done: (c(), d.set()))
            t.start()
            assert not done.wait(0.3), f"{name} warm ran without the screen slot"
        t.join(5)
        assert done.is_set()


def _fake_signal_result(*symbols: str) -> SignalTestResult:
    """An empty-universe signal test (the real pure path, so the shape is the
    model's own) whose ``per_name`` lists ``symbols``."""
    ev = evaluate_screens([], top_k=5, n_random=10)
    names = [
        NameRecord(symbol=sym, n_eligible_periods=3, by_regime=[], screens=[]) for sym in symbols
    ]
    return SignalTestResult.model_validate(
        {
            **{f: getattr(ev, f) for f in Evaluation.model_fields},
            "per_name": names,
            "as_of": dt.date(2026, 10, 9),
            "moneyness_pct": None,
            "strike_rule": "delta",
            "target_delta": 0.10,
            "tenor_weeks": 4.0,
            "signal_years": 4.0,
            "top_k": 5,
            "n_random": 10,
            "seed": 0,
            "universe_size": 3,
        }
    )


def _fake_bakeoff() -> MetricScreenComparison:
    return MetricScreenComparison(
        as_of=dt.date(2026, 10, 9),
        moneyness_pct=5.0,
        tenor_weeks=4.0,
        lookback_years=4.0,
        top_k=5,
        universe_size=3,
        baseline_roi=0.0,
        n_comparisons=0,
        fdr_alpha=0.1,
        entries=[],
    )


class _RecordingLock:
    """A real lock that records how every acquisition was made."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.acquisitions: list[tuple[bool, float]] = []

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        self.acquisitions.append((blocking, timeout))
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


def test_ranking_and_bakeoff_never_screen_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two memos would otherwise screen in parallel on one shared CPU -- the
    2026-10-08 health-check failure. Driven through the real closures: a test
    that handed `memo.get` its own compute would bypass the slot entirely."""
    slot = _RecordingLock()
    monkeypatch.setattr(putlab_routes, "_SCREEN_SLOT", slot)
    reset_all()
    in_ranking, release, bakeoff_runs = threading.Event(), threading.Event(), []

    def slow_rank(*_a: object, **_k: object) -> object:
        in_ranking.set()
        assert release.wait(5)
        return putlab_routes.UniverseRanking(
            as_of=dt.date(2026, 10, 9),
            moneyness_pct=5.0,
            tenor_weeks=4.0,
            lookback_years=4.0,
            notional=1000.0,
            ranked=[],
        )

    def fake_bakeoff(*_a: object, **_k: object) -> object:
        bakeoff_runs.append(1)
        return _fake_bakeoff()

    monkeypatch.setattr(putlab_routes, "rank_universe", slow_rank)
    monkeypatch.setattr(putlab_routes, "compare_metric_screens", fake_bakeoff)
    store = DeltaLakeStore(tmp_path)
    app.dependency_overrides[get_lake_store] = lambda: store
    try:
        ranking = threading.Thread(
            target=putlab_routes._rank_cached,
            kwargs={
                "store": store,
                "moneyness_pct": 5.0,
                "tenor_weeks": 4.0,
                "years": 4.0,
                "resolved": dt.date(2026, 10, 9),
            },
        )
        ranking.start()
        assert in_ranking.wait(5)
        responses: list[int] = []
        bakeoff = threading.Thread(
            target=lambda: responses.append(
                TestClient(app)
                .get(
                    "/api/putlab/metric-screen",
                    params={"moneyness_pct": 5, "tenor_weeks": 4, "years": 4, "top_k": 5},
                )
                .status_code
            )
        )
        bakeoff.start()
        # Wait until the bake-off has actually reached the slot (the recording
        # lock logs the attempt before blocking), so the check below cannot
        # pass merely because its thread had not got there yet.
        deadline = time.monotonic() + 10
        while len(slot.acquisitions) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(slot.acquisitions) >= 2, "the bake-off never reached the screen slot"
        time.sleep(0.5)
        assert bakeoff_runs == [], "the bake-off screened while the ranking held the slot"
        release.set()
        ranking.join(5)
        bakeoff.join(10)
        assert responses == [200]
        assert bakeoff_runs == [1]
        # Every acquisition waited without a timeout: a timed-out fall-through
        # would also pass the steps above once the ranking finished.
        assert slot.acquisitions and all(
            blocking and timeout == -1 for blocking, timeout in slot.acquisitions
        )
    finally:
        app.dependency_overrides.clear()
        reset_all()


def test_metric_screen_returns_bakeoff(client: TestClient) -> None:
    resp = client.get(
        "/api/putlab/metric-screen",
        params={"moneyness_pct": 10, "tenor_weeks": 4, "years": 1, "top_k": 2},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) >= {
        "as_of",
        "moneyness_pct",
        "tenor_weeks",
        "lookback_years",
        "top_k",
        "universe_size",
        "baseline_roi",
        "entries",
    }
    # Only spy has data in the fixture, so one name is scored across seven screens.
    assert body["universe_size"] == 1
    assert len(body["entries"]) == 7
    entry = body["entries"][0]
    assert set(entry) >= {
        "metric",
        "label",
        "top_k_assets",
        "roi_on_premium",
        "hit_rate",
        "combined_max_drawdown",
        "verdict",
        "regime_slices",
        "spearman_vs_payoff",
        "lift_vs_baseline",
    }
    assert entry["top_k_assets"] == ["spy"]
    assert entry["verdict"] in {"confirmed", "regime_only", "failed", "untested"}


def test_metric_screen_404_without_vix(tmp_path: Path) -> None:
    """No VIX in the store -> the regime timeline is missing -> 404."""
    store = DeltaLakeStore(tmp_path)
    today = dt.datetime.now(dt.UTC).date()
    _seed_ohlcv(store, "spy", today)  # OHLCV but deliberately no VIX
    reset_all()
    app.dependency_overrides[get_lake_store] = lambda: store
    try:
        resp = TestClient(app).get("/api/putlab/metric-screen", params={"years": 1})
        assert resp.status_code == 404
    finally:
        app.dependency_overrides.pop(get_lake_store, None)


def test_backtest_carries_spot(client: TestClient) -> None:
    body = client.get("/api/putlab/backtest", params={"asset": "spy", "years": 1}).json()
    assert body["spot"] > 0
    # strike at 5% OOM is spot below-by-5%; the UI shows this in real $.
    assert body["cycles"][0]["strike"] == pytest.approx(body["cycles"][0]["spot"] * 0.95)


def test_regimes_endpoint(client: TestClient) -> None:
    resp = client.get("/api/putlab/regimes")
    assert resp.status_code == 200
    body = resp.json()
    assert body["current"] in {"calm", "elevated", "crisis"}
    assert body["segments"]
    seg = body["segments"][0]
    assert set(seg) == {"regime", "start", "end", "n_days"}
    assert sum(body["day_counts"].values()) == sum(s["n_days"] for s in body["segments"])


def _seed_hy(store: DeltaLakeStore, dataset: str, day: dt.date, obs: list[dt.date]) -> None:
    frame = pd.DataFrame(
        {
            "series_id": "BAMLH0A0HYM2",
            "obs_date": pd.to_datetime(obs),
            "value": 4.0,
            "vintage_date": pd.to_datetime(obs),
        }
    )
    store.write_bronze(dataset, day, frame)


@pytest.mark.parametrize(
    ("first_live_obs", "status"),
    [(dt.date(2025, 11, 4), 200), (dt.date(2025, 11, 20), 500)],
    ids=["healthy-seam", "17-day-gap"],
)
def test_regimes_seam_breach_is_a_500_not_a_silent_vix_fallback(
    client: TestClient, first_live_obs: dt.date, status: int
) -> None:
    """A broken archive/live seam is a data fault: it must surface as a 500, not
    as a 404 (a LookupError) or as quietly VIX-only labels. The healthy seam is
    the positive control."""
    store = app.dependency_overrides[get_lake_store]()
    day = dt.date(2026, 1, 5)
    _seed_hy(store, "credit_archive", day, [dt.date(2025, 10, 31), dt.date(2025, 11, 3)])
    _seed_hy(store, "credit", day, [first_live_obs, first_live_obs + dt.timedelta(days=1)])
    resp = TestClient(app, raise_server_exceptions=False).get("/api/putlab/regimes")
    assert resp.status_code == status


def test_regimes_archive_without_live_hy_is_a_500(client: TestClient) -> None:
    store = app.dependency_overrides[get_lake_store]()
    _seed_hy(store, "credit_archive", dt.date(2026, 1, 5), [dt.date(2025, 11, 3)])
    resp = TestClient(app, raise_server_exceptions=False).get("/api/putlab/regimes")
    assert resp.status_code == 500


def test_data_quality_endpoint(client: TestClient) -> None:
    resp = client.get("/api/putlab/data-quality", params={"asset": "spy"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["asset"] == "spy"
    assert body["n_bars"] > 0
    assert body["n_suspicious"] == len(body["flags"])


def test_data_quality_404_unknown(client: TestClient) -> None:
    assert client.get("/api/putlab/data-quality", params={"asset": "nope"}).status_code == 404


def test_cadence_known_and_unknown(client: TestClient) -> None:
    known = client.get("/api/putlab/cadence", params={"asset": "spy"})
    assert known.status_code == 200
    assert known.json()["cadence"] == "weekly"
    assert known.json()["symbol"] == "SPY"

    unknown = client.get("/api/putlab/cadence", params={"asset": "zzz"})
    assert unknown.status_code == 200
    body = unknown.json()
    assert body["symbol"] == "ZZZ"
    assert "assumed" in body["label"].lower()  # flagged as a default, not a verified listing


def test_cadence_prefers_a_live_snapshot_over_the_static_table(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    today = dt.datetime.now(dt.UTC).date()
    dates = [today + dt.timedelta(days=d) for d in range(0, 90, 30)]  # monthly gaps
    df = pd.DataFrame(
        {
            "symbol": pd.Series(["IWM"] * len(dates), dtype="object"),
            "expiration_date": pd.Series(pd.to_datetime(dates), dtype="datetime64[ns]"),
        }
    )
    store.write_bronze(options_expiry_dataset_id("iwm"), today, df)
    app.dependency_overrides[get_lake_store] = lambda: store
    try:
        resp = TestClient(app).get("/api/putlab/cadence", params={"asset": "iwm"})
    finally:
        app.dependency_overrides.pop(get_lake_store, None)

    assert resp.status_code == 200
    body = resp.json()
    # IWM is "weekly" in the static table; the live snapshot must override it.
    assert body["cadence"] == "monthly"
    assert body["label"] == "Monthlies (live)"


def test_accuracy_never_404s_even_with_nothing_to_report(client: TestClient) -> None:
    """The constitutional guarantee. A 404 here would let the frontend render
    an empty space where the size of the error belongs, and an empty space
    reads as "no concerns"."""
    resp = client.get(
        "/api/putlab/accuracy",
        params={"asset": "zzzz", "moneyness_pct": 5, "tenor_weeks": 4, "years": 1},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["model"]["applicability"] == "unmeasured"
    assert body["model"]["expected_optimism"] is None
    assert body["data_quality_note"] == "no price snapshot to scan"
    assert body["assumptions"]  # never depends on the lake


def test_accuracy_reports_the_regime_mix_and_the_input_scan(client: TestClient) -> None:
    resp = client.get(
        "/api/putlab/accuracy",
        params={"asset": "spy", "moneyness_pct": 5, "tenor_weeks": 4, "years": 1},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["asset"] == "SPY"
    # The seeded VIX oscillates across all three buckets, so the mix is real.
    assert sum(s["share"] for s in body["model"]["regime_mix"]) == pytest.approx(1.0)
    assert body["data_quality_flags"] is not None
    assert body["model"]["caveat"]


def test_accuracy_tells_the_frontend_what_priced_the_result(client: TestClient) -> None:
    """The provenance block on the surface is served from here.

    Asserted at the API boundary rather than only in the research layer
    because the frontend reads THIS shape: a key silently renamed or dropped
    would blank the block, and a blank provenance block reads as "priced from
    real quotes" -- the one conclusion it exists to prevent.
    """
    resp = client.get(
        "/api/putlab/accuracy",
        params={"asset": "spy", "moneyness_pct": 5, "tenor_weeks": 4, "years": 1},
    )

    assert resp.status_code == 200
    cov = resp.json()["quote_coverage"]
    # The roll engine is still Black-Scholes at a flat vol (docs/adr/0004), so
    # this must read "model" no matter how much vendor history the lake holds.
    assert cov["priced_from"] == "model"
    assert set(cov) == {
        "priced_from",
        "real_quotes_available",
        "window_months",
        "months_present",
        "months_missing",
        "complete",
        "panel_first_month",
        "panel_last_month",
        "note",
    }
    # Windowed, like every other block in the report.
    assert cov["months_present"] + cov["months_missing"] == cov["window_months"]
    assert cov["note"]


def _counted(monkeypatch: pytest.MonkeyPatch, name: str) -> list[int]:
    """Count the calls ``putlab_routes`` makes to its imported ``name``."""
    calls: list[int] = []
    real = getattr(putlab_routes, name)

    def counted(*args: object, **kwargs: object) -> object:
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(putlab_routes, name, counted)
    return calls


def test_accuracy_is_cached_per_parameter_set(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _counted(monkeypatch, "compute_accuracy_report")
    params = {"asset": "spy", "moneyness_pct": 5, "tenor_weeks": 4, "years": 1}
    first = client.get("/api/putlab/accuracy", params=params).json()
    assert client.get("/api/putlab/accuracy", params=params).json() == first
    assert calls == [1]
    client.get("/api/putlab/accuracy", params={**params, "years": 2})
    assert calls == [1, 1]


def test_a_lake_with_no_cboe_snapshot_caches_the_absent_residual(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rediscovering "there is no snapshot" by replaying 438 rolls on every
    request would be the slowest possible way to serve a null."""
    calls = _counted(monkeypatch, "compute_index_replication")
    params = {"asset": "spy", "moneyness_pct": 5, "tenor_weeks": 4, "years": 1}
    first = client.get("/api/putlab/accuracy", params=params).json()
    assert first["model"]["reference"] is None  # no residual: nothing replicated
    replayed = len(calls)
    assert replayed == len(putlab_routes.RESIDUAL_PROGRAMS)  # each tried, and each absent
    # Another parameter set misses the report memo but not the replication's.
    client.get("/api/putlab/accuracy", params={**params, "years": 2})
    assert len(calls) == replayed


def test_sweep_tells_the_client_where_the_pricer_stops_being_trustworthy(
    client: TestClient,
) -> None:
    """The grid deliberately shows strikes deeper than the flat-vol model can
    price, so the client has to be able to mark them. It reads the threshold
    from the server rather than hard-coding a second copy of the number that
    would drift from `research/backtest/sweep.py` (docs/adr/0018)."""
    from tail_lab.research.backtest.sweep import MODEL_PRICED_MAX_MONEYNESS_PCT

    resp = client.get("/api/putlab/sweep", params={"asset": "spy", "notional": 1000, "years": 1})
    assert resp.status_code == 200
    body = resp.json()

    assert body["model_priced_max_moneyness_pct"] == MODEL_PRICED_MAX_MONEYNESS_PCT
    # ...and there is something for the client to mark.
    assert any(c["moneyness_pct"] > MODEL_PRICED_MAX_MONEYNESS_PCT for c in body["cells"])


def test_leaderboards_best_cell_carries_its_own_stats(client: TestClient) -> None:
    """Every ``best_*`` field describes the same run, so the Workspace's
    best-return view can print a whole strategy per row without mixing two."""
    resp = client.get(
        "/api/putlab/leaderboard", params={"moneyness_pct": 5, "tenor_weeks": 4, "years": 1}
    )
    assert resp.status_code == 200
    ranked = resp.json()["ranked"]
    assert ranked
    scored = [r for r in ranked if r["best_annualized"] is not None]
    assert scored, "no name scored a best cell"
    for row in scored:
        for field in (
            "best_moneyness_pct",
            "best_tenor_weeks",
            "best_roi_on_premium",
            "best_hit_rate",
            "best_n_cycles",
            "best_verdict",
            "best_q_source",
            "best_priced_from",
        ):
            assert row[field] is not None, field
        # The headline never advertises a strike the model cannot price.
        assert row["best_moneyness_pct"] <= 10.0


def test_roll_schedule_is_placeable_order_intent(client: TestClient) -> None:
    """The one artefact that crosses adr/0007's wall. It has to be actionable by
    something that cannot see this codebase, and honest about what it is."""
    resp = client.get(
        "/api/putlab/roll-schedule",
        params={"moneyness_pct": 5, "tenor_weeks": 4, "years": 1, "notional": 1000, "top_k": 3},
    )
    assert resp.status_code == 200
    body = resp.json()

    assert len(body["schedule_id"]) == 16
    assert body["premium_budget_per_leg"] == 1000
    assert 0 < len(body["legs"]) <= 3
    assert body["execution_notes"]
    assert "not advice" in body["basis"].lower()

    leg = body["legs"][0]
    assert leg["action"] == "BUY_PUT"
    assert leg["rank"] == 1
    # A strike a broker could snap to, derived from this leg's own moneyness.
    assert leg["target_strike"] == pytest.approx(leg["spot"] * (1 - leg["moneyness_pct"] / 100))
    assert leg["premium_budget"] == 1000
    # The model's own price travels with the order so the fill can be compared
    # against it -- that gap is the open question in adr/0018.
    assert leg["model_premium"] is not None and leg["model_premium"] > 0
    assert leg["model_contracts"] >= 1
    # Never a strike the pricer cannot price (adr/0018).
    assert leg["moneyness_pct"] <= 10.0


def test_marked_schedule_reports_no_quotes_when_no_chain_was_collected(
    client: TestClient,
) -> None:
    """The fixture lake carries OHLCV and VIX but no option_chain_snapshot, which
    is exactly the state this route must survive: it is the state the platform
    was in until 2026-08-26, and the state it returns to for any as-of before
    the first sweep. Every leg marks not_collected -- a gap in the data, never a
    silent zero and never a crash."""
    resp = client.get(
        "/api/putlab/roll-schedule/marked",
        params={"moneyness_pct": 5, "tenor_weeks": 4, "years": 1, "notional": 1000, "top_k": 3},
    )
    assert resp.status_code == 200
    body = resp.json()

    assert body["quoted_legs"] == 0
    assert body["quote_session"] is None
    assert body["marks_notes"]
    for leg in body["legs"]:
        assert leg["quote_status"] == "not_collected"
        assert leg["listed_strike"] is None
        assert leg["market_contracts"] is None


def test_marking_preserves_the_screen_identity(client: TestClient) -> None:
    """An executor dedupes on schedule_id. Marking says what the market thinks
    of a recommendation; it must not look like a different recommendation."""
    params = {"moneyness_pct": 5, "tenor_weeks": 4, "years": 1, "notional": 1000, "top_k": 3}
    plain = client.get("/api/putlab/roll-schedule", params=params).json()
    marked = client.get("/api/putlab/roll-schedule/marked", params=params).json()

    assert marked["schedule_id"] == plain["schedule_id"]
    assert [leg["asset"] for leg in marked["legs"]] == [leg["asset"] for leg in plain["legs"]]
    # ...and the screen's own fields are carried through untouched.
    assert marked["legs"][0]["target_strike"] == plain["legs"][0]["target_strike"]
    assert marked["legs"][0]["model_premium"] == plain["legs"][0]["model_premium"]


def test_roll_schedule_is_stable_for_the_same_screen(client: TestClient) -> None:
    """An executor dedupes on schedule_id; re-fetching must not look like a new
    set of orders to place."""
    params = {"moneyness_pct": 5, "tenor_weeks": 4, "years": 1, "notional": 1000, "top_k": 3}
    first = client.get("/api/putlab/roll-schedule", params=params).json()
    second = client.get("/api/putlab/roll-schedule", params=params).json()
    assert first["schedule_id"] == second["schedule_id"]

    bigger = client.get("/api/putlab/roll-schedule", params={**params, "notional": 5000}).json()
    assert bigger["schedule_id"] != first["schedule_id"]


def test_both_schedule_routes_mark_and_log_from_the_research_call(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Each route is deps, one ``research/backtest/roll_schedule_reads`` call
    and its log (ADR 0037 Decision 5): the marked route quotes SPY against a
    chain collected today, and both write the ``putlab.roll_schedule`` line,
    the marked route its own line after it, field by field."""
    from tail_lab.config import Settings
    from tail_lab.contracts.option_chain import DATASET
    from tests.test_research_dividends import seed_tiingo_eod

    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    seed_tiingo_eod(store, ["spy"], today)
    spot = float(store.read_bronze_as_of(dataset_id("spy"), today)["close"].iloc[-1])
    store.write_bronze(
        DATASET,
        today,
        pd.DataFrame(
            [
                {
                    "underlying": "SPY",
                    "quote_date": pd.Timestamp(today),
                    "expiration": pd.Timestamp(today + dt.timedelta(weeks=weeks)),
                    "strike": round(spot * pct / 100, 2),
                    "bid": 0.01 * pct * weeks,
                    "ask": 0.0105 * pct * weeks,
                    "volume": 5,
                    "open_interest": 500,
                    "spot": spot,
                    "iv": 0.25,
                    "delta": -0.1,
                    "theo": None,
                }
                for weeks in range(1, 10)
                for pct in range(70, 101)
            ]
        ),
    )
    monkeypatch.setattr(putlab_routes, "get_settings", lambda: Settings(code_sha="abc1234"))
    params = {"moneyness_pct": 5, "tenor_weeks": 4, "years": 1, "notional": 1000, "top_k": 3}
    with caplog.at_level("INFO", logger="tail_lab.api.putlab"):
        plain = client.get("/api/putlab/roll-schedule", params=params).json()
        marked = client.get("/api/putlab/roll-schedule/marked", params=params).json()

    assert [leg["asset"] for leg in marked["legs"]] == ["spy"]
    assert marked["legs"][0]["quote_status"] == "quoted"
    assert marked["quoted_legs"] == 1 and marked["quote_session"] == today.isoformat()
    tiingo = store.bronze_snapshot_id("tiingo_eod", today)
    schedule_line = (
        f"event=putlab.roll_schedule ranking_dividend_snapshot={tiingo} "
        f"premium_dividend_snapshot={tiingo} as_of={today} moneyness_pct=5 tenor_weeks=4 "
        f"years=1 notional=1000 code_sha=abc1234 schedule_id={plain['schedule_id']} n_legs=1 "
        f"snapshots={store.bronze_snapshot_id(dataset_id('spy'), today)};{tiingo}"
    )
    lines = [
        r.getMessage()
        for r in caplog.records
        if "event=putlab.roll_schedule" in r.getMessage()
        or "event=api.putlab.roll_schedule_marked" in r.getMessage()
    ]
    assert lines == [
        schedule_line,
        schedule_line,
        f"event=api.putlab.roll_schedule_marked as_of={today} "
        f"schedule_id={plain['schedule_id']} legs=1 quoted=1 quote_session={today} "
        f"chain_snapshot={store.bronze_snapshot_id(DATASET, today)}",
    ]


_SCHEDULE_CALLS = ("compute_roll_schedule", "compute_marked_schedule")


@pytest.mark.parametrize(
    ("path", "research"),
    [
        ("/api/putlab/roll-schedule", "compute_roll_schedule"),
        ("/api/putlab/roll-schedule/marked", "compute_marked_schedule"),
    ],
)
def test_each_schedule_route_serves_its_one_research_call(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str, research: str
) -> None:
    """At runtime, each route quotes its legs through ``compute_roll_schedule``
    once, and only the marked route marks them. A route that quoted its legs
    inline would serve the same body, so only the call shows it."""
    calls = {name: _counted(monkeypatch, name) for name in _SCHEDULE_CALLS}
    params = {"moneyness_pct": 5, "tenor_weeks": 4, "years": 1, "top_k": 3}
    assert client.get(path, params=params).status_code == 200
    assert {name: len(c) for name, c in calls.items()} == {
        "compute_roll_schedule": 1,
        "compute_marked_schedule": int(research == "compute_marked_schedule"),
    }


def _seed_chain(store: DeltaLakeStore, ingest_date: dt.date) -> None:
    from tail_lab.contracts.option_chain import DATASET
    from tail_lab.research.surface.paretan import ParetanTail

    tail = ParetanTail(alpha=3.0, karamata_l=0.05, basis="returns")
    rows = []
    for k in range(945, 600, -5):
        p = tail.put_price(strike=float(k), spot=1000.0)
        rows.append(
            {
                "underlying": "SPY",
                "quote_date": pd.Timestamp(ingest_date),
                "expiration": pd.Timestamp(ingest_date + dt.timedelta(days=30)),
                "strike": float(k),
                "bid": p * 0.98,
                "ask": p * 1.02,
                "volume": 1,
                "open_interest": 500,
                "spot": 1000.0,
                "iv": 0.25,
                "delta": None,
                "theo": None,
            }
        )
    store.write_bronze(DATASET, ingest_date, pd.DataFrame(rows))


def test_surface_serves_implied_side_with_refused_realised_and_provenance(
    client: TestClient,
) -> None:
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_chain(store, today)
    resp = client.get(
        "/api/putlab/surface",
        params={"asset": "spy", "moneyness_pct": 7, "as_of": today.isoformat()},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["chain_snapshot"] and body["ohlcv_snapshot"] and body["code_sha"]
    surface = body["surface"]
    assert "fixed moneyness" in surface["parameterisation"]
    assert surface["r"] == 0.04 and surface["q"] == 0.019
    assert surface["anchors"]["dispersion"] < 1e-6
    assert surface["anchors"]["readings"][0]["fit"]["alpha"] == pytest.approx(3.0, abs=1e-3)
    assert surface["realised"]["alpha"] is None and surface["realised"]["refusal"]
    assert surface["alpha_gap"] is None and surface["alpha_gap_reason"]
    assert 0 < len(surface["ladder"]) <= 8


def test_surface_404s_without_a_chain_or_a_listed_name(client: TestClient) -> None:
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    params = {"asset": "spy", "as_of": today.isoformat()}
    assert client.get("/api/putlab/surface", params=params).status_code == 404
    _seed_chain(store, today)
    reset_all()
    assert client.get("/api/putlab/surface", params={**params, "asset": "qqq"}).status_code == 404


def test_surface_never_reads_the_optionsdx_panel(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every table the store touches resolves through ``_table_uri``, whichever
    read method asked (a frame, a cited frame, projected columns, a DuckDB
    relation), so the spy sees every dataset the route reads."""
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_chain(store, today)
    seen: list[str] = []
    real = store._table_uri

    def spy(key: str) -> str:
        seen.append(key)
        return real(key)

    monkeypatch.setattr(store, "_table_uri", spy)
    resp = client.get("/api/putlab/surface", params={"asset": "spy", "as_of": today.isoformat()})
    assert resp.status_code == 200
    assert {"bronze/option_chain_snapshot", "bronze/ohlcv_spy"} <= set(seen)
    assert not any("optionsdx" in key for key in seen), seen


def test_surface_and_strike_preview_never_splice_the_panel(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both routes read OHLCV alone (their docstrings): a route switched to
    the splicing reader would call ``with_panel_prehistory_cited`` (which
    every splice, ``with_panel_prehistory`` included, goes through) and fail
    here."""
    from tail_lab.research.backtest import put_roll, quote_fills

    calls: list[str] = []
    real = quote_fills.with_panel_prehistory_cited

    def spy(*args: object, **kwargs: object) -> object:
        calls.append("spliced")
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(quote_fills, "with_panel_prehistory_cited", spy)
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_chain(store, today)
    for path, params in (
        ("/api/putlab/surface", {"asset": "spy", "as_of": today.isoformat()}),
        (
            "/api/putlab/strike-preview",
            {"asset": "spy", "target_delta": 0.10, "as_of": today.isoformat()},
        ),
    ):
        assert client.get(path, params=params).status_code == 200
    assert calls == []
    # The spy is live: the splicing reader does reach it.
    put_roll.load_asof_series(store, "spy", today)
    assert calls == ["spliced"]


def test_the_surface_serves_its_one_research_call_and_logs_its_run(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """ADR 0037 Decision 5: the route is deps, one ``compute_surface`` call
    (the reads and the dividend fallback, in ``research/surface/reads.py``),
    its ``code_sha`` stamp and its log. A route reading the lake inline
    would serve the same body, so only the call shows it; the memo serves a
    repeat without a second call or a second line. The line is pinned field
    by field: it is the only record of which snapshots a reading came from."""
    from tail_lab.config import Settings
    from tail_lab.contracts.option_chain import DATASET
    from tests.test_research_dividends import seed_tiingo_eod

    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_chain(store, today)
    seed_tiingo_eod(store, ["spy"], today)
    monkeypatch.setattr(putlab_routes, "get_settings", lambda: Settings(code_sha="abc1234"))
    calls = _counted(monkeypatch, "compute_surface")
    params = {"asset": "SPY", "moneyness_pct": 7, "as_of": today.isoformat()}
    with caplog.at_level("INFO", logger="tail_lab.api.putlab"):
        body = client.get("/api/putlab/surface", params=params).json()
        assert client.get("/api/putlab/surface", params=params).json() == body
    assert calls == [1]
    chain = store.bronze_snapshot_id(DATASET, today)
    ohlcv = store.bronze_snapshot_id(dataset_id("spy"), today)
    assert (body["chain_snapshot"], body["ohlcv_snapshot"], body["code_sha"]) == (
        chain,
        ohlcv,
        "abc1234",
    )
    surface = body["surface"]
    lines = [
        r.getMessage() for r in caplog.records if "event=api.putlab.surface " in r.getMessage()
    ]
    assert lines == [
        f"event=api.putlab.surface dividend_snapshot={store.bronze_snapshot_id('tiingo_eod', today)} "
        f"asset=spy as_of={today} moneyness_pct=7 tenor_days=30 "
        f"expiration={surface['expiration']} chain_snapshot={chain} ohlcv_snapshot={ohlcv} "
        f"code_sha=abc1234 anchors=3 dispersion={surface['anchors']['dispersion']:.6g}"
    ]


# ---------------------------------------------------------------- Overlay


def _seed_cboe(store: DeltaLakeStore, ingest_date: dt.date) -> None:
    dates = pd.bdate_range(end=ingest_date, periods=400)
    rng = np.random.default_rng(5)
    level = 100 * np.cumprod(1 + rng.normal(0.0003, 0.01, len(dates)))
    frames = [
        pd.DataFrame({"index_symbol": s, "trade_date": dates, "close": level * k})
        for s, k in (("SPX", 1.0), ("PPUT", 0.5))
    ]
    store.write_bronze("cboe_strategy", ingest_date, pd.concat(frames, ignore_index=True))


def test_hedge_overlay_404s_without_a_cboe_snapshot(client: TestClient) -> None:
    resp = client.get("/api/putlab/hedge-overlay")
    assert resp.status_code == 404
    assert "no Cboe strategy indices" in resp.json()["detail"]


def test_hedge_overlay_carries_its_snapshot_and_logs_each_verdict(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_cboe(store, today)

    with caplog.at_level("INFO", logger="tail_lab"):
        resp = client.get("/api/putlab/hedge-overlay")

    assert resp.status_code == 200
    body = resp.json()
    # A result is never shown without the snapshot it was computed from.
    assert body["cboe_snapshot"]
    assert [p["index_symbol"] for p in body["overlay"]["programs"]] == ["PPUT"]
    line = next(r.getMessage() for r in caplog.records if "hedge_overlay" in r.getMessage())
    assert "cboe_snapshot=" in line
    assert "PPUT_full_outcome=" in line and "PPUT_full_margin=" in line
    assert "PPUT_full_clipped=false" in line
    assert f"code_sha={body['code_sha']}" in line
    for field in (
        "start",
        "end",
        "requested",
        "best_weight",
        "best_weight_risk_adjusted",
        "outcome_risk_adjusted",
        "legs",
        "recommended",
        "sizing_reason",
        "w_star",
        "w_star_grid",
        "margins",
        "rck_interval",
        "w_rck",
        "rck_meets",
    ):
        assert f" PPUT_full_{field}=" in line, field
    # Sizing is withheld here, so there is no held size to judge.
    assert "PPUT_full_rck_meets=withheld" in line
    # No tiingo_eod in this lake: the assumed fallback, labelled, and no size.
    assert "dividend_source=assumed" in line and "tiingo_snapshot=none" in line
    assert "PPUT_full_recommended=withheld" in line
    assert body["tiingo_snapshot"] is None and body["rates_snapshot"] is None
    # Each leg entry carries its name, outcome and margin.
    legs = line.split(" PPUT_full_legs=")[1].split()[0].split(",")
    assert [e.split(":")[0] for e in legs] == ["q0.014", "q0.019", "q0.024"]
    assert all(e.split(":")[1] in {"holds", "inconclusive", "fails"} for e in legs)
    margins = [float(e.split(":")[2]) for e in legs]
    assert margins == pytest.approx(
        [r["margin"] for r in body["overlay"]["programs"][0]["windows"][-1]["legs"]],
        abs=1e-6,
    )
    # 400 days of history cannot cover 2005-2016: the refusal is logged too.
    assert "PPUT_cole_unavailable=" in line
    assert "VXTH_missing=" in line
    assert "cole" in body["overlay"]["programs"][0]["unavailable"]
    # Memoised: a repeat read is served, not rebuilt (it would log again).
    caplog.clear()
    with caplog.at_level("INFO", logger="tail_lab"):
        assert client.get("/api/putlab/hedge-overlay").json() == body
    assert "api.putlab.hedge_overlay" not in caplog.text


def _seed_dividends(store: DeltaLakeStore, ingest_date: dt.date, *, rates: bool) -> None:
    """SPY's Tiingo rows on the Cboe calendar (and DGS3MO, optionally), so
    the Book runs on the measured index leg."""
    from tests.test_research_backtest_index_leg import rates_rows, spy_rows

    dates = pd.bdate_range(end=ingest_date, periods=400)
    store.write_bronze("tiingo_eod", ingest_date, spy_rows(dates))
    if rates:
        obs = pd.bdate_range(end=ingest_date, periods=800)
        store.write_bronze(
            "rates", ingest_date, rates_rows(obs, first_vintage="2005-06-28", value=2.0)
        )


def test_hedge_overlay_on_measured_dividends_cites_them_and_sizes_the_hedge(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_cboe(store, today)
    _seed_dividends(store, today, rates=True)
    with caplog.at_level("INFO", logger="tail_lab"):
        resp = client.get("/api/putlab/hedge-overlay")
    assert resp.status_code == 200
    body = resp.json()
    assert body["tiingo_snapshot"].startswith("tiingo_eod@")
    assert body["rates_snapshot"].startswith("rates@")
    overlay = body["overlay"]
    assert overlay["dividend_yield"] is None and overlay["dividend"]["source"] == "measured"
    full = overlay["programs"][0]["windows"][-1]
    assert [r["key"] for r in full["legs"]] == [
        {"kind": "leg", "leg": "base"},
        {"kind": "leg", "leg": "conservative"},
    ]
    assert full["sizing"]["recommended_ratio"] is not None
    line = next(r.getMessage() for r in caplog.records if "hedge_overlay" in r.getMessage())
    assert "dividend_source=measured" in line and "dividend_yield=measured" in line
    assert f"tiingo_snapshot={body['tiingo_snapshot']}" in line
    assert " PPUT_full_legs=base:" in line and ",conservative:" in line
    assert "PPUT_full_recommended=withheld" not in line


def test_hedge_overlay_without_rates_withholds_the_size_and_says_why(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_cboe(store, today)
    _seed_dividends(store, today, rates=False)
    with caplog.at_level("INFO", logger="tail_lab"):
        body = client.get("/api/putlab/hedge-overlay").json()
    full = body["overlay"]["programs"][0]["windows"][-1]
    assert body["rates_snapshot"] is None
    assert full["sizing"]["recommended_ratio"] is None
    assert full["sizing"]["reason"] == "sizing needs T-bills for the cash-drag check"
    line = next(r.getMessage() for r in caplog.records if "hedge_overlay" in r.getMessage())
    assert "PPUT_full_recommended=withheld" in line
    assert "conservative_reason=" in line


@pytest.mark.parametrize("error", [KeyError("store bug"), ValueError("corrupt parquet")])
def test_hedge_overlay_lets_a_store_bug_fail_loudly(error: Exception) -> None:
    """Only "the lake has no data" is a 404. A broken store is a 500, never
    relabelled as an empty lake (KeyError is a LookupError, hence the test)."""

    class BrokenStore:
        def read_bronze_snapshot_as_of(self, dataset: str, as_of: dt.date) -> BronzeSnapshot:
            raise error

    reset_all()
    app.dependency_overrides[get_lake_store] = lambda: BrokenStore()
    try:
        resp = TestClient(app, raise_server_exceptions=False).get("/api/putlab/hedge-overlay")
    finally:
        app.dependency_overrides.pop(get_lake_store, None)
    assert resp.status_code == 500


def test_hedge_overlay_logs_an_undefined_ratio_as_undefined_not_absent(
    client: TestClient, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """log_event drops None, so a missing risk-adjusted verdict would vanish
    from the run record instead of reading as undefined (STANDARDS §f)."""
    store = app.dependency_overrides[get_lake_store]()
    _seed_cboe(store, dt.datetime.now(dt.UTC).date())
    real = putlab_routes.compute_hedge_overlay

    def undefined_ratio(*args: object, **kwargs: object) -> HedgeOverlayRun:
        result = real(*args, **kwargs)  # type: ignore[arg-type]
        for program in result.overlay.programs:
            for w in program.windows:
                w.best_weight_risk_adjusted = None
                w.outcome_risk_adjusted = None
        return result

    monkeypatch.setattr(putlab_routes, "compute_hedge_overlay", undefined_ratio)
    with caplog.at_level("INFO", logger="tail_lab"):
        assert client.get("/api/putlab/hedge-overlay").status_code == 200
    line = next(r.getMessage() for r in caplog.records if "hedge_overlay" in r.getMessage())
    assert "PPUT_full_outcome_risk_adjusted=undefined" in line
    assert "PPUT_full_best_weight_risk_adjusted=undefined" in line


# ---------------------------------------------------------------- Book plan


def test_book_plan_404s_without_a_cboe_snapshot(client: TestClient) -> None:
    resp = client.get("/api/putlab/book-plan")
    assert resp.status_code == 404
    assert "no Cboe strategy indices" in resp.json()["detail"]


@pytest.mark.parametrize(
    ("params", "detail"),
    [
        ({"program": "LTV"}, "program must be one of"),
        ({"comparator": "QQQ"}, "comparator must be one of"),
        ({"e0": 0, "monthly": 0}, "a plan needs"),
    ],
)
def test_book_plan_rejects_a_bad_request(
    client: TestClient, params: dict[str, object], detail: str
) -> None:
    resp = client.get("/api/putlab/book-plan", params=params)
    assert resp.status_code == 422
    assert detail in resp.json()["detail"]


def test_book_plan_carries_provenance_and_logs_the_verdict(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    store = app.dependency_overrides[get_lake_store]()
    _seed_cboe(store, dt.datetime.now(dt.UTC).date())
    with caplog.at_level("INFO", logger="tail_lab"):
        resp = client.get(
            "/api/putlab/book-plan", params={"horizon_years": 1, "monthly": 100, "e0": 1000}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["cboe_snapshot"]
    assert body["rates_snapshot"] is None and body["tiingo_snapshot"] is None
    plan = body["plan"]
    assert plan["refusal"] is None and plan["rolling"]["n_starts"] > 0
    line = next(r.getMessage() for r in caplog.records if "book_plan" in r.getMessage())
    for field in (
        f"code_sha={body['code_sha']}",
        "rates_snapshot=none",
        "program=PPUT",
        "comparator=spx",
        "hedged_irr=",
        "share_ahead=",
        "legs=q0.014:",
        "tiingo_snapshot=none",
        "dividend_source=assumed",
        "dividend_yield=0.019",
    ):
        assert field in line, field
    # Memoised: a repeat read is served, not rebuilt (it would log again).
    caplog.clear()
    with caplog.at_level("INFO", logger="tail_lab"):
        again = client.get(
            "/api/putlab/book-plan", params={"horizon_years": 1, "monthly": 100, "e0": 1000}
        )
    assert again.json() == body
    assert "book_plan" not in caplog.text


def test_book_plan_on_measured_dividends_cites_tiingo_and_logs_both_legs(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_cboe(store, today)
    _seed_dividends(store, today, rates=True)
    with caplog.at_level("INFO", logger="tail_lab"):
        resp = client.get(
            "/api/putlab/book-plan", params={"horizon_years": 1, "monthly": 100, "e0": 1000}
        )
    body = resp.json()
    assert body["tiingo_snapshot"].startswith("tiingo_eod@")
    assert [y["key"]["leg"] for y in body["plan"]["legs"]] == ["base", "conservative"]
    line = next(r.getMessage() for r in caplog.records if "book_plan" in r.getMessage())
    assert "dividend_source=measured" in line and "legs=base:" in line


def test_book_plan_refuses_t_bills_inside_a_200_until_rates_exist(client: TestClient) -> None:
    """A comparator the lake cannot offer is a value the page shows, not an
    error that blanks the whole tab."""
    store = app.dependency_overrides[get_lake_store]()
    _seed_cboe(store, dt.datetime.now(dt.UTC).date())
    resp = client.get("/api/putlab/book-plan", params={"comparator": "bills", "horizon_years": 1})
    assert resp.status_code == 200
    plan = resp.json()["plan"]
    assert plan["window"] is None
    assert plan["refusal"] == "T-bills: no T-bill history in the lake yet (rates not ingested)"
    bills = next(o for o in plan["comparators"] if o["key"] == "bills")
    assert bills["available"] is False


# ---------------------------------------------------------------- Book model plan


def test_model_plan_offers_only_the_measured_depths(client: TestClient) -> None:
    resp = client.get("/api/putlab/book-plan/model", params={"moneyness_pct": 20})
    assert resp.status_code == 422
    assert "must be one of [5.0, 10.0]" in resp.json()["detail"]


def test_model_plan_404s_without_spx(client: TestClient) -> None:
    resp = client.get("/api/putlab/book-plan/model")
    assert resp.status_code == 404
    assert "no cboe_strategy known" in resp.json()["detail"]


def test_model_plan_carries_its_error_bar_and_logs_it(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    store = app.dependency_overrides[get_lake_store]()
    _seed_cboe(store, dt.datetime.now(dt.UTC).date())  # SPX; the fixture already has VIX
    with caplog.at_level("INFO", logger="tail_lab"):
        resp = client.get(
            "/api/putlab/book-plan/model",
            params={"moneyness_pct": 10, "horizon_years": 1, "monthly": 100, "put_share": 0.2},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["vix_snapshot"] and body["cboe_snapshot"]
    plan = body["plan"]
    assert plan["accuracy"]["vol_gap"] == 0.072
    assert plan["accounting"].startswith("contribution-funded")
    line = next(r.getMessage() for r in caplog.records if "book_plan_model" in r.getMessage())
    for field in (
        "vol_gap=0.072",
        "put_share=0.2",
        f"code_sha={body['code_sha']}",
        "vix_snapshot=",
    ):
        assert field in line, field


#: Each Book route: its one research call, its log event and the
#: (response field, dataset) pairs it cites.
_BOOK_ROUTES: dict[str, tuple[str, str, tuple[tuple[str, str], ...]]] = {
    "/api/putlab/hedge-overlay": (
        "compute_hedge_overlay",
        "api.putlab.hedge_overlay",
        (
            ("cboe_snapshot", "cboe_strategy"),
            ("tiingo_snapshot", "tiingo_eod"),
            ("rates_snapshot", "rates"),
        ),
    ),
    "/api/putlab/book-plan": (
        "compute_book_plan",
        "api.putlab.book_plan",
        (
            ("cboe_snapshot", "cboe_strategy"),
            ("rates_snapshot", "rates"),
            ("tiingo_snapshot", "tiingo_eod"),
        ),
    ),
    "/api/putlab/book-plan/model": (
        "compute_model_plan",
        "api.putlab.book_plan_model",
        (("cboe_snapshot", "cboe_strategy"), ("vix_snapshot", "vix")),
    ),
}


@pytest.mark.parametrize("path", list(_BOOK_ROUTES))
def test_each_book_route_makes_one_research_call_and_logs_once(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """ADR 0037 Decision 5: deps, the memo, one research call, the stamp
    and the log. A cold request makes the one call and writes one line
    citing what the response cites; a memo repeat makes neither."""
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_cboe(store, today)
    _seed_dividends(store, today, rates=True)
    name, event, cited = _BOOK_ROUTES[path]
    calls = _counted(monkeypatch, name)
    with caplog.at_level("INFO", logger="tail_lab.api.putlab"):
        body = client.get(path).json()
        assert client.get(path).json() == body
    assert calls == [1]
    (line,) = (r.getMessage() for r in caplog.records if f"event={event} " in r.getMessage())
    for field, dataset in cited:
        assert body[field] == store.bronze_snapshot_id(dataset, today), field
        assert f" {field}={body[field]} " in line, field


@pytest.mark.parametrize("path", list(_BOOK_ROUTES))
def test_each_book_route_cites_the_partitions_it_read(tmp_path: Path, path: str) -> None:
    """Each dataset's read sees a newer copy of its partition land while it
    runs (resolve TTL zero, as when the store's 45 s window expires). The
    response must cite the partitions read; an id looked up again after the
    reads, in the route or in research, would name the newer ones."""
    today = dt.datetime.now(dt.UTC).date()
    later = today + dt.timedelta(days=2)
    landed: list[str] = []

    class Racing(DeltaLakeStore):
        _RESOLVE_TTL_S = 0.0

        def _land(self, dataset: str, frame: pd.DataFrame) -> None:
            if dataset not in landed:
                landed.append(dataset)
                self.write_bronze(dataset, later, frame)

        def _read_bronze_partition(self, table_uri: str, snapshot_date: dt.date) -> pd.DataFrame:
            frame = super()._read_bronze_partition(table_uri, snapshot_date)
            self._land(table_uri.rstrip("/").rsplit("/", 1)[-1], frame)
            return frame

        def read_bronze_columns_as_of(
            self, dataset: str, as_of: dt.date, columns: list[str]
        ) -> pd.DataFrame:
            frame = super().read_bronze_columns_as_of(dataset, as_of, columns)
            self._land(dataset, frame)
            return frame

    store = Racing(tmp_path)
    _seed_vix(store, today)
    _seed_cboe(store, today)
    _seed_dividends(store, today, rates=True)
    reset_all()
    app.dependency_overrides[get_lake_store] = lambda: store
    try:
        resp = TestClient(app).get(path, params={"as_of": later.isoformat()})
    finally:
        app.dependency_overrides.pop(get_lake_store, None)
    assert resp.status_code == 200
    _, _, cited = _BOOK_ROUTES[path]
    assert sorted(landed) == sorted(dataset for _, dataset in cited)
    for field, dataset in cited:
        assert f"{dataset}@{today.isoformat()}#" in resp.json()[field], field
        assert f"@{later.isoformat()}#" in store.bronze_snapshot_id(dataset, later), dataset


_PORTFOLIO_BODY = {
    "legs": [{"asset": "spy", "moneyness_pct": 5, "tenor_weeks": 4, "weight": 1}],
    "notional": 10000,
    "years": 1,
}


def _portfolio_line(caplog: pytest.LogCaptureFixture) -> str:
    (line,) = (
        r.getMessage() for r in caplog.records if "event=putlab.portfolio " in r.getMessage()
    )
    return line


def test_the_portfolio_route_makes_one_research_call_and_logs_once(
    client: TestClient, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR 0037 Decision 5: deps, one research call, the stamp and the log.
    The line cites what the response cites, and the dividend partition the
    legs priced with."""
    from tail_lab.config import Settings
    from tests.test_research_dividends import seed_tiingo_eod

    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    seed_tiingo_eod(store, ["spy"], today)
    calls = _counted(monkeypatch, "compute_portfolio")
    monkeypatch.setattr(putlab_routes, "get_settings", lambda: Settings(code_sha="abc1234"))
    with caplog.at_level("INFO", logger="tail_lab.api.putlab"):
        body = client.post("/api/putlab/portfolio", json=_PORTFOLIO_BODY).json()
    assert calls == [1]
    line = _portfolio_line(caplog)
    assert " code_sha=abc1234 " in line
    tiingo = store.bronze_snapshot_id("tiingo_eod", today)
    assert body["snapshot_ids"] == [
        store.bronze_snapshot_id("vix", today),
        store.bronze_snapshot_id(dataset_id("spy"), today),
        tiingo,
    ]
    assert f" dividend_snapshot={tiingo} " in line
    assert line.endswith(f" snapshots={';'.join(body['snapshot_ids'])}")


@pytest.mark.parametrize(
    ("legs", "seed_vix", "status", "detail"),
    [
        # InvalidPortfolio, a request that describes no portfolio.
        (
            [{"asset": "spy", "moneyness_pct": 5, "tenor_weeks": 4, "weight": 0}],
            True,
            422,
            "leg weights must sum to a positive number",
        ),
        # Every leg skipped: nothing is known to score.
        (
            [{"asset": "zzzz", "moneyness_pct": 5, "tenor_weeks": 4, "weight": 1}],
            True,
            404,
            "no portfolio leg could be scored as of {today}",
        ),
        # No VIX: the regime timeline is not known.
        (_PORTFOLIO_BODY["legs"], False, 404, "no VIX known as of {today}"),
    ],
)
def test_the_portfolio_route_refuses_with_the_status_its_error_means(
    tmp_path: Path,
    legs: object,
    seed_vix: bool,
    status: int,
    detail: str,
) -> None:
    """ADR 0037 Decision 2: a request that describes no portfolio is a 422,
    data not known as of the date a 404."""
    today = dt.datetime.now(dt.UTC).date()
    store = DeltaLakeStore(tmp_path)
    _seed_ohlcv(store, "spy", today)
    if seed_vix:
        _seed_vix(store, today)
    _clear_putlab_caches()
    app.dependency_overrides[get_lake_store] = lambda: store
    try:
        resp = TestClient(app).post(
            "/api/putlab/portfolio", json={"legs": legs, "notional": 10000, "years": 1}
        )
    finally:
        app.dependency_overrides.pop(get_lake_store, None)
    assert resp.status_code == status
    assert resp.json() == {"detail": detail.format(today=today.isoformat())}


def test_the_portfolio_route_cites_the_partitions_it_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Each dataset's read sees a newer copy of its partition land while it
    runs (resolve TTL zero, as when the store's 45 s window expires). The
    response and the log line must cite the partitions read; an id looked up
    again after the reads, in the route or in research, would name the newer
    ones."""
    from tests.test_research_dividends import seed_tiingo_eod

    today = dt.datetime.now(dt.UTC).date()
    later = today + dt.timedelta(days=2)
    landed: list[str] = []

    class Racing(DeltaLakeStore):
        _RESOLVE_TTL_S = 0.0

        def _land(self, dataset: str, frame: pd.DataFrame) -> None:
            if dataset not in landed:
                landed.append(dataset)
                self.write_bronze(dataset, later, frame)

        def _read_bronze_partition(self, table_uri: str, snapshot_date: dt.date) -> pd.DataFrame:
            frame = super()._read_bronze_partition(table_uri, snapshot_date)
            self._land(table_uri.rstrip("/").rsplit("/", 1)[-1], frame)
            return frame

        def read_bronze_columns_as_of(
            self, dataset: str, as_of: dt.date, columns: list[str]
        ) -> pd.DataFrame:
            frame = super().read_bronze_columns_as_of(dataset, as_of, columns)
            self._land(dataset, frame)
            return frame

    store = Racing(tmp_path)
    _seed_ohlcv(store, "spy", today)
    _seed_vix(store, today)
    seed_tiingo_eod(store, ["spy"], today)
    _clear_putlab_caches()
    app.dependency_overrides[get_lake_store] = lambda: store
    try:
        with caplog.at_level("INFO", logger="tail_lab.api.putlab"):
            resp = TestClient(app).post(
                "/api/putlab/portfolio", json={**_PORTFOLIO_BODY, "as_of": later.isoformat()}
            )
    finally:
        app.dependency_overrides.pop(get_lake_store, None)
    assert resp.status_code == 200
    datasets = ["vix", dataset_id("spy"), "tiingo_eod"]
    assert sorted(landed) == sorted(datasets)
    cited = resp.json()["snapshot_ids"]
    assert [s.split("@")[0] for s in cited] == datasets
    assert all(f"@{today.isoformat()}#" in s for s in cited), cited
    line = _portfolio_line(caplog)
    assert f" dividend_snapshot={cited[-1]} " in line
    assert line.endswith(f" snapshots={';'.join(cited)}")
    for dataset in datasets:
        assert f"@{later.isoformat()}#" in store.bronze_snapshot_id(dataset, later), dataset


@pytest.mark.parametrize("params", [{"e0": "inf"}, {"monthly": "inf"}, {"e0": 1e12}])
def test_book_plan_refuses_absurd_amounts_before_the_solver(
    client: TestClient, params: dict[str, object]
) -> None:
    assert client.get("/api/putlab/book-plan", params=params).status_code == 422
    assert client.get("/api/putlab/book-plan/model", params=params).status_code == 422


def test_a_window_of_days_is_a_refusal_inside_a_200_not_a_500(client: TestClient) -> None:
    """A start one day before as_of used to meet the IRR bracket and crash."""
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_cboe(store, today)
    first_of_month = today.replace(day=1)
    resp = client.get(
        "/api/putlab/book-plan",
        params={"start": first_of_month.isoformat(), "horizon_years": 1, "comparator": "cash"},
    )
    assert resp.status_code == 200
    plan = resp.json()["plan"]
    assert plan["window"] is None
    assert plan["refusal"] in {
        "the window holds less than one full month",
        f"no month start on or after {first_of_month}",
    }


def test_book_plan_logs_its_start_and_its_404s(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO", logger="tail_lab"):
        assert client.get("/api/putlab/book-plan").status_code == 404
    refused = next(r.getMessage() for r in caplog.records if "refused_404=" in r.getMessage())
    assert "program=PPUT" in refused and "start=default" in refused
    store = app.dependency_overrides[get_lake_store]()
    _seed_cboe(store, dt.datetime.now(dt.UTC).date())
    caplog.clear()
    with caplog.at_level("INFO", logger="tail_lab"):
        client.get("/api/putlab/book-plan", params={"horizon_years": 1, "comparator": "cash"})
    line = next(r.getMessage() for r in caplog.records if "book_plan" in r.getMessage())
    assert "start=default" in line


#: Every putlab memo's bound. Plan inputs, strikes and tenors are free numbers
#: and tickers are typed, so an unbounded memo grows per keystroke on a 1 GB VM;
#: too small a bound evicts the working set (the cockpit's seven-combo
#: prefetch, a day's screens) and recomputes it. Changing one is a memory
#: decision, made here on purpose.
_MEMO_BOUNDS = {
    "_LEADERBOARD_CACHE": 64,
    "_METRIC_SCREEN_CACHE": 32,
    "_SIGNAL_TEST_CACHE": 16,
    "_BACKTEST_CACHE": 24,
    "_REGIME_VERDICT_CACHE": 64,
    "_SWEEP_CACHE": 16,
    "_REPLICATION_CACHE": 8,
    "_ACCURACY_CACHE": 32,
    "_SURFACE_CACHE": 32,
    "_PREVIEW_CACHE": 32,
    "_OVERLAY_CACHE": 8,
    "_BOOK_PLAN_CACHE": 128,
    "_MODEL_PLAN_CACHE": 128,
}


def test_every_putlab_memo_is_listed_with_its_bound() -> None:
    memos = {
        name for name, value in vars(putlab_routes).items() if isinstance(value, RefreshingMemo)
    }
    assert memos == set(_MEMO_BOUNDS)


@pytest.mark.parametrize(("name", "bound"), _MEMO_BOUNDS.items())
def test_each_memo_holds_its_bound_and_no_more(name: str, bound: int) -> None:
    """Past the bound the oldest-computed entry goes, and only it. The plan
    memos replaced a shared cache that started over at 256 entries; the two
    bounds together hold no more than it could."""
    memo = getattr(putlab_routes, name)
    reset_all()
    try:
        for i in range(bound + 1):
            memo.get(("probe", i), lambda: "computed")
        evicted = memo.get(("probe", 0), lambda: "recomputed")
        # The re-store just evicted probe 1, the oldest left; probe 2 is
        # still held at exactly the bound.
        kept = memo.get(("probe", 2), lambda: "recomputed")
    finally:
        reset_all()
    assert (evicted, kept) == ("recomputed", "computed")


#: The memos that were plain TTL dicts, with their TTLs. They stay plain TTL
#: (never served past it): the Book's "at most one ingest old" holds only if
#: an expired entry is recomputed in the caller, not served stale while a
#: refresh runs (docs/adr/0037 Decision 3).
_PLAIN_TTLS = {
    "_BACKTEST_CACHE": 120.0,
    "_SWEEP_CACHE": 120.0,
    "_REGIME_VERDICT_CACHE": 120.0,
    "_ACCURACY_CACHE": 120.0,
    "_SURFACE_CACHE": 120.0,
    "_PREVIEW_CACHE": 120.0,
    "_REPLICATION_CACHE": 900.0,
    "_OVERLAY_CACHE": 900.0,
    "_BOOK_PLAN_CACHE": 900.0,
    "_MODEL_PLAN_CACHE": 900.0,
}


@pytest.mark.parametrize(("name", "ttl"), _PLAIN_TTLS.items())
def test_a_plain_ttl_memo_serves_until_its_ttl_and_never_stale_after(
    monkeypatch: pytest.MonkeyPatch, name: str, ttl: float
) -> None:
    memo = getattr(putlab_routes, name)
    now = [1000.0]
    monkeypatch.setattr(memo, "_clock", lambda: now[0])
    spawned: list[object] = []
    monkeypatch.setattr(memo, "_spawn", spawned.append)
    reset_all()
    try:
        memo.get(("probe",), lambda: "first")
        now[0] += ttl - 1
        held = memo.get(("probe",), lambda: "second")
        now[0] += 2
        expired = memo.get(("probe",), lambda: "third")
    finally:
        reset_all()
    assert (held, expired) == ("first", "third")
    assert spawned == []  # nothing refreshed in the background


def test_model_plan_refuses_a_plan_with_no_starting_book(client: TestClient) -> None:
    """With no book the puts arm is a standalone put (the Workspace's job),
    and its time-weighted drawdown would read -100% for a sleeve that wins."""
    assert client.get("/api/putlab/book-plan/model", params={"e0": 0}).status_code == 422


def test_model_plan_cache_keys_on_every_input(client: TestClient) -> None:
    store = app.dependency_overrides[get_lake_store]()
    _seed_cboe(store, dt.datetime.now(dt.UTC).date())
    base = {
        "horizon_years": 1,
        "put_share": 1.0,
        "e0": 1000.0,
        "monthly": 100.0,
        "moneyness_pct": 5,
    }
    for field, other in (
        ("put_share", 0.2),
        ("horizon_years", 2),
        ("e0", 2000.0),
        ("monthly", 200.0),
        ("moneyness_pct", 10),
    ):
        first = client.get("/api/putlab/book-plan/model", params=base).json()["plan"]
        varied = client.get("/api/putlab/book-plan/model", params=base | {field: other}).json()[
            "plan"
        ]
        assert varied[field] == other and first[field] == base[field], field


def test_model_plan_logs_its_404s_with_inputs(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO", logger="tail_lab"):
        assert (
            client.get("/api/putlab/book-plan/model", params={"put_share": 0.3}).status_code == 404
        )
    line = next(r.getMessage() for r in caplog.records if "refused_404=" in r.getMessage())
    assert "book_plan_model" in line and "put_share=0.3" in line


# --- Dividend yields reach every pricing path (docs/DATA_CONTRACTS.md #14) ---
#
# Each test runs a route on the seeded lake with no Tiingo snapshot (every roll
# priced at an unknown q = 0), then seeds a 6% payer and runs it again. A path
# that forgot to pass the lookup would return the identical body both times --
# exactly the headline-measured / sibling-at-zero split this guards against.


def _clear_putlab_caches() -> None:
    from tail_lab.research import dividends

    reset_all()
    dividends._memo.clear()


def _before_and_after_dividends(
    call: Callable[[], dict[str, Any]], day: dt.date | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    from tests.test_research_dividends import seed_tiingo_eod

    _clear_putlab_caches()
    before = call()
    store = app.dependency_overrides[get_lake_store]()
    seed_tiingo_eod(store, ["spy"], day or dt.datetime.now(dt.UTC).date(), annual_yield=0.06)
    _clear_putlab_caches()
    return before, call()


def test_backtest_prices_every_roll_with_the_measured_yield(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    params = {"asset": "spy", "notional": 1000, "moneyness_pct": 5, "tenor_weeks": 4, "years": 1}
    before, after = _before_and_after_dividends(
        lambda: client.get("/api/putlab/backtest", params=params).json()
    )
    assert before["q_source"] == "none" and before["dividend_snapshot"] is None
    assert after["q_source"] == "measured"
    assert after["dividend_snapshot"].startswith("tiingo_eod@")
    assert all(c["q_source"] == "measured" and c["q"] > 0.05 for c in after["cycles"])
    # Same spot, strike and vol: a dividend lowers the forward, so the put is dearer.
    assert after["cycles"][0]["premium"] > before["cycles"][0]["premium"]
    # The Workspace lays the latest roll's yield out to be redone by hand:
    # q = -ln(1 - sum(adjusted) / close), from the four quarterly payments.
    basis = after["dividend_basis"]
    assert basis["source"] == "measured" and len(basis["payments"]) == 4
    total = sum(p["adjusted"] for p in basis["payments"])
    assert basis["q"] == pytest.approx(-np.log1p(-total / basis["close"]))
    assert before["dividend_basis"]["source"] == "unknown"
    # The structured run line names the dividend snapshot it priced with (§f).
    lines = [r.getMessage() for r in caplog.records if "event=putlab.backtest " in r.getMessage()]
    assert any("dividend_snapshot=tiingo_eod@" in m and "q_source=measured" in m for m in lines)


def test_sweep_cells_price_on_the_same_dividend_basis(client: TestClient) -> None:
    params = {"asset": "spy", "notional": 1000, "years": 1}
    before, after = _before_and_after_dividends(
        lambda: client.get("/api/putlab/sweep", params=params).json()
    )
    assert before["cells"] != after["cells"]


def test_portfolio_prices_with_dividends_and_cites_the_snapshot(client: TestClient) -> None:
    body = {
        "legs": [{"asset": "spy", "moneyness_pct": 5, "tenor_weeks": 4, "weight": 1}],
        "notional": 10000,
        "years": 1,
    }
    before, after = _before_and_after_dividends(
        lambda: client.post("/api/putlab/portfolio", json=body).json()
    )
    assert before["legs"] != after["legs"]
    assert any(s.startswith("tiingo_eod@") for s in after["snapshot_ids"])


def test_leaderboard_rows_price_with_dividends_and_say_so(client: TestClient) -> None:
    params = {"moneyness_pct": 5, "tenor_weeks": 4, "years": 1}
    before, after = _before_and_after_dividends(
        lambda: client.get("/api/putlab/leaderboard", params=params).json()
    )
    (row_before,) = [r for r in before["ranked"] if r["asset"] == "spy"]
    (row_after,) = [r for r in after["ranked"] if r["asset"] == "spy"]
    assert (row_before["q_source"], row_after["q_source"]) == ("none", "measured")
    assert row_before["roi_on_premium"] != row_after["roi_on_premium"]
    # The best cell is picked by the ranking's own sweep: it must be on the same basis.
    assert row_before["best_annualized"] != row_after["best_annualized"]
    # ...and every best_* figure comes from a re-roll at that cell: same basis too.
    assert row_before["best_roi_on_premium"] != row_after["best_roi_on_premium"]
    assert any(s.startswith("tiingo_eod@") for s in after["snapshot_ids"])
    # The best cell's own dividend basis, served beside it.
    assert (row_before["best_q_source"], row_after["best_q_source"]) == ("none", "measured")


def test_the_leaderboard_serves_which_way_each_metric_is_fragile(client: TestClient) -> None:
    """The Workspace shades each metric column by fragility rank; it reads the
    direction from here rather than keeping a copy that could drift."""
    body = client.get(
        "/api/putlab/leaderboard", params={"moneyness_pct": 5, "tenor_weeks": 4, "years": 1}
    ).json()
    assert body["fragile_high"] == {
        "downside_beta": True,
        "co_skewness": False,
        "co_kurtosis": True,
        "tail_beta": True,
        "downside_capture": True,
        "vol_beta": False,
    }


def test_roll_schedule_quotes_the_premium_with_dividends(client: TestClient) -> None:
    params = {"moneyness_pct": 5, "tenor_weeks": 4, "years": 1, "top_k": 1}
    before, after = _before_and_after_dividends(
        lambda: client.get("/api/putlab/roll-schedule", params=params).json()
    )
    leg_before, leg_after = before["legs"][0], after["legs"][0]
    assert leg_after["model_premium"] > leg_before["model_premium"]


def test_surface_uses_the_names_own_yield_and_says_where_it_came_from(
    client: TestClient,
) -> None:
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_chain(store, today)
    params = {"asset": "spy", "moneyness_pct": 7, "as_of": today.isoformat()}
    # Seed on the same frozen day the request reads, so a run straddling UTC
    # midnight cannot date the snapshot after as_of.
    before, after = _before_and_after_dividends(
        lambda: client.get("/api/putlab/surface", params=params).json()["surface"], day=today
    )
    # Without a measured yield: the old flat fallback, labelled as assumed.
    assert (before["q"], before["q_source"]) == (0.019, "assumed")
    assert "assumed" in before["rate_note"]
    # "carried" on a weekend or holiday: the seeded history ends on the last
    # business day and the surface reads today.
    assert after["q_source"] in {"measured", "carried"}
    assert after["q"] == pytest.approx(-np.log1p(-0.06))
    assert "own dividend yield" in after["rate_note"]


def test_surface_says_a_stale_yield_is_stale_and_asks_for_a_refresh(
    client: TestClient,
) -> None:
    # The Surface passes the dividend source straight to the reader: a yield
    # carried more than CARRY_STALE_DAYS past Tiingo's last row must say so on
    # the page, not pass for a fresh measurement.
    from tests.test_research_dividends import seed_tiingo_eod

    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_chain(store, today)
    _clear_putlab_caches()
    seed_tiingo_eod(store, ["spy"], today - dt.timedelta(days=40), annual_yield=0.06)
    params = {"asset": "spy", "moneyness_pct": 7, "as_of": today.isoformat()}
    surface = client.get("/api/putlab/surface", params=params).json()["surface"]
    assert surface["q_source"] == "stale"
    # Still the name's own yield -- never dropped to zero for being old.
    assert surface["q"] == pytest.approx(-np.log1p(-0.06))
    assert "carried over three weeks" in surface["rate_note"]
    assert "Tiingo needs a refresh" in surface["rate_note"]


def test_metric_screen_baskets_price_with_dividends(client: TestClient) -> None:
    # 5% below spot, not 10%: at 10% no put in this fixture pays, and since the
    # bake-off dropped commission (2026-11-01) dividends could only move a
    # worthless roll's cost through the commission's contract count.
    params = {"moneyness_pct": 5, "tenor_weeks": 4, "years": 1, "top_k": 2}
    before, after = _before_and_after_dividends(
        lambda: client.get("/api/putlab/metric-screen", params=params).json()
    )
    assert before["baseline_roi"] != after["baseline_roi"]
    assert before["entries"] != after["entries"]


def test_the_bakeoff_cites_what_it_read(client: TestClient) -> None:
    """docs/STANDARDS.md: a result without its snapshot ids and code sha must
    not be surfaced -- and the Workspace now shows this one on its landing view.
    It prices every name with dividends, so it cites that snapshot too."""
    params = {"moneyness_pct": 10, "tenor_weeks": 4, "years": 1, "top_k": 2}
    before, after = _before_and_after_dividends(
        lambda: client.get("/api/putlab/metric-screen", params=params).json()
    )
    assert before["snapshot_ids"][0].startswith("vix@")
    assert any(s.startswith("ohlcv_spy@") for s in before["snapshot_ids"])
    assert not any(s.startswith("tiingo_eod@") for s in before["snapshot_ids"])
    assert any(s.startswith("tiingo_eod@") for s in after["snapshot_ids"])


def test_the_bakeoff_is_stamped_with_the_running_code(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sha is the deploy's, stamped on the way out: a real one, not the
    model's own ``"unknown"`` default, so a route that forgot to stamp fails."""
    from tail_lab.config import Settings

    monkeypatch.setattr(putlab_routes, "get_settings", lambda: Settings(code_sha="abc1234"))
    _clear_putlab_caches()
    params = {"moneyness_pct": 10, "tenor_weeks": 4, "years": 1, "top_k": 2}
    body = client.get("/api/putlab/metric-screen", params=params).json()
    assert body["code_sha"] == "abc1234"
    # The memo keeps the unstamped value: the next deploy's sha is not baked in.
    (cached,) = [e.value for e in putlab_routes._METRIC_SCREEN_CACHE._entries.values()]
    assert cached.code_sha == "unknown"


def test_the_bakeoff_logs_once_per_compute_not_per_read(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """``putlab.metric_screen`` records a computed bake-off; a memo hit is not
    a new one and must not log as if it were."""
    _clear_putlab_caches()
    params = {"moneyness_pct": 10, "tenor_weeks": 4, "years": 1, "top_k": 2}
    with caplog.at_level("INFO", logger="tail_lab.api.putlab"):
        for _ in range(3):
            assert client.get("/api/putlab/metric-screen", params=params).status_code == 200
    assert caplog.text.count("event=putlab.metric_screen ") == 1


def test_a_screen_logs_how_long_it_queued_for_the_slot(caplog: pytest.LogCaptureFixture) -> None:
    """``putlab.screen_slot_wait`` is the only record that splits a memo's
    ``compute_done`` seconds into queueing behind another screen and work
    (STANDARDS §f; ADR 0028's amendment points at it)."""
    run = putlab_routes._in_screen_slot("bakeoff", lambda: "done")
    out: list[str] = []
    with caplog.at_level("INFO", logger="tail_lab.api.putlab"):
        with putlab_routes._SCREEN_SLOT:
            worker = threading.Thread(target=lambda: out.append(run()))
            worker.start()
            time.sleep(0.3)
        worker.join(timeout=5)
    assert out == ["done"]
    [line] = [
        r.getMessage() for r in caplog.records if "event=putlab.screen_slot_wait " in r.getMessage()
    ]
    assert "screen=bakeoff" in line
    assert float(line.split("seconds=")[1].split()[0]) >= 0.25


def test_a_repeat_bakeoff_is_served_from_the_memo(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Workspace reads its bake-off line on every page load: up to 70
    backtests each time without the memo."""
    calls: list[int] = []
    real = putlab_routes.compare_metric_screens

    def counted(*args: Any, **kwargs: Any) -> MetricScreenComparison:
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(putlab_routes, "compare_metric_screens", counted)
    # Record any background refresh instead of running it: a memo that thought
    # its entry stale would serve it AND spawn a recompute, and this test must
    # see that rather than race it.
    spawned: list[object] = []
    monkeypatch.setattr(putlab_routes._METRIC_SCREEN_CACHE, "_spawn", spawned.append)
    _clear_putlab_caches()
    params = {"moneyness_pct": 10, "tenor_weeks": 4, "years": 1, "top_k": 2}
    for _ in range(3):
        assert client.get("/api/putlab/metric-screen", params=params).status_code == 200
    assert calls == [1]
    assert spawned == []


# --- The out-of-sample signal test (research/backtest/signal_test.py) ---


def _count_walk_forward(monkeypatch: pytest.MonkeyPatch, *symbols: str) -> list[dict[str, object]]:
    """Replace the (universe-wide, slow) walk-forward with a counted fake; each
    entry is the keyword arguments of one compute. Background refreshes are
    recorded, not run, so a memo that thought its entry stale shows up."""
    calls: list[dict[str, object]] = []

    def fake(*_args: object, **kwargs: object) -> SignalTestResult:
        calls.append(kwargs)
        return _fake_signal_result(*symbols)

    monkeypatch.setattr(putlab_routes, "walk_forward", fake)
    spawned: list[object] = []
    monkeypatch.setattr(putlab_routes._SIGNAL_TEST_CACHE, "_spawn", spawned.append)
    return calls


def test_signal_test_returns_the_walk_forward_result_on_the_real_path(client: TestClient) -> None:
    """End to end through the real walk-forward on a lake too thin to test
    anything: the verdict is a value (``insufficient_data``), not an error."""
    resp = client.get("/api/putlab/signal-test", params={"signal_years": 1})
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == set(SignalTestResult.model_fields)
    assert body["strike_rule"] == "delta"
    assert body["target_delta"] == 0.10
    assert body["verdict"]["status"] == "insufficient_data"


def test_the_beyond_vol_fields_reach_the_response_and_ride_the_memo(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Fama-MacBeth verdict, its mode and the reason it was not run are part
    of the signal-test body, served from the one memo entry (a second GET does
    not recompute), and the run's own mode is what the API reports."""
    from tail_lab.research.backtest.beyond_vol import beyond_vol_test

    calls: list[dict[str, object]] = []
    planted = _fake_signal_result("aapl").model_copy(
        update={"beyond_vol": beyond_vol_test([]), "beyond_vol_mode": "confirmatory"}
    )

    def fake(*_args: object, **kwargs: object) -> SignalTestResult:
        calls.append(kwargs)
        return planted

    monkeypatch.setattr(putlab_routes, "walk_forward", fake)
    monkeypatch.setattr(putlab_routes._SIGNAL_TEST_CACHE, "_spawn", lambda _f: None)
    first = client.get("/api/putlab/signal-test").json()
    second = client.get("/api/putlab/signal-test").json()
    assert first["beyond_vol_mode"] == "confirmatory"
    assert first["beyond_vol_unavailable_reason"] is None
    assert first["beyond_vol"]["status"] == "insufficient_data"
    assert first["beyond_vol"]["mde_pay_rate_gap"] == 0.096
    assert first["beyond_vol"] == second["beyond_vol"]
    assert len(calls) == 1


def test_the_warmed_signal_test_is_the_preregistered_beyond_vol_setting() -> None:
    """One constant, not two that agree today: the setting the Fama-MacBeth
    test was pre-registered at is the one the server warms. (Whether a result is
    confirmatory also depends on its date: ``signal_test.FREEZE_AS_OF``. The
    warmed result on a later date is a monitoring re-run.)"""
    from tail_lab.research.backtest.signal_test import CONFIRMATORY_SETTING

    assert putlab_routes._WARM_SIGNAL_TEST is CONFIRMATORY_SETTING


def test_signal_test_and_its_per_name_route_share_one_compute(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-name page reads its slice from the SAME memo entry: the symbol
    is not in the key, so opening a name never re-runs the universe-wide test."""
    calls = _count_walk_forward(monkeypatch, "aapl", "msft")
    assert client.get("/api/putlab/signal-test").status_code == 200
    one = client.get("/api/putlab/signal-test/AAPL")
    two = client.get("/api/putlab/signal-test/msft")
    assert (one.status_code, two.status_code) == (200, 200)
    assert one.json()["symbol"] == "aapl"
    assert two.json()["symbol"] == "msft"
    assert len(calls) == 1
    # The other way round, from cold: a name first, then the whole.
    reset_all()
    assert client.get("/api/putlab/signal-test/aapl").status_code == 200
    assert client.get("/api/putlab/signal-test").status_code == 200
    assert len(calls) == 2


def test_signal_test_symbol_route_404s_a_name_outside_the_result(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _count_walk_forward(monkeypatch, "aapl")
    resp = client.get("/api/putlab/signal-test/zzzz")
    assert resp.status_code == 404
    assert "zzzz" in resp.json()["detail"]


def test_signal_test_recomputes_for_other_parameters_and_hands_them_down(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each parameter is part of the key (a stale entry is served without
    recomputing), and reaches the walk-forward as asked."""
    calls = _count_walk_forward(monkeypatch)
    for extra in (
        {},
        {"top_k": 3},
        {"tenor_weeks": 2},
        {"signal_years": 2},
        {"as_of": "2026-01-02"},
    ):
        assert client.get("/api/putlab/signal-test", params=extra).status_code == 200
    assert len(calls) == 5
    assert calls[0]["rule"] == putlab_routes.ByDelta(0.10)
    assert (calls[1]["top_k"], calls[2]["tenor_weeks"], calls[3]["signal_years"]) == (3, 2.0, 2.0)
    assert calls[4]["as_of"] == dt.date(2026, 1, 2)
    reset_all()
    assert (
        client.get(
            "/api/putlab/signal-test", params={"strike_rule": "moneyness", "moneyness_pct": 7}
        ).status_code
        == 200
    )
    assert calls[-1]["rule"] == putlab_routes.ByMoneyness(7.0)


@pytest.mark.parametrize(
    "params",
    [
        {"top_k": 1},
        {"top_k": 16},
        {"tenor_weeks": 0},
        {"tenor_weeks": 53},
        {"signal_years": 0},
        {"signal_years": 21},
        {"strike_rule": "other"},
        {"target_delta": 0.9},
        {"strike_rule": "moneyness", "moneyness_pct": 100},
    ],
)
def test_signal_test_validates_like_the_metric_screen(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, params: dict[str, object]
) -> None:
    calls = _count_walk_forward(monkeypatch)
    assert client.get("/api/putlab/signal-test", params=params).status_code == 422
    assert client.get("/api/putlab/signal-test/aapl", params=params).status_code == 422
    assert calls == []


def test_signal_test_ignores_the_inactive_rules_leftover_parameter(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The UI keeps both values, so an out-of-range moneyness arrives with a
    delta request; it must not refuse a valid one (as `_rule` does for the
    bake-off)."""
    _count_walk_forward(monkeypatch)
    resp = client.get("/api/putlab/signal-test", params={"moneyness_pct": 500})
    assert resp.status_code == 200


def test_signal_test_maps_its_known_refusals_to_statuses(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_vix(*_a: object, **_k: object) -> SignalTestResult:
        raise LookupError("no VIX known as of 2026-10-09")

    monkeypatch.setattr(putlab_routes, "walk_forward", no_vix)
    resp = client.get("/api/putlab/signal-test")
    assert (resp.status_code, resp.json()["detail"]) == (404, "no VIX known as of 2026-10-09")

    def unreachable(*_a: object, **_k: object) -> SignalTestResult:
        raise putlab_routes.UnreachableDeltaError("no strike has that delta")

    monkeypatch.setattr(putlab_routes, "walk_forward", unreachable)
    assert client.get("/api/putlab/signal-test").status_code == 422


def test_signal_test_is_stamped_with_the_running_code_but_the_memo_is_not(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tail_lab.config import Settings

    _count_walk_forward(monkeypatch, "aapl")
    monkeypatch.setattr(putlab_routes, "get_settings", lambda: Settings(code_sha="abc1234"))
    assert client.get("/api/putlab/signal-test").json()["code_sha"] == "abc1234"
    (cached,) = [e.value for e in putlab_routes._SIGNAL_TEST_CACHE._entries.values()]
    assert cached.code_sha == "unknown"


def test_signal_test_logs_once_per_compute_with_its_parameters_and_verdict(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """STANDARDS §f: a computed test leaves one record (what it ran on, what it
    said, how long it took); a memo hit, or the per-name route, is not a new one."""
    _count_walk_forward(monkeypatch, "aapl")
    with caplog.at_level("INFO", logger="tail_lab.api.putlab"):
        for url in ("/api/putlab/signal-test",) * 2 + ("/api/putlab/signal-test/aapl",):
            assert client.get(url).status_code == 200
    [line] = [
        r.getMessage() for r in caplog.records if "event=putlab.signal_test " in r.getMessage()
    ]
    for part in (
        "strike_rule=delta",
        "target_delta=0.1",
        "tenor_weeks=4 ",
        "signal_years=4 ",
        "top_k=5",
        "status=insufficient_data",
        "n_periods=0",
        "seconds=",
    ):
        assert part in line


def test_every_pricing_route_logs_the_dividend_snapshot_it_priced_with(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    # docs/STANDARDS.md §f: the structured run line, not just the response,
    # must name the data version -- including the dividend basis.
    from tests.test_research_dividends import seed_tiingo_eod

    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_chain(store, today)
    seed_tiingo_eod(store, ["spy"], today)
    _clear_putlab_caches()
    grid = {"moneyness_pct": 5, "tenor_weeks": 4, "years": 1}
    client.get("/api/putlab/leaderboard", params=grid)
    client.get("/api/putlab/roll-schedule", params={**grid, "top_k": 1})
    client.get("/api/putlab/metric-screen", params={**grid, "top_k": 2})
    client.post(
        "/api/putlab/portfolio",
        json={"legs": [{"asset": "spy", **grid, "weight": 1}], "notional": 1000, "years": 1},
    )
    client.get(
        "/api/putlab/surface",
        params={"asset": "spy", "moneyness_pct": 7, "as_of": today.isoformat()},
    )
    lines = [r.getMessage() for r in caplog.records]
    for event, field in [
        ("putlab.leaderboard", "dividend_snapshot"),
        ("putlab.roll_schedule", "ranking_dividend_snapshot"),
        ("putlab.roll_schedule", "premium_dividend_snapshot"),
        ("putlab.metric_screen", "dividend_snapshot"),
        ("putlab.portfolio", "dividend_snapshot"),
        ("api.putlab.surface", "dividend_snapshot"),
    ]:
        assert any(f"event={event} " in m and f"{field}=tiingo_eod@" in m for m in lines), (
            event,
            field,
        )


def test_a_memoised_ranking_never_logs_a_snapshot_it_did_not_price_with(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    # The leaderboard can serve the memo's copy priced before a Tiingo ingest:
    # its log must cite what that ranking used (none), not a fresh read.
    from tests.test_research_dividends import seed_tiingo_eod

    _clear_putlab_caches()
    grid = {"moneyness_pct": 5, "tenor_weeks": 4, "years": 1}
    client.get("/api/putlab/leaderboard", params=grid)
    seed_tiingo_eod(
        app.dependency_overrides[get_lake_store](), ["spy"], dt.datetime.now(dt.UTC).date()
    )
    caplog.clear()
    served = client.get("/api/putlab/leaderboard", params=grid).json()
    assert not any(s.startswith("tiingo_eod@") for s in served["snapshot_ids"])
    lines = [
        r.getMessage() for r in caplog.records if "event=putlab.leaderboard " in r.getMessage()
    ]
    assert lines and not any("dividend_snapshot=tiingo_eod@" in m for m in lines)


# --- strike rule: by delta (docs/adr/0029) ---


def test_backtest_by_delta_serves_the_rule_and_lands_on_the_target(client: TestClient) -> None:
    body = client.get(
        "/api/putlab/backtest",
        params={"asset": "spy", "strike_rule": "delta", "target_delta": 0.15, "years": 1},
    ).json()
    assert (body["strike_rule"], body["target_delta"], body["moneyness_pct"]) == (
        "delta",
        0.15,
        None,
    )
    assert all(c["entry_delta"] == pytest.approx(-0.15, abs=1e-9) for c in body["cycles"])
    assert body["beyond_model_depth_share"] is not None


def test_a_leftover_moneyness_never_splits_or_changes_a_delta_answer(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The UI keeps both values, so one always arrives: in delta mode it is
    # ignored -- one compute, one cache entry -- and even an out-of-range
    # leftover never refuses the request.
    calls = {"n": 0}
    real = putlab_routes.compute_backtest_vs_benchmark

    def counted(*args: object, **kwargs: object) -> object:
        calls["n"] += 1
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(putlab_routes, "compute_backtest_vs_benchmark", counted)
    a = {
        "asset": "spy",
        "strike_rule": "delta",
        "target_delta": 0.10,
        "years": 1,
        "moneyness_pct": 5,
    }
    first = client.get("/api/putlab/backtest", params=a).json()
    second = client.get("/api/putlab/backtest", params={**a, "moneyness_pct": 20}).json()
    third = client.get("/api/putlab/backtest", params={**a, "moneyness_pct": 400})
    assert third.status_code == 200
    assert first["cycles"] == second["cycles"] == third.json()["cycles"]
    assert calls["n"] == 1


def test_a_moneyness_and_a_delta_request_never_share_a_cache_entry(client: TestClient) -> None:
    # 10% below spot and 0.10 delta are different rules with numerically
    # similar parameters: the cache must keep them apart.
    m = client.get(
        "/api/putlab/backtest", params={"asset": "spy", "moneyness_pct": 10, "years": 1}
    ).json()
    d = client.get(
        "/api/putlab/backtest",
        params={"asset": "spy", "strike_rule": "delta", "target_delta": 0.10, "years": 1},
    ).json()
    assert (m["strike_rule"], d["strike_rule"]) == ("moneyness", "delta")
    assert [c["strike"] for c in m["cycles"]] != [c["strike"] for c in d["cycles"]]


def test_metric_screen_cache_keys_on_the_rule(client: TestClient) -> None:
    base = {"tenor_weeks": 4, "years": 1, "top_k": 2, "moneyness_pct": 10}
    m = client.get("/api/putlab/metric-screen", params=base).json()
    d = client.get(
        "/api/putlab/metric-screen", params={**base, "strike_rule": "delta", "target_delta": 0.1}
    ).json()
    assert (m["strike_rule"], d["strike_rule"]) == ("moneyness", "delta")


def test_metric_screen_cache_keys_on_basket_size_and_window(client: TestClient) -> None:
    """The memo serves a key for 24h and `_bakeoff` computes from the key, so a
    key that dropped `top_k` or `years` would hand one request's basket or
    window to every later request with different ones."""
    base = {"tenor_weeks": 4, "moneyness_pct": 10}
    first = client.get("/api/putlab/metric-screen", params={**base, "top_k": 2, "years": 1})
    other = client.get("/api/putlab/metric-screen", params={**base, "top_k": 3, "years": 2})
    assert (first.json()["top_k"], first.json()["lookback_years"]) == (2, 1)
    assert (other.json()["top_k"], other.json()["lookback_years"]) == (3, 2)


def test_strike_preview_cache_keys_on_the_target(client: TestClient) -> None:
    ten = client.get(
        "/api/putlab/strike-preview", params={"asset": "spy", "target_delta": 0.10}
    ).json()
    twenty = client.get(
        "/api/putlab/strike-preview", params={"asset": "spy", "target_delta": 0.20}
    ).json()
    assert ten["model"]["strike"] < twenty["model"]["strike"]


def test_only_the_active_rules_parameter_is_validated(client: TestClient) -> None:
    bad_moneyness = client.get(
        "/api/putlab/backtest", params={"asset": "spy", "moneyness_pct": 400}
    )
    assert bad_moneyness.status_code == 422
    leftover_delta = client.get(
        "/api/putlab/backtest",
        params={"asset": "spy", "moneyness_pct": 5, "target_delta": 9, "years": 1},
    )
    assert leftover_delta.status_code == 200


@pytest.mark.parametrize("bad", [0.0, 0.005, 0.6])
def test_a_target_delta_outside_the_hedge_range_is_rejected(client: TestClient, bad: float) -> None:
    resp = client.get(
        "/api/putlab/backtest", params={"asset": "spy", "strike_rule": "delta", "target_delta": bad}
    )
    assert resp.status_code == 422


def test_a_delta_regime_verdict_has_no_memory_identity(client: TestClient) -> None:
    body = client.get(
        "/api/putlab/regime-verdict",
        params={"asset": "spy", "strike_rule": "delta", "target_delta": 0.10, "years": 1},
    ).json()
    # Memory records moneyness rules only: a delta verdict carries no hash.
    assert body["rule_hash"] is None and body["rule_spec"] is None
    moneyness = client.get("/api/putlab/regime-verdict", params={"asset": "spy", "years": 1}).json()
    assert moneyness["rule_hash"].startswith("h-")


def test_metric_screen_by_delta_states_its_rule(client: TestClient) -> None:
    body = client.get(
        "/api/putlab/metric-screen",
        params={
            "strike_rule": "delta",
            "target_delta": 0.10,
            "tenor_weeks": 4,
            "years": 1,
            "top_k": 2,
        },
    ).json()
    assert (body["strike_rule"], body["target_delta"], body["moneyness_pct"]) == (
        "delta",
        0.10,
        None,
    )


def test_strike_preview_shows_the_model_and_the_market_strike(client: TestClient) -> None:
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_chain(store, today)
    body = client.get(
        "/api/putlab/strike-preview",
        params={"asset": "spy", "target_delta": 0.10, "tenor_weeks": 4, "as_of": today.isoformat()},
    ).json()
    assert body["market_status"] == "quoted"
    model, market = body["model"], body["market"]
    # Each side lands on its target under the one convention, on its own vol.
    from tail_lab.research.backtest.strike_rule import put_delta

    assert put_delta(
        spot=model["spot"],
        strike=model["strike"],
        sigma=model["sigma"],
        t_years=model["t_years"],
        r=body["r"],
        q=body["q"],
    ) == pytest.approx(-0.10, abs=1e-9)
    assert market["iv"] == 0.25 and market["delta"] == pytest.approx(-0.10, abs=0.03)
    assert market["expiration"] == (today + dt.timedelta(days=30)).isoformat()


def test_strike_preview_without_a_chain_says_not_collected(client: TestClient) -> None:
    body = client.get("/api/putlab/strike-preview", params={"asset": "spy"}).json()
    assert body["model"] is not None
    assert body["market"] is None and body["market_status"] == "not_collected"


def test_strike_preview_answers_the_same_whatever_the_case_of_the_name(client: TestClient) -> None:
    lower = client.get("/api/putlab/strike-preview", params={"asset": "spy"}).json()
    upper = client.get("/api/putlab/strike-preview", params={"asset": "SPY"}).json()
    assert lower == upper and upper["asset"] == "spy"


@pytest.mark.parametrize("route", ["/api/putlab/backtest", "/api/putlab/regime-verdict"])
def test_two_delta_targets_never_share_a_cache_entry(client: TestClient, route: str) -> None:
    base = {"asset": "spy", "strike_rule": "delta", "years": 1}
    ten = client.get(route, params={**base, "target_delta": 0.10}).json()
    thirty = client.get(route, params={**base, "target_delta": 0.30}).json()
    if route.endswith("backtest"):
        assert ten["target_delta"] == 0.10 and thirty["target_delta"] == 0.30
        assert [c["strike"] for c in ten["cycles"]] != [c["strike"] for c in thirty["cycles"]]
    else:
        assert ten["slices"] != thirty["slices"]


def test_metric_screen_never_shares_an_entry_between_two_targets_of_one_rule(
    client: TestClient,
) -> None:
    base = {"tenor_weeks": 4, "years": 1, "top_k": 2}
    d10 = client.get(
        "/api/putlab/metric-screen", params={**base, "strike_rule": "delta", "target_delta": 0.1}
    ).json()
    d30 = client.get(
        "/api/putlab/metric-screen", params={**base, "strike_rule": "delta", "target_delta": 0.3}
    ).json()
    assert (d10["target_delta"], d30["target_delta"]) == (0.1, 0.3)
    m5 = client.get("/api/putlab/metric-screen", params={**base, "moneyness_pct": 5}).json()
    m10 = client.get("/api/putlab/metric-screen", params={**base, "moneyness_pct": 10}).json()
    assert (m5["moneyness_pct"], m10["moneyness_pct"]) == (5, 10)


def test_strike_preview_cache_keys_on_the_tenor(client: TestClient) -> None:
    four = client.get(
        "/api/putlab/strike-preview", params={"asset": "spy", "tenor_weeks": 4}
    ).json()
    twelve = client.get(
        "/api/putlab/strike-preview", params={"asset": "spy", "tenor_weeks": 12}
    ).json()
    assert (four["tenor_weeks"], twelve["tenor_weeks"]) == (4, 12)
    assert four["model"]["t_years"] != twelve["model"]["t_years"]


def test_strike_preview_strikes_on_the_measured_yield_and_the_backtests_rate(
    client: TestClient,
) -> None:
    # The page says the preview uses "the same q and r" as the backtest: a
    # preview struck at q = 0 or r = 0 would put a different strike beside the
    # backtest's and still look plausible, so pin both against the lookups.
    from tail_lab.research import dividends
    from tail_lab.research.backtest.put_roll import DEFAULT_RATE
    from tail_lab.research.backtest.strike_rule import ByDelta
    from tests.test_research_dividends import seed_tiingo_eod

    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    seed_tiingo_eod(store, ["spy"], today, annual_yield=0.06)
    dividends._memo.clear()
    expected = dividends.dividend_lookup(store, "spy", today).lookup(today)
    # "carried" on a weekend (the seed ends on the last business day).
    assert expected.source in ("measured", "carried") and expected.q > 0.05
    body = client.get(
        "/api/putlab/strike-preview",
        params={"asset": "spy", "target_delta": 0.10, "as_of": today.isoformat()},
    ).json()
    assert (body["q"], body["q_source"], body["r"]) == (
        expected.q,
        expected.source,
        DEFAULT_RATE,
    )
    assert body["as_of"] == today.isoformat()
    model = body["model"]
    assert model["strike"] == pytest.approx(
        ByDelta(0.10).strike(
            spot=model["spot"],
            sigma=model["sigma"],
            t_years=model["t_years"],
            r=DEFAULT_RATE,
            q=expected.q,
        ),
        rel=1e-12,
    )


@pytest.mark.parametrize(
    ("route", "extra"),
    [
        ("/api/putlab/strike-preview", {}),
        ("/api/putlab/backtest", {"strike_rule": "delta", "years": 1}),
        ("/api/putlab/regime-verdict", {"strike_rule": "delta", "years": 1}),
        ("/api/putlab/metric-screen", {"strike_rule": "delta", "years": 1, "top_k": 2}),
    ],
)
def test_a_delta_no_strike_can_reach_is_refused_not_a_server_error(
    client: TestClient, route: str, extra: dict[str, Any]
) -> None:
    # A yield of ~161% (D = 80% of the close) over a 26-week roll caps a put's
    # |delta| at e^(-qT) ~ 0.44: no strike has delta -0.50, and the rule says so. That is the request's inputs, not a
    # fault -- a 422 naming the cause, never a 500.
    from tail_lab.research import dividends
    from tests.test_research_dividends import seed_tiingo_eod

    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    seed_tiingo_eod(store, ["spy"], today, annual_yield=0.8)
    dividends._memo.clear()
    resp = TestClient(app, raise_server_exceptions=False).get(
        route,
        params={"asset": "spy", "target_delta": 0.5, "tenor_weeks": 26, **extra},
    )
    assert resp.status_code == 422, resp.text
    assert "no strike has put delta" in resp.json()["detail"]


def test_the_run_log_cites_the_panel_a_price_path_was_read_from(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from tail_lab.api.putlab_routes import _log_run
    from tests.test_research_backtest_quote_fills import INGEST, _write_ohlcv, _write_panel

    store = DeltaLakeStore(tmp_path)
    _write_ohlcv(store)
    caplog.set_level(logging.INFO)
    _log_run(store, "putlab.probe", asset="spy", as_of=INGEST, params={}, outputs={})
    _write_panel(store, [200.0] * 70)
    _log_run(store, "putlab.probe", asset="spy", as_of=INGEST, params={}, outputs={})

    without, with_panel = [
        r.getMessage() for r in caplog.records if "putlab.probe" in r.getMessage()
    ]
    assert "price_prehistory_snapshot" not in without
    assert "price_prehistory_snapshot=optionsdx_quotes_spy@" in with_panel


def test_the_sizing_log_carries_the_drawdown_bound_values() -> None:
    """The Book's run line must let a reader rebuild the bound: the interval
    in order, the clipped ratio (not w*), and the held size's reading."""
    from tail_lab.research.backtest.hedge_overlay import _sizing_fields
    from tail_lab.research.backtest.hedge_sizing import size
    from tests.test_research_backtest_hedge_sizing import _inputs, _pair

    held = size(_inputs(_pair((1.2, 0.9), (0.85, 1.05))))
    fields = dict(_sizing_fields(held))
    bound = held.drawdown
    assert bound.lo is not None and bound.hi is not None and bound.w_rck is not None
    assert fields["rck_interval"] == f"{bound.lo:.6f}-{bound.hi:.6f}"
    assert bound.lo < bound.hi
    assert fields["w_rck"] == bound.w_rck != held.w_star  # clipped down to hi
    # The 0.5 held (the cap) sits below lo here: the reading is "fails".
    assert held.recommended_ratio == 0.5 < bound.lo
    assert fields["rck_meets"] is bound.recommended_meets is False

    unattainable = size(_inputs(_pair((0.6, 1.0), (0.5, 2.0))))
    fields = dict(_sizing_fields(unattainable))
    assert (fields["rck_interval"], fields["w_rck"]) == ("none", "none")
    assert fields["rck_meets"] is False


# --- The as-of a memo is keyed on (docs/adr/0037, "Point-in-time rules") ---


@pytest.fixture
def clock_at() -> Iterator[Callable[[dt.date], None]]:
    """Set the API's one clock to noon UTC on a date."""

    def set_day(day: dt.date) -> None:
        noon = dt.datetime.combine(day, dt.time(12), tzinfo=dt.UTC)
        app.dependency_overrides[deps.get_now] = lambda: noon

    try:
        yield set_day
    finally:
        app.dependency_overrides.pop(deps.get_now, None)


@pytest.mark.parametrize(
    ("route", "params", "memo"),
    [
        ("/api/putlab/backtest", {"asset": "spy", "years": 1}, "backtest"),
        ("/api/putlab/sweep", {"asset": "spy", "years": 1}, "sweep"),
        ("/api/putlab/regime-verdict", {"asset": "spy", "years": 1}, "regime_verdict"),
        ("/api/putlab/accuracy", {"asset": "spy", "years": 1}, "accuracy"),
        ("/api/putlab/accuracy", {"asset": "spy", "years": 1}, "replication"),
        ("/api/putlab/strike-preview", {"asset": "spy"}, "strike_preview"),
        ("/api/putlab/surface", {"asset": "spy"}, "surface"),
        ("/api/putlab/hedge-overlay", {}, "overlay"),
        ("/api/putlab/book-plan", {"horizon_years": 1, "comparator": "cash"}, "plan.book"),
        ("/api/putlab/book-plan/model", {"horizon_years": 1}, "plan.model"),
        ("/api/putlab/leaderboard", {"years": 1}, "leaderboard"),
        ("/api/putlab/metric-screen", {"years": 1, "top_k": 2}, "metric_screen"),
        ("/api/putlab/signal-test", {"signal_years": 1}, "signal_test"),
    ],
)
def test_an_omitted_as_of_is_keyed_on_the_date_it_resolved_to(
    client: TestClient,
    clock_at: Callable[[dt.date], None],
    caplog: pytest.LogCaptureFixture,
    route: str,
    params: dict[str, object],
    memo: str,
) -> None:
    """A key built before resolution (``None``) would serve one day's answer
    on the next, and miss on an explicit as_of of the same day."""
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    _seed_chain(store, today)
    _seed_cboe(store, today)

    def computes() -> int:
        return sum(
            f"memo={memo} " in r.getMessage() and "memo.compute_start" in r.getMessage()
            for r in caplog.records
        )

    with caplog.at_level("INFO", logger="tail_lab.api.memo"):
        clock_at(today)
        assert client.get(route, params=params).status_code == 200
        assert computes() == 1
        assert client.get(route, params={**params, "as_of": today.isoformat()}).status_code == 200
        assert computes() == 1  # the same key: the date it resolved to
        clock_at(today + dt.timedelta(days=1))
        assert client.get(route, params=params).status_code == 200
        assert computes() == 2  # a new day is a new key


def test_the_portfolio_resolves_its_body_date_on_the_apis_clock(
    client: TestClient, clock_at: Callable[[dt.date], None]
) -> None:
    """Its as_of arrives in the body, so not through ``AsOfDep``; an omitted
    one must still be the one clock's date."""
    tomorrow = dt.datetime.now(dt.UTC).date() + dt.timedelta(days=1)
    clock_at(tomorrow)
    leg = {"asset": "spy", "moneyness_pct": 5, "tenor_weeks": 4, "weight": 1}
    resp = client.post("/api/putlab/portfolio", json={"legs": [leg], "years": 1})
    assert resp.status_code == 200
    assert resp.json()["as_of"] == tomorrow.isoformat()


def test_an_omitted_as_of_never_reads_a_later_partition(
    client: TestClient, clock_at: Callable[[dt.date], None]
) -> None:
    """The resolution moved into ``AsOfDep``: with the clock on ``today``, a
    partition ingested after it must stay invisible."""
    store = app.dependency_overrides[get_lake_store]()
    today = dt.datetime.now(dt.UTC).date()
    later = today + dt.timedelta(days=3)
    _seed_ohlcv(store, "spy", later, n=330)  # a different series, ingested later
    params = {"asset": "spy", "years": 1}
    future = client.get("/api/putlab/backtest", params={**params, "as_of": later.isoformat()})
    clock_at(today)
    now = client.get("/api/putlab/backtest", params=params)
    assert (future.status_code, now.status_code) == (200, 200)
    assert now.json()["as_of"] == today.isoformat()
    assert now.json()["snapshot_ids"] != future.json()["snapshot_ids"]
    assert now.json()["n_cycles"] != future.json()["n_cycles"] or (
        now.json()["cycles"] != future.json()["cycles"]
    )


@pytest.mark.parametrize(
    "route",
    [
        "/api/putlab/backtest",
        "/api/putlab/sweep",
        "/api/putlab/regime-verdict",
        "/api/putlab/cadence",
        "/api/putlab/data-quality",
        "/api/putlab/accuracy",
        "/api/putlab/surface",
        "/api/putlab/strike-preview",
    ],
)
def test_a_ticker_that_is_not_one_is_a_422_before_the_lake_is_asked(route: str) -> None:
    """``AssetQuery`` on every route taking ``asset``: a path or an overlong
    name is refused, never a lake path (accuracy and cadence answered such a
    name with a 200 before)."""
    asked: list[str] = []

    class Untouchable:
        """A store that records any read: FastAPI still builds the
        dependency, but no route body may use it."""

        def __getattr__(self, name: str) -> object:
            asked.append(name)
            raise AssertionError(name)

    app.dependency_overrides[get_lake_store] = Untouchable
    try:
        for raw in ("../../outside", "nosuchticker"):
            resp = TestClient(app).get(route, params={"asset": raw})
            assert resp.status_code == 422, (route, raw)
            assert resp.json()["detail"][0]["loc"] == ["query", "asset"]
    finally:
        app.dependency_overrides.pop(get_lake_store, None)
    assert asked == []


#: Every putlab_routes read that takes an as-of: (method, path, params).
_AS_OF_ROUTES: list[tuple[str, str, dict[str, object]]] = [
    ("GET", "/api/putlab/backtest", {"asset": "spy", "years": 1}),
    ("GET", "/api/putlab/sweep", {"asset": "spy", "years": 1}),
    ("GET", "/api/putlab/regime-verdict", {"asset": "spy", "years": 1}),
    ("GET", "/api/putlab/cadence", {"asset": "spy"}),
    ("GET", "/api/putlab/regimes", {}),
    ("GET", "/api/putlab/data-quality", {"asset": "spy"}),
    ("GET", "/api/putlab/accuracy", {"asset": "spy", "years": 1}),
    ("POST", "/api/putlab/portfolio", {}),
    ("GET", "/api/putlab/roll-schedule", {"years": 1, "top_k": 3}),
    ("GET", "/api/putlab/roll-schedule/marked", {"years": 1, "top_k": 3}),
    ("GET", "/api/putlab/leaderboard", {"years": 1}),
    ("GET", "/api/putlab/metric-screen", {"years": 1, "top_k": 2}),
    ("GET", "/api/putlab/signal-test", {"signal_years": 1}),
    ("GET", "/api/putlab/surface", {"asset": "spy"}),
    ("GET", "/api/putlab/strike-preview", {"asset": "spy"}),
    ("GET", "/api/putlab/hedge-overlay", {}),
    ("GET", "/api/putlab/book-plan", {"horizon_years": 1, "comparator": "cash"}),
    ("GET", "/api/putlab/book-plan/model", {"horizon_years": 1}),
    ("GET", "/api/putlab/coverage/spy", {}),
]


def _seed_as_of_day(store: DeltaLakeStore, day: dt.date, *, n: int, expiry_gap_days: int) -> None:
    """One ingest of everything the as-of routes read, landing on ``day``."""
    _seed_ohlcv(store, "spy", day, n=n)
    _seed_vix(store, day, n=n)
    _seed_chain(store, day)
    _seed_cboe(store, day)
    expiries = pd.to_datetime([day + dt.timedelta(days=d) for d in range(0, 90, expiry_gap_days)])
    store.write_bronze(
        options_expiry_dataset_id("spy"),
        day,
        pd.DataFrame(
            {
                "symbol": pd.Series(["SPY"] * len(expiries), dtype="object"),
                "expiration_date": pd.Series(expiries, dtype="datetime64[ns]"),
            }
        ),
    )


#: Routes where reading no data is not the same as an empty lake: accuracy
#: degrades each input on its own, so one read before the pinned partition
#: leaves the others intact. Its truth must show each seeded input found:
#: the replication, the benchmarks, the price scan and the regime mix. Quote
#: coverage is not seeded here (it reads "model" either way), so an early
#: read of it is not caught.
_MEASURED_ON_THE_PINNED_DATE: dict[str, tuple[str, ...]] = {
    "/api/putlab/accuracy": (
        '"applicability":"direct","reference":"PPUT"',
        '"benchmarks":[{"index_symbol":"PPUT"',
        '"data_quality_flags":0,"data_quality_note":"clean across 300 bars"',
        '"regime_mix":[{"regime":',
    ),
}


#: A snapshot id ends in a content hash of the Delta log, which differs
#: between two lakes holding the same rows; the date before it does not.
_SNAPSHOT_HASH = re.compile(r"(@\d{4}-\d{2}-\d{2})#[0-9a-f]+")


@pytest.mark.parametrize(("method", "path", "params"), _AS_OF_ROUTES, ids=lambda v: str(v))
def test_every_route_reads_exactly_the_date_it_resolved_no_later_no_earlier(
    tmp_path: Path,
    clock_at: Callable[[dt.date], None],
    method: str,
    path: str,
    params: dict[str, object],
) -> None:
    """ADR 0037 Decision 1: the test fails when the resolution is broken.

    What it pins: the date each route resolves, and that the date it hands to
    its compute (the ``_compute_*`` behind a memo, the accuracy's shared
    replication) is that date, neither later nor earlier. One partition sits
    on the pinned date, another on the next day (the real wall clock). The
    truth is the same request served by a lake holding only the pinned
    date's partition: an omitted as_of and an explicit as_of of the pinned
    date must both equal it, which catches a later read; the next day's
    answer must differ from it; and it must differ from an empty lake's, which
    catches an earlier read, since the truth lake's code is mutated alike and
    finds nothing before the pinned date. Accuracy degrades each input on its
    own, so for it the truth must also show the replication measured
    (``_MEASURED_ON_THE_PINNED_DATE``).

    What it does not pin: point-in-time reads inside the research functions.
    For ``/metric-screen`` and ``/signal-test`` these fixtures give the same
    body at both partitions apart from the echoed date, so a read past the
    as-of inside ``compare_metric_screens`` or ``walk_forward`` passes here
    (AGENT_TODO.md, 2026-12-17).
    """
    later = dt.datetime.now(dt.UTC).date()  # the wall clock's day
    # One day before: a read one day past the date it was given already
    # lands on the later partition.
    pinned = later - dt.timedelta(days=1)
    # The earlier partition lands ON the pinned date, so a read before the
    # date it was given finds nothing, in both lakes alike.
    earlier = pinned
    truth_lake, both_lake = DeltaLakeStore(tmp_path / "truth"), DeltaLakeStore(tmp_path / "both")
    # Monthly listings in the earlier expiry snapshot, weekly in the later,
    # so the cadence a date reads is visible too.
    _seed_as_of_day(truth_lake, earlier, n=300, expiry_gap_days=30)
    _seed_as_of_day(both_lake, earlier, n=300, expiry_gap_days=30)
    _seed_as_of_day(both_lake, later, n=320, expiry_gap_days=7)
    clock_at(pinned)
    leg = {"asset": "spy", "moneyness_pct": 5, "tenor_weeks": 4, "weight": 1}

    def read(lake: DeltaLakeStore, as_of: dt.date | None) -> tuple[int, str]:
        reset_all()  # every read computes: a memo hit would prove nothing
        app.dependency_overrides[get_lake_store] = lambda: lake
        try:
            client = TestClient(app)
            if method == "POST":
                body: dict[str, object] = {"legs": [leg], "years": 1}
                if as_of is not None:
                    body["as_of"] = as_of.isoformat()
                resp = client.post(path, json=body)
            else:
                extra = {} if as_of is None else {"as_of": as_of.isoformat()}
                resp = client.get(path, params={**params, **extra})
        finally:
            app.dependency_overrides.pop(get_lake_store, None)
            reset_all()
        return resp.status_code, _SNAPSHOT_HASH.sub(r"\1#", resp.text)

    truth = read(truth_lake, pinned)
    assert truth[0] == 200, truth
    assert read(both_lake, None) == truth  # omitted: the pinned clock's date
    assert read(both_lake, pinned) == truth  # asked for: that date, no later
    assert read(both_lake, later) != truth  # and the later partition shows
    # The pinned date's partition shows: a read of an earlier date sees no data
    # and would equal what an empty lake serves.
    assert read(DeltaLakeStore(tmp_path / "empty"), pinned) != truth
    for found in _MEASURED_ON_THE_PINNED_DATE.get(path, ()):
        assert found in truth[1], found
