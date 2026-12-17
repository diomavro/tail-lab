"""The roll schedule's per-leg reads: what the Blotter quotes its legs from.

``roll_schedule.build_roll_schedule`` and ``marks.mark_schedule`` are pure;
this module is the I/O around them. For the top ``top_k`` names of a ranking
already computed, it reads each name's trailing realised vol (the model
premium's sigma) and its dividend yield on ``as_of`` (its q), builds the
schedule, and, for the marked schedule, reads the listed chain to mark it.
Only the legs are read, on top of the (cached) screen, never every universe
member.

Point-in-time: every read is an as-of read on the one date given --
``put_roll.load_asof_prices_cited`` for the vol, ``dividends.dividend_lookup``
for q, ``read_bronze_snapshot_as_of`` for the chain -- so a partition
ingested after ``as_of`` is never read.

The ids a result cites come from those reads' own resolutions, never a second
lookup: each leg's OHLCV id from its partition read and its panel id from the
splice it consulted (``quote_fills.with_panel_prehistory_cited`` says when
that id can trail the panel it scanned); each leg's ``tiingo_eod`` id from its
own ``dividend_lookup`` (``dividends._read`` resolves the id and the frame
separately, see ``AGENT_TODO.md``); the chain's from its partition read.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass

import pandas as pd

from tail_lab.contracts.option_chain import DATASET as OPTION_CHAIN_DATASET
from tail_lab.lake.store import LakeStore
from tail_lab.research.backtest.marks import MarkedSchedule, mark_schedule
from tail_lab.research.backtest.put_roll import load_asof_prices_cited, trailing_realized_vol
from tail_lab.research.backtest.ranking import RankedAsset
from tail_lab.research.backtest.roll_schedule import RollSchedule, build_roll_schedule
from tail_lab.research.dividends import dividend_lookup

__all__ = [
    "MarkedScheduleRun",
    "QuotedSchedule",
    "compute_marked_schedule",
    "compute_roll_schedule",
]


@dataclass(frozen=True)
class QuotedSchedule:
    """A roll schedule, the request it answers, and the snapshots its legs
    were quoted from.

    ``price_snapshot_ids`` are the OHLCV and panel ids of every row read, in
    read order, and ``dividend_snapshot_ids`` the ``tiingo_eod`` ids their q
    came from; each id appears once. The rows read are the ``top_k`` by
    ``best_annualized`` (:func:`compute_roll_schedule`), which are the legs
    unless a row has no best strike or tenor: such a row is read and cited
    but never becomes a leg (``rank_universe`` sets the three together, so
    it does not arise from the screen). A row whose price read finds no
    OHLCV snapshot reads no dividend either, and cites nothing."""

    schedule: RollSchedule
    notional: float
    price_snapshot_ids: tuple[str, ...]
    dividend_snapshot_ids: tuple[str, ...]

    @property
    def snapshot_ids(self) -> tuple[str, ...]:
        """Every snapshot the per-leg reads read: prices, then dividends."""
        return (*self.price_snapshot_ids, *self.dividend_snapshot_ids)

    def log_fields(self, *, code_sha: str) -> dict[str, object]:
        """The ``putlab.roll_schedule`` line's fields after the ranking's own
        dividend snapshot, in the order the route logs them. ``code_sha`` is
        the deploy's, which ``research/`` cannot read.

        ``premium_dividend_snapshot`` is the dividend basis the premiums were
        quoted on: the one id the legs read, ``None`` when no leg read one,
        and every id ``;``-joined if an ingest landed between two legs'
        reads. ``snapshots`` is every id read (:attr:`snapshot_ids`,
        ``;``-joined; ``docs/STANDARDS.md`` §f), absent when none was."""
        return {
            "premium_dividend_snapshot": ";".join(self.dividend_snapshot_ids) or None,
            "as_of": self.schedule.as_of,
            "moneyness_pct": self.schedule.screen_moneyness_pct,
            "tenor_weeks": self.schedule.screen_tenor_weeks,
            "years": self.schedule.lookback_years,
            "notional": self.notional,
            "code_sha": code_sha,
            "schedule_id": self.schedule.schedule_id,
            "n_legs": len(self.schedule.legs),
            "snapshots": ";".join(self.snapshot_ids) or None,
        }


@dataclass(frozen=True)
class MarkedScheduleRun:
    """The quoted schedule, the same schedule marked against the listed
    chain, and the chain snapshot read (``None`` when none is known as of
    the date, and every leg marks ``not_collected``)."""

    quoted: QuotedSchedule
    marked: MarkedSchedule
    chain_snapshot_id: str | None

    @property
    def snapshot_ids(self) -> tuple[str, ...]:
        """The quoted schedule's snapshots, then the chain's."""
        chain = () if self.chain_snapshot_id is None else (self.chain_snapshot_id,)
        return (*self.quoted.snapshot_ids, *chain)

    def log_fields(self) -> dict[str, object]:
        """The ``api.putlab.roll_schedule_marked`` line's fields, ending with
        the chain snapshot read (absent when none was known); the quoted
        schedule's own snapshots are on its ``putlab.roll_schedule`` line."""
        return {
            "as_of": self.marked.as_of,
            "schedule_id": self.marked.schedule_id,
            "legs": len(self.marked.legs),
            "quoted": self.marked.quoted_legs,
            "quote_session": self.marked.quote_session,
            "chain_snapshot": self.chain_snapshot_id,
        }


def compute_roll_schedule(
    store: LakeStore,
    ranked: Sequence[RankedAsset],
    *,
    as_of: dt.date,
    notional: float,
    top_k: int,
    screen_moneyness_pct: float,
    screen_tenor_weeks: float,
    lookback_years: float,
) -> QuotedSchedule:
    """The top ``top_k`` of ``ranked`` as a roll schedule, each leg's model
    premium priced on its own trailing realised vol and dividend yield as of
    ``as_of``.

    Only the legs are read: the ``top_k`` rows with the best
    ``best_annualized``. (``build_roll_schedule`` also drops a row with no
    best strike or tenor; such a row is read here but never becomes a leg,
    and the leg that takes its place carries no model premium.)
    ``ranked`` may be a memo's copy while the q is read fresh: for one memo
    refresh after a weekly Tiingo ingest the premium is quoted on the new q
    and the ranking that picked the leg on the old one, which is why the
    route logs both."""
    wanted = sorted(
        (r for r in ranked if r.best_annualized is not None),
        key=lambda r: -(r.best_annualized or 0.0),
    )[:top_k]
    sigma_by_asset: dict[str, float] = {}
    q_by_asset: dict[str, float] = {}
    price_ids: dict[str, None] = {}
    dividend_ids: dict[str, None] = {}
    for row in wanted:
        try:
            prices, read = load_asof_prices_cited(store, row.asset, as_of)
        except LookupError:
            # It ranked, so a store answering the screen's reads has it; a
            # leg the read cannot find just carries no model premium.
            continue
        price_ids.update(dict.fromkeys(read))
        trailing = trailing_realized_vol(prices).dropna()
        if not trailing.empty:
            sigma_by_asset[row.asset] = float(trailing.iloc[-1])
        dividends = dividend_lookup(store, row.asset, as_of)
        if dividends.snapshot_id is not None:
            dividend_ids[dividends.snapshot_id] = None
        q_by_asset[row.asset] = dividends.lookup(as_of).q

    schedule = build_roll_schedule(
        ranked,
        as_of=as_of,
        notional=notional,
        top_k=top_k,
        sigma_by_asset=sigma_by_asset,
        screen_moneyness_pct=screen_moneyness_pct,
        screen_tenor_weeks=screen_tenor_weeks,
        lookback_years=lookback_years,
        q_by_asset=q_by_asset,
    )
    return QuotedSchedule(schedule, notional, tuple(price_ids), tuple(dividend_ids))


def compute_marked_schedule(
    store: LakeStore,
    ranked: Sequence[RankedAsset],
    *,
    as_of: dt.date,
    notional: float,
    top_k: int,
    screen_moneyness_pct: float,
    screen_tenor_weeks: float,
    lookback_years: float,
) -> MarkedScheduleRun:
    """:func:`compute_roll_schedule`, then marked against the
    ``option_chain_snapshot`` known on ``as_of`` (``marks.mark_schedule``).

    The chain is read after the schedule is built. With no chain known as of
    the date (before the first sweep, or an ``as_of`` that predates it),
    every leg marks ``not_collected``, which is the honest answer."""
    quoted = compute_roll_schedule(
        store,
        ranked,
        as_of=as_of,
        notional=notional,
        top_k=top_k,
        screen_moneyness_pct=screen_moneyness_pct,
        screen_tenor_weeks=screen_tenor_weeks,
        lookback_years=lookback_years,
    )
    try:
        read = store.read_bronze_snapshot_as_of(OPTION_CHAIN_DATASET, as_of)
    except LookupError:
        return MarkedScheduleRun(quoted, mark_schedule(quoted.schedule, pd.DataFrame()), None)
    return MarkedScheduleRun(quoted, mark_schedule(quoted.schedule, read.frame), read.snapshot_id)
