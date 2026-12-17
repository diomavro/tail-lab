"""Tests for the tape's buy-and-hold benchmark (``research/backtest/benchmark.py``).

The route-level tests (``tests/test_api_putlab.py``) pin the served bodies;
these pin what the research functions read: that nothing ingested after
``as_of`` reaches the hurdle (``docs/STANDARDS.md`` §a, ``docs/adr/0037``'s
future-partition rule), that the result cites the partitions it read and no
other, and the window arithmetic. Expected returns are derived from the
closes each lake was seeded with, never read back from the function.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from tail_lab.contracts.ohlcv import dataset_id
from tail_lab.lake.store import DeltaLakeStore
from tail_lab.research.backtest import quote_fills
from tail_lab.research.backtest.benchmark import (
    BuyAndHold,
    buy_and_hold,
    compute_backtest_vs_benchmark,
)
from tail_lab.research.backtest.put_roll import (
    annualized_return,
    compute_put_backtest,
    price_snapshot_ids,
)
from tail_lab.research.backtest.strike_rule import ByMoneyness
from tests.test_api_putlab import _seed_ohlcv
from tests.test_research_backtest_quote_fills import _row
from tests.test_research_name_coverage import _CountingStore

DAY = dt.date(2026, 6, 30)  # a Tuesday
#: The next day: a partition landing here is the nearest possible future.
NEXT = DAY + dt.timedelta(days=1)
PANEL = "optionsdx_quotes_spy"
N = 320
YEARS = 1.0
RUN = {"notional": 1000.0, "rule": ByMoneyness(5.0), "tenor_weeks": 4.0, "years": YEARS}


@pytest.fixture(autouse=True)
def _fresh_spot_memo() -> None:
    # The panel's spot is memoised by (lake location, snapshot id); each
    # test's lake is new, but clear anyway so no test leans on another.
    quote_fills._spot_memo.clear()


def _closes(n: int) -> np.ndarray:
    """The closes ``_seed_ohlcv`` writes for ``n`` sessions (its own rng)."""
    rng = np.random.default_rng(seed=11)
    return np.clip(100 + np.cumsum(rng.normal(0, 1.0, size=n)), 20, None)


def _seed_panel(store: DeltaLakeStore, day: dt.date, *, n: int) -> None:
    """SPY's optionsDX panel: 30 sessions before ``_seed_ohlcv``'s first,
    then its first 40 at the same spot, so the splice's seam accepts it."""
    closes = _closes(n)
    ohlcv_days = pd.date_range(end=day, periods=n, freq="B")
    early = pd.bdate_range(end=ohlcv_days[0] - pd.Timedelta(days=1), periods=30)
    days = [*early, *ohlcv_days[:40]]
    spots = [closes[0] * (1 + 0.001 * i) for i in range(30)] + list(closes[:40])
    rows = [
        _row(
            underlying="SPY",
            quote_date=d,
            expiration=d + pd.Timedelta(days=28),
            spot=float(s),
            strike=float(s) * 0.9,
        )
        for d, s in zip(days, spots, strict=True)
    ]
    store.write_bronze(PANEL, day, pd.DataFrame(rows))


def _seed_day(store: DeltaLakeStore, day: dt.date, *, n: int, panel: bool = True) -> None:
    _seed_ohlcv(store, "spy", day, n=n)
    _seed_ohlcv(store, "qqq", day, n=n)
    if panel:
        _seed_panel(store, day, n=n)


def _expected(n: int, years: float) -> tuple[float, float]:
    window = _closes(n)[-round(years * 252) :]
    total = float(window[-1] / window[0] - 1.0)
    return total, annualized_return(total, years)


# --- the hurdle itself ----------------------------------------------------------


def test_the_hurdle_is_the_trailing_windows_buy_and_hold(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed_day(store, DAY, n=N)
    total, annualized = _expected(N, YEARS)

    got = buy_and_hold(store, DAY, YEARS)

    assert got.total == pytest.approx(total)
    assert got.annualized == pytest.approx(annualized)
    assert got.snapshot_ids == (
        store.bronze_snapshot_id(dataset_id("spy"), DAY),
        store.bronze_snapshot_id(PANEL, DAY),
    )


def test_no_benchmark_known_is_no_hurdle_and_no_citation(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed_ohlcv(store, "qqq", DAY, n=N)
    assert buy_and_hold(store, DAY, YEARS) == BuyAndHold(None, None, ())


def test_a_benchmark_only_known_later_is_not_read(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed_day(store, NEXT, n=N)
    assert buy_and_hold(store, DAY, YEARS) == BuyAndHold(None, None, ())


def test_a_one_bar_benchmark_is_no_hurdle_but_is_cited(tmp_path: Path) -> None:
    """It was read, so it is cited, even though no return can be taken."""
    store = DeltaLakeStore(tmp_path)
    _seed_ohlcv(store, "spy", DAY, n=1)
    assert buy_and_hold(store, DAY, YEARS) == BuyAndHold(
        None, None, (store.bronze_snapshot_id(dataset_id("spy"), DAY),)
    )


def test_a_window_starting_at_a_zero_close_is_no_hurdle(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    days = pd.date_range(end=DAY, periods=3, freq="B")
    store.write_bronze(
        dataset_id("spy"),
        DAY,
        pd.DataFrame(
            {
                "symbol": "SPY",
                "trade_date": days,
                "open": [0.0, 1.0, 2.0],
                "high": [0.0, 1.0, 2.0],
                "low": [0.0, 1.0, 2.0],
                "close": [0.0, 1.0, 2.0],
                "volume": 1_000_000,
                "adj_close": [0.0, 1.0, 2.0],
            }
        ),
    )
    got = buy_and_hold(store, DAY, YEARS)
    assert (got.total, got.annualized) == (None, None)
    assert got.snapshot_ids == (store.bronze_snapshot_id(dataset_id("spy"), DAY),)


# --- point in time --------------------------------------------------------------


def test_a_partition_ingested_after_as_of_never_reaches_the_hurdle(tmp_path: Path) -> None:
    """ADR 0037's future-partition rule. The next day's SPY OHLCV and panel
    change the hurdle (a longer history ends on different closes), so a read
    past ``as_of`` would show; the truth is a lake that never held them."""
    truth = DeltaLakeStore(tmp_path / "truth")
    _seed_day(truth, DAY, n=N)
    both = DeltaLakeStore(tmp_path / "both")
    _seed_day(both, DAY, n=N)
    _seed_day(both, NEXT, n=N + 15)

    got = buy_and_hold(both, DAY, YEARS)

    assert got == buy_and_hold(truth, DAY, YEARS)
    assert got.total == pytest.approx(_expected(N, YEARS)[0])
    assert all(f"@{DAY.isoformat()}#" in s for s in got.snapshot_ids), got.snapshot_ids
    # The later partition does change the hurdle, so the test can fail.
    later = buy_and_hold(both, NEXT, YEARS)
    assert later.total == pytest.approx(_expected(N + 15, YEARS)[0])
    assert later.total != got.total
    assert all(f"@{NEXT.isoformat()}#" in s for s in later.snapshot_ids), later.snapshot_ids


def test_the_backtest_never_sees_a_benchmark_partition_after_as_of(tmp_path: Path) -> None:
    """The same rule through the backtest the tape serves: only SPY moves on
    the next day, so the asset's run is identical and only the hurdle would
    show a read past ``as_of``."""
    truth = DeltaLakeStore(tmp_path / "truth")
    _seed_day(truth, DAY, n=N)
    both = DeltaLakeStore(tmp_path / "both")
    _seed_day(both, DAY, n=N)
    _seed_ohlcv(both, "spy", NEXT, n=N + 15)
    _seed_panel(both, NEXT, n=N + 15)

    got = compute_backtest_vs_benchmark(both, asset="qqq", as_of=DAY, **RUN)

    assert got == compute_backtest_vs_benchmark(truth, asset="qqq", as_of=DAY, **RUN)
    assert got.benchmark_annualized == pytest.approx(_expected(N, YEARS)[1])
    later = compute_backtest_vs_benchmark(both, asset="qqq", as_of=NEXT, **RUN)
    assert later.benchmark_annualized == pytest.approx(_expected(N + 15, YEARS)[1])


def test_an_ingest_during_a_read_does_not_change_what_is_cited(tmp_path: Path) -> None:
    """Each benchmark read sees a newer partition of its dataset land while it
    is being read (resolve TTL zero, as when the store's 45 s window expires):
    SPY's OHLCV during its partition read, the panel during its scan. The
    hurdle is computed from what was read, so it must cite that, and equal a
    lake the ingest never reached; a second lookup would name the newer one."""
    later = DAY + dt.timedelta(days=2)
    landed: list[str] = []

    class Racing(DeltaLakeStore):
        _RESOLVE_TTL_S = 0.0

        def _read_bronze_partition(self, table_uri: str, snapshot_date: dt.date) -> pd.DataFrame:
            frame = super()._read_bronze_partition(table_uri, snapshot_date)
            if table_uri.rstrip("/").endswith(dataset_id("spy")) and "ohlcv" not in landed:
                landed.append("ohlcv")
                _seed_ohlcv(self, "spy", later, n=N + 2)
            return frame

        def query(self, sql: str) -> pd.DataFrame:
            frame = super().query(sql)
            if PANEL in sql and "panel" not in landed:
                landed.append("panel")
                _seed_panel(self, later, n=N + 2)
            return frame

    truth = DeltaLakeStore(tmp_path / "truth")
    _seed_day(truth, DAY, n=N)
    racing = Racing(tmp_path / "racing")
    _seed_day(racing, DAY, n=N)

    got = buy_and_hold(racing, later, YEARS)

    assert landed == ["ohlcv", "panel"]
    assert got == buy_and_hold(truth, later, YEARS)
    assert all(f"@{DAY.isoformat()}#" in s for s in got.snapshot_ids), got.snapshot_ids
    # The race happened: a lookup now finds the newer partitions.
    assert price_snapshot_ids(racing, "spy", later) == [
        racing.bronze_snapshot_id(dataset_id("spy"), later),
        racing.bronze_snapshot_id(PANEL, later),
    ]
    assert all(f"@{later.isoformat()}#" in s for s in price_snapshot_ids(racing, "spy", later))


# --- the backtest the tape serves -----------------------------------------------


def test_the_backtest_carries_the_hurdle_and_cites_the_benchmark(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed_day(store, DAY, n=N)
    bare = compute_put_backtest(
        store,
        asset="qqq",
        as_of=DAY,
        notional=1000.0,
        rule=ByMoneyness(5.0),
        tenor_weeks=4.0,
        lookback_years=YEARS,
    )

    got = compute_backtest_vs_benchmark(store, asset="qqq", as_of=DAY, **RUN)

    assert got.benchmark_annualized == pytest.approx(_expected(N, YEARS)[1])
    assert got.snapshot_ids == [
        store.bronze_snapshot_id(dataset_id("qqq"), DAY),
        store.bronze_snapshot_id(dataset_id("spy"), DAY),
        store.bronze_snapshot_id(PANEL, DAY),
    ]
    # Nothing else of the engine's run changes.
    changed = {"benchmark_annualized", "snapshot_ids"}
    assert got.model_dump(exclude=changed) == bare.model_dump(exclude=changed)


def test_spy_is_its_own_benchmark_and_is_cited_once(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed_day(store, DAY, n=N)
    got = compute_backtest_vs_benchmark(store, asset="spy", as_of=DAY, **RUN)
    assert got.snapshot_ids == [
        store.bronze_snapshot_id(dataset_id("spy"), DAY),
        store.bronze_snapshot_id(PANEL, DAY),
    ]


def test_a_run_that_fails_reads_no_benchmark(tmp_path: Path) -> None:
    """The run's LookupError comes first, as it did in the route: a 404 for
    an unknown asset costs no benchmark read."""
    store = _CountingStore(tmp_path)
    _seed_day(store, DAY, n=N)
    store.calls.clear()
    with pytest.raises(LookupError):
        compute_backtest_vs_benchmark(store, asset="zzzz", as_of=DAY, **RUN)
    assert store.calls["partition"] == 0


def test_the_log_outputs_are_the_runs_headline_figures(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed_day(store, DAY, n=N)
    got = compute_backtest_vs_benchmark(store, asset="qqq", as_of=DAY, **RUN)
    assert got.log_outputs() == {
        "n_cycles": got.n_cycles,
        "roi_on_premium": got.roi_on_premium,
        "net_pnl": got.net_pnl,
        "q_source": got.q_source,
        "sharpe_ratio": got.sharpe_ratio,
        "benchmark_annualized": got.benchmark_annualized,
    }


# --- the ids are the reads' own, at no extra cost -------------------------------


class _CountingQueries(_CountingStore):
    """Also counts the panel scan: its relation and its DuckDB query."""

    def bronze_relation_as_of(self, dataset: str, as_of: dt.date, *, history: bool = False) -> str:
        self.calls["relation"] += 1
        return super().bronze_relation_as_of(dataset, as_of, history=history)

    def query(self, sql: str) -> pd.DataFrame:
        self.calls["query"] += 1
        return super().query(sql)


#: (open, add_actions, partition, relation, query) per call, cold then warm,
#: keyed by (asset, SPY panel in the lake, SPY in the lake).
_COSTS = {
    ("qqq", True, True): [(7, 7, 2, 1, 1), (3, 3, 0, 0, 0)],
    ("qqq", False, True): [(6, 6, 2, 0, 0), (4, 4, 0, 0, 0)],
    ("qqq", False, False): [(5, 5, 1, 0, 0), (4, 4, 0, 0, 0)],
    ("spy", True, True): [(4, 4, 1, 1, 1), (1, 1, 0, 0, 0)],
    ("spy", False, True): [(5, 5, 1, 0, 0), (4, 4, 0, 0, 0)],
}
#: The same, measured on c6721bc's route body before the move
#: (``compute_put_backtest``, ``_benchmark_buy_and_hold``, then
#: ``price_snapshot_ids`` for the ids). The second lookup was free when it
#: succeeded and cost one more open each time it re-ran a failed resolve (no
#: SPY panel, or no SPY at all). Every count above is equal or lower.
_BASE_COSTS = {
    ("qqq", True, True): [(7, 7, 2, 1, 1), (3, 3, 0, 0, 0)],
    ("qqq", False, True): [(7, 7, 2, 0, 0), (5, 5, 0, 0, 0)],
    ("qqq", False, False): [(7, 7, 1, 0, 0), (6, 6, 0, 0, 0)],
    ("spy", True, True): [(4, 4, 1, 1, 1), (1, 1, 0, 0, 0)],
    ("spy", False, True): [(6, 6, 1, 0, 0), (5, 5, 0, 0, 0)],
}


def test_the_costs_pinned_are_no_higher_than_before_the_move() -> None:
    assert _COSTS.keys() == _BASE_COSTS.keys()
    for key, runs in _COSTS.items():
        for got, base in zip(runs, _BASE_COSTS[key], strict=True):
            assert all(g <= b for g, b in zip(got, base, strict=True)), (key, got, base)


@pytest.mark.parametrize(("asset", "panel", "spy"), list(_COSTS))
def test_citing_the_benchmark_costs_no_extra_lake_call(
    tmp_path: Path, asset: str, panel: bool, spy: bool
) -> None:
    store = _CountingQueries(tmp_path)
    _seed_ohlcv(store, "qqq", DAY, n=N)
    if spy:
        _seed_ohlcv(store, "spy", DAY, n=N)
    if panel:
        _seed_panel(store, DAY, n=N)
    costs = []
    for _ in range(2):
        store.calls.clear()
        result = compute_backtest_vs_benchmark(store, asset=asset, as_of=DAY, **RUN)
        costs.append(
            tuple(store.calls[k] for k in ("open", "add_actions", "partition", "relation", "query"))
        )
    assert costs == _COSTS[(asset, panel, spy)]
    assert len(result.snapshot_ids) == (asset != "spy") + spy + panel
