"""The Put Lab's live regime breakdown (``docs/adr/0015``): split one
backtest's rolls by the market regime each was *entered* in, and classify the
rule — did it pay off across regimes (``confirmed``), in only one
(``regime_only``), or none (``failed``)?

This is the visible half of the memory layer: it needs no stored history, so
the dashboard can show a real ``regime_only`` verdict for whatever parameters
you're looking at right now. The persistent memory (``memory/store.py``)
records these same outcomes over time; both classify with the one shared
:func:`~tail_lab.contracts.hypothesis.verdict_from_passing_regimes`, so the
live view and the stored view can never disagree on the line.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from typing import Literal

import pandas as pd
from pydantic import BaseModel

from tail_lab.contracts.hypothesis import (
    RuleSpec,
    Verdict,
    rule_spec_for,
    verdict_from_passing_regimes,
)
from tail_lab.contracts.regime import REGIME_LABELS, RegimeLabel
from tail_lab.lake.store import LakeStore
from tail_lab.research.backtest.put_roll import PutRollCycle, compute_put_backtest
from tail_lab.research.backtest.strike_rule import ByMoneyness, StrikeRule
from tail_lab.research.regimes.timeline import compute_regime_timeline, regime_on_or_before


class RegimeSlice(BaseModel):
    """One regime's slice of a single backtest."""

    regime: RegimeLabel
    n_cycles: int
    #: Premium paid across this slice's rolls -- ``roi_on_premium``'s
    #: denominator, so a reader can tell a % on one roll from one on forty.
    total_premium: float
    roi_on_premium: float
    paid_off: bool
    hit_rate: float
    biggest_payoff_mult: float


class RegimeVerdict(BaseModel):
    """A rule's live standing, broken down by the regime each roll entered in."""

    asset: str
    as_of: dt.date
    #: The spec this verdict's outcomes are recorded under -- carried so the
    #: memory recorder stores exactly this, never a second spec built apart.
    #: ``None`` under a delta strike rule: hypothesis memory records moneyness
    #: rules only (docs/adr/0029), so a delta verdict has no stored identity.
    rule_spec: RuleSpec | None
    rule_hash: str | None
    #: The ``tiingo_eod`` snapshot the backtest priced from -- carried so the
    #: recorder cites the one it used, never a re-read that a weekly ingest
    #: landing mid-request could change.
    dividend_snapshot: str | None = None
    #: The backtest's pricing basis, echoed so every slice ROI can name it.
    priced_from: Literal["model", "market"]
    verdict: Verdict
    slices: list[RegimeSlice]


def _premium(cycle: PutRollCycle) -> float:
    """The premium one roll paid: ``payoff - net - cost`` (``net`` is net of
    brokerage, so the ``cost`` term backs it out to leave the budget)."""
    return cycle.payoff - cycle.net - cycle.cost


def roi_on_premium(cycles: list[PutRollCycle]) -> float:
    """Net ROI on premium over ``cycles``, net of brokerage:
    ``sum(net) / sum(premium)``, or 0.0 when nothing was paid."""
    total_premium = sum(_premium(c) for c in cycles)
    return sum(c.net for c in cycles) / total_premium if total_premium > 0 else 0.0


def regime_breakdown(
    cycles: list[PutRollCycle], timeline: pd.Series
) -> tuple[list[RegimeSlice], Verdict]:
    """Group ``cycles`` by the regime in force at each entry date and compute
    per-regime ROI on premium, then classify the rule.

    A roll is attributed to the regime it was *bought into* (its entry date):
    that is the information available when the position is opened. Premium paid
    per roll is recovered by :func:`_premium` (the fixed notional budget), and
    ROI is :func:`roi_on_premium`: on that premium, net of brokerage. A cycle
    whose entry predates the regime timeline is skipped (not mislabeled).
    Verdict is ``untested`` only when no cycle could be labeled.
    """
    buckets: dict[RegimeLabel, list[PutRollCycle]] = defaultdict(list)
    for cycle in cycles:
        try:
            regime = regime_on_or_before(timeline, cycle.entry_date)
        except LookupError:
            continue
        buckets[regime].append(cycle)

    slices: list[RegimeSlice] = []
    passing: set[RegimeLabel] = set()
    for regime in REGIME_LABELS:  # stable, stress-ordered output
        group = buckets.get(regime)
        if not group:
            continue
        roi = roi_on_premium(group)
        paid = roi > 0.0
        if paid:
            passing.add(regime)
        # A cycle "hits" when its net-of-brokerage P&L clears zero.
        wins = sum(1 for c in group if c.net > 0.0)
        mults = [c.payoff / _premium(c) for c in group if _premium(c) > 0.0]
        slices.append(
            RegimeSlice(
                regime=regime,
                n_cycles=len(group),
                total_premium=sum(_premium(c) for c in group),
                roi_on_premium=roi,
                paid_off=paid,
                hit_rate=wins / len(group),
                biggest_payoff_mult=max(mults, default=0.0),
            )
        )

    verdict: Verdict = "untested" if not slices else verdict_from_passing_regimes(passing)
    return slices, verdict


def compute_regime_verdict(
    store: LakeStore,
    *,
    asset: str,
    as_of: dt.date,
    notional: float,
    rule: StrikeRule,
    tenor_weeks: float,
    years: float,
) -> RegimeVerdict:
    """Run the backtest, label its rolls by VIX regime as of ``as_of``, and
    return the per-regime breakdown + verdict. Raises ``LookupError`` if the
    asset OHLCV or the VIX regime timeline is missing as of that date."""
    result = compute_put_backtest(
        store,
        asset=asset,
        as_of=as_of,
        notional=notional,
        rule=rule,
        tenor_weeks=tenor_weeks,
        lookback_years=years,
    )
    timeline = compute_regime_timeline(store, as_of=as_of)
    slices, verdict = regime_breakdown(result.cycles, timeline)
    spec = (
        rule_spec_for(
            asset=asset,
            moneyness_pct=rule.pct,
            tenor_weeks=tenor_weeks,
            years=years,
            q_source=result.q_source,
        )
        if isinstance(rule, ByMoneyness)
        else None
    )
    return RegimeVerdict(
        asset=asset,
        as_of=as_of,
        rule_spec=spec,
        rule_hash=None if spec is None else spec.rule_hash(),
        dividend_snapshot=result.dividend_snapshot,
        priced_from=result.priced_from,
        verdict=verdict,
        slices=slices,
    )
