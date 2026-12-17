"""Tests for the roll schedule's per-leg reads
(``research/backtest/roll_schedule_reads.py``).

The route-level tests (``tests/test_api_putlab.py``) pin the served bodies;
these pin what the research functions read: that nothing ingested after
``as_of`` reaches a leg's vol, its q or its marks (``docs/STANDARDS.md`` §a,
``docs/adr/0037``'s future-partition rule), that the result cites the
partitions it read and no other, and what each read costs. Expected values
are built from what each lake was seeded with -- the vol from the seeded
closes, q from the seeded dividends, the marks from the date's own chain --
never read back through the functions under test.
"""

from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from tail_lab.contracts.ohlcv import dataset_id
from tail_lab.contracts.option_chain import DATASET as CHAIN
from tail_lab.contracts.tiingo_eod import DATASET as TIINGO
from tail_lab.lake.store import DeltaLakeStore
from tail_lab.research import dividends
from tail_lab.research.backtest import quote_fills
from tail_lab.research.backtest.marks import mark_schedule
from tail_lab.research.backtest.put_roll import trailing_realized_vol
from tail_lab.research.backtest.ranking import RankedAsset
from tail_lab.research.backtest.roll_schedule import RollSchedule, build_roll_schedule
from tail_lab.research.backtest.roll_schedule_reads import (
    MarkedScheduleRun,
    QuotedSchedule,
    compute_marked_schedule,
    compute_roll_schedule,
)
from tail_lab.transforms.dividend_yield import build_dividend_yields
from tests.test_research_backtest_benchmark import _CountingQueries, _seed_panel

DAY = dt.date(2026, 6, 30)  # a Tuesday
#: An earlier partition: a read one day before ``DAY`` resolves here.
EARLY = DAY - dt.timedelta(days=10)
#: The next day: a partition landing here is the nearest possible future.
NEXT = DAY + dt.timedelta(days=1)
N = 320
PANEL = "optionsdx_quotes_spy"

#: symbol: (rng seed, start, drift, step sd, annual dividend yield). Every
#: name walks its own path and pays its own yield, so no leg's vol or q can
#: stand in for another's.
NAMES: dict[str, tuple[int, float, float, float, float]] = {
    "spy": (11, 100.0, 0.0, 1.0, 0.015),
    "qqq": (23, 300.0, 0.3, 4.0, 0.006),
    "xlf": (37, 40.0, 0.01, 0.9, 0.04),
    "iwm": (31, 200.0, -0.05, 3.5, 0.012),
}
#: Per partition: (closes' seed offset, sessions, yield scale, chain price scale).
PARTITIONS = {EARLY: (100, 300, 0.5, 0.6), DAY: (0, N, 1.0, 1.0), NEXT: (200, N + 15, 2.5, 1.7)}
#: The names the chain sweep collects; ``qqq``'s contracts carry too little
#: open interest to trade, so its leg marks ``illiquid``.
CHAIN_OI = {"spy": 500, "qqq": 2}

SCREEN = {
    "notional": 1000.0,
    "screen_moneyness_pct": 5.0,
    "screen_tenor_weeks": 4.0,
    "lookback_years": 1.0,
}


@pytest.fixture(autouse=True)
def _fresh_memos() -> None:
    # Both are memoised by (lake location, snapshot id); each test's lake is
    # new, but clear anyway so no test leans on another.
    quote_fills._spot_memo.clear()
    dividends._memo.clear()


def _closes(symbol: str, day: dt.date) -> np.ndarray:
    seed, start, drift, sd, _ = NAMES[symbol]
    offset, n, _, _ = PARTITIONS[day]
    # SPY on DAY walks exactly the benchmark tests' SPY (seed 11 from 100, sd
    # 1, floored at 20), so their panel splices onto it.
    rng = np.random.default_rng(seed + offset)
    return np.clip(start + np.cumsum(rng.normal(drift, sd, size=n)), start * 0.2, None)


def _ohlcv(symbol: str, day: dt.date) -> pd.DataFrame:
    closes = _closes(symbol, day)
    return pd.DataFrame(
        {
            "symbol": symbol.upper(),
            "trade_date": pd.date_range(end=day, periods=len(closes), freq="B"),
            "open": closes,
            "high": closes * 1.002,
            "low": closes * 0.998,
            "close": closes,
            "volume": np.full(len(closes), 1_000_000, dtype=int),
            "adj_close": closes,
        }
    )


def _seed_ohlcv(store: DeltaLakeStore, symbol: str, day: dt.date) -> None:
    store.write_bronze(dataset_id(symbol), day, _ohlcv(symbol, day))


def _tiingo(day: dt.date) -> pd.DataFrame:
    """Quarterly payers at a flat close of 100, each at its own yield, scaled
    per partition. ``xlf`` also goes ex a special dividend on the
    partition's own last session, so its q on that date differs from the
    day before and the week before: a q read at any earlier date shows."""
    scale = PARTITIONS[day][2]
    n = 1300
    dates = pd.bdate_range(end=day, periods=n)
    frames = []
    for symbol, (*_, annual_yield) in NAMES.items():
        frame = pd.DataFrame(
            {
                "symbol": symbol,
                "trade_date": dates,
                "close": 100.0,
                "adj_close": 100.0,
                "div_cash": 0.0,
                "split_factor": 1.0,
            }
        )
        frame.loc[np.arange(30, n, 63), "div_cash"] = 100.0 * annual_yield * scale / 4
        if symbol == "xlf":
            frame.loc[n - 1, "div_cash"] = 100.0 * annual_yield * scale
        frames.append(frame)
    return pd.concat(frames, ignore_index=True)


def _chain_frame(day: dt.date) -> pd.DataFrame:
    """Weekly expiries one to nine weeks out, strikes 70-100% of spot, priced
    by the partition's own scale."""
    k = PARTITIONS[day][3]
    rows = []
    for symbol, oi in CHAIN_OI.items():
        spot = float(_closes(symbol, day)[-1])
        for weeks in range(1, 10):
            for pct in range(70, 101):
                mid = k * spot * 0.002 * (1 + (pct - 70) / 6) * weeks**0.5
                rows.append(
                    {
                        "underlying": symbol.upper(),
                        "quote_date": pd.Timestamp(day),
                        "expiration": pd.Timestamp(day + dt.timedelta(weeks=weeks)),
                        "strike": round(spot * pct / 100, 2),
                        "bid": mid * 0.97,
                        "ask": mid * 1.03,
                        "volume": 5,
                        "open_interest": oi,
                        "spot": spot,
                        "iv": 0.25,
                        "delta": -0.1,
                        "theo": None,
                    }
                )
    return pd.DataFrame(rows)


def _seed_chain(store: DeltaLakeStore, day: dt.date) -> None:
    store.write_bronze(CHAIN, day, _chain_frame(day))


def _seed_day(
    store: DeltaLakeStore,
    day: dt.date,
    *,
    tiingo: bool = True,
    chain: bool = True,
    names: tuple[str, ...] = tuple(NAMES),
) -> None:
    for symbol in names:
        _seed_ohlcv(store, symbol, day)
    if tiingo:
        store.write_bronze(TIINGO, day, _tiingo(day))
    if chain:
        _seed_chain(store, day)
    if day == DAY and "spy" in names:
        _seed_panel(store, day, n=N)


def _ranked(asset: str, best: float | None, *, spot: float = 100.0) -> RankedAsset:
    return RankedAsset(
        asset=asset,
        name=f"{asset.upper()} fund",
        spot=spot,
        downside_beta=1.0,
        co_skewness=-0.5,
        co_kurtosis=3.0,
        tail_beta=1.0,
        downside_capture=1.0,
        vol_beta=-1.0,
        fragility_score=0.5,
        roi_on_premium=-0.4,
        annualized_return=-0.1,
        verdict="failed",
        hit_rate=0.05,
        biggest_payoff_mult=2.0,
        n_cycles=50,
        priced_from="model",
        best_annualized=best,
        best_moneyness_pct=5.0,
        best_tenor_weeks=4.0,
        best_roi_on_premium=None if best is None else best * 3,
        best_hit_rate=0.07,
        best_biggest_payoff_mult=3.0,
        best_n_cycles=52,
        best_verdict="confirmed",
    )


#: The ranking the schedule is built from, out of return order: the top four
#: are ``spy``, ``qqq``, ``xlf`` and ``zzz`` (no data anywhere); ``iwm`` is
#: fifth and ``dia`` unscored, so neither is ever read.
def _ranking() -> list[RankedAsset]:
    return [
        _ranked("xlf", 0.1, spot=40.0),
        _ranked("spy", 0.4),
        _ranked("zzz", 0.05),
        _ranked("qqq", 0.3, spot=300.0),
        _ranked("iwm", 0.01, spot=200.0),
        _ranked("dia", None),
    ]


TOP_K = 4
LEGS = ("spy", "qqq", "xlf")  # the legs with data, in rank order


def _expected_schedule(day: dt.date, as_of: dt.date) -> RollSchedule:
    """The schedule as of ``as_of`` built from what ``day``'s partitions were
    seeded with: each leg's vol from its seeded closes, its q from the seeded
    dividends, with no lake read at all."""
    yields = build_dividend_yields(_tiingo(day).drop(columns="adj_close"))
    sigma: dict[str, float] = {}
    q: dict[str, float] = {}
    for symbol in LEGS:
        closes = pd.Series(_closes(symbol, day))
        sigma[symbol] = float(trailing_realized_vol(closes).dropna().iloc[-1])
        q[symbol] = yields[symbol].at(as_of).q
    return build_roll_schedule(
        _ranking(),
        as_of=as_of,
        top_k=TOP_K,
        sigma_by_asset=sigma,
        q_by_asset=q,
        notional=SCREEN["notional"],
        screen_moneyness_pct=SCREEN["screen_moneyness_pct"],
        screen_tenor_weeks=SCREEN["screen_tenor_weeks"],
        lookback_years=SCREEN["lookback_years"],
    )


def _quoted(store: DeltaLakeStore, as_of: dt.date, top_k: int = TOP_K) -> QuotedSchedule:
    return compute_roll_schedule(store, _ranking(), as_of=as_of, top_k=top_k, **SCREEN)


def _marked(store: DeltaLakeStore, as_of: dt.date, top_k: int = TOP_K) -> MarkedScheduleRun:
    return compute_marked_schedule(store, _quoted(store, as_of, top_k))


def _ids(store: DeltaLakeStore, day: dt.date) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What a schedule over ``_ranking()`` read as of ``day`` must cite:
    each leg's OHLCV in leg order (SPY's panel after SPY), then the Tiingo
    snapshot."""
    prices: list[str] = []
    for symbol in ("spy", "qqq", "xlf"):
        prices.append(store.bronze_snapshot_id(dataset_id(symbol), day))
        if symbol == "spy":
            prices.append(store.bronze_snapshot_id(PANEL, day))
    return tuple(prices), (store.bronze_snapshot_id(TIINGO, day),)


# --- what the legs are quoted from --------------------------------------------


def test_each_leg_is_quoted_on_its_own_vol_and_yield(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed_day(store, DAY)
    with caplog.at_level(logging.INFO, logger="tail_lab.research.backtest.quote_fills"):
        got = _quoted(store, DAY)

    expected = _expected_schedule(DAY, DAY)
    assert got.schedule == expected
    assert [leg.asset for leg in got.schedule.legs] == ["spy", "qqq", "xlf", "zzz"]
    premiums = [leg.model_premium for leg in got.schedule.legs]
    assert all(p is not None and p > 0 for p in premiums[:3])
    # A leg the read cannot find carries no model premium, not a guessed one.
    assert premiums[3] is None
    assert (got.price_snapshot_ids, got.dividend_snapshot_ids) == _ids(store, DAY)
    assert got.snapshot_ids == got.price_snapshot_ids + got.dividend_snapshot_ids
    # SPY's vol was read through the splicing reader: its panel prehistory
    # was spliced on, not merely consulted.
    assert any("price_prehistory.spliced symbol=spy" in r.getMessage() for r in caplog.records)


def test_the_yields_and_vols_differ_by_leg_so_a_swap_would_show() -> None:
    """Guards the fixtures: if two legs shared a vol or a yield, quoting one
    leg on another's would pass every test here."""
    yields = build_dividend_yields(_tiingo(DAY).drop(columns="adj_close"))
    qs = [yields[s].at(DAY).q for s in LEGS]
    sigmas = [float(trailing_realized_vol(pd.Series(_closes(s, DAY))).iloc[-1]) for s in LEGS]
    assert len(set(qs)) == len(LEGS) and len(set(sigmas)) == len(LEGS)
    # ...and a leg's q depends on the date it is read at, so a lookup dated
    # before as_of would show.
    xlf = yields["xlf"]
    for earlier in (DAY - dt.timedelta(days=1), DAY - dt.timedelta(days=7)):
        assert xlf.at(earlier).q != xlf.at(DAY).q, earlier


def test_no_dividend_snapshot_quotes_at_q_zero_and_cites_none(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed_day(store, DAY, tiingo=False)
    got = _quoted(store, DAY)
    assert got.dividend_snapshot_ids == ()
    zero_q = build_roll_schedule(
        _ranking(),
        as_of=DAY,
        top_k=TOP_K,
        sigma_by_asset={
            s: float(trailing_realized_vol(pd.Series(_closes(s, DAY))).iloc[-1]) for s in LEGS
        },
        notional=SCREEN["notional"],
        screen_moneyness_pct=SCREEN["screen_moneyness_pct"],
        screen_tenor_weeks=SCREEN["screen_tenor_weeks"],
        lookback_years=SCREEN["lookback_years"],
    )
    assert got.schedule == zero_q
    assert got.log_fields(code_sha="x")["premium_dividend_snapshot"] is None
    assert got.log_fields(code_sha="x")["snapshots"] == ";".join(got.price_snapshot_ids)


def test_a_leg_too_short_for_a_vol_is_read_and_cited_but_not_priced(tmp_path: Path) -> None:
    """Five sessions give no trailing vol (``REALIZED_VOL_WINDOW`` is 20): the
    leg carries no model premium, its q is still read, and both reads are
    cited."""
    store = DeltaLakeStore(tmp_path)
    store.write_bronze(dataset_id("xlf"), DAY, _ohlcv("xlf", DAY).tail(5))
    store.write_bronze(TIINGO, DAY, _tiingo(DAY))
    got = compute_roll_schedule(
        store, [_ranked("xlf", 0.1, spot=40.0)], as_of=DAY, top_k=1, **SCREEN
    )
    assert got.schedule.legs[0].model_premium is None
    assert got.price_snapshot_ids == (store.bronze_snapshot_id(dataset_id("xlf"), DAY),)
    assert got.dividend_snapshot_ids == (store.bronze_snapshot_id(TIINGO, DAY),)


def test_only_the_top_k_legs_are_read(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed_day(store, DAY)
    got = _quoted(store, DAY, top_k=1)
    assert [leg.asset for leg in got.schedule.legs] == ["spy"]
    assert got.price_snapshot_ids == (
        store.bronze_snapshot_id(dataset_id("spy"), DAY),
        store.bronze_snapshot_id(PANEL, DAY),
    )
    # No leg at all: nothing read, nothing cited.
    empty = compute_roll_schedule(store, [_ranked("dia", None)], as_of=DAY, top_k=3, **SCREEN)
    assert (empty.schedule.legs, empty.snapshot_ids) == ([], ())
    # ...and the log line says so by leaving both fields out.
    fields = empty.log_fields(code_sha="x")
    assert (fields["premium_dividend_snapshot"], fields["snapshots"]) == (None, None)


# --- ADR 0037's future-partition rule -----------------------------------------


def test_a_partition_ingested_after_as_of_never_reaches_a_leg(tmp_path: Path) -> None:
    """The next day's OHLCV, Tiingo and panel change every leg's vol and q,
    and the earlier partition differs too, so a read one day either side of
    ``as_of`` (or at the end of time) quotes different premiums. The truth is
    built from what ``DAY`` was seeded with."""
    store = DeltaLakeStore(tmp_path)
    for day in (EARLY, DAY, NEXT):
        _seed_day(store, day)

    got = _quoted(store, DAY)

    assert got.schedule == _expected_schedule(DAY, DAY)
    assert (got.price_snapshot_ids, got.dividend_snapshot_ids) == _ids(store, DAY)
    # Both other partitions do change the answer, so the test can fail.
    for day in (EARLY, NEXT):
        other = _expected_schedule(day, DAY)
        for ours, theirs in zip(got.schedule.legs[:3], other.legs[:3], strict=True):
            assert ours.model_premium != theirs.model_premium, (day, ours.asset)
    later = _quoted(store, NEXT)
    assert later.schedule == _expected_schedule(NEXT, NEXT)


def test_the_vol_and_the_yield_are_each_read_as_of(tmp_path: Path) -> None:
    """Each read on its own: only the OHLCV moves on the next day in one
    lake, only Tiingo in the other, so a read past ``as_of`` in either one
    shows."""
    for moved in ("ohlcv", "tiingo"):
        store = DeltaLakeStore(tmp_path / moved)
        _seed_day(store, DAY)
        if moved == "ohlcv":
            _seed_day(store, NEXT, tiingo=False, chain=False)
        else:
            store.write_bronze(TIINGO, NEXT, _tiingo(NEXT))
        assert _quoted(store, DAY).schedule == _expected_schedule(DAY, DAY), moved


def test_the_chain_is_read_as_of(tmp_path: Path) -> None:
    """The marks come from ``DAY``'s chain, which quotes ``spy`` and refuses
    ``qqq`` as illiquid; the earlier and the next day's chains price the same
    contracts differently, so reading either one shows."""
    store = DeltaLakeStore(tmp_path)
    for day in (EARLY, DAY, NEXT):
        _seed_day(store, day)
    truth = DeltaLakeStore(tmp_path / "chain_only")
    _seed_chain(truth, DAY)

    got = _marked(store, DAY)

    chain = truth.read_bronze_as_of(CHAIN, DAY)
    assert got.marked == mark_schedule(_expected_schedule(DAY, DAY), chain)
    assert [leg.quote_status for leg in got.marked.legs] == [
        "quoted",
        "illiquid",
        "not_collected",
        "not_collected",
    ]
    assert got.marked.quote_session == DAY
    assert got.chain_snapshot_id == store.bronze_snapshot_id(CHAIN, DAY)
    assert got.quoted == _quoted(store, DAY)
    for day in (EARLY, NEXT):
        other = DeltaLakeStore(tmp_path / f"chain_{day}")
        _seed_chain(other, day)
        moved = mark_schedule(_expected_schedule(DAY, DAY), other.read_bronze_as_of(CHAIN, day))
        assert moved.legs[0].market_ask != got.marked.legs[0].market_ask


def test_a_chain_known_only_later_marks_nothing(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed_day(store, DAY, chain=False)
    _seed_chain(store, NEXT)
    got = _marked(store, DAY)
    assert got.chain_snapshot_id is None
    assert got.marked.quote_session is None
    assert {leg.quote_status for leg in got.marked.legs} == {"not_collected"}
    # The later chain would quote spy.
    assert _marked(store, NEXT).marked.quoted_legs == 1


def test_a_leg_known_only_later_carries_no_premium(tmp_path: Path) -> None:
    """``xlf``'s prices and every name's yields land only after ``as_of``."""
    store = DeltaLakeStore(tmp_path)
    _seed_day(store, DAY, tiingo=False, names=("spy", "qqq"))
    _seed_day(store, NEXT, names=("xlf",))
    got = _quoted(store, DAY)
    assert {leg.asset: leg.model_premium is None for leg in got.schedule.legs} == {
        "spy": False,
        "qqq": False,
        "xlf": True,
        "zzz": True,
    }
    assert got.dividend_snapshot_ids == ()
    assert all(f"@{DAY.isoformat()}#" in s for s in got.price_snapshot_ids)


# --- the ids are the reads' own ---------------------------------------------


def test_an_ingest_during_a_read_does_not_change_what_is_cited(tmp_path: Path) -> None:
    """Each read sees a newer partition land while it runs (resolve TTL zero,
    as when the store's 45 s window expires): the leg's OHLCV during its
    partition read, Tiingo during its frame read, the chain during its read.
    The schedule is quoted and marked from what was read, so it must cite
    that and equal a lake the ingest never reached; a second lookup would
    name the newer partitions."""
    later = DAY + dt.timedelta(days=2)
    landed: list[str] = []

    class Racing(DeltaLakeStore):
        _RESOLVE_TTL_S = 0.0

        def _read_bronze_partition(self, table_uri: str, snapshot_date: dt.date) -> pd.DataFrame:
            frame = super()._read_bronze_partition(table_uri, snapshot_date)
            uri = table_uri.rstrip("/")
            if uri.endswith(dataset_id("spy")) and "ohlcv" not in landed:
                landed.append("ohlcv")
                self.write_bronze(dataset_id("spy"), later, _ohlcv("spy", NEXT))
            elif uri.endswith(CHAIN) and "chain" not in landed:
                landed.append("chain")
                self.write_bronze(CHAIN, later, _chain_frame(NEXT))
            return frame

        def read_bronze_columns_as_of(
            self, dataset: str, as_of: dt.date, columns: list[str]
        ) -> pd.DataFrame:
            frame = super().read_bronze_columns_as_of(dataset, as_of, columns)
            if dataset == TIINGO and "tiingo" not in landed:
                landed.append("tiingo")
                self.write_bronze(TIINGO, later, _tiingo(NEXT))
            return frame

    truth = DeltaLakeStore(tmp_path / "truth")
    _seed_day(truth, DAY)
    racing = Racing(tmp_path / "racing")
    _seed_day(racing, DAY)

    # One leg, so every read happens once and the race lands between a read
    # and anything that could look its id up again.
    got = _marked(racing, later, top_k=1)

    assert landed == ["ohlcv", "tiingo", "chain"]
    dividends._memo.clear()
    want = _marked(truth, later, top_k=1)
    assert (got.quoted.schedule, got.marked) == (want.quoted.schedule, want.marked)
    cited = (*got.quoted.snapshot_ids, got.chain_snapshot_id)
    assert cited == (*want.quoted.snapshot_ids, want.chain_snapshot_id)
    assert all(f"@{DAY.isoformat()}#" in str(s) for s in cited), cited
    assert got.quoted.log_fields(code_sha="x")["premium_dividend_snapshot"] == (
        truth.bronze_snapshot_id(TIINGO, DAY)
    )
    # The race happened: a lookup now finds the newer partitions.
    for dataset in (dataset_id("spy"), TIINGO, CHAIN):
        assert f"@{later.isoformat()}#" in racing.bronze_snapshot_id(dataset, later), dataset


# --- the log lines ------------------------------------------------------------


def test_the_log_fields_are_the_routes_line(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed_day(store, DAY)
    got = _marked(store, DAY)
    schedule = got.quoted.schedule
    assert list(got.quoted.log_fields(code_sha="abc1234").items()) == [
        ("premium_dividend_snapshot", store.bronze_snapshot_id(TIINGO, DAY)),
        ("as_of", DAY),
        ("moneyness_pct", 5.0),
        ("tenor_weeks", 4.0),
        ("years", 1.0),
        ("notional", 1000.0),
        ("code_sha", "abc1234"),
        ("schedule_id", schedule.schedule_id),
        ("n_legs", 4),
        ("snapshots", ";".join(got.quoted.snapshot_ids)),
    ]
    assert list(got.log_fields().items()) == [
        ("as_of", DAY),
        ("schedule_id", schedule.schedule_id),
        ("legs", 4),
        ("quoted", 1),
        ("quote_session", DAY),
        ("chain_snapshot", store.bronze_snapshot_id(CHAIN, DAY)),
    ]


def test_two_dividend_bases_are_both_logged() -> None:
    schedule = build_roll_schedule([], as_of=DAY, notional=1.0, top_k=1, sigma_by_asset={})
    quoted = QuotedSchedule(schedule, 1.0, (), ("tiingo_eod@a#1", "tiingo_eod@b#2"))
    assert quoted.log_fields(code_sha="x")["premium_dividend_snapshot"] == (
        "tiingo_eod@a#1;tiingo_eod@b#2"
    )


# --- what the reads cost --------------------------------------------------------


class _CountingReads(_CountingQueries):
    """Also counts the projected reads (``dividends._read``'s frame)."""

    def read_bronze_columns_as_of(
        self, dataset: str, as_of: dt.date, columns: list[str]
    ) -> pd.DataFrame:
        self.calls["columns"] += 1
        return super().read_bronze_columns_as_of(dataset, as_of, columns)


_COUNTED = ("open", "add_actions", "partition", "relation", "query", "columns")
#: Per marked-schedule call (three legs with data, one without), cold then
#: warm, keyed by (Tiingo in the lake, chain in the lake): ``_COUNTED`` in
#: order.
_COSTS = {
    (True, True): [(9, 9, 4, 1, 1, 1), (2, 2, 0, 0, 0, 0)],
    (True, False): [(9, 9, 3, 1, 1, 1), (3, 3, 0, 0, 0, 0)],
    (False, True): [(11, 11, 4, 1, 1, 0), (5, 5, 0, 0, 0, 0)],
    (False, False): [(11, 11, 3, 1, 1, 0), (6, 6, 0, 0, 0, 0)],
}
#: The same, measured on e1186c4's route bodies after the ranking (the
#: per-leg ``load_asof_series`` and ``dividend_lookup``,
#: ``dividend_snapshot_id`` for the log, ``build_roll_schedule``, then
#: ``read_bronze_as_of`` on the chain and ``mark_schedule``). With no Tiingo
#: snapshot the log's second lookup re-ran the failed resolve: one more open
#: per call. Every count above is equal or lower.
_BASE_COSTS = {
    (True, True): [(9, 9, 4, 1, 1, 1), (2, 2, 0, 0, 0, 0)],
    (True, False): [(9, 9, 3, 1, 1, 1), (3, 3, 0, 0, 0, 0)],
    (False, True): [(12, 12, 4, 1, 1, 0), (6, 6, 0, 0, 0, 0)],
    (False, False): [(12, 12, 3, 1, 1, 0), (7, 7, 0, 0, 0, 0)],
}


def test_the_costs_pinned_are_no_higher_than_before_the_move() -> None:
    assert _COSTS.keys() == _BASE_COSTS.keys()
    for key, runs in _COSTS.items():
        for got, base in zip(runs, _BASE_COSTS[key], strict=True):
            assert all(g <= b for g, b in zip(got, base, strict=True)), (key, got, base)


@pytest.mark.parametrize(("tiingo", "chain"), list(_COSTS))
def test_citing_the_reads_costs_no_extra_lake_call(
    tmp_path: Path, tiingo: bool, chain: bool
) -> None:
    store = _CountingReads(tmp_path)
    _seed_day(store, DAY, tiingo=tiingo, chain=chain)
    costs = []
    for _ in range(2):
        store.calls.clear()
        run = _marked(store, DAY)
        costs.append(tuple(store.calls[k] for k in _COUNTED))
    assert costs == _COSTS[(tiingo, chain)]
    assert len(run.quoted.snapshot_ids) + (run.chain_snapshot_id is not None) == 4 + tiingo + chain
