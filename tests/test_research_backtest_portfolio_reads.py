"""Tests for the Portfolio's reads (``docs/adr/0037`` batch 6.6).

``portfolio.compute_portfolio`` reads the VIX (through the regime timeline),
each leg's OHLCV and optionsDX panel (``put_roll.load_asof_prices_cited``) and
each leg's ``tiingo_eod`` (``dividends.dividend_lookup``), then blends the
legs with the pure ``portfolio.run_portfolio``. These pin what it reads: that
nothing ingested after ``as_of`` reaches the answer (``docs/STANDARDS.md``
§a, ADR 0037's future-partition rule), that each read is on ``as_of`` itself,
that the run cites the partitions it read and no other (also when an ingest
lands during a read, or between two legs' reads), the log fields the route
writes, and what the reads cost against 8ed8bf7's route body. Expected
answers are built from the seeded frames through the pure functions, never
read back through the function under test.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest
from deltalake import DeltaTable

from tail_lab.contracts.ohlcv import dataset_id
from tail_lab.contracts.tiingo_eod import DATASET as TIINGO
from tail_lab.lake.store import DataNotKnown, DeltaLakeStore
from tail_lab.research import dividends
from tail_lab.research.backtest import quote_fills
from tail_lab.research.backtest.portfolio import (
    PortfolioLeg,
    PortfolioRun,
    compute_portfolio,
    run_portfolio,
)
from tail_lab.research.backtest.put_roll import (
    PricingBasis,
    PutBacktestResult,
    run_put_roll,
    trailing_realized_vol,
)
from tail_lab.research.backtest.strike_rule import ByMoneyness
from tail_lab.research.regimes.timeline import label_vix_series
from tail_lab.transforms.dividend_yield import build_dividend_yields

VIX = "vix"
SPY = dataset_id("spy")
TSLA = dataset_id("tsla")
PANEL = "optionsdx_quotes_spy"
DAY = dt.date(2026, 6, 30)  # a Tuesday
#: An earlier partition: a read one day before ``DAY`` resolves here.
EARLY = DAY - dt.timedelta(days=10)
#: The next day: a partition landing here is the nearest possible future.
NEXT = DAY + dt.timedelta(days=1)
#: Per partition: a scale on each OHLCV path's drift after its seam, on the
#: panel's earlier sessions, on every dividend and on the VIX, so a read of
#: any other partition shows in the answer.
SCALE = {EARLY: 0.8, DAY: 1.0, NEXT: 1.5}
#: OHLCV's first session; the panel's own sessions start 200 before it, and
#: share the first ``SEAM`` with it.
START = pd.Timestamp("2025-05-01")
SEAM = 40
PRE = pd.bdate_range(end=START - pd.Timedelta(days=1), periods=200)
#: Two years: the window reaches back past OHLCV into the panel's sessions,
#: so the splice moves the answer.
YEARS = 2.0
LEGS = [
    PortfolioLeg(asset="spy", moneyness_pct=5.0, tenor_weeks=4.0, weight=1.0),
    PortfolioLeg(asset="tsla", moneyness_pct=10.0, tenor_weeks=2.0, weight=3.0),
]
NOTIONAL = 10_000.0


@pytest.fixture(autouse=True)
def _fresh_memos() -> None:
    # Memoised by (lake location, snapshot id); each test's lake is new, but
    # clear anyway so no test leans on another.
    dividends._memo.clear()
    quote_fills._spot_memo.clear()


def _ohlcv_closes(symbol: str, day: dt.date) -> np.ndarray:
    """A path whose first ``SEAM`` sessions are the same in every partition
    (so any panel partition's seam matches any OHLCV partition) and whose
    drift after them is scaled by the partition."""
    days, k = pd.bdate_range(START, day), SCALE[day]
    rng = np.random.default_rng(1 if symbol == "spy" else 2)
    sigma = 0.01 if symbol == "spy" else 0.03
    drift = np.where(np.arange(len(days)) < SEAM, 0.0003, 0.0003 + 0.002 * k)
    return 400.0 * np.cumprod(1 + rng.normal(0.0, sigma, len(days)) + drift)


def _ohlcv(symbol: str) -> Callable[[dt.date], pd.DataFrame]:
    def frame(day: dt.date) -> pd.DataFrame:
        days, closes = pd.bdate_range(START, day), _ohlcv_closes(symbol, day)
        return pd.DataFrame(
            {
                "symbol": symbol.upper(),
                "trade_date": days,
                "open": closes,
                "high": closes * 1.003,
                "low": closes * 0.997,
                "close": closes,
                "volume": np.full(len(days), 1_000_000, dtype=int),
                "adj_close": closes,
            }
        )

    return frame


def _panel_spot(day: dt.date) -> pd.Series:
    """The panel's own sessions: 200 before OHLCV, wandering by the
    partition's scale, then OHLCV's first ``SEAM`` closes exactly (a basis of
    1, so the splice adds the earlier sessions unchanged)."""
    k = SCALE[day]
    seam = _ohlcv_closes("spy", DAY)[:SEAM]
    earlier = seam[0] * (1 + 0.05 * k * np.sin(np.arange(len(PRE)) / 9.0))
    return pd.Series(np.r_[earlier, seam], index=PRE.append(pd.bdate_range(START, periods=SEAM)))


def _panel(day: dt.date) -> pd.DataFrame:
    spot = _panel_spot(day)
    return pd.DataFrame(
        {
            "underlying": "SPY",
            "quote_date": spot.index,
            "expiration": spot.index + pd.Timedelta(days=28),
            "strike": spot.to_numpy() * 0.9,
            "bid": 1.2,
            "ask": 1.3,
            "volume": 500,
            "spot": spot.to_numpy(),
            "iv": 0.28,
            "delta": -0.32,
            "vega": 0.15,
            "theta": -12.0,
        }
    )


def _tiingo(day: dt.date) -> pd.DataFrame:
    """SPY and TSLA at a flat close, each paying a quarterly dividend scaled
    by the partition and differing quarter to quarter, so q moves."""
    days, k = pd.bdate_range(START - pd.Timedelta(days=800), day), SCALE[day]
    frames = []
    for i, symbol in enumerate(("spy", "tsla")):
        div = np.zeros(len(days))
        paid = np.arange(30, len(days), 63)
        div[paid] = (1.0 + 0.4 * (np.arange(len(paid)) % 4) + i) * k
        frames.append(
            pd.DataFrame(
                {
                    "symbol": symbol,
                    "trade_date": days,
                    "close": 100.0,
                    "adj_close": 100.0,
                    "div_cash": div,
                    "split_factor": 1.0,
                }
            )
        )
    return pd.concat(frames, ignore_index=True)


def _vix(day: dt.date) -> pd.DataFrame:
    """Every session from the panel's first, scaled by the partition, except
    NEXT's, which starts a week before its date: no roll is entered inside
    it, so every verdict as of NEXT reads ``untested`` (the VIX moves only
    the verdicts, which a scale alone need not flip)."""
    first = PRE[0] if day != NEXT else pd.Timestamp(day - dt.timedelta(days=7))
    days, k = pd.bdate_range(first, day), SCALE[day]
    return pd.DataFrame(
        {"date": days, "close": 14.0 + 6.0 * k + 12.0 * np.sin(np.arange(len(days)) / 40.0) ** 2}
    )


FRAMES: dict[str, Callable[[dt.date], pd.DataFrame]] = {
    VIX: _vix,
    SPY: _ohlcv("spy"),
    TSLA: _ohlcv("tsla"),
    PANEL: _panel,
    TIINGO: _tiingo,
}


def _seed(store: DeltaLakeStore, day: dt.date, datasets: tuple[str, ...] = tuple(FRAMES)) -> None:
    for dataset in datasets:
        store.write_bronze(dataset, day, FRAMES[dataset](day))


def _lake(tmp_path: Path, *days: dt.date, name: str = "lake") -> DeltaLakeStore:
    store = DeltaLakeStore(tmp_path / name)
    for day in days:
        _seed(store, day)
    return store


def _run(
    store: DeltaLakeStore, as_of: dt.date = DAY, legs: list[PortfolioLeg] = LEGS
) -> PortfolioRun:
    return compute_portfolio(store, legs=legs, as_of=as_of, notional=NOTIONAL, years=YEARS)


def _answer(run: PortfolioRun) -> str:
    """The result without its citations, which the id assertions check."""
    return run.result.model_copy(update={"snapshot_ids": []}).model_dump_json()


def _ids(run: PortfolioRun) -> dict[str, tuple[str, ...]]:
    return {
        VIX: (run.vix_snapshot_id,),
        "prices": run.price_snapshot_ids,
        TIINGO: run.dividend_snapshot_ids,
    }


def _partition_ids(store: DeltaLakeStore, day: dt.date) -> dict[str, tuple[str, ...]]:
    """What a run as of ``day`` on a lake holding only ``day``'s partitions
    must cite, in read order."""
    return {
        VIX: (store.bronze_snapshot_id(VIX, day),),
        "prices": tuple(store.bronze_snapshot_id(d, day) for d in (SPY, PANEL, TSLA)),
        TIINGO: (store.bronze_snapshot_id(TIINGO, day),),
    }


# --- expected answers, from the seeded frames ------------------------------------


def _prices(symbol: str, day: dt.date, panel_day: dt.date | None) -> pd.Series:
    """The OHLCV closes of ``day``'s partition, with ``panel_day``'s panel
    sessions before them (``None``: no panel)."""
    closes = pd.Series(
        _ohlcv_closes(symbol, day), index=pd.bdate_range(START, day), name=symbol.upper()
    )
    if panel_day is None:
        return closes
    spot = _panel_spot(panel_day)
    spliced = pd.concat([spot.loc[spot.index < closes.index[0]], closes])
    spliced.name = closes.name
    return spliced


def _expected(day: dt.date, *, panel_day: dt.date | None = None) -> str:
    """The run as of ``day`` from ``day``'s frames, through the pure
    ``run_put_roll`` and ``run_portfolio``."""
    timeline = label_vix_series(
        _vix(day).set_index(pd.DatetimeIndex(_vix(day)["date"]))["close"].rename("close")
    )
    yields = build_dividend_yields(_tiingo(day).drop(columns=["adj_close"]))
    rolled: list[tuple[PortfolioLeg, PutBacktestResult]] = []
    for leg in LEGS:
        prices = _prices(leg.asset, day, panel_day if leg.asset == "spy" else None)
        unit = run_put_roll(
            prices,
            trailing_realized_vol(prices),
            asset=leg.asset,
            as_of=day,
            notional=1.0,
            rule=ByMoneyness(leg.moneyness_pct),
            tenor_weeks=leg.tenor_weeks,
            lookback_years=YEARS,
            basis=PricingBasis(dividends=yields[leg.asset].at),
        )
        rolled.append((leg, unit))
    result = run_portfolio(
        rolled,
        timeline,
        as_of=day,
        budget=NOTIONAL,
        total_weight=sum(leg.weight for leg in LEGS),
        years=YEARS,
        snapshot_ids=[],
    )
    return result.model_dump_json()


def test_the_run_answers_from_the_dates_own_frames(tmp_path: Path) -> None:
    store = _lake(tmp_path, EARLY, DAY, NEXT)
    run = _run(store)
    assert _answer(run) == _expected(DAY, panel_day=DAY)
    assert run.result.snapshot_ids == [
        run.vix_snapshot_id,
        *run.price_snapshot_ids,
        *run.dividend_snapshot_ids,
    ]


def test_the_fixture_tells_every_partition_apart(tmp_path: Path) -> None:
    """Each partition's frames differ from every other's, the panel's
    sessions move the answer, and so does the dividend, so a read of the
    wrong partition, or no splice, or no q, shows in the answer."""
    for name, frame in FRAMES.items():
        a, b, c = (frame(d) for d in (EARLY, DAY, NEXT))
        assert not a.equals(b.iloc[: len(a)]) and not b.equals(c.iloc[: len(b)]), name
    assert _expected(DAY, panel_day=DAY) != _expected(DAY)
    assert _expected(DAY, panel_day=DAY) != _expected(DAY, panel_day=NEXT)
    store = _lake(tmp_path, DAY)
    no_q = DeltaLakeStore(tmp_path / "no_q")
    _seed(no_q, DAY, (VIX, SPY, TSLA, PANEL))
    assert _answer(_run(store)) != _answer(_run(no_q))


# --- point-in-time ------------------------------------------------------------------


def test_every_read_is_on_as_of_itself(tmp_path: Path) -> None:
    """Partitions on either side of DAY change nothing as of DAY: the answer
    and its citations are a DAY-only lake's, and each id names DAY's
    partition. A read a day early would find EARLY (a DAY-only lake has
    none); a day late, or at ``date.max``, NEXT."""
    got = _run(_lake(tmp_path, EARLY, DAY, NEXT, name="all"))
    day_only = _lake(tmp_path, DAY, name="day")
    want = _run(day_only)
    assert _answer(got) == _answer(want)
    assert _ids(got) == _ids(want) == _partition_ids(day_only, DAY)


@pytest.mark.parametrize("dataset", list(FRAMES))
def test_a_partition_ingested_after_as_of_never_reaches_the_answer(
    tmp_path: Path, dataset: str
) -> None:
    """A next-day partition of one dataset, on its own, changes the answer as
    of the next day -- so the run reads it -- and does not reach the answer
    as of DAY (ADR 0037's future-partition rule)."""
    store = _lake(tmp_path, DAY, name="later")
    store.write_bronze(dataset, NEXT, FRAMES[dataset](NEXT))
    day_only = _lake(tmp_path, DAY, name="day")
    assert _answer(_run(store)) == _answer(_run(day_only))
    assert _ids(_run(store)) == _ids(_run(day_only))
    seen = _run(store, NEXT)
    assert _answer(seen) != _answer(_run(day_only, NEXT))
    cited = {i for ids in _ids(seen).values() for i in ids}
    assert store.bronze_snapshot_id(dataset, NEXT) in cited


def test_no_vix_is_not_known(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed(store, DAY, (SPY, TSLA, PANEL, TIINGO))
    with pytest.raises(DataNotKnown, match="no VIX"):
        _run(store)


# --- what is cited ------------------------------------------------------------------


def test_a_skipped_leg_cites_nothing_it_read(tmp_path: Path) -> None:
    """A leg whose OHLCV is read but whose window is too short for a roll is
    skipped; its partition is not cited, and the request's leg count is still
    what the log says."""
    store = _lake(tmp_path, DAY)
    short = dataset_id("qqq")
    store.write_bronze(short, DAY, _ohlcv("spy")(DAY).iloc[-5:].assign(symbol="QQQ"))
    legs = [*LEGS, PortfolioLeg(asset="qqq", moneyness_pct=5.0, tenor_weeks=4.0, weight=1.0)]
    run = _run(store, legs=legs)
    assert store.bronze_snapshot_id(short, DAY) not in run.result.snapshot_ids
    assert run.price_snapshot_ids == _partition_ids(store, DAY)["prices"]
    assert [leg.asset for leg in run.result.legs] == ["spy", "tsla"]
    assert run.n_legs == 3
    # Each share is of the weight asked for, the skipped leg's 1 of 5
    # included, so the scored legs deploy 4/5 of the notional.
    assert run.result.total_premium == pytest.approx(NOTIONAL * 4 / 5)
    assert [leg.weight for leg in run.result.legs] == pytest.approx([1 / 5, 3 / 5])


def test_without_tiingo_no_dividend_is_cited(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed(store, DAY, (VIX, SPY, TSLA, PANEL))
    run = _run(store)
    assert run.dividend_snapshot_ids == ()
    assert not any(s.startswith(f"{TIINGO}@") for s in run.result.snapshot_ids)
    assert run.log_fields(code_sha="abc1234")["dividend_snapshot"] is None


def test_a_leg_seen_twice_is_cited_once(tmp_path: Path) -> None:
    store = _lake(tmp_path, DAY)
    legs = [LEGS[0], LEGS[0].model_copy(update={"tenor_weeks": 8.0}), LEGS[1]]
    run = _run(store, legs=legs)
    assert _ids(run) == _partition_ids(store, DAY)


class _Racing(DeltaLakeStore):
    """A newer partition of each dataset in ``land`` lands while it is read
    (resolve TTL zero, as when the store's 45 s window expires): the VIX and
    OHLCV during their partition reads, Tiingo after its projected read, the
    panel after its spot scan."""

    _RESOLVE_TTL_S = 0.0

    def __init__(self, root: Path, land: tuple[str, ...], later: dt.date) -> None:
        super().__init__(root)
        self.land, self.later = land, later
        self.landed: list[str] = []

    def _land(self, dataset: str) -> None:
        if dataset in self.land and dataset not in self.landed:
            self.landed.append(dataset)
            self.write_bronze(dataset, self.later, FRAMES[dataset](self.later))

    def _read_bronze_partition(self, table_uri: str, snapshot_date: dt.date) -> pd.DataFrame:
        frame = super()._read_bronze_partition(table_uri, snapshot_date)
        self._land(table_uri.rstrip("/").rsplit("/", 1)[-1])
        return frame

    def read_bronze_columns_as_of(
        self, dataset: str, as_of: dt.date, columns: list[str]
    ) -> pd.DataFrame:
        frame = super().read_bronze_columns_as_of(dataset, as_of, columns)
        self._land(dataset)
        return frame

    def query(self, sql: str) -> pd.DataFrame:
        frame = super().query(sql)
        if PANEL in sql:
            self._land(PANEL)
        return frame


@pytest.fixture
def later() -> Iterator[dt.date]:
    day = DAY + dt.timedelta(days=2)
    SCALE[day] = 2.0
    yield day
    del SCALE[day]


def test_an_ingest_during_each_read_does_not_change_what_is_cited(
    tmp_path: Path, later: dt.date
) -> None:
    """One leg (SPY, with its panel): every dataset it reads sees a newer
    partition land while it is read. The run is computed from what was read,
    so it must cite that and equal a lake the ingest never reached; a second
    lookup of any id would find the newer partitions."""
    leg = [LEGS[0]]
    racing = _Racing(tmp_path / "racing", (VIX, SPY, PANEL, TIINGO), later)
    _seed(racing, DAY)
    got = _run(racing, later, leg)
    assert sorted(racing.landed) == sorted((VIX, SPY, PANEL, TIINGO))
    dividends._memo.clear()
    quote_fills._spot_memo.clear()
    truth = _lake(tmp_path, DAY, name="truth")
    want = _run(truth, later, leg)
    assert _answer(got) == _answer(want)
    assert _ids(got) == _ids(want)
    cited = got.result.snapshot_ids
    assert len(cited) == 4 and all(f"@{DAY.isoformat()}#" in s for s in cited), cited
    assert got.log_fields(code_sha="abc1234")["snapshots"] == ";".join(cited)
    # The race happened: a lookup now finds the newer partitions.
    for dataset in (VIX, SPY, PANEL, TIINGO):
        assert f"@{later.isoformat()}#" in racing.bronze_snapshot_id(dataset, later), dataset


def test_an_ingest_between_two_legs_cites_both_dividend_partitions(
    tmp_path: Path, later: dt.date
) -> None:
    """Tiingo lands after the first leg's dividend read, so the second leg
    reads the newer partition. Each leg priced with its own, and the run
    cites both, in read order, in the result and in the log line."""
    racing = _Racing(tmp_path / "racing", (TIINGO,), later)
    _seed(racing, DAY)
    run = _run(racing, later)
    first, second = (racing.bronze_snapshot_id(TIINGO, d) for d in (DAY, later))
    assert run.dividend_snapshot_ids == (first, second)
    assert run.result.snapshot_ids[-2:] == [first, second]
    assert run.log_fields(code_sha="abc1234")["dividend_snapshot"] == f"{first};{second}"


# --- the log line -------------------------------------------------------------------


def test_the_log_fields_are_the_routes_line(tmp_path: Path) -> None:
    store = _lake(tmp_path, DAY)
    run = _run(store)
    result = run.result
    ids = _partition_ids(store, DAY)
    assert list(run.log_fields(code_sha="abc1234").items()) == [
        ("dividend_snapshot", ids[TIINGO][0]),
        ("as_of", DAY),
        ("n_legs", 2),
        ("notional", NOTIONAL),
        ("years", YEARS),
        ("code_sha", "abc1234"),
        ("verdict", result.verdict),
        ("roi_on_premium", result.roi_on_premium),
        ("snapshots", ";".join([*ids[VIX], *ids["prices"], *ids[TIINGO]])),
    ]


# --- what the reads cost ------------------------------------------------------------


class _CountingStore(DeltaLakeStore):
    """Counts a Delta table open, a listing of its add-actions, a partition
    read, a projected read (``dividends._read``'s frame) and a DuckDB query
    (the panel's spot scan)."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.calls: Counter[str] = Counter()

    def _open_delta_table(self, table_uri: str) -> DeltaTable | None:
        self.calls["open"] += 1
        return super()._open_delta_table(table_uri)

    def _add_actions(self, table_uri: str) -> pa.Table | None:
        self.calls["add_actions"] += 1
        return super()._add_actions(table_uri)

    def _read_bronze_partition(self, table_uri: str, snapshot_date: dt.date) -> pd.DataFrame:
        self.calls["partition"] += 1
        return super()._read_bronze_partition(table_uri, snapshot_date)

    def read_bronze_columns_as_of(
        self, dataset: str, as_of: dt.date, columns: list[str]
    ) -> pd.DataFrame:
        self.calls["columns"] += 1
        return super().read_bronze_columns_as_of(dataset, as_of, columns)

    def query(self, sql: str) -> pd.DataFrame:
        self.calls["query"] += 1
        return super().query(sql)


_COUNTED = ("open", "add_actions", "partition", "columns", "query")
#: Per lake (the datasets it holds), cold then warm: ``_COUNTED`` in order.
_COSTS: dict[tuple[str, ...], list[tuple[int, int, int, int, int]]] = {
    (VIX, SPY, TSLA, PANEL, TIINGO): [(9, 9, 3, 1, 1), (1, 1, 0, 0, 0)],
    (VIX, SPY, TSLA, PANEL): [(10, 10, 3, 0, 1), (3, 3, 0, 0, 0)],
    (VIX, SPY, TSLA, TIINGO): [(8, 8, 3, 1, 0), (2, 2, 0, 0, 0)],
    (VIX, SPY, TSLA): [(9, 9, 3, 0, 0), (4, 4, 0, 0, 0)],
    (VIX,): [(5, 5, 1, 0, 0), (2, 2, 0, 0, 0)],
    (SPY, TSLA, PANEL, TIINGO): [(1, 1, 0, 0, 0), (1, 1, 0, 0, 0)],
}
#: The same, measured on 8ed8bf7's route body (``run_portfolio``, then the
#: log's ``dividend_snapshot_id``) over the same lakes. Its lookups after the
#: reads cost an open (and an add-actions listing) each time they re-ran a
#: resolve that had failed: TSLA's panel, which no lake here holds, SPY's
#: where the lake has none, and Tiingo twice (the run's lookup and the log's)
#: where it has none. Every count above is equal or lower; none is excused.
_BASE_COSTS: dict[tuple[str, ...], list[tuple[int, int, int, int, int]]] = {
    (VIX, SPY, TSLA, PANEL, TIINGO): [(10, 10, 3, 1, 1), (2, 2, 0, 0, 0)],
    (VIX, SPY, TSLA, PANEL): [(13, 13, 3, 0, 1), (6, 6, 0, 0, 0)],
    (VIX, SPY, TSLA, TIINGO): [(10, 10, 3, 1, 0), (4, 4, 0, 0, 0)],
    (VIX, SPY, TSLA): [(13, 13, 3, 0, 0), (8, 8, 0, 0, 0)],
    (VIX,): [(5, 5, 1, 0, 0), (2, 2, 0, 0, 0)],
    (SPY, TSLA, PANEL, TIINGO): [(1, 1, 0, 0, 0), (1, 1, 0, 0, 0)],
}


def test_the_costs_pinned_are_no_higher_than_before_the_move() -> None:
    assert _COSTS.keys() == _BASE_COSTS.keys()
    for key, runs in _COSTS.items():
        for got, base in zip(runs, _BASE_COSTS[key], strict=True):
            assert all(g <= b for g, b in zip(got, base, strict=True)), (key, got, base)


@pytest.mark.parametrize("datasets", list(_COSTS))
def test_citing_the_reads_costs_no_extra_lake_call(
    tmp_path: Path, datasets: tuple[str, ...]
) -> None:
    store = _CountingStore(tmp_path)
    _seed(store, DAY, datasets)
    costs = []
    for _ in range(2):
        store.calls.clear()
        try:
            _run(store)
        except DataNotKnown:
            assert VIX not in datasets or SPY not in datasets
        costs.append(tuple(store.calls[k] for k in _COUNTED))
    assert costs == _COSTS[datasets]
