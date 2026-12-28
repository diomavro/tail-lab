"""The fragility screen (``docs/END_STATE.md`` §1.1, §4 Q1).

The strategy is timing-free: don't predict *when* disorder comes — hold OOM-put
convexity continuously on the **most fragile** names, and the fragility itself
produces the payoff when the (untimed) dislocation hits. So this ranks the
universe by fragility, not by market-timing.

Fragility is measured by six complementary sensitivity metrics — five against
the market (SPY): downside beta (how far it falls with the market),
co-skewness (crash-direction co-movement), co-kurtosis (tail amplification),
tail beta (beta restricted to the market's worst days), and downside
capture (the ratio of mean returns on the market's down days); plus one
against the volatility factor: vol beta (co-movement with VIX changes,
independent of what the benchmark's own price did that day) — combined
into a cross-sectional composite. Alongside each
name's fragility, it runs the model-priced put backtest, so you can see whether
fragility actually translates into put payoff (the §4 Q1 question) and spot
"cheap fragility": fragile names whose puts the market still underprices.

The VIX regime timeline and the market benchmark are read once and reused
across every name.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import Literal

import pandas as pd
from pydantic import BaseModel, Field

from tail_lab.contracts.hypothesis import Verdict
from tail_lab.contracts.option_chain import DATASET as OPTION_CHAIN_DATASET
from tail_lab.contracts.options_calendar import cadence_for
from tail_lab.lake.store import LakeStore
from tail_lab.research.backtest.put_roll import (
    DEFAULT_RATE,
    PricingBasis,
    load_asof_series,
    price_snapshot_ids,
    run_put_roll,
)
from tail_lab.research.backtest.regime_verdict import regime_breakdown
from tail_lab.research.backtest.sizing import SizingMode
from tail_lab.research.backtest.strike_preview import today_strikes
from tail_lab.research.backtest.strike_rule import ByMoneyness
from tail_lab.research.backtest.sweep import (
    MODEL_PRICED_SWEEP_MONEYNESS,
    best_point,
    run_sweep,
)
from tail_lab.research.dividends import dividend_lookup, dividend_snapshot_id
from tail_lab.research.metrics.co_kurtosis import co_kurtosis
from tail_lab.research.metrics.co_skewness import co_skewness
from tail_lab.research.metrics.downside_beta import downside_beta
from tail_lab.research.metrics.downside_capture import downside_capture
from tail_lab.research.metrics.tail_beta import tail_beta
from tail_lab.research.metrics.vol_beta import vol_beta
from tail_lab.research.regimes.timeline import VIX_DATASET, compute_regime_timeline, load_vix_close

#: The market benchmark the fragility metrics are measured against.
BENCHMARK = "spy"

#: How much of the asked-for window a name must actually cover to be ranked.
#:
#: ``run_put_roll`` now paces ``annualized_return`` by the span actually traded
#: (fixed 2026-09-09), so the specific distortion this was written for — a name
#: listed two years ago getting its two-year loss annualized as if over four,
#: shrinking it toward zero and floating it up a ranking sorted on that number —
#: no longer happens.
#:
#: The floor stays, because coverage and pacing are different objections. A name
#: with one year of history against a four-year request is now annualized
#: honestly, and is still not comparable to names measured over four: it has not
#: been through the same regimes, and one lucky or unlucky year annualizes into a
#: confident-looking rate. Correct pacing removes the arithmetic flatterer, not
#: the sampling problem.
#:
#: 0.9 rather than 1.0 because a real listing's first bars are ragged and the
#: IV proxy needs a warm-up, so an exact match never happens.
MIN_WINDOW_COVERAGE = 0.9

#: Metrics that feed the composite fragility score. Co-kurtosis is computed and
#: shown on the screen but DELIBERATELY EXCLUDED here: co-kurtosis *with the
#: benchmark* rewards names that co-move with SPY's own tails, so it scores
#: broad indices (SPY/DIA/QQQ) as most "fragile" -- backwards for a single-name
#: OOM-put screen, which wants names that fall *harder* than the market. The
#: metric bake-off (``metric_screen.py``, END_STATE §4 Q1) confirmed it as the
#: worst screen in-sample, but the exclusion is structural, not curve-fit. Vol
#: beta IS included: it measures co-movement with the volatility factor (VIX
#: changes) rather than the benchmark's own tails, so it does not share
#: co-kurtosis's index-flattering bias. The remaining five are equal-weighted.
#: One place, so the screen and the bake-off composite can never diverge.
COMPOSITE_METRICS: tuple[str, ...] = (
    "downside_beta",
    "co_skewness",
    "tail_beta",
    "downside_capture",
    "vol_beta",
)

#: Which direction is fragile, per metric: ``True`` = a higher raw value is
#: more fragile. Co-skewness and vol beta are fragile when *low* (more
#: negative = more crash-prone / more reactive to a fear spike). One place:
#: the composite below, the metric bake-off (``metric_screen.py``) and the
#: Workspace's per-column shading (served as ``UniverseRanking.fragile_high``)
#: all read it, so they cannot disagree about which way is fragile.
FRAGILE_HIGH: dict[str, bool] = {
    "downside_beta": True,
    "co_skewness": False,
    "co_kurtosis": True,
    "tail_beta": True,
    "downside_capture": True,
    "vol_beta": False,
}


class RankedAsset(BaseModel):
    """One universe member: its fragility vs the market + the put backtest."""

    asset: str
    name: str
    spot: float
    #: The dividend basis the backtest priced with: "measured" iff no roll used
    #: an unknown yield (see `PutBacktestResult.q_source`).
    q_source: Literal["measured", "none"] | None = None
    # fragility (vs SPY); None if too little overlapping history to estimate
    downside_beta: float | None
    co_skewness: float | None
    co_kurtosis: float | None
    tail_beta: float | None
    downside_capture: float | None
    vol_beta: float | None  # fragility vs the volatility factor (VIX changes), not SPY
    fragility_score: float | None  # cross-sectional composite, 0..1 (1 = most fragile)
    # put backtest at the screened strike/tenor
    roi_on_premium: float
    annualized_return: float  # geometric annualization of roi_on_premium over `years`
    verdict: Verdict
    hit_rate: float
    biggest_payoff_mult: float
    n_cycles: int
    # "model" (BlackScholesPricer) or "market" (a real listed quote) -- see
    # PutBacktestResult.priced_from. `rank_universe` never passes a
    # PricingBasis today, so this is always "model"; the field exists so the
    # screen states that plainly (AGENT_TODO.md, "the ranked screen is still
    # model-priced") instead of leaving a model-priced ROI looking identical
    # to a market-priced one, and so it flips honestly the day this orchestrator
    # is wired to real quotes.
    priced_from: Literal["model", "market"]
    # What the screened put costs to hold against what a 20% fall pays
    # (`strike_preview.convexity_ratio`, docs/PRIOR_ART.md §11), today: on the
    # model side at the latest realised vol, on the market side at the listed
    # ask of the strike nearest the screened distance in the latest collected
    # chain (`None` when the name is not collected or no quote qualifies).
    # Two fields, never pooled: the model ratio rises as realised vol falls,
    # so ranking on it alone is drawn to the contracts least like a real fill.
    convexity_ratio: float | None = None
    market_convexity_ratio: float | None = None
    # The best this name gets when its parameters are chosen well: the argmax
    # of its own strike x tenor sweep, bounded to the strikes the model can
    # actually price (docs/adr/0018). This is the headline the ranking leads
    # with, and the parameters a click on the row lands on -- so the number the
    # user reads in the table is the number the backtest then shows them.
    # ``None`` when the window was too short to score any cell.
    #
    # EVERY ``best_*`` field below is measured at the SAME cell. That is the
    # point of the prefix: a recommendation is a whole strategy, and quoting an
    # argmax return beside a hit rate from the screened cell would describe two
    # different strategies on one line. Do not add a ``best_*`` field sourced
    # from anywhere but the run at (best_moneyness_pct, best_tenor_weeks).
    best_annualized: float | None = None
    best_moneyness_pct: float | None = None
    best_tenor_weeks: float | None = None
    best_roi_on_premium: float | None = None
    best_hit_rate: float | None = None
    best_biggest_payoff_mult: float | None = None
    best_n_cycles: int | None = None
    best_verdict: Verdict | None = None
    best_q_source: Literal["measured", "none"] | None = None
    best_priced_from: Literal["model", "market"] | None = None


class UniverseRanking(BaseModel):
    as_of: dt.date
    moneyness_pct: float
    tenor_weeks: float
    lookback_years: float
    notional: float
    ranked: list[RankedAsset]
    #: The bronze snapshots this screen actually read (VIX, one per ranked
    #: name, the SPY benchmark whenever it was loaded, and the dividend
    #: snapshot once one exists -- see
    #: `snapshot_ids_for`), and the code that computed it. `docs/STANDARDS.md`: "a result
    #: without both is not trustworthy and should not be surfaced" -- this is
    #: the standing-directive screen (Dio's north star), so it is the first
    #: surface to carry them in the payload, not only the run log.
    #: `code_sha` defaults to "unknown" (the honest local value, never `None`)
    #: and is filled in by the API route from `Settings`, which `research/`
    #: may not import.
    snapshot_ids: list[str] = Field(default_factory=list)
    code_sha: str = "unknown"
    #: `FRAGILE_HIGH`, served so the client shades each metric column by its
    #: fragility rank without keeping a copy of the directions.
    fragile_high: dict[str, bool] = Field(default_factory=lambda: dict(FRAGILE_HIGH))
    #: The chain session every ``market_convexity_ratio`` was read from, or
    #: ``None`` when no collected chain was known as of ``as_of``.
    chain_session: dt.date | None = None


def _returns(prices: pd.Series) -> pd.Series:
    return prices.pct_change().dropna()


def _frac_rank(values: list[float | None], *, fragile_high: bool) -> dict[int, float]:
    """Cross-sectional fragility rank of one metric, 0..1 (1 = most fragile).
    ``fragile_high`` = a higher raw value means more fragile."""
    present = [(i, v) for i, v in enumerate(values) if v is not None]
    if len(present) < 2:
        return {i: 0.5 for i, _ in present}
    ordered = sorted(present, key=lambda x: x[1], reverse=fragile_high)
    return {i: 1.0 - pos / (len(ordered) - 1) for pos, (i, _) in enumerate(ordered)}


def _load_benchmark_returns(store: LakeStore, as_of: dt.date) -> pd.Series | None:
    """SPY's returns as of ``as_of``, or ``None`` if no benchmark snapshot exists yet
    (a name's own fragility columns come back ``None`` in that case, not a hard failure)."""
    try:
        bench_prices, _ = load_asof_series(store, BENCHMARK, as_of)
    except LookupError:
        return None
    return _returns(bench_prices)


def composite_scores(rows: Sequence[Mapping[str, float | None]]) -> list[float | None]:
    """Composite fragility score per row: the average of its
    ``COMPOSITE_METRICS`` cross-sectional ranks (0..1, 1 = most fragile),
    ranked among ``rows`` only. A row with none of the five metrics scores
    ``None``. One place, so the shipped screen, the in-sample bake-off and the
    walk-forward compute the composite identically."""
    ranks = {
        m: _frac_rank([r.get(m) for r in rows], fragile_high=FRAGILE_HIGH[m])
        for m in COMPOSITE_METRICS
    }
    scores: list[float | None] = []
    for i in range(len(rows)):
        parts = [ranks[m][i] for m in COMPOSITE_METRICS if i in ranks[m]]
        scores.append(sum(parts) / len(parts) if parts else None)
    return scores


def _score_and_sort(rows: list[RankedAsset]) -> list[RankedAsset]:
    """Composite fragility score (:func:`composite_scores`) then sort
    most-fragile-first; rows too thin to score sort last."""
    scores = composite_scores([{m: getattr(r, m) for m in COMPOSITE_METRICS} for r in rows])
    for r, score in zip(rows, scores, strict=True):
        r.fragility_score = score
    rows.sort(
        key=lambda r: r.fragility_score if r.fragility_score is not None else -1.0, reverse=True
    )
    return rows


@dataclass(frozen=True)
class _RankContext:
    """Everything ``_rank_one`` needs for a single name, computed once per
    ``rank_universe`` call and shared read-only across the thread pool."""

    store: LakeStore
    as_of: dt.date
    notional: float
    moneyness_pct: float
    tenor_weeks: float
    years: float
    timeline: pd.Series
    bench_ret: pd.Series | None
    vol_changes: pd.Series
    lookback_days: int
    #: The latest collected put chain known as of ``as_of`` (empty if none).
    chain: pd.DataFrame


#: The five benchmark-regressed raw sensitivity metrics, in stable display
#: order. Vol beta is NOT here: it regresses against VIX changes, not the SPY
#: benchmark, so it needs a different aligned pair -- see
#: :func:`fragility_from_returns`.
FRAGILITY_METRIC_FUNCS: dict[str, Callable[[pd.Series, pd.Series], float]] = {
    "downside_beta": downside_beta,
    "co_skewness": co_skewness,
    "co_kurtosis": co_kurtosis,
    "tail_beta": tail_beta,
    "downside_capture": downside_capture,
}


def _safe_metric(
    fn: Callable[[pd.Series, pd.Series], float], a: pd.Series, b: pd.Series
) -> float | None:
    try:
        return fn(a, b)
    except ValueError:
        return None


def fragility_from_returns(
    bench_pair_window: pd.DataFrame, vol_pair_window: pd.DataFrame
) -> dict[str, float | None]:
    """Every raw fragility metric from two ALREADY-windowed return frames:
    ``bench_pair_window`` (columns ``a`` = the asset, ``b`` = SPY) for the five
    benchmark-regressed metrics, and ``vol_pair_window`` (``a`` = the asset,
    ``v`` = VIX changes) for vol beta. They are separately inner-joined
    windows, never one frame: the VIX pair has its own dates, and sharing a
    join would shrink one metric's sample to the other's overlap. A metric
    that cannot be estimated is ``None``. The one fold behind the Screen, the
    in-sample Bake-off and the walk-forward signal test, so the signal the
    Bake-off judges is the signal the Screen ranks on."""
    a, b = bench_pair_window["a"], bench_pair_window["b"]
    values: dict[str, float | None] = {
        name: _safe_metric(fn, a, b) for name, fn in FRAGILITY_METRIC_FUNCS.items()
    }
    try:
        values["vol_beta"] = vol_beta(vol_pair_window["a"], vol_pair_window["v"])
    except ValueError:
        values["vol_beta"] = None
    return values


def trailing_fragility(
    asset_prices: pd.Series,
    *,
    bench_ret: pd.Series | None,
    vol_changes: pd.Series,
    lookback_days: int,
) -> dict[str, float | None]:
    """Every raw fragility metric for ``asset_prices`` over the trailing
    ``lookback_days``, keyed by name: inner-joins and windows the two pairs,
    then defers to :func:`fragility_from_returns`. With no benchmark
    (``bench_ret is None``) the five benchmark metrics are ``None`` and vol
    beta, which needs only VIX, is still computed."""
    asset_ret = _returns(asset_prices)
    bench_b = bench_ret if bench_ret is not None else pd.Series(dtype=float)
    bench = pd.concat({"a": asset_ret, "b": bench_b}, axis=1).dropna()
    vol = pd.concat({"a": asset_ret, "v": vol_changes}, axis=1).dropna()
    return fragility_from_returns(bench.iloc[-lookback_days:], vol.iloc[-lookback_days:])


def _rank_one(symbol: str, ctx: _RankContext) -> RankedAsset | None:
    # One dividend basis for all three pricing calls below, so the headline,
    # the cell-picking sweep and the best-cell re-roll never disagree on q.
    dividends = dividend_lookup(ctx.store, symbol, ctx.as_of).lookup
    basis = PricingBasis(dividends=dividends)
    try:
        prices, realized_vol_proxy = load_asof_series(ctx.store, symbol, ctx.as_of)
        result = run_put_roll(
            prices,
            realized_vol_proxy,
            asset=symbol,
            as_of=ctx.as_of,
            notional=ctx.notional,
            rule=ByMoneyness(ctx.moneyness_pct),
            tenor_weeks=ctx.tenor_weeks,
            lookback_years=ctx.years,
            basis=basis,
        )
    except LookupError:
        return None  # no data / too short a window for this name -> skip
    # Drop a name whose history does not cover the window being asked about,
    # rather than comparing an annualized-over-four-years figure that only
    # saw two (see MIN_WINDOW_COVERAGE).
    covered_days = (result.cycles[-1].expiry_date - result.cycles[0].entry_date).days
    if covered_days / 365.25 < ctx.years * MIN_WINDOW_COVERAGE:
        return None
    # The heatmap's grid, over the price path already in hand, but only the
    # strikes the model can actually price: `best_point` is bounded to them
    # (the raw argmax is drawn to the deepest cell, where the premium rounds
    # to nothing -- docs/adr/0018), so sweeping deeper here would compute
    # numbers this function is required to discard.
    best = best_point(
        run_sweep(
            prices,
            realized_vol_proxy,
            asset=symbol,
            as_of=ctx.as_of,
            notional=ctx.notional,
            years=ctx.years,
            moneyness_grid=MODEL_PRICED_SWEEP_MONEYNESS,
            dividends=dividends,
        )
    )
    fragility = trailing_fragility(
        prices,
        bench_ret=ctx.bench_ret,
        vol_changes=ctx.vol_changes,
        lookback_days=ctx.lookback_days,
    )
    _, verdict = regime_breakdown(result.cycles, ctx.timeline)
    model_today, market_today, _ = today_strikes(
        ctx.chain,
        prices,
        realized_vol_proxy,
        asset=symbol,
        rule=ByMoneyness(ctx.moneyness_pct),
        tenor_weeks=ctx.tenor_weeks,
        r=DEFAULT_RATE,
        q=dividends(ctx.as_of).q,
    )
    # One more roll, at the winning cell, so every ``best_*`` figure comes from
    # the same strategy. ~2% on top of the 55-cell sweep already run.
    best_run = None
    best_verdict: Verdict | None = None
    if best is not None:
        try:
            best_run = run_put_roll(
                prices,
                realized_vol_proxy,
                asset=symbol,
                as_of=ctx.as_of,
                notional=ctx.notional,
                rule=ByMoneyness(best.moneyness_pct),
                tenor_weeks=best.tenor_weeks,
                lookback_years=ctx.years,
                basis=basis,
                include_curves=False,
            )
            _, best_verdict = regime_breakdown(best_run.cycles, ctx.timeline)
        except LookupError:  # pragma: no cover - the sweep already scored it
            best_run = None
    return RankedAsset(
        asset=symbol,
        name=cadence_for(symbol).name,
        spot=result.spot,
        downside_beta=fragility["downside_beta"],
        co_skewness=fragility["co_skewness"],
        co_kurtosis=fragility["co_kurtosis"],
        tail_beta=fragility["tail_beta"],
        downside_capture=fragility["downside_capture"],
        vol_beta=fragility["vol_beta"],
        fragility_score=None,  # filled in cross-sectionally below
        roi_on_premium=result.roi_on_premium,
        annualized_return=result.annualized_return,
        q_source=result.q_source,
        verdict=verdict,
        hit_rate=result.hit_rate,
        biggest_payoff_mult=result.biggest_payoff_mult,
        n_cycles=result.n_cycles,
        priced_from=result.priced_from,
        convexity_ratio=model_today.convexity_ratio if model_today else None,
        market_convexity_ratio=market_today.convexity_ratio if market_today else None,
        best_annualized=best.annualized_return if best else None,
        best_moneyness_pct=best.moneyness_pct if best else None,
        best_tenor_weeks=best.tenor_weeks if best else None,
        best_roi_on_premium=best_run.roi_on_premium if best_run else None,
        best_hit_rate=best_run.hit_rate if best_run else None,
        best_biggest_payoff_mult=best_run.biggest_payoff_mult if best_run else None,
        best_n_cycles=best_run.n_cycles if best_run else None,
        best_verdict=best_verdict,
        best_q_source=best_run.q_source if best_run else None,
        best_priced_from=best_run.priced_from if best_run else None,
    )


def snapshot_ids_for(store: LakeStore, as_of: dt.date, symbols: Iterable[str]) -> list[str]:
    """The bronze snapshots a universe-wide screen read, for its provenance.

    Looked up after the reads, unlike `portfolio.py`'s, which come from
    them (``AGENT_TODO.md``), but in the same order: VIX first (every regime verdict
    depends on it, whether or not any name was scored), then each scored
    name's own price snapshots (OHLCV, and the optionsDX panel where one
    is consulted for prehistory), deduplicated, then the dividend snapshot every
    name was priced with (absent before the first Tiingo ingest, when every q
    was an unknown 0). Shared by the ranking and the metric bake-off; both
    pass the SPY benchmark among ``symbols`` so it is cited even when SPY
    itself is not scored.
    """
    snapshot_ids = [store.bronze_snapshot_id(VIX_DATASET, as_of)]
    for symbol in symbols:
        for snap in price_snapshot_ids(store, symbol, as_of):
            if snap not in snapshot_ids:
                snapshot_ids.append(snap)
    dividend_snapshot = dividend_snapshot_id(store, as_of)
    if dividend_snapshot is not None:
        snapshot_ids.append(dividend_snapshot)
    return snapshot_ids


def rank_universe(
    store: LakeStore,
    *,
    symbols: tuple[str, ...],
    as_of: dt.date,
    moneyness_pct: float,
    tenor_weeks: float,
    years: float,
    notional: float = 1000.0,
    sizing_mode: SizingMode | None = None,
) -> UniverseRanking:
    """Rank ``symbols`` by fragility (most fragile first), each with its put
    backtest at the given strike/tenor.

    Point-in-time: the regime timeline, the benchmark, and every price path are
    read as of ``as_of``. A symbol with no OHLCV as-of, or too short a window
    for one roll, is skipped. Raises ``LookupError`` only if the VIX regime
    timeline itself is missing.

    ``sizing_mode``, when given, resolves the per-name premium budget and
    ``notional`` is ignored; it resolves with ``n_legs=len(symbols)`` since
    every screened name is priced independently, so a wealth fraction is split
    evenly across the whole universe being ranked. Leaving it ``None`` (the
    default) uses ``notional`` for every name exactly as before -- see
    ``research/backtest/sizing.py``.
    """
    budget = (
        sizing_mode.resolve(n_legs=len(symbols))
        if sizing_mode is not None and symbols
        else notional
    )
    timeline = compute_regime_timeline(store, as_of=as_of)
    lookback_days = round(years * 252)
    # compute_regime_timeline above already proved a VIX snapshot exists as of
    # `as_of`, so this cannot raise LookupError here.
    vol_changes = load_vix_close(store, as_of=as_of).pct_change().dropna()
    bench_ret = _load_benchmark_returns(store, as_of)
    try:
        chain = store.read_bronze_as_of(OPTION_CHAIN_DATASET, as_of)
    except LookupError:
        chain = pd.DataFrame()
    ctx = _RankContext(
        store=store,
        as_of=as_of,
        notional=budget,
        moneyness_pct=moneyness_pct,
        tenor_weeks=tenor_weeks,
        years=years,
        timeline=timeline,
        bench_ret=bench_ret,
        vol_changes=vol_changes,
        lookback_days=lookback_days,
        chain=chain,
    )

    # Each name is an independent lake read + roll; the S3 read releases the
    # GIL, so a bounded thread pool cuts the cold warm-up.
    with ThreadPoolExecutor(max_workers=8) as pool:
        # `is not None`, not `filter(None, ...)`: the latter drops every falsy
        # value, and only stays correct while RankedAsset happens to define no
        # __bool__/__len__. Making the predicate say what it means costs
        # nothing and removes a trap for whoever adds one. (Design review, #60.)
        ranked_or_none = pool.map(partial(_rank_one, ctx=ctx), symbols)
        rows = [row for row in ranked_or_none if row is not None]

    # Composite fragility: higher downside beta / tail beta / downside capture,
    # and *lower* (more negative) co-skewness / vol beta, all mean more fragile.
    # Average the cross-sectional ranks of the COMPOSITE_METRICS present
    # (co-kurtosis is ranked for display but excluded from the blend -- see
    # COMPOSITE_METRICS). Most fragile first; names with no fragility estimate
    # sort last.
    rows = _score_and_sort(rows)
    # Every row's fragility columns read SPY's returns, so the benchmark is
    # cited whenever it was loaded -- even when SPY itself is not a ranked row.
    read = [row.asset for row in rows] + ([BENCHMARK] if bench_ret is not None else [])
    snapshot_ids = snapshot_ids_for(store, as_of, read)
    if any(row.market_convexity_ratio is not None for row in rows):
        snapshot_ids.append(store.bronze_snapshot_id(OPTION_CHAIN_DATASET, as_of))
    return UniverseRanking(
        as_of=as_of,
        moneyness_pct=moneyness_pct,
        tenor_weeks=tenor_weeks,
        lookback_years=years,
        notional=budget,
        ranked=rows,
        snapshot_ids=snapshot_ids,
        chain_session=None if chain.empty else pd.Timestamp(chain["quote_date"].max()).date(),
    )
