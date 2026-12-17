"""The S&P 500 buy-and-hold hurdle the strategy tape is drawn against.

The Workspace's backtest and its strike x tenor heatmap both compare the put
roll with simply holding :data:`~tail_lab.research.backtest.ranking.BENCHMARK`
over the same trailing window. :func:`buy_and_hold` reads that benchmark once;
:func:`compute_backtest_vs_benchmark` is the backtest the tape serves: the
engine's run (``put_roll.compute_put_backtest``, which reads no benchmark)
with the hurdle filled in and the benchmark's snapshots cited beside the
asset's.

Point-in-time: the benchmark is read through ``put_roll.load_asof_prices_cited``,
an as-of read on the one date given, so a partition ingested after ``as_of``
is never read. The OHLCV id cited is the one that read resolved; the panel id
is the one the splice consulted (see ``quote_fills.with_panel_prehistory_cited``
for the one window in which it can trail the panel it scanned).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from tail_lab.lake.store import LakeStore
from tail_lab.research.backtest.put_roll import (
    PutBacktestResult,
    annualized_return,
    compute_put_backtest,
    load_asof_prices_cited,
)
from tail_lab.research.backtest.ranking import BENCHMARK
from tail_lab.research.backtest.strike_rule import StrikeRule


@dataclass(frozen=True)
class BuyAndHold:
    """The benchmark's buy-and-hold return over the window, and what was read.

    ``total``/``annualized`` are ``None`` when there is no benchmark history
    as of the date, or it is too short; ``snapshot_ids`` is empty only when
    nothing was read (no OHLCV snapshot known)."""

    total: float | None
    annualized: float | None
    snapshot_ids: tuple[str, ...]


def buy_and_hold(store: LakeStore, as_of: dt.date, years: float) -> BuyAndHold:
    """:data:`BENCHMARK` buy-and-hold over the trailing window.

    Reads ``BENCHMARK``'s as-of price path, takes the trailing ``round(years*252)``
    daily closes (the same lookback the roll trades over), and returns
    ``last/first - 1`` and its geometric annualization. Both are ``None`` if the
    benchmark's history is missing or too short, so a caller still succeeds
    (the heatmap falls back to a two-way split at 0). The snapshots are cited
    whenever the path was read, even when the window is too short to use.
    """
    try:
        prices, snapshot_ids = load_asof_prices_cited(store, BENCHMARK, as_of)
    except LookupError:
        return BuyAndHold(None, None, ())
    ids = tuple(snapshot_ids)
    window = prices.iloc[-round(years * 252) :]
    if len(window) < 2:
        return BuyAndHold(None, None, ids)
    first = float(window.iloc[0])
    last = float(window.iloc[-1])
    if first <= 0.0:
        return BuyAndHold(None, None, ids)
    total = last / first - 1.0
    return BuyAndHold(total, annualized_return(total, years), ids)


def compute_backtest_vs_benchmark(
    store: LakeStore,
    *,
    asset: str,
    as_of: dt.date,
    notional: float,
    rule: StrikeRule,
    tenor_weeks: float,
    years: float,
) -> PutBacktestResult:
    """``compute_put_backtest`` over ``years``, with ``benchmark_annualized``
    filled from :func:`buy_and_hold` over the same window and the benchmark's
    snapshots appended to ``snapshot_ids`` (each id once, so SPY's own run
    cites its OHLCV once).

    The benchmark is read only after the run succeeds: the run's
    ``LookupError`` (no snapshot, window too short) and
    ``UnreachableDeltaError`` propagate before any benchmark read."""
    result = compute_put_backtest(
        store,
        asset=asset,
        as_of=as_of,
        notional=notional,
        rule=rule,
        tenor_weeks=tenor_weeks,
        lookback_years=years,
    )
    benchmark = buy_and_hold(store, as_of, years)
    return result.model_copy(
        update={
            "benchmark_annualized": benchmark.annualized,
            "snapshot_ids": list(dict.fromkeys([*result.snapshot_ids, *benchmark.snapshot_ids])),
        }
    )
