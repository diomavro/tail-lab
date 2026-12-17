"""HTTP routes for the Put Lab (``docs/END_STATE.md`` §1.2/§1.5). All public
GET, like the other cockpit reads — no auth to gate, model-priced data.

Three endpoints, all thin wrappers that resolve the as-of clock in UTC (so it
agrees with the ingest clock, as ``/api/vix/stretch`` does) and delegate to
``research.backtest.put_roll``:

- ``GET /api/putlab/backtest`` — one parameter set -> full equity curve,
  per-cycle P&L, and headline stats.
- ``GET /api/putlab/sweep`` — the strike x tenor grid of total return, one
  backtest per cell (the heatmap).
- ``GET /api/putlab/cadence`` — an asset's options-listing cadence, live-
  derived from the forward-collected chain snapshot when one exists
  (``research/cadence.py``), else the static fallback
  (``contracts/options_calendar.py``).
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query

from tail_lab.api.deps import (
    AsOfDep,
    AssetQuery,
    LakeStoreDep,
    Moneyness,
    NowDep,
    TenorWeeks,
    Years,
    get_now,
)
from tail_lab.api.memo import RefreshingMemo
from tail_lab.api.schemas import (
    BookPlanResponse,
    HedgeOverlayResponse,
    ModelPlanResponse,
    PortfolioRequest,
    SurfaceResponse,
    SweepResponse,
)
from tail_lab.config import get_settings
from tail_lab.contracts.cboe_strategy import DATASET as CBOE_STRATEGY_DATASET
from tail_lab.contracts.ohlcv import dataset_id
from tail_lab.contracts.option_chain import DATASET as OPTION_CHAIN_DATASET
from tail_lab.contracts.options_calendar import (
    OptionsCadence,
    screening_universe,
    universe_symbols,
)
from tail_lab.contracts.rates import DATASET as RATES_DATASET
from tail_lab.contracts.tiingo_eod import DATASET as TIINGO_EOD_DATASET
from tail_lab.lake.store import LakeStore
from tail_lab.observability import log_event
from tail_lab.research.accuracy import (
    RESIDUAL_PROGRAMS,
    AccuracyReport,
    compute_accuracy_report,
)
from tail_lab.research.backtest.contribution_plan import (
    COMPARATOR_KEYS,
    BookPlanResult,
    PlanRequest,
    compute_book_plan,
)
from tail_lab.research.backtest.hedge_overlay import (
    OVERLAY_PROGRAMS,
    OverlayDataMissing,
    compute_hedge_overlay,
)
from tail_lab.research.backtest.hedge_sizing import SizingAnswer
from tail_lab.research.backtest.index_leg import AssumedYieldTag, LegTag
from tail_lab.research.backtest.index_replication import (
    DEFAULT_DIVIDEND_YIELD,
    IndexReplicationResult,
    compute_index_replication,
)
from tail_lab.research.backtest.marks import MarkedSchedule, mark_schedule
from tail_lab.research.backtest.metric_screen import (
    MetricScreenComparison,
    compare_metric_screens,
)
from tail_lab.research.backtest.model_plan import (
    MEASURED_VOL_GAP,
    ModelPlanResult,
    compute_model_plan,
)
from tail_lab.research.backtest.portfolio import PortfolioResult, run_portfolio
from tail_lab.research.backtest.put_roll import (
    DEFAULT_RATE,
    MODEL_PRICED_MAX_MONEYNESS_PCT,
    PutBacktestResult,
    annualized_return,
    compute_put_backtest,
    load_asof_series,
    load_ohlcv_series,
    price_snapshot_ids,
)
from tail_lab.research.backtest.quote_fills import panel_snapshot_id
from tail_lab.research.backtest.ranking import BENCHMARK, UniverseRanking, rank_universe
from tail_lab.research.backtest.regime_verdict import RegimeVerdict, compute_regime_verdict
from tail_lab.research.backtest.roll_schedule import RollSchedule, build_roll_schedule
from tail_lab.research.backtest.signal_test import (
    CONFIRMATORY_SETTING,
    SignalTestResult,
    walk_forward,
)
from tail_lab.research.backtest.strike_preview import StrikePreview, preview_strikes
from tail_lab.research.backtest.strike_rule import (
    MAX_TARGET_DELTA,
    MIN_TARGET_DELTA,
    ByDelta,
    ByMoneyness,
    StrikeRule,
    UnreachableDeltaError,
)
from tail_lab.research.backtest.sweep import run_sweep
from tail_lab.research.backtest.walk_forward import NameRecord
from tail_lab.research.cadence import resolve_cadence
from tail_lab.research.data_quality import DataQualityReport, assess_asset_quality
from tail_lab.research.dividends import dividend_lookup, dividend_snapshot_id
from tail_lab.research.regimes.timeline import RegimeTimelineView, compute_regime_view
from tail_lab.research.surface.reading import read_surface

router = APIRouter()
logger = logging.getLogger("tail_lab.api.putlab")

#: The universe ranking, keyed by (moneyness, tenor, years, as_of). A cold
#: screen takes ~25 s on the app's one shared CPU when nothing else runs, and
#: minutes when several overlap, so the memo serves a stale entry at once while
#: one background refresh recomputes it, and concurrent misses share a single
#: compute (api/memo.py). Fresh for 15 minutes -- longer than a screen, so a
#: steady reader does not keep one running; ingests land daily, and one shows
#: up after one refresh. Servable for the rest of the as-of day, whose date is
#: in the key (it changes at midnight UTC, when the daily warm re-screens).
#: Bounded at 64: the opening screen plus every (strike, tenor, lookback) a
#: day's visitors pick, ~70 names a ranking; an evicted entry costs a cold
#: screen of minutes, so the bound is generous.
_LEADERBOARD_CACHE: RefreshingMemo[tuple[float, float, float, str], UniverseRanking] = (
    RefreshingMemo(name="leaderboard", fresh_s=15 * 60.0, serve_stale_s=24 * 3600.0, max_entries=64)
)
#: The screen the app opens on (the Workspace defaults, which are also the
#: leaderboard route's query defaults), warmed at startup -- every deploy
#: restarts the process with an empty memo -- and again each UTC day.
_WARM_SCREEN = (5.0, 4.0, 4.0)

#: Short-TTL memos of the single-name reads the Backtest cockpit refetches on
#: every OOM/tenor click. Bronze is immutable for a given as_of, so caching a
#: computed combo makes repeat/preset clicks instant server-side too. Keyed by
#: the endpoint's params + resolved as_of (mirrors the leaderboard pattern).
#: Each is a plain TTL (fresh_s == serve_stale_s): never served past it.
_BACKTEST_TTL_S = 120.0
_SWEEP_TTL_S = 120.0
_REGIME_VERDICT_TTL_S = 120.0
#: The backtest and the regime verdict are what the cockpit prefetches: the
#: primary combo plus six rail presets (`prefetchCombo` in PutLab.tsx). A
#: backtest carries every cycle and its equity curve: a 20-year weekly one is
#: ~1 MB of JSON and ~7.9 MB as objects (measured in review), so 24 (three
#: such pages within one TTL) caps it near 190 MB on the 1 GB VM. A regime
#: verdict is three fixed regime slices, ~1 KB at any lookback, so 64 (nine
#: pages) costs nothing.
_BACKTEST_CACHE: RefreshingMemo[
    tuple[str, float, StrikeRule, float, float, str], PutBacktestResult
] = RefreshingMemo(
    name="backtest", fresh_s=_BACKTEST_TTL_S, serve_stale_s=_BACKTEST_TTL_S, max_entries=24
)
_REGIME_VERDICT_CACHE: RefreshingMemo[
    tuple[str, float, StrikeRule, float, float, str], RegimeVerdict
] = RefreshingMemo(
    name="regime_verdict",
    fresh_s=_REGIME_VERDICT_TTL_S,
    serve_stale_s=_REGIME_VERDICT_TTL_S,
    max_entries=64,
)
#: Not prefetched, and one per (asset, notional, lookback): the six rail
#: assets plus typed tickers fit in 16.
_SWEEP_CACHE: RefreshingMemo[tuple[str, float, float, str], SweepResponse] = RefreshingMemo(
    name="sweep", fresh_s=_SWEEP_TTL_S, serve_stale_s=_SWEEP_TTL_S, max_entries=16
)

#: The metric bake-off (one backtest per screened name, up to the 70-name
#: universe), keyed by (rule, tenor, years, top_k, as_of). A RefreshingMemo
#: like the leaderboard's, for the same reasons: the Workspace now reads one
#: fixed-parameter bake-off on every page load (`_WARM_BAKEOFF`), so a stale
#: entry is served at once while one refresh recomputes it.
#: Bounded at 32: the Workspace's one fixed bake-off plus the Bake-off view's
#: own picks over a day.
_METRIC_SCREEN_CACHE: RefreshingMemo[
    tuple[StrikeRule, float, float, int, str], MetricScreenComparison
] = RefreshingMemo(
    name="metric_screen", fresh_s=15 * 60.0, serve_stale_s=24 * 3600.0, max_entries=32
)
#: The bake-off the Workspace's ranking strip reads: the composite fragility
#: screen at the app's opening screen (`_WARM_SCREEN`), top 5. Warmed after
#: the leaderboard each day.
_WARM_BAKEOFF: tuple[StrikeRule, float, float, int] = (
    ByMoneyness(_WARM_SCREEN[0]),
    _WARM_SCREEN[1],
    _WARM_SCREEN[2],
    5,
)

#: The out-of-sample signal test (`research/backtest/signal_test.py`), keyed
#: by (rule, tenor, signal years, top_k, as_of) -- no symbol: the per-name
#: route reads its record out of this same entry. A RefreshingMemo for the
#: reasons of the two above. Bounded at 16: the strip's one setting plus the
#: few a reader changes in a day (each entry holds every name's record).
_SIGNAL_TEST_CACHE: RefreshingMemo[tuple[StrikeRule, float, float, int, str], SignalTestResult] = (
    RefreshingMemo(name="signal_test", fresh_s=15 * 60.0, serve_stale_s=24 * 3600.0, max_entries=16)
)
#: The signal test the Workspace's strip reads (`STRIP_SIGNAL_TEST` in the
#: frontend's putlab/types.ts): 0.10 delta, 4-week puts, 4 years, top 5 --
#: the setting the beyond-volatility test was pre-registered at, so it is
#: `signal_test.CONFIRMATORY_SETTING` itself. Warmed after the bake-off each day.
_WARM_SIGNAL_TEST: tuple[StrikeRule, float, float, int] = CONFIRMATORY_SETTING

#: Universe-wide screens (the ranking and the bake-off) take one at a time.
#: Each memo already single-flights its own keys, but two memos -- or two keys
#: -- would otherwise screen in parallel on the app's one shared CPU, which is
#: what failed Fly's health check on 2026-10-08. Taken inside each compute, so
#: it covers warms, misses and stale refreshes alike. A request waiting here
#: holds a threadpool thread but no CPU; `threading.Lock` is not fair, so a
#: live reader can wait behind an abandoned screen (docs/adr/0028 amendment).
_SCREEN_SLOT = threading.Lock()


def _in_screen_slot[T](what: str, compute: Callable[[], T]) -> Callable[[], T]:
    """``compute``, run only while holding `_SCREEN_SLOT`; logs the wait so a
    memo's ``compute_done`` seconds can be split into queueing and work."""

    def run() -> T:
        started = time.monotonic()
        with _SCREEN_SLOT:
            log_event(
                logger,
                "putlab.screen_slot_wait",
                screen=what,
                seconds=round(time.monotonic() - started, 3),
            )
            return compute()

    return run


#: The accuracy panel's residual comes from replaying 438 monthly PPUT rolls,
#: which is far too expensive to redo per request and depends only on the
#: as-of date. Memoized separately from the report so every asset and every
#: parameter combination on the same day shares one replication. Keyed on the
#: date alone, so 8 holds today and a few pinned past dates.
_REPLICATION_TTL_S = 900.0
_REPLICATION_CACHE: RefreshingMemo[str, list[IndexReplicationResult]] = RefreshingMemo(
    name="replication",
    fresh_s=_REPLICATION_TTL_S,
    serve_stale_s=_REPLICATION_TTL_S,
    max_entries=8,
)
#: Read for the cockpit's primary combo only (not prefetched): 32.
_ACCURACY_TTL_S = 120.0
_ACCURACY_CACHE: RefreshingMemo[tuple[str, float, float, float, str], AccuracyReport] = (
    RefreshingMemo(
        name="accuracy", fresh_s=_ACCURACY_TTL_S, serve_stale_s=_ACCURACY_TTL_S, max_entries=32
    )
)

#: The Surface reads one ~20k-row chain session plus one OHLCV series; bronze
#: is immutable for a given as_of, so memoize on (asset, m, tenor, as_of).
#: Both it and the strike preview are read for the primary combo only: 32.
_SURFACE_TTL_S = 120.0
_SURFACE_CACHE: RefreshingMemo[tuple[str, float, float, str], SurfaceResponse] = RefreshingMemo(
    name="surface", fresh_s=_SURFACE_TTL_S, serve_stale_s=_SURFACE_TTL_S, max_entries=32
)
#: As the Surface: both read one chain session that changes once a day.
_PREVIEW_TTL_S = 120.0
_PREVIEW_CACHE: RefreshingMemo[tuple[str, float, float, str], StrikePreview] = RefreshingMemo(
    name="strike_preview", fresh_s=_PREVIEW_TTL_S, serve_stale_s=_PREVIEW_TTL_S, max_entries=32
)

#: The Book blends three programs at eleven hedge ratios over two windows
#: and three dividend yields -- a few seconds of pandas that depends only on
#: the as-of date, so it shares the replication cache's TTL, and its bound.
_OVERLAY_CACHE: RefreshingMemo[str, HedgeOverlayResponse] = RefreshingMemo(
    name="overlay",
    fresh_s=_REPLICATION_TTL_S,
    serve_stale_s=_REPLICATION_TTL_S,
    max_entries=8,
)

#: The contributions plan re-runs every rolling start at four yields (~2 s on
#: PPUT's 40 years); it depends only on its parameters and the as-of date, at
#: the replication cache's TTL. One memo per plan endpoint, each key leading
#: with the endpoint's name. Plan inputs are free-form numbers, so these grow
#: per keystroke: 128 each, the old shared cache's 256 between them.
_BOOK_PLAN_CACHE: RefreshingMemo[tuple[str, PlanRequest, str], BookPlanResponse] = RefreshingMemo(
    name="plan.book",
    fresh_s=_REPLICATION_TTL_S,
    serve_stale_s=_REPLICATION_TTL_S,
    max_entries=128,
)
_MODEL_PLAN_CACHE: RefreshingMemo[
    tuple[str, float, float, float, float, int, str], ModelPlanResponse
] = RefreshingMemo(
    name="plan.model",
    fresh_s=_REPLICATION_TTL_S,
    serve_stale_s=_REPLICATION_TTL_S,
    max_entries=128,
)


def _plan_outcome_fields(plan: BookPlanResult | ModelPlanResult) -> dict[str, object]:
    """The window and rolling fields both plan endpoints log."""
    w, r = plan.window, plan.rolling
    return {
        # None in the Book's measured mode: log_event would drop the key.
        "dividend_yield": "measured" if plan.dividend_yield is None else plan.dividend_yield,
        "refusal": plan.refusal or "none",
        "window": f"{w.start}..{w.end}" if w else "none",
        "hedged_irr": w.hedged.irr if w else "none",
        "comparator_irr": w.comparator.irr if w else "none",
        "rolling_starts": r.n_starts if r else "none",
        "share_ahead": r.share_ahead if r else "none",
        "median_gap": r.median_gap if r else "none",
    }


#: A plan amount past this is a typo or an overflow probe, not a plan; it is
#: refused (422) before ``inf`` can reach the IRR solver.
MAX_PLAN_AMOUNT = 1e9


def _leg_name(key: LegTag | AssumedYieldTag) -> str:
    """A per-leg row's name on a log line: ``base``, ``conservative`` or
    ``q0.014`` (an assumed yield, in the fallback)."""
    return key.leg if isinstance(key, LegTag) else f"q{key.dividend_yield}"


def _rck_interval(sizing: SizingAnswer) -> str:
    """The drawdown bound's interval as ``lo-hi``, or ``none`` when no mix
    meets it."""
    lo, hi = sizing.drawdown.lo, sizing.drawdown.hi
    return "none" if lo is None or hi is None else f"{lo:.6f}-{hi:.6f}"


def _sizing_fields(sizing: SizingAnswer) -> list[tuple[str, object]]:
    """The size the Book serves for one program and window, as log fields."""
    return [
        (
            "recommended",
            "withheld" if sizing.recommended_ratio is None else sizing.recommended_ratio,
        ),
        ("sizing_reason", sizing.reason),
        ("w_star", sizing.w_star),
        ("w_star_grid", sizing.w_star_grid),
        ("g0", sizing.g0),
        ("g_star", sizing.g_star),
        ("margins", ",".join(f"{k}:{v:.6f}" for k, v in sizing.margin_by_leg.items())),
        ("rck_interval", _rck_interval(sizing)),
        ("w_rck", "none" if sizing.drawdown.w_rck is None else sizing.drawdown.w_rck),
        (
            "rck_meets",
            "withheld"
            if sizing.drawdown.recommended_meets is None
            else sizing.drawdown.recommended_meets,
        ),
    ]


def _snapshot(store: LakeStore, dataset: str, as_of: dt.date) -> str | None:
    """The bronze snapshot id used, for the run log — ``None`` (dropped from
    the line) if it can't be resolved, so logging never fails a request."""
    try:
        return store.bronze_snapshot_id(dataset, as_of)
    except LookupError:
        return None


def _strike_rule(
    rule: Literal["moneyness", "delta"], moneyness_pct: float
) -> Callable[..., StrikeRule]:
    """A dependency reading the strike rule a request asks for, with this
    route's defaults. Only the active rule's parameter is read OR validated:
    the UI keeps both values, so a leftover one always arrives, and an
    out-of-range leftover must not refuse a valid request."""

    def read(
        moneyness_pct: float = Query(
            default=moneyness_pct,
            description="Percent below spot for strike_rule=moneyness (0-100).",
        ),
        strike_rule: Literal["moneyness", "delta"] = Query(
            default=rule, description="Pick strikes by distance below spot or by put delta."
        ),
        target_delta: float = Query(
            default=0.10,
            description="Absolute put delta for strike_rule=delta (model delta at realised vol).",
        ),
    ) -> StrikeRule:
        if strike_rule == "moneyness":
            if not 0.0 < moneyness_pct < 100.0:
                raise HTTPException(status_code=422, detail="moneyness_pct must be in (0, 100)")
            return ByMoneyness(moneyness_pct)
        if not MIN_TARGET_DELTA <= target_delta <= MAX_TARGET_DELTA:
            raise HTTPException(
                status_code=422,
                detail=f"target_delta must be in [{MIN_TARGET_DELTA}, {MAX_TARGET_DELTA}]",
            )
        return ByDelta(target_delta)

    return read


def _cited_dividend_snapshot(
    result: UniverseRanking | MetricScreenComparison | SignalTestResult,
) -> str | None:
    """The dividend snapshot a screen cites in its own ``snapshot_ids``."""
    return next((s for s in result.snapshot_ids if s.startswith("tiingo_eod@")), None)


def _log_run(
    store: LakeStore,
    event: str,
    *,
    asset: str,
    as_of: dt.date,
    params: Mapping[str, object],
    outputs: Mapping[str, object],
    extra_snapshots: Sequence[tuple[str, str]] = (),
) -> None:
    """Emit the §f structured run line for a backtest/mart build: identity
    (asset, as-of, bronze snapshot ids, code SHA), parameters, and headline
    outputs (docs/STANDARDS.md §f)."""
    snaps: dict[str, str | None] = {
        "ohlcv_snapshot": _snapshot(store, dataset_id(asset), as_of),
        # The dividend basis every model price used (None before the first
        # Tiingo ingest, when every q was an unknown 0).
        "dividend_snapshot": dividend_snapshot_id(store, as_of),
        # The optionsDX panel the price path's prehistory is read from, for
        # a name that has one (`quote_fills.with_panel_prehistory`).
        "price_prehistory_snapshot": panel_snapshot_id(store, asset, as_of),
    }
    for field, ds in extra_snapshots:
        snaps[field] = _snapshot(store, ds, as_of)
    log_event(
        logger,
        event,
        asset=asset,
        as_of=as_of,
        **params,
        **snaps,
        code_sha=get_settings().code_sha,
        **outputs,
    )


@router.get("/api/putlab/backtest")
def putlab_backtest(
    *,
    asset: AssetQuery,
    notional: float = Query(default=1000.0, gt=0, le=1_000_000),
    rule: StrikeRule = Depends(_strike_rule("moneyness", 5.0)),
    tenor_weeks: TenorWeeks = 4.0,
    years: Years = 4.0,
    resolved: AsOfDep,
    store: LakeStoreDep,
) -> PutBacktestResult:
    cache_key = (asset, notional, rule, tenor_weeks, years, resolved.isoformat())
    return _BACKTEST_CACHE.get(
        cache_key,
        lambda: _compute_backtest(
            store,
            asset=asset,
            notional=notional,
            rule=rule,
            tenor_weeks=tenor_weeks,
            years=years,
            resolved=resolved,
        ),
    )


def _compute_backtest(
    store: LakeStore,
    *,
    asset: str,
    notional: float,
    rule: StrikeRule,
    tenor_weeks: float,
    years: float,
    resolved: dt.date,
) -> PutBacktestResult:
    try:
        result = compute_put_backtest(
            store,
            asset=asset,
            as_of=resolved,
            notional=notional,
            rule=rule,
            tenor_weeks=tenor_weeks,
            lookback_years=years,
        )
    except LookupError as exc:
        log_event(logger, "putlab.backtest.miss", asset=asset, as_of=resolved, reason=str(exc))
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except UnreachableDeltaError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    # The S&P 500 buy-and-hold hurdle over the same window, so the tape can draw
    # the horizon at which the annualized-so-far line crossed the market. The
    # pure engine has no benchmark; the route fills it before caching, and
    # cites the benchmark's snapshots beside the asset's whenever it read them.
    _, benchmark_annualized = _benchmark_buy_and_hold(store, resolved, years)
    try:
        benchmark_ids = price_snapshot_ids(store, BENCHMARK, resolved)
    except LookupError:
        benchmark_ids = []  # no benchmark read, so none to cite
    result = result.model_copy(
        update={
            "benchmark_annualized": benchmark_annualized,
            "snapshot_ids": list(dict.fromkeys([*result.snapshot_ids, *benchmark_ids])),
            "code_sha": get_settings().code_sha,
        }
    )
    _log_run(
        store,
        "putlab.backtest",
        asset=asset,
        as_of=resolved,
        params={
            "moneyness_pct": rule.pct if isinstance(rule, ByMoneyness) else None,
            "strike_rule": rule.kind,
            "target_delta": rule.target if isinstance(rule, ByDelta) else None,
            "tenor_weeks": tenor_weeks,
            "years": years,
            "notional": notional,
        },
        outputs={
            "n_cycles": result.n_cycles,
            "roi_on_premium": result.roi_on_premium,
            "net_pnl": result.net_pnl,
            "q_source": result.q_source,
            "sharpe_ratio": result.sharpe_ratio,
            "benchmark_annualized": result.benchmark_annualized,
        },
    )
    return result


def _benchmark_buy_and_hold(
    store: LakeStore, as_of: dt.date, years: float
) -> tuple[float | None, float | None]:
    """S&P 500 buy-and-hold ``(total, annualized)`` over the sweep's window.

    Reads ``BENCHMARK``'s as-of price path, takes the trailing ``round(years*252)``
    daily closes (the same lookback the roll trades over), and returns
    ``last/first - 1`` and its geometric annualization. ``(None, None)`` if the
    benchmark's history is missing or too short — the sweep still succeeds, the
    heatmap just falls back to a two-way split at 0.
    """
    try:
        prices, _ = load_asof_series(store, BENCHMARK, as_of)
    except LookupError:
        return None, None
    window = prices.iloc[-round(years * 252) :]
    if len(window) < 2:
        return None, None
    first = float(window.iloc[0])
    last = float(window.iloc[-1])
    if first <= 0.0:
        return None, None
    total = last / first - 1.0
    return total, annualized_return(total, years)


@router.get("/api/putlab/sweep")
def putlab_sweep(
    *,
    asset: AssetQuery,
    notional: float = Query(default=1000.0, gt=0, le=1_000_000),
    years: Years = 4.0,
    resolved: AsOfDep,
    store: LakeStoreDep,
) -> SweepResponse:
    cache_key = (asset, notional, years, resolved.isoformat())
    return _SWEEP_CACHE.get(
        cache_key,
        lambda: _compute_sweep(
            store, asset=asset, notional=notional, years=years, resolved=resolved
        ),
    )


def _compute_sweep(
    store: LakeStore, *, asset: str, notional: float, years: float, resolved: dt.date
) -> SweepResponse:
    # Read the as-of price path ONCE, then roll every cell over it (one lake
    # read for the whole grid) instead of re-reading per cell.
    try:
        prices, realized_vol_proxy = load_asof_series(store, asset, resolved)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    cells = run_sweep(
        prices,
        realized_vol_proxy,
        asset=asset,
        as_of=resolved,
        notional=notional,
        years=years,
        dividends=dividend_lookup(store, asset, resolved).lookup,
    )
    if not cells:
        raise HTTPException(status_code=404, detail=f"no scorable window for {asset}")
    # The S&P 500 hurdle the heatmap colours against: buy-and-hold over the same
    # window, read once (not per cell). None if SPY history is missing as-of.
    bench_total, bench_annualized = _benchmark_buy_and_hold(store, resolved, years)
    _log_run(
        store,
        "putlab.sweep",
        asset=asset,
        as_of=resolved,
        params={"notional": notional, "years": years},
        outputs={"n_cells": len(cells), "benchmark_annualized": bench_annualized},
    )
    return SweepResponse(
        asset=asset,
        as_of=resolved,
        notional=notional,
        lookback_years=years,
        cells=cells,
        benchmark_symbol=BENCHMARK,
        benchmark_annualized=bench_annualized,
        benchmark_total=bench_total,
        model_priced_max_moneyness_pct=MODEL_PRICED_MAX_MONEYNESS_PCT,
    )


@router.get("/api/putlab/regime-verdict")
def putlab_regime_verdict(
    *,
    asset: AssetQuery,
    notional: float = Query(default=1000.0, gt=0, le=1_000_000),
    rule: StrikeRule = Depends(_strike_rule("moneyness", 5.0)),
    tenor_weeks: TenorWeeks = 4.0,
    years: Years = 4.0,
    resolved: AsOfDep,
    store: LakeStoreDep,
) -> RegimeVerdict:
    cache_key = (asset, notional, rule, tenor_weeks, years, resolved.isoformat())
    return _REGIME_VERDICT_CACHE.get(
        cache_key,
        lambda: _compute_regime_verdict(
            store,
            asset=asset,
            notional=notional,
            rule=rule,
            tenor_weeks=tenor_weeks,
            years=years,
            resolved=resolved,
        ),
    )


def _compute_regime_verdict(
    store: LakeStore,
    *,
    asset: str,
    notional: float,
    rule: StrikeRule,
    tenor_weeks: float,
    years: float,
    resolved: dt.date,
) -> RegimeVerdict:
    try:
        result = compute_regime_verdict(
            store,
            asset=asset,
            as_of=resolved,
            notional=notional,
            rule=rule,
            tenor_weeks=tenor_weeks,
            years=years,
        )
    except LookupError as exc:
        log_event(
            logger, "putlab.regime_verdict.miss", asset=asset, as_of=resolved, reason=str(exc)
        )
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except UnreachableDeltaError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _log_run(
        store,
        "putlab.regime_verdict",
        asset=asset,
        as_of=resolved,
        params={
            "moneyness_pct": rule.pct if isinstance(rule, ByMoneyness) else None,
            "strike_rule": rule.kind,
            "target_delta": rule.target if isinstance(rule, ByDelta) else None,
            "tenor_weeks": tenor_weeks,
            "years": years,
            "notional": notional,
        },
        outputs={
            "verdict": result.verdict,
            "rule_hash": result.rule_hash,
            "n_slices": len(result.slices),
        },
        extra_snapshots=[("vix_snapshot", "vix")],
    )
    return result


@router.get("/api/putlab/cadence")
def putlab_cadence(asset: AssetQuery, resolved: AsOfDep, store: LakeStoreDep) -> OptionsCadence:
    return resolve_cadence(store, asset, as_of=resolved)


@router.get("/api/putlab/regimes")
def putlab_regimes(resolved: AsOfDep, store: LakeStoreDep) -> RegimeTimelineView:
    """The market-regime history for the cockpit panel — the current regime
    plus run-length-encoded calm/elevated/crisis bands. VIX-based, escalated
    by credit-spread stress wherever HY OAS history is available (the union
    of `credit` partitions plus `credit_archive`, ADR 0034)
    (`research/regimes/timeline.py:compute_regime_timeline`)."""
    try:
        return compute_regime_view(store, as_of=resolved)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/putlab/data-quality")
def putlab_data_quality(
    asset: AssetQuery, resolved: AsOfDep, store: LakeStoreDep
) -> DataQualityReport:
    """Flag bad ticks (spike-and-revert) and stale runs in the asset's price
    history, so a print error can't silently skew a verdict."""
    try:
        return assess_asset_quality(store, asset=asset, as_of=resolved)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _cached_replications(store: LakeStore, as_of: dt.date) -> list[IndexReplicationResult]:
    """The reference replications for ``as_of``, memoized — including an empty
    list when the lake has none.

    A lake with no Cboe snapshot is a legitimate state (a fresh local dev
    environment), and replaying hundreds of rolls on every request just to
    rediscover that would be the slowest possible way to serve a null, so the
    empty result is cached with the same TTL as a hit.
    """
    return _REPLICATION_CACHE.get(as_of.isoformat(), lambda: _replicate(store, as_of))


def _replicate(store: LakeStore, as_of: dt.date) -> list[IndexReplicationResult]:
    results: list[IndexReplicationResult] = []
    for symbol in RESIDUAL_PROGRAMS:
        try:
            results.append(compute_index_replication(store, index_symbol=symbol, as_of=as_of))
        except (LookupError, KeyError) as exc:
            log_event(
                logger,
                "putlab.accuracy.no_residual",
                program=symbol,
                as_of=as_of,
                reason=str(exc),
            )
    return results


@router.get("/api/putlab/accuracy")
def putlab_accuracy(
    *,
    asset: AssetQuery,
    moneyness_pct: Moneyness = 5.0,
    tenor_weeks: TenorWeeks = 4.0,
    years: Years = 4.0,
    resolved: AsOfDep,
    store: LakeStoreDep,
) -> AccuracyReport:
    """How wrong the matching backtest is likely to be.

    The constitution requires a result to be shown with the known size of its
    error (README, "Accuracy is surfaced, not filed"), so this endpoint is the
    companion of ``/api/putlab/backtest`` and is never optional on the surface.
    It **does not 404**: every component degrades independently and a missing
    input is reported as a missing input, because a silent accuracy panel is
    indistinguishable from an accurate result.
    """
    key = (asset, moneyness_pct, tenor_weeks, years, resolved.isoformat())
    return _ACCURACY_CACHE.get(
        key,
        lambda: _compute_accuracy(
            store,
            asset=asset,
            moneyness_pct=moneyness_pct,
            tenor_weeks=tenor_weeks,
            years=years,
            resolved=resolved,
        ),
    )


def _compute_accuracy(
    store: LakeStore,
    *,
    asset: str,
    moneyness_pct: float,
    tenor_weeks: float,
    years: float,
    resolved: dt.date,
) -> AccuracyReport:
    report = compute_accuracy_report(
        store,
        asset=asset,
        as_of=resolved,
        years=years,
        moneyness_pct=moneyness_pct,
        tenor_weeks=tenor_weeks,
        replications=_cached_replications(store, resolved),
    )
    _log_run(
        store,
        "putlab.accuracy",
        asset=asset,
        as_of=resolved,
        params={"moneyness_pct": moneyness_pct, "tenor_weeks": tenor_weeks, "years": years},
        outputs={
            "expected_optimism": report.model.expected_optimism,
            "reference": report.model.reference,
            "applicability": report.model.applicability,
            "n_benchmarks": len(report.benchmarks),
            "data_quality_flags": report.data_quality_flags,
        },
    )
    return report


@router.post("/api/putlab/portfolio")
def putlab_portfolio(body: PortfolioRequest, now: NowDep, store: LakeStoreDep) -> PortfolioResult:
    """Backtest a weighted mix of OOM-put legs as one blended hedge."""
    # The date arrives in the body, not as a query, so not through AsOfDep:
    # the same resolution over the same clock.
    resolved = body.as_of or now.date()
    try:
        result = run_portfolio(
            store,
            legs=body.legs,
            as_of=resolved,
            notional=body.notional,
            years=body.years,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    log_event(
        logger,
        "putlab.portfolio",
        dividend_snapshot=dividend_snapshot_id(store, resolved),
        as_of=resolved,
        n_legs=len(body.legs),
        notional=body.notional,
        years=body.years,
        code_sha=get_settings().code_sha,
        verdict=result.verdict,
        roi_on_premium=result.roi_on_premium,
        snapshots=";".join(result.snapshot_ids),
    )
    return result


@router.get("/api/putlab/universe")
def putlab_universe() -> list[OptionsCadence]:
    """The screening universe — every name the Put Lab covers, with its display
    name and listing cadence (the dropdown's source of truth)."""
    return screening_universe()


def _rank_cached(
    store: LakeStore, *, moneyness_pct: float, tenor_weeks: float, years: float, resolved: dt.date
) -> UniverseRanking:
    """The universe ranking, memoized. Shared by the leaderboard endpoint and
    the roll schedule so asking for the schedule never re-screens a universe
    the leaderboard just screened."""
    cache_key = (moneyness_pct, tenor_weeks, years, resolved.isoformat())
    try:
        return _LEADERBOARD_CACHE.get(cache_key, _screen(store, cache_key))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def warm_leaderboard(store: LakeStore, *, now: Callable[[], dt.datetime] = get_now) -> None:
    """Screen the app's opening ranking, then the Workspace's bake-off line,
    then start warming its signal test, so the first visitor after a deploy
    waits for none of them.

    Called only from the daily warm's daemon thread, so it may block: the
    ranking and the bake-off are computed first and in full (``get`` blocks),
    one after the other, because the landing view needs them and
    `_SCREEN_SLOT` is not fair -- background warms could let a later screen
    take the slot first. A failed screen is logged and does not stop the
    warms after it or the daily loop.

    Each date is ``now``'s, the API's one clock (``deps.get_now``), so a warm
    fills the key an as-of-less request resolves to.
    """
    key = (*_WARM_SCREEN, now().date().isoformat())
    try:
        _LEADERBOARD_CACHE.get(key, _screen(store, key), miss_reason="warm")
    except Exception:
        # Deliberately broad (Rule 14's process-boundary case): the daily
        # warm's daemon thread has no caller to raise to, and one failed
        # screen must not stop the warms after it or every later day's. Not
        # silent -- the traceback is logged.
        logger.exception("event=putlab.leaderboard_warm_failed")
    # Read the date again before each step: the screen above blocks, and if it
    # ran past midnight UTC the next should warm the day that has begun, not
    # the one that ended (which no reader will ask for).
    bakeoff_key = (*_WARM_BAKEOFF, now().date().isoformat())
    try:
        _METRIC_SCREEN_CACHE.get(bakeoff_key, _bakeoff(store, bakeoff_key), miss_reason="warm")
    except Exception:
        # Same process boundary as above; the signal test still warms.
        logger.exception("event=putlab.bakeoff_warm_failed")
    signal_key = (*_WARM_SIGNAL_TEST, now().date().isoformat())
    _SIGNAL_TEST_CACHE.warm(signal_key, _signal_test(store, signal_key))


#: How long after midnight UTC the next day's ranking is warmed: past the date
#: change, so ``now`` already answers the new day.
_WARM_AFTER_MIDNIGHT = dt.timedelta(minutes=1)


def warm_leaderboard_daily(
    store: LakeStore,
    *,
    now: Callable[[], dt.datetime] = get_now,
    sleep: Callable[[float], None] = time.sleep,
    rounds: int | None = None,
) -> None:
    """Warm the opening ranking and the Workspace's bake-off line now and
    again just after each UTC midnight.

    The as-of date is in the memo key, so without this the first visitor of
    every day would wait for the cold screen. Runs in a daemon thread for the
    life of the process; ``rounds`` bounds it for tests.

    The next warm is scheduled from the clock read *before* the warm, and the
    sleep measured from a second read after it: the warm blocks for a whole
    screen, so scheduling from the later read could skip a day when the warm
    crosses midnight, and sleeping from the earlier read would drift later by
    the warm's length every day. The same ``now`` dates each warm, so the
    schedule and the warmed date cannot disagree.
    """
    done = 0
    while rounds is None or done < rounds:
        started = now()
        next_warm = (started + dt.timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        ) + _WARM_AFTER_MIDNIGHT
        warm_leaderboard(store, now=now)
        log_event(logger, "putlab.leaderboard_warm_scheduled", next_warm=next_warm.isoformat())
        done += 1
        sleep(max(0.0, (next_warm - now()).total_seconds()))


def _screen(
    store: LakeStore, key: tuple[float, float, float, str]
) -> Callable[[], UniverseRanking]:
    """The universe screen a memo key stands for, as a deferred compute."""
    moneyness_pct, tenor_weeks, years, as_of = key
    return _in_screen_slot(
        "leaderboard",
        lambda: rank_universe(
            store,
            symbols=universe_symbols(),
            as_of=dt.date.fromisoformat(as_of),
            moneyness_pct=moneyness_pct,
            tenor_weeks=tenor_weeks,
            years=years,
        ),
    )


def _bakeoff(
    store: LakeStore, key: tuple[StrikeRule, float, float, int, str]
) -> Callable[[], MetricScreenComparison]:
    """The metric bake-off a memo key stands for, as a deferred compute.
    Logs once per compute (memo hits are not new bake-offs)."""
    rule, tenor_weeks, years, top_k, as_of = key

    def compute() -> MetricScreenComparison:
        comparison = compare_metric_screens(
            store,
            symbols=universe_symbols(),
            as_of=dt.date.fromisoformat(as_of),
            rule=rule,
            tenor_weeks=tenor_weeks,
            years=years,
            top_k=top_k,
        )
        log_event(
            logger,
            "putlab.metric_screen",
            # What this bake-off priced with, from its own provenance.
            dividend_snapshot=_cited_dividend_snapshot(comparison),
            as_of=as_of,
            moneyness_pct=rule.pct if isinstance(rule, ByMoneyness) else None,
            strike_rule=rule.kind,
            target_delta=rule.target if isinstance(rule, ByDelta) else None,
            tenor_weeks=tenor_weeks,
            years=years,
            top_k=top_k,
            code_sha=get_settings().code_sha,
            n_entries=len(comparison.entries),
            winning_metric=comparison.entries[0].metric if comparison.entries else None,
        )
        return comparison

    return _in_screen_slot("metric_screen", compute)


def _signal_test(
    store: LakeStore, key: tuple[StrikeRule, float, float, int, str]
) -> Callable[[], SignalTestResult]:
    """The walk-forward signal test a memo key stands for, as a deferred
    compute. Logs once per compute (memo hits are not new tests)."""
    rule, tenor_weeks, signal_years, top_k, as_of = key

    def compute() -> SignalTestResult:
        started = time.monotonic()
        result = walk_forward(
            store,
            symbols=universe_symbols(),
            as_of=dt.date.fromisoformat(as_of),
            rule=rule,
            tenor_weeks=tenor_weeks,
            signal_years=signal_years,
            top_k=top_k,
        )
        log_event(
            logger,
            "putlab.signal_test",
            dividend_snapshot=_cited_dividend_snapshot(result),
            as_of=as_of,
            moneyness_pct=rule.pct if isinstance(rule, ByMoneyness) else None,
            strike_rule=rule.kind,
            target_delta=rule.target if isinstance(rule, ByDelta) else None,
            tenor_weeks=tenor_weeks,
            signal_years=signal_years,
            top_k=top_k,
            code_sha=get_settings().code_sha,
            status=result.verdict.status,
            n_periods=result.n_periods,
            seconds=round(time.monotonic() - started, 1),
        )
        return result

    return _in_screen_slot("signal_test", compute)


@router.get("/api/putlab/roll-schedule/marked")
def putlab_roll_schedule_marked(
    *,
    moneyness_pct: Moneyness = 5.0,
    tenor_weeks: TenorWeeks = 4.0,
    years: Years = 4.0,
    notional: float = Query(default=1000.0, gt=0, le=1_000_000),
    top_k: int = Query(default=10, ge=1, le=50),
    resolved: AsOfDep,
    store: LakeStoreDep,
) -> MarkedSchedule:
    """The same order intent, priced against the **listed** chain.

    ``/roll-schedule`` states what the screen concluded in the screen's own
    units: a strike at an exact real number no board lists, an expiry counted
    in trading days, and a Black-Scholes premium at a flat vol. This route adds
    what the market says about that same recommendation -- the listed strike
    and expiry it snaps to, the real bid/ask, the contract count the premium
    budget actually buys at the offer, and the market/model ratio.

    It also *refuses*. A leg with no bid, too little open interest, or a spread
    wider than half its mid comes back ``illiquid`` and carries no contract
    count, because the screen ranks on fragility and has never once asked
    whether anyone trades the contract it names.

    Coverage is partial on purpose (``docs/adr/0020`` collects 24 of the 70
    screened names), so a leg may come back ``not_collected``. That is a gap in
    the data, not a verdict on the trade, and the two are deliberately
    distinguishable.
    """
    schedule = putlab_roll_schedule(
        moneyness_pct=moneyness_pct,
        tenor_weeks=tenor_weeks,
        years=years,
        notional=notional,
        top_k=top_k,
        resolved=resolved,
        store=store,
    )
    try:
        chain = store.read_bronze_as_of(OPTION_CHAIN_DATASET, resolved)
    except LookupError:
        # Before the first sweep, or as-of a date that predates it. Every leg
        # marks as not_collected, which is the honest answer.
        chain = pd.DataFrame()
    marked = mark_schedule(schedule, chain)
    log_event(
        logger,
        "api.putlab.roll_schedule_marked",
        as_of=resolved,
        schedule_id=marked.schedule_id,
        legs=len(marked.legs),
        quoted=marked.quoted_legs,
        quote_session=marked.quote_session,
    )
    return marked


@router.get("/api/putlab/roll-schedule")
def putlab_roll_schedule(
    *,
    moneyness_pct: Moneyness = 5.0,
    tenor_weeks: TenorWeeks = 4.0,
    years: Years = 4.0,
    notional: float = Query(default=1000.0, gt=0, le=1_000_000),
    top_k: int = Query(default=10, ge=1, le=50),
    resolved: AsOfDep,
    store: LakeStoreDep,
) -> RollSchedule:
    """The top strategies as placeable order intent.

    This is the artefact that crosses ``docs/adr/0007``'s wall: it states what
    the screen concluded in units an executor can act on, and holds no
    credential and places no order. Read-only, like every other route here.

    Strikes and expiries are TARGETS -- the backtest strikes at an exact real
    number no chain lists and counts trading days rather than resolving a listed
    expiry -- and sizing is a premium budget rather than a contract count,
    because the model's premium is not the market's. The response says all of
    this in ``execution_notes`` so a consumer that never reads this docstring
    still cannot get it wrong.
    """
    ranking = _rank_cached(
        store,
        moneyness_pct=moneyness_pct,
        tenor_weeks=tenor_weeks,
        years=years,
        resolved=resolved,
    )

    # The model's own premium, for the top K only: one lake read per leg, so a
    # schedule costs a handful of reads on top of the (cached) screen rather
    # than one per universe member.
    wanted = sorted(
        (r for r in ranking.ranked if r.best_annualized is not None),
        key=lambda r: -(r.best_annualized or 0.0),
    )[:top_k]
    sigma_by_asset: dict[str, float] = {}
    q_by_asset: dict[str, float] = {}
    for row in wanted:
        try:
            _, realized_vol_proxy = load_asof_series(store, row.asset, resolved)
        except LookupError:  # pragma: no cover - it ranked, so it has data
            continue
        trailing = realized_vol_proxy.dropna()
        if not trailing.empty:
            sigma_by_asset[row.asset] = float(trailing.iloc[-1])
        # Read fresh, while `ranking` may be the memo's copy: for up to one memo
        # refresh (15 min) after a weekly Tiingo ingest, the quoted premium uses
        # the new q and the ranking that picked the leg the old one. Accepted:
        # q moves by basis points week to week, and the next refresh realigns.
        q_by_asset[row.asset] = dividend_lookup(store, row.asset, resolved).lookup(resolved).q

    schedule = build_roll_schedule(
        ranking.ranked,
        as_of=resolved,
        notional=notional,
        top_k=top_k,
        sigma_by_asset=sigma_by_asset,
        screen_moneyness_pct=moneyness_pct,
        screen_tenor_weeks=tenor_weeks,
        lookback_years=years,
        q_by_asset=q_by_asset,
    )
    log_event(
        logger,
        "putlab.roll_schedule",
        # Two bases can differ for one memo refresh after a weekly ingest: the
        # (possibly memoised) ranking that picked the legs, and the fresh read
        # the premiums were quoted on. Log both rather than claim one.
        ranking_dividend_snapshot=_cited_dividend_snapshot(ranking),
        premium_dividend_snapshot=dividend_snapshot_id(store, resolved),
        as_of=resolved,
        moneyness_pct=moneyness_pct,
        tenor_weeks=tenor_weeks,
        years=years,
        notional=notional,
        code_sha=get_settings().code_sha,
        schedule_id=schedule.schedule_id,
        n_legs=len(schedule.legs),
    )
    return schedule


@router.get("/api/putlab/leaderboard")
def putlab_leaderboard(
    *,
    moneyness_pct: Moneyness = 5.0,
    tenor_weeks: TenorWeeks = 4.0,
    years: Years = 4.0,
    resolved: AsOfDep,
    store: LakeStoreDep,
) -> UniverseRanking:
    """Rank the whole universe by return on premium at this strike/tenor —
    "which names' OOM puts got the best results" — each tagged with its
    cross-regime verdict."""
    # Ranking the universe is a strike x tenor sweep per name, minutes cold;
    # the memo (stale-while-revalidate, single flight) keeps visits from
    # waiting on it. Shared with the roll-schedule route.
    ranking = _rank_cached(
        store,
        moneyness_pct=moneyness_pct,
        tenor_weeks=tenor_weeks,
        years=years,
        resolved=resolved,
    )
    # `code_sha` is a deploy identity, not a screen result, so it is stamped
    # onto the (cached) ranking here rather than threaded into `rank_universe`
    # -- `research/` may not import `config` and the cache key must stay the
    # backtest params, not the running binary's SHA.
    code_sha = get_settings().code_sha
    ranking = ranking.model_copy(update={"code_sha": code_sha})
    log_event(
        logger,
        "putlab.leaderboard",
        # What THIS ranking priced with -- it may be the memo's copy, so a
        # fresh read could name a snapshot it never used.
        dividend_snapshot=_cited_dividend_snapshot(ranking),
        as_of=resolved,
        moneyness_pct=moneyness_pct,
        tenor_weeks=tenor_weeks,
        years=years,
        code_sha=code_sha,
        n_ranked=len(ranking.ranked),
    )
    return ranking


@router.get("/api/putlab/metric-screen")
def putlab_metric_screen(
    *,
    rule: StrikeRule = Depends(_strike_rule("moneyness", 10.0)),
    tenor_weeks: TenorWeeks = 4.0,
    years: Years = 4.0,
    top_k: int = Query(default=5, ge=2, le=15),
    resolved: AsOfDep,
    store: LakeStoreDep,
) -> MetricScreenComparison:
    """The metric bake-off (``docs/END_STATE.md`` §4 Q1) — which fragility
    metric best sorted realized OOM-put payoffs over the lookback. An in-sample
    cross-sectional association (a screen chooser), not a forward backtest."""
    # One backtest per screened name (up to the 70-name universe);
    # deterministic given the immutable bronze, so the memo (stale-while-
    # revalidate, single flight, shared screen slot) serves repeats at once.
    # A run on parameters already computed today returns that result, until a
    # deploy or restart empties the in-process memo.
    cache_key = (rule, tenor_weeks, years, top_k, resolved.isoformat())
    try:
        comparison = _METRIC_SCREEN_CACHE.get(cache_key, _bakeoff(store, cache_key))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except UnreachableDeltaError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    # `code_sha` is a deploy identity, stamped here as the leaderboard does
    # (`research/` may not import `config`; the memo key stays the params).
    return comparison.model_copy(update={"code_sha": get_settings().code_sha})


@dataclass(frozen=True)
class _SignalTestRequest:
    """A signal-test request's validated parameters: the memo key's pieces."""

    rule: StrikeRule
    tenor_weeks: float
    signal_years: float
    top_k: int
    #: Resolved: the date the request asked for, else today in UTC.
    as_of: dt.date


def _signal_test_request(
    *,
    rule: StrikeRule = Depends(_strike_rule("delta", 10.0)),
    tenor_weeks: TenorWeeks = 4.0,
    signal_years: Years = 4.0,
    top_k: int = Query(default=5, ge=2, le=15),
    resolved: AsOfDep,
) -> _SignalTestRequest:
    """The query parameters both signal-test routes take, validated as
    `/metric-screen` validates its own."""
    return _SignalTestRequest(rule, tenor_weeks, signal_years, top_k, resolved)


def _read_signal_test(store: LakeStore, req: _SignalTestRequest) -> SignalTestResult:
    """The memoised signal test for a request, stamped with the running code's
    sha (`research/` may not import `config`; the memo keeps the unstamped
    value)."""
    cache_key = (
        req.rule,
        req.tenor_weeks,
        req.signal_years,
        req.top_k,
        req.as_of.isoformat(),
    )
    try:
        result = _SIGNAL_TEST_CACHE.get(cache_key, _signal_test(store, cache_key))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except UnreachableDeltaError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return result.model_copy(update={"code_sha": get_settings().code_sha})


@router.get("/api/putlab/signal-test")
def putlab_signal_test(
    req: _SignalTestRequest = Depends(_signal_test_request),
    *,
    store: LakeStoreDep,
) -> SignalTestResult:
    """The out-of-sample test of the fragility signal (docs/adr/0033): at each
    rebalance, rank names on what was knowable then and buy the top-k puts,
    versus the universe and a random draw. Unlike `/metric-screen`, nothing in
    it is fitted on the period it is judged on."""
    return _read_signal_test(store, req)


@router.get("/api/putlab/signal-test/{symbol}")
def putlab_signal_test_symbol(
    symbol: str,
    req: _SignalTestRequest = Depends(_signal_test_request),
    *,
    store: LakeStoreDep,
) -> NameRecord:
    """One name's slice of the signal test, from the same memo entry as
    `/signal-test` (never a second compute). 404 if the name is not in it."""
    result = _read_signal_test(store, req)
    name = symbol.lower()
    found = next((r for r in result.per_name if r.symbol.lower() == name), None)
    if found is None:
        raise HTTPException(status_code=404, detail=f"{name!r} is not in this signal test")
    return found


@router.get("/api/putlab/surface")
def putlab_surface(
    *,
    asset: AssetQuery,
    moneyness_pct: Moneyness = 5.0,
    tenor_days: float = Query(default=30.0, gt=0, le=180),
    resolved: AsOfDep,
    store: LakeStoreDep,
) -> SurfaceResponse:
    """The Paretan Surface: the implied tail index at three anchors beside the
    realised one, the ladder, and the survival curves behind them.

    Reads ONLY ``option_chain_snapshot`` (one session) and ``ohlcv_<asset>``;
    never the optionsDX panel, whose load would exhaust the 1 GB VM. Anchors are
    picked by fixed moneyness (the payload says so); every refusal is a value.
    """
    cache_key = (asset, moneyness_pct, tenor_days, resolved.isoformat())
    return _SURFACE_CACHE.get(
        cache_key,
        lambda: _compute_surface(
            store,
            asset=asset,
            moneyness_pct=moneyness_pct,
            tenor_days=tenor_days,
            resolved=resolved,
        ),
    )


def _compute_surface(
    store: LakeStore, *, asset: str, moneyness_pct: float, tenor_days: float, resolved: dt.date
) -> SurfaceResponse:
    try:
        chain = store.read_bronze_as_of(OPTION_CHAIN_DATASET, resolved)
    except LookupError as exc:
        raise HTTPException(
            status_code=404, detail="no option chain known as of that date"
        ) from exc
    try:
        prices: pd.Series | None = load_ohlcv_series(store, asset, resolved)[0]
    except LookupError:
        prices = None
    # The name's own measured yield; without one, the old flat index-like
    # yield, labelled "assumed" so the page can say it is wrong for income names.
    dividend = dividend_lookup(store, asset, resolved).lookup(resolved)
    measured = dividend.source != "unknown"
    reading = read_surface(
        chain,
        prices,
        underlying=asset,
        moneyness_pct=moneyness_pct,
        tenor_days=tenor_days,
        r=DEFAULT_RATE,
        q=dividend.q if measured else DEFAULT_DIVIDEND_YIELD,
        q_source=dividend.source if measured else "assumed",
    )
    if reading is None:
        raise HTTPException(status_code=404, detail=f"no listed expiry for {asset} in the chain")
    code_sha = get_settings().code_sha
    chain_snapshot = _snapshot(store, OPTION_CHAIN_DATASET, resolved)
    ohlcv_snapshot = _snapshot(store, dataset_id(asset), resolved)
    log_event(
        logger,
        "api.putlab.surface",
        dividend_snapshot=dividend_snapshot_id(store, resolved),
        asset=asset,
        as_of=resolved,
        moneyness_pct=moneyness_pct,
        tenor_days=tenor_days,
        expiration=reading.expiration,
        chain_snapshot=chain_snapshot,
        ohlcv_snapshot=ohlcv_snapshot,
        code_sha=code_sha,
        anchors=len(reading.anchors.readings),
        dispersion=reading.anchors.dispersion,
        realised_alpha=reading.realised.alpha if reading.realised else None,
        alpha_gap=reading.alpha_gap,
    )
    return SurfaceResponse(
        asset=asset,
        as_of=resolved,
        chain_snapshot=chain_snapshot,
        ohlcv_snapshot=ohlcv_snapshot,
        code_sha=code_sha,
        surface=reading,
    )


@router.get("/api/putlab/strike-preview")
def putlab_strike_preview(
    *,
    asset: AssetQuery,
    target_delta: float = Query(default=0.10, ge=MIN_TARGET_DELTA, le=MAX_TARGET_DELTA),
    tenor_weeks: TenorWeeks = 4.0,
    resolved: AsOfDep,
    store: LakeStoreDep,
) -> StrikePreview:
    """Today's strike for a delta target, at realised vol (what the backtest
    picks) beside the market's (our convention on the chain's implied vol).

    Reads ``ohlcv_<asset>``, the ``tiingo_eod`` dividend basis and, when the
    asset is collected, ``option_chain_snapshot`` (one session) -- never the
    optionsDX panel (ADR 0027 §5). A missing chain is a status, not an error.
    """
    # `AssetQuery` lower-cases the name, so "SPY" after "spy" is served exactly
    # what a fresh "SPY" would be: one spelling for the key AND the answer.
    cache_key = (asset, target_delta, tenor_weeks, resolved.isoformat())
    return _PREVIEW_CACHE.get(
        cache_key,
        lambda: _compute_strike_preview(
            store,
            asset=asset,
            target_delta=target_delta,
            tenor_weeks=tenor_weeks,
            resolved=resolved,
        ),
    )


def _compute_strike_preview(
    store: LakeStore, *, asset: str, target_delta: float, tenor_weeks: float, resolved: dt.date
) -> StrikePreview:
    try:
        prices, realized_vol = load_ohlcv_series(store, asset, resolved)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=f"no price data for {asset}") from exc
    try:
        chain = store.read_bronze_as_of(OPTION_CHAIN_DATASET, resolved)
    except LookupError:
        chain = pd.DataFrame()
    dividend = dividend_lookup(store, asset, resolved).lookup(resolved)
    try:
        preview = preview_strikes(
            chain,
            prices,
            realized_vol,
            asset=asset,
            as_of=resolved,
            target_delta=target_delta,
            tenor_weeks=tenor_weeks,
            r=DEFAULT_RATE,
            q=dividend.q,
            q_source=dividend.source,
        )
    except UnreachableDeltaError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    log_event(
        logger,
        "api.putlab.strike_preview",
        asset=asset,
        as_of=resolved,
        target_delta=target_delta,
        tenor_weeks=tenor_weeks,
        ohlcv_snapshot=_snapshot(store, dataset_id(asset), resolved),
        chain_snapshot=_snapshot(store, OPTION_CHAIN_DATASET, resolved)
        if not chain.empty
        else None,
        dividend_snapshot=dividend_snapshot_id(store, resolved),
        model_strike=preview.model.strike if preview.model else None,
        market_strike=preview.market.strike if preview.market else None,
        market_status=preview.market_status,
    )
    return preview


@router.get("/api/putlab/hedge-overlay")
def putlab_hedge_overlay(resolved: AsOfDep, store: LakeStoreDep) -> HedgeOverlayResponse:
    """The Book: Rodman's Paradox, tested: S&P 500 total return blended with each hedged
    Cboe program at every hedge ratio, whether any mix out-grows both ends,
    and how much of the book to hold.

    Reads the ``cboe_strategy`` snapshot (programs, and SPX for the window-end
    extension or the assumed-yield fallback), ``tiingo_eod`` (SPY's total
    return, the index leg) and ``rates`` (T-bills for the conservative leg);
    the last two may be absent, which degrades the answer, never fails it.
    404 only when there is no Cboe snapshot.
    """
    # Keyed on the date only, like every memo here (PR #157's policy): a new
    # Tiingo or rates snapshot shows up within the TTL, and the response always
    # names the snapshots it was built from, so a cached answer is never
    # mislabelled -- it is at most one ingest old. A plain TTL, never served
    # stale, so that bound holds.
    return _OVERLAY_CACHE.get(resolved.isoformat(), lambda: _compute_hedge_overlay(store, resolved))


def _compute_hedge_overlay(store: LakeStore, resolved: dt.date) -> HedgeOverlayResponse:
    try:
        overlay = compute_hedge_overlay(store, as_of=resolved)
    except OverlayDataMissing as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    response = HedgeOverlayResponse(
        cboe_snapshot=_snapshot(store, CBOE_STRATEGY_DATASET, resolved),
        tiingo_snapshot=_snapshot(store, TIINGO_EOD_DATASET, resolved),
        rates_snapshot=_snapshot(store, RATES_DATASET, resolved),
        code_sha=get_settings().code_sha,
        overlay=overlay,
    )
    basis = overlay.dividend
    log_event(
        logger,
        "api.putlab.hedge_overlay",
        as_of=resolved,
        cboe_snapshot=response.cboe_snapshot,
        tiingo_snapshot=response.tiingo_snapshot or "none",
        rates_snapshot=response.rates_snapshot or "none",
        code_sha=response.code_sha,
        dividend_source=basis.source,
        dividend_yield="measured" if overlay.dividend_yield is None else overlay.dividend_yield,
        assumed_reason=basis.assumed_reason or "none",
        conservative_reason=basis.conservative_reason or "none",
        spans=",".join(f"{sp.source}:{sp.start}..{sp.end}:{sp.days}d" for sp in basis.spans),
        unextended_gap_days=basis.unextended_gap_days,
        # Flat k=v fields, one set per program and window, so the log line
        # stays greppable: ``PPUT_cole_outcome=fails``.
        **{
            f"{p.index_symbol}_{w.key}_{field}": value
            for p in overlay.programs
            for w in p.windows
            for field, value in (
                ("start", w.start),
                ("end", w.end),
                ("clipped", w.clipped),
                ("requested", f"{w.requested_start}..{w.requested_end}"),
                ("best_weight", w.best_weight),
                ("margin", w.margin),
                ("outcome", w.outcome),
                # log_event drops None; "undefined" keeps the key on the line.
                ("outcome_risk_adjusted", w.outcome_risk_adjusted or "undefined"),
                (
                    "best_weight_risk_adjusted",
                    "undefined"
                    if w.best_weight_risk_adjusted is None
                    else w.best_weight_risk_adjusted,
                ),
                # The verdict on each leg: "base:fails:-0.002035,conservative:...".
                (
                    "legs",
                    ",".join(f"{_leg_name(r.key)}:{r.outcome}:{r.margin:.6f}" for r in w.legs),
                ),
                *_sizing_fields(w.sizing),
            )
        },
        # A window the lake could not cover is a result too (refusals are values).
        **{
            f"{p.index_symbol}_{key}_unavailable": reason
            for p in overlay.programs
            for key, reason in p.unavailable.items()
        },
        **{f"{symbol}_missing": reason for symbol, reason in overlay.missing.items()},
    )
    return response


@router.get("/api/putlab/book-plan")
def putlab_book_plan(
    *,
    program: str = Query(default="PPUT", description="PPUT, PPUT3M or VXTH."),
    hedge_ratio: float = Query(default=0.5, ge=0, le=1),
    e0: float = Query(default=10_000.0, ge=0, le=MAX_PLAN_AMOUNT, description="Starting book."),
    monthly: float = Query(default=500.0, ge=0, le=MAX_PLAN_AMOUNT, description="Paid in monthly."),
    comparator: str = Query(default="spx"),
    horizon_years: int = Query(default=10, ge=1, le=30),
    start: dt.date | None = Query(default=None, description="Illustrated window start."),
    resolved: AsOfDep,
    store: LakeStoreDep,
) -> BookPlanResponse:
    """The Book in contributions mode (docs/adr/0027 §3): the same monthly
    cash into a self-financed hedged book or a comparator, with the
    rolling-start verdict. 404 only when the lake cannot answer at all; a
    comparator it cannot offer is a refusal inside a 200."""
    if program not in OVERLAY_PROGRAMS:
        raise HTTPException(status_code=422, detail=f"program must be one of {OVERLAY_PROGRAMS}")
    if comparator not in COMPARATOR_KEYS:
        raise HTTPException(status_code=422, detail=f"comparator must be one of {COMPARATOR_KEYS}")
    if e0 + monthly <= 0:
        raise HTTPException(status_code=422, detail="a plan needs E0 or a monthly amount")
    request = PlanRequest(program, hedge_ratio, e0, monthly, comparator, horizon_years, start)
    key = ("book", request, resolved.isoformat())
    return _BOOK_PLAN_CACHE.get(key, lambda: _compute_book_plan(store, request, resolved))


def _compute_book_plan(
    store: LakeStore, request: PlanRequest, resolved: dt.date
) -> BookPlanResponse:
    try:
        plan = compute_book_plan(store, request, as_of=resolved)
    except OverlayDataMissing as exc:
        log_event(
            logger,
            "api.putlab.book_plan",
            as_of=resolved,
            program=request.program,
            hedge_ratio=request.hedge_ratio,
            e0=request.e0,
            monthly=request.monthly,
            comparator=request.comparator,
            horizon_years=request.horizon_years,
            start=request.start or "default",
            refused_404=str(exc),
        )
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    response = BookPlanResponse(
        cboe_snapshot=_snapshot(store, CBOE_STRATEGY_DATASET, resolved),
        rates_snapshot=_snapshot(store, RATES_DATASET, resolved),
        tiingo_snapshot=_snapshot(store, TIINGO_EOD_DATASET, resolved),
        code_sha=get_settings().code_sha,
        plan=plan,
    )
    log_event(
        logger,
        "api.putlab.book_plan",
        as_of=resolved,
        cboe_snapshot=response.cboe_snapshot,
        rates_snapshot=response.rates_snapshot or "none",
        tiingo_snapshot=response.tiingo_snapshot or "none",
        dividend_source=plan.dividend.source,
        code_sha=response.code_sha,
        program=request.program,
        hedge_ratio=request.hedge_ratio,
        e0=request.e0,
        monthly=request.monthly,
        comparator=request.comparator,
        horizon_years=request.horizon_years,
        start=request.start or "default",
        **_plan_outcome_fields(plan),
        window_outcome=plan.window.outcome if plan.window else "none",
        legs=",".join(f"{_leg_name(y.key)}:{y.share_ahead:.4f}" for y in plan.legs) or "none",
    )
    return response


@router.get("/api/putlab/book-plan/model")
def putlab_book_plan_model(
    *,
    moneyness_pct: float = Query(default=5.0, description="5 or 10: the measured depths."),
    e0: float = Query(default=10_000.0, gt=0, le=MAX_PLAN_AMOUNT, description="Starting book."),
    monthly: float = Query(default=500.0, gt=0, le=MAX_PLAN_AMOUNT, description="Paid in monthly."),
    put_share: float = Query(default=1.0, gt=0, le=1, description="Share of X spent on puts."),
    horizon_years: int = Query(default=10, ge=1, le=30),
    resolved: AsOfDep,
    store: LakeStoreDep,
) -> ModelPlanResponse:
    """The Book's model-priced, contribution-funded plan (docs/adr/0027 §2-3):
    a share of each month's X buys S&P 500 puts priced by Black-Scholes at the
    VIX plus the measured skew gap. 404 when SPX or the VIX is absent."""
    if moneyness_pct not in MEASURED_VOL_GAP:
        raise HTTPException(
            status_code=422, detail=f"moneyness_pct must be one of {sorted(MEASURED_VOL_GAP)}"
        )
    key = ("model", moneyness_pct, e0, monthly, put_share, horizon_years, resolved.isoformat())
    return _MODEL_PLAN_CACHE.get(
        key,
        lambda: _compute_model_plan(
            store,
            moneyness_pct=moneyness_pct,
            e0=e0,
            monthly=monthly,
            put_share=put_share,
            horizon_years=horizon_years,
            resolved=resolved,
        ),
    )


def _compute_model_plan(
    store: LakeStore,
    *,
    moneyness_pct: float,
    e0: float,
    monthly: float,
    put_share: float,
    horizon_years: int,
    resolved: dt.date,
) -> ModelPlanResponse:
    try:
        plan = compute_model_plan(
            store,
            as_of=resolved,
            moneyness_pct=moneyness_pct,
            e0=e0,
            monthly=monthly,
            horizon_years=horizon_years,
            put_share=put_share,
        )
    except OverlayDataMissing as exc:
        log_event(
            logger,
            "api.putlab.book_plan_model",
            as_of=resolved,
            moneyness_pct=moneyness_pct,
            e0=e0,
            monthly=monthly,
            put_share=put_share,
            horizon_years=horizon_years,
            refused_404=str(exc),
        )
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    response = ModelPlanResponse(
        cboe_snapshot=_snapshot(store, CBOE_STRATEGY_DATASET, resolved),
        vix_snapshot=_snapshot(store, "vix", resolved),
        code_sha=get_settings().code_sha,
        plan=plan,
    )
    log_event(
        logger,
        "api.putlab.book_plan_model",
        as_of=resolved,
        cboe_snapshot=response.cboe_snapshot,
        vix_snapshot=response.vix_snapshot,
        code_sha=response.code_sha,
        moneyness_pct=moneyness_pct,
        vol_gap=plan.accuracy.vol_gap,
        e0=e0,
        monthly=monthly,
        put_share=put_share,
        horizon_years=horizon_years,
        **_plan_outcome_fields(plan),
    )
    return response
