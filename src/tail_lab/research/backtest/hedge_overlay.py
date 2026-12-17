"""Rodman's Paradox, tested: does a hedged S&P 500 program make the blend
better than either end?

Artemis Capital's April 2016 letter ("Dennis Rodman and the Art of Portfolio
Optimization") claims that a 50/50 mix of a long-volatility hedge-fund index
and the S&P 500 beat both, 2005-2016: a negative-carry asset that pays in the
left tail lifts the *combined* portfolio. That is the claim ``docs/END_STATE.md``
§4 Q8 says is the only way a put book can be justified -- as a hedge, judged
on the growth of the whole portfolio, never standalone.

**What this tests, and what it does not.** The letter's long-vol index
(CBOE Eurekahedge) is licensed and not in the lake. What the lake has is
Cboe's own strategy indices, priced from real OPRA data (PPUT's family at
traded VWAPs, VXTH at quoted mid and ask), and every one
of them already *contains* the S&P 500: PPUT is the index plus a monthly 5%
OTM put, PPUT3M plus a quarterly 10% OTM put, VXTH plus VIX calls. So the
test is a **hedge-ratio blend**: hold ``w`` in the program and ``1 - w`` in
the plain S&P 500 total return, rebalanced monthly. ``w`` is then the
fraction of the equity book that carries the hedge. The paradox holds, in the
sense the letter means, when some interior ``w`` grows faster than both
``w = 0`` (no hedge) and ``w = 1`` (all hedged). ``LTV`` is deliberately
absent: it is a quoted price of tail protection, not a return series, and
blending a price level is meaningless.

**The unhedged leg** comes from :func:`~index_leg.index_leg_from`: SPY's
measured total return, fee-adjusted, in two named legs (base and
conservative) when ``tiingo_eod`` holds SPY -- windows then start no earlier
than SPY's 1993 listing -- else the labelled flat-yield fallback, re-run at
each assumed yield. The headline verdict reads the base (or default-yield)
leg; every leg's verdict is served beside it as ``legs``.

**How much to hold** is :mod:`hedge_sizing`'s answer per program and window,
served as ``OverlayWindow.sizing``.

**What it reads** (:func:`compute_hedge_overlay`), each as of one date: the
``cboe_strategy`` partition, SPY's ``tiingo_eod`` rows
(``dividends.index_history``) and, only for a measured leg, ``rates``. The
:class:`HedgeOverlayRun` cites the Cboe partition by the id its read
resolved, ``tiingo_eod`` by the id ``index_history``'s rows are memoised
under (``dividends._read`` itself resolves that id and its frame
separately; see ``AGENT_TODO.md``), and ``rates`` by the measured leg's own
read. A fallback leg reads no rates, so there the rates id is a lookup of
the partition known on the date (:func:`known_snapshot_id`), as the route
has always cited it.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel

from tail_lab.contracts.cboe_strategy import DATASET as CBOE_STRATEGY_DATASET
from tail_lab.contracts.cboe_strategy import STRATEGY_INDEX_CATALOGUE
from tail_lab.contracts.rates import DATASET as RATES_DATASET
from tail_lab.lake.store import DataNotKnown, LakeStore
from tail_lab.research.backtest.hedge_sizing import (
    MIN_MARGIN as MIN_MARGIN,
)
from tail_lab.research.backtest.hedge_sizing import (
    SizingAnswer,
    SizingInputs,
    rebalance_points,
    segments,
    size,
)
from tail_lab.research.backtest.index_leg import (
    AssumedYieldTag,
    DividendBasis,
    IndexLeg,
    LegKey,
    LegTag,
    assumed_leg,
    index_leg_from,
    is_measurable,
    read_rates,
)
from tail_lab.research.backtest.index_leg import (
    total_return_levels as total_return_levels,
)
from tail_lab.research.backtest.index_replication import (
    DAYS_PER_YEAR,
    DEFAULT_DIVIDEND_YIELD,
    UNDERLYING_SYMBOL,
    series_from,
)
from tail_lab.research.dividends import index_history

#: The hedged programs blended against the S&P 500. Each is a total-return
#: S&P 500 position plus a hedge, so a blend weight is a hedge ratio.
OVERLAY_PROGRAMS: tuple[str, ...] = ("PPUT", "PPUT3M", "VXTH")

#: Hedge ratios evaluated, 0% to 100% of the book in the program.
WEIGHTS: tuple[float, ...] = tuple(round(0.1 * i, 1) for i in range(11))

#: The letter's own window: "since 2005" to its April 2016 publication.
COLE_WINDOW: tuple[dt.date, dt.date] = (dt.date(2005, 1, 3), dt.date(2016, 3, 31))

#: Trading days per year, for annualising daily volatility.
TRADING_DAYS = 252

#: ``MIN_MARGIN`` (imported from ``hedge_sizing``, which gates on it too): a
#: margin within it of zero, either side, is ``inconclusive`` -- 1bp/yr of
#: growth, and the same absolute amount of CAGR-per-vol on the risk-adjusted
#: test. Symmetric on purpose -- a 0.1bp loss is no more a verdict than a
#: 0.1bp win, and on every real window a 0.5pp change in the assumed dividend
#: yield moves the margin by more than 5bp.

#: How far a window's data may fall short of the span asked for before it is
#: flagged ``clipped``: a long weekend plus a holiday, not a missing feed.
CLIP_TOLERANCE_DAYS = 7

#: The three readings of a margin. ``inconclusive`` exists so a page never
#: calls a sliver either way a win or a loss.
Outcome = Literal["holds", "inconclusive", "fails"]


class OverlayDataMissing(DataNotKnown):
    """The lake cannot answer: no snapshot, no SPX, or too short an overlap.

    Its own type so callers can turn exactly this into a refusal; a
    ``KeyError`` from a bug is also a ``LookupError`` and must not be.
    """


#: Fewer common trading days than this cannot carry a monthly-rebalanced test.
MIN_DAYS = 60


class WeightPoint(BaseModel):
    """The blend at one hedge ratio."""

    weight: float  # fraction of the book in the hedged program
    cagr: float  # geometric growth rate per year: the time-average growth
    volatility: float  # annualised stdev of daily returns
    max_drawdown: float  # worst peak-to-trough, as a negative fraction
    cagr_per_vol: float | None  # risk-adjusted; no risk-free rate is netted


class OverlayLegRow(BaseModel):
    """The growth verdict re-run on one index leg: a measured leg (base or
    conservative) or, in the fallback, one assumed dividend yield."""

    key: LegKey
    best_weight: float
    margin: float
    outcome: Outcome


class OverlayWindow(BaseModel):
    """One program blended against the S&P 500 over one window."""

    key: str  # "cole" | "full"
    label: str
    #: The span asked for, and the span the data actually cover.
    requested_start: dt.date
    requested_end: dt.date
    start: dt.date
    end: dt.date
    #: True when the data cover less than the span asked for -- the program
    #: or SPX starts late, a feed goes stale, or ``as_of`` precedes the
    #: window's end -- so this is a different test from the one asked for.
    clipped: bool
    years: float
    points: list[WeightPoint]
    #: Hedge ratio with the highest growth rate.
    best_weight: float
    #: Best interior growth minus the better of the two ends.
    margin: float
    outcome: Outcome
    #: Same test on CAGR per unit of volatility -- the letter's own yardstick.
    #: ``None`` when any mix has zero volatility and the ratio is undefined.
    best_weight_risk_adjusted: float | None
    outcome_risk_adjusted: Outcome | None
    #: The verdict on every leg: base + conservative when measured (base only
    #: without T-bills for this window), each assumed yield in the fallback.
    legs: list[OverlayLegRow]
    #: How much of the book to hold in this program over this window.
    sizing: SizingAnswer


class ProgramOverlay(BaseModel):
    """Every window for one hedged program."""

    index_symbol: str
    description: str
    first_date: dt.date
    windows: list[OverlayWindow]
    #: Windows the lake cannot cover, keyed by window, with the reason -- a
    #: refusal is a value, so a missing window is never just an absent row.
    unavailable: dict[str, str]


class HedgeOverlayResult(BaseModel):
    """The whole test, as of one date."""

    as_of: dt.date
    #: The assumed flat yield in the fallback; ``None`` when measured.
    dividend_yield: float | None
    dividend: DividendBasis
    weights: list[float]
    programs: list[ProgramOverlay]
    #: Programs the test wanted but the snapshot lacks, with the reason.
    missing: dict[str, str]


def blend_nav(program: pd.Series, equity: pd.Series, *, weight: float) -> pd.Series:
    """Daily NAV of ``weight`` in ``program``, the rest in ``equity``.

    Rebalanced to target on the first trading day of each calendar month and
    left to drift in between, which is what an investor holding two funds
    does. The two series must share an index. Starts at 1.0.
    """
    if not program.index.equals(equity.index):
        raise ValueError("program and equity must share one date index")
    last = len(program) - 1
    # Rebalance days: the first date, then the first date of each new month.
    resets = rebalance_points(pd.DatetimeIndex(program.index))
    prog = program.to_numpy(dtype=float)
    eq = equity.to_numpy(dtype=float)
    nav = np.empty(len(program))
    base = 1.0
    for s, e in zip(resets, [*resets[1:], last], strict=True):
        # Each segment runs from one rebalance close to the next, inclusive,
        # so the reset day ends one segment and starts the next.
        p, q = prog[s : e + 1], eq[s : e + 1]
        nav[s : e + 1] = base * (weight * p / p[0] + (1.0 - weight) * q / q[0])
        base = nav[e]
    return pd.Series(nav, index=program.index)


def _point(nav: pd.Series, *, weight: float, years: float) -> WeightPoint:
    daily = nav.pct_change().dropna()
    vol = float(daily.std(ddof=1) * math.sqrt(TRADING_DAYS))
    cagr = float(nav.iloc[-1] / nav.iloc[0]) ** (1.0 / years) - 1.0
    drawdown = float((nav / nav.cummax() - 1.0).min())
    return WeightPoint(
        weight=weight,
        cagr=cagr,
        volatility=vol,
        max_drawdown=drawdown,
        cagr_per_vol=cagr / vol if vol > 0 else None,
    )


def _verdict(values: Sequence[float]) -> tuple[int, float]:
    """Index of the best value, and best-interior minus better-end.

    A tie goes to an end -- either end -- so an interior mix is only ever
    "best" when it strictly beats both.
    """
    if len(values) < 3:
        raise ValueError("a verdict needs both ends and at least one interior mix")
    ends = max(values[0], values[-1])
    margin = max(values[1:-1]) - ends
    if margin > 0:
        return int(np.argmax(values)), margin
    return (0 if values[0] >= values[-1] else len(values) - 1), margin


def outcome(margin: float) -> Outcome:
    """Read a margin: a clear win, a clear loss, or too close to call."""
    if margin > MIN_MARGIN:
        return "holds"
    return "fails" if margin < -MIN_MARGIN else "inconclusive"


class _Window(BaseModel):
    """Every hedge ratio over one span, before the verdict is dressed up."""

    start: dt.date
    end: dt.date
    years: float
    points: list[WeightPoint]


def common_days(
    program: pd.Series, equity: pd.Series, *, start: dt.date, end: dt.date
) -> pd.DatetimeIndex:
    """The two legs' shared trading days in ``[start, end]``; refused when too
    few to carry a monthly-rebalanced test."""
    common = program.index.intersection(equity.index)
    common = common[(common >= pd.Timestamp(start)) & (common <= pd.Timestamp(end))]
    if len(common) < MIN_DAYS:
        raise OverlayDataMissing(f"only {len(common)} common trading days in {start}..{end}")
    return pd.DatetimeIndex(common)


def evaluate_window(
    program: pd.Series, equity: pd.Series, *, start: dt.date, end: dt.date
) -> _Window:
    """Every hedge ratio over the common trading days in ``[start, end]``.

    ``equity`` is the index leg's total-return levels (an :class:`IndexLeg`
    series), never a price."""
    common = common_days(program, equity, start=start, end=end)
    prog = program.loc[common]
    eq = equity.loc[common]
    years = (common[-1] - common[0]).days / DAYS_PER_YEAR
    return _Window(
        start=common[0].date(),
        end=common[-1].date(),
        years=years,
        points=[_point(blend_nav(prog, eq, weight=w), weight=w, years=years) for w in WEIGHTS],
    )


def _leg_rows(
    program: pd.Series, leg: IndexLeg, window: _Window, common: pd.DatetimeIndex
) -> list[OverlayLegRow]:
    """The verdict on every leg, on the headline's calendar. A leg with no
    value on some of those days (the conservative leg before T-bills are
    known) is left out, never run on a shorter window."""
    rows: list[OverlayLegRow] = []
    for key, levels in leg.rows:
        on = levels.reindex(common)
        if on.isna().any():
            continue
        alt = evaluate_window(program.loc[common], on, start=window.start, end=window.end)
        w, m = _verdict([p.cagr for p in alt.points])
        rows.append(OverlayLegRow(key=key, best_weight=WEIGHTS[w], margin=m, outcome=outcome(m)))
    return rows


def _sizing(
    program: pd.Series, leg: IndexLeg, window: _Window, common: pd.DatetimeIndex
) -> SizingAnswer:
    """``hedge_sizing.size`` on this window's legs, with the reason it is
    withheld when the inputs are degraded."""
    measured = leg.basis.source == "measured"
    cons = leg.conservative
    cons_on = None if cons is None else cons.reindex(common)
    cons_ok = cons_on is not None and not cons_on.isna().any()
    withheld: str | None = None
    if not measured:
        withheld = "sizing needs measured dividends"
    elif not cons_ok:
        # The leg's own reason (no T-bills, or no measured y); a leg that
        # exists but starts late is short of T-bill history.
        withheld = leg.basis.conservative_reason or "sizing needs T-bills for the cash-drag check"
        if leg.basis.conservative_from is not None:
            withheld += f" (T-bill history starts {leg.basis.conservative_from})"
    prog = program.loc[common]
    grid_best = WEIGHTS[int(np.argmax([p.cagr for p in window.points]))]
    return size(
        SizingInputs(
            base=segments(prog, leg.headline.loc[common]),
            conservative=segments(prog, cons_on) if cons_ok and cons_on is not None else None,
            grid_best=grid_best,
            withheld=withheld,
            base_leg_name="base" if measured else "assumed",
        )
    )


def run_overlay_window(
    program: pd.Series,
    leg: IndexLeg,
    *,
    key: str,
    label: str,
    start: dt.date,
    end: dt.date,
) -> OverlayWindow:
    """One program over one window, with every leg's verdict and the size."""
    window = evaluate_window(program, leg.headline, start=start, end=end)
    common = common_days(program, leg.headline, start=start, end=end)
    best, margin = _verdict([p.cagr for p in window.points])
    ratios = [p.cagr_per_vol for p in window.points]
    best_rv: float | None = None
    outcome_rv: Outcome | None = None
    if all(r is not None for r in ratios):
        i, m = _verdict([r for r in ratios if r is not None])
        best_rv, outcome_rv = WEIGHTS[i], outcome(m)
    return OverlayWindow(
        key=key,
        label=label,
        requested_start=start,
        requested_end=end,
        start=window.start,
        end=window.end,
        clipped=(window.start - start).days > CLIP_TOLERANCE_DAYS
        or (end - window.end).days > CLIP_TOLERANCE_DAYS,
        years=window.years,
        points=window.points,
        best_weight=WEIGHTS[best],
        margin=margin,
        outcome=outcome(margin),
        best_weight_risk_adjusted=best_rv,
        outcome_risk_adjusted=outcome_rv,
        legs=_leg_rows(program, leg, window, common),
        sizing=_sizing(program, leg, window, common),
    )


def run_hedge_overlay(
    spx: pd.Series,
    programs: Mapping[str, pd.Series],
    *,
    as_of: dt.date,
    leg: IndexLeg | None = None,
    dividend_yield: float = DEFAULT_DIVIDEND_YIELD,
) -> HedgeOverlayResult:
    """The test over the letter's window and over each program's full history.

    Every series is cut at ``as_of`` first, so no window can read past it; an
    ``as_of`` before the letter's window ends shows up as that window
    ``clipped``, never as a shorter test wearing the letter's label.

    ``leg`` is the index leg (:func:`~index_leg.index_leg_from`); without one
    the flat-yield fallback is built on ``spx`` at ``dividend_yield``. A
    measured leg starts at SPY's listing, so "full history" is asked for from
    the later of the program's first date and the leg's -- that clamp is the
    requested start, so ``clipped`` stays truthful.
    """
    unknown = sorted(set(programs) - set(OVERLAY_PROGRAMS))
    if unknown:
        # LTV in particular is a quoted level, not a NAV: never blend it.
        raise ValueError(f"not a hedged S&P 500 program: {unknown}; use {OVERLAY_PROGRAMS}")
    cutoff = pd.Timestamp(as_of)
    spx = spx[spx.index <= cutoff]
    leg = (leg or assumed_leg(spx, dividend_yield=dividend_yield)).cut(as_of)
    leg_first = leg.basis.first_date if leg.basis.source == "measured" else None
    out: list[ProgramOverlay] = []
    missing = {s: "not in the Cboe snapshot" for s in OVERLAY_PROGRAMS if s not in programs}
    for symbol, full_levels in programs.items():
        levels = full_levels[full_levels.index <= cutoff]
        if levels.empty:
            missing[symbol] = f"no rows on or before {as_of.isoformat()}"
            continue
        first = levels.index[0].date()
        spans = (
            ("cole", "The letter's window (2005 to Mar 2016)", *COLE_WINDOW),
            ("full", "Full history", max(first, leg_first or first), as_of),
        )
        windows: list[OverlayWindow] = []
        unavailable: dict[str, str] = {}
        for key, label, start, end in spans:
            try:
                windows.append(
                    run_overlay_window(levels, leg, key=key, label=label, start=start, end=end)
                )
            except OverlayDataMissing as exc:
                unavailable[key] = str(exc)
        out.append(
            ProgramOverlay(
                index_symbol=symbol,
                description=STRATEGY_INDEX_CATALOGUE[symbol],
                first_date=first,
                windows=windows,
                unavailable=unavailable,
            )
        )
    return HedgeOverlayResult(
        as_of=as_of,
        dividend_yield=leg.basis.assumed_yield,
        dividend=leg.basis,
        weights=list(WEIGHTS),
        programs=out,
        missing=missing,
    )


@dataclass(frozen=True)
class CboeCloses:
    """SPX's closes and every other Cboe index's, by symbol, from one
    ``cboe_strategy`` partition, and that partition's id."""

    spx: pd.Series
    indices: dict[str, pd.Series]
    snapshot_id: str


def read_cboe_closes(store: LakeStore, as_of: dt.date) -> CboeCloses:
    """SPX's close and every other Cboe index's, by symbol, known as of
    ``as_of``, with the id of the partition read (the same resolution).

    Raises :class:`OverlayDataMissing` when there is no Cboe snapshot or no
    SPX in it.
    """
    try:
        bronze = store.read_bronze_snapshot_as_of(CBOE_STRATEGY_DATASET, as_of)
    except KeyError:
        # A LookupError subclass, but a store bug, not an absent snapshot.
        raise
    except LookupError as exc:
        raise OverlayDataMissing(
            f"no Cboe strategy indices known as of {as_of.isoformat()}"
        ) from exc
    cboe = {
        str(sym): series_from(rows, date_col="trade_date", value_col="close")
        for sym, rows in bronze.frame.groupby("index_symbol")
    }
    spx = cboe.pop(UNDERLYING_SYMBOL, None)
    if spx is None:
        raise OverlayDataMissing(f"no {UNDERLYING_SYMBOL} rows in the snapshot known as of {as_of}")
    return CboeCloses(spx, cboe, bronze.snapshot_id)


def known_snapshot_id(store: LakeStore, dataset: str, as_of: dt.date) -> str | None:
    """The id of ``dataset``'s partition known on ``as_of``, for a dataset
    the result names but did not read; ``None`` when there is none. A
    ``KeyError`` from the store is a bug and propagates."""
    try:
        return store.bronze_snapshot_id(dataset, as_of)
    except KeyError:
        raise
    except LookupError:
        return None


def leg_name(key: LegTag | AssumedYieldTag) -> str:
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


@dataclass(frozen=True)
class HedgeOverlayRun:
    """The Book's hedge-ratio test and the partitions it was read from: the
    ``cboe_strategy`` id from the closes' read, the ``tiingo_eod`` id SPY's
    rows were read under (``None`` without a snapshot), and the ``rates``
    id -- the partition the measured leg read, or, for a fallback leg that
    reads no rates, the one known on the date (``None`` when there is none)."""

    overlay: HedgeOverlayResult
    cboe_snapshot_id: str
    tiingo_snapshot_id: str | None
    rates_snapshot_id: str | None

    def log_fields(self, *, code_sha: str) -> dict[str, object]:
        """The ``api.putlab.hedge_overlay`` line's fields, in the order the
        route logs them. ``code_sha`` is the deploy's, which ``research/``
        cannot read."""
        overlay = self.overlay
        basis = overlay.dividend
        return {
            "as_of": overlay.as_of,
            "cboe_snapshot": self.cboe_snapshot_id,
            "tiingo_snapshot": self.tiingo_snapshot_id or "none",
            "rates_snapshot": self.rates_snapshot_id or "none",
            "code_sha": code_sha,
            "dividend_source": basis.source,
            "dividend_yield": (
                "measured" if overlay.dividend_yield is None else overlay.dividend_yield
            ),
            "assumed_reason": basis.assumed_reason or "none",
            "conservative_reason": basis.conservative_reason or "none",
            "spans": ",".join(f"{sp.source}:{sp.start}..{sp.end}:{sp.days}d" for sp in basis.spans),
            "unextended_gap_days": basis.unextended_gap_days,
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
                        ",".join(f"{leg_name(r.key)}:{r.outcome}:{r.margin:.6f}" for r in w.legs),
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
        }


def compute_hedge_overlay(store: LakeStore, *, as_of: dt.date) -> HedgeOverlayRun:
    """Read SPX and the programs point-in-time as of ``as_of`` and run the test.

    Reads the ``cboe_strategy`` partition, SPY's ``tiingo_eod`` rows and,
    only when those can carry the measured leg, ``rates``; every read is an
    as-of read on ``as_of`` itself, so a partition ingested after it is never
    read.

    Raises :class:`OverlayDataMissing` when there is no Cboe snapshot or no
    SPX in it. A program missing from the snapshot does not fail the others;
    it is listed in ``missing`` with the reason.
    """
    closes = read_cboe_closes(store, as_of)
    programs = {s: closes.indices[s] for s in OVERLAY_PROGRAMS if s in closes.indices}
    spy = index_history(store, as_of)
    if is_measurable(spy):
        rates = read_rates(store, as_of)
        rates_id = None if rates is None else rates.snapshot_id
    else:
        # An assumed leg reads no rates; the response still names the
        # partition known on the date, as it always has.
        rates = None
        rates_id = known_snapshot_id(store, RATES_DATASET, as_of)
    leg = index_leg_from(spy, closes.spx, rates, as_of=as_of)
    return HedgeOverlayRun(
        overlay=run_hedge_overlay(closes.spx, programs, as_of=as_of, leg=leg),
        cboe_snapshot_id=closes.snapshot_id,
        tiingo_snapshot_id=None if spy is None else spy.snapshot_id,
        rates_snapshot_id=rates_id,
    )
