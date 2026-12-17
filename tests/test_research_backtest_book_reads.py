"""Tests for the Book's reads (``docs/adr/0037`` batch 6.5).

The Book's three research calls -- ``hedge_overlay.compute_hedge_overlay``,
``contribution_plan.compute_book_plan`` and ``model_plan.compute_model_plan``
-- read the same datasets, so their read tests share one lake here, as
``tests/test_research_surface_reads.py`` does for the Surface. Each module's
own test file keeps its computation tests.

These pin what the calls read: that nothing ingested after ``as_of`` reaches
any of them (``docs/STANDARDS.md`` §a, ADR 0037's future-partition rule),
that each read is on ``as_of`` itself, that each run cites the partitions
it read and no other (also when an ingest lands during a read), the log
fields the routes write, and what the reads cost against 88f6b45's route
bodies. Expected answers are built from what each lake was seeded with --
the date's own frames passed to the pure ``run_*`` functions -- never read
back through the function under test.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest
from deltalake import DeltaTable

from tail_lab.contracts.cboe_strategy import DATASET as CBOE
from tail_lab.contracts.rates import DATASET as RATES
from tail_lab.contracts.tiingo_eod import DATASET as TIINGO
from tail_lab.lake.store import BronzeSnapshot, DeltaLakeStore
from tail_lab.research import dividends
from tail_lab.research.backtest.contribution_plan import (
    BookPlanRun,
    PlanRequest,
    compute_book_plan,
    run_book_plan,
)
from tail_lab.research.backtest.hedge_overlay import (
    HedgeOverlayRun,
    OverlayDataMissing,
    compute_hedge_overlay,
    leg_name,
    run_hedge_overlay,
)
from tail_lab.research.backtest.index_leg import index_leg_from
from tail_lab.research.backtest.index_replication import series_from
from tail_lab.research.backtest.model_plan import (
    ModelPlanRun,
    compute_model_plan,
    run_model_plan,
)
from tail_lab.research.dividends import IndexHistory

VIX = "vix"
DAY = dt.date(2026, 6, 30)  # a Tuesday
#: An earlier partition: a read one day before ``DAY`` resolves here.
EARLY = DAY - dt.timedelta(days=10)
#: The next day: a partition landing here is the nearest possible future.
NEXT = DAY + dt.timedelta(days=1)
#: Per partition: a scale on every series' drift, every dividend, every bill
#: rate and the VIX, so a read of any other partition shows in the answer.
SCALE = {EARLY: 0.8, DAY: 1.0, NEXT: 1.5}
#: SPX, the three programs and a comparator, each on its own path.
SYMBOLS = ("SPX", "PPUT", "PPUT3M", "VXTH", "CLL")
START = "2016-01-04"
#: The plan the tests ask for: T-bills as the comparator, so ``rates`` moves
#: the answer directly as well as through the conservative leg.
REQUEST = PlanRequest("PPUT", 0.5, 10_000.0, 500.0, "bills", 5)
MODEL = {"moneyness_pct": 5.0, "e0": 10_000.0, "monthly": 500.0, "horizon_years": 3}


@pytest.fixture(autouse=True)
def _fresh_memo() -> None:
    # Memoised by (lake location, snapshot id); each test's lake is new, but
    # clear anyway so no test leans on another.
    dividends._memo.clear()


def _days(day: dt.date) -> pd.DatetimeIndex:
    return pd.bdate_range(START, day)


def _cboe(day: dt.date) -> pd.DataFrame:
    days, k = _days(day), SCALE[day]
    frames = []
    for i, symbol in enumerate(SYMBOLS):
        rng = np.random.default_rng(40 + i)
        steps = rng.normal((0.0002 + 0.0001 * i) * k, 0.008 + 0.002 * i, len(days))
        level = (100.0 + 10 * i) * np.cumprod(1 + steps)
        frames.append(pd.DataFrame({"index_symbol": symbol, "trade_date": days, "close": level}))
    return pd.concat(frames, ignore_index=True)


def _tiingo(day: dt.date, *, symbol: str = "spy") -> pd.DataFrame:
    """SPY's rows: a price drifting by the partition's scale and a quarterly
    dividend that differs quarter to quarter, so q moves across dates."""
    days, k = _days(day), SCALE[day]
    rng = np.random.default_rng(7)
    close = 200.0 * np.cumprod(1 + rng.normal(0.0003 * k, 0.009, len(days)))
    quarter = days.to_period("Q")
    div = np.zeros(len(days))
    first = np.flatnonzero(quarter[1:] != quarter[:-1]) + 1
    div[first] = (0.4 + 0.15 * (np.arange(len(first)) % 4)) * k
    growth = np.r_[1.0, (close[1:] + div[1:]) / close[:-1]]
    return pd.DataFrame(
        {
            "symbol": symbol,
            "trade_date": days,
            "close": close,
            "adj_close": 100.0 * np.cumprod(growth),
            "div_cash": div,
            "split_factor": 1.0,
        }
    )


def _rates(day: dt.date) -> pd.DataFrame:
    days, k = _days(day), SCALE[day]
    return pd.DataFrame(
        {
            "series_id": "DGS3MO",
            "obs_date": days,
            "value": 1.0 + 2.0 * k + 0.5 * np.sin(np.arange(len(days)) / 60.0),
            "vintage_date": days + pd.Timedelta(days=1),
        }
    )


def _vix(day: dt.date) -> pd.DataFrame:
    days, k = _days(day), SCALE[day]
    return pd.DataFrame(
        {"date": days, "close": 14.0 + 6.0 * k + 4.0 * np.sin(np.arange(len(days)) / 40.0)}
    )


FRAMES: dict[str, Callable[[dt.date], pd.DataFrame]] = {
    CBOE: _cboe,
    TIINGO: _tiingo,
    RATES: _rates,
    VIX: _vix,
}


def _seed(store: DeltaLakeStore, day: dt.date, datasets: tuple[str, ...] = tuple(FRAMES)) -> None:
    for dataset in datasets:
        store.write_bronze(dataset, day, FRAMES[dataset](day))


def _lake(tmp_path: Path, *days: dt.date, name: str = "lake") -> DeltaLakeStore:
    store = DeltaLakeStore(tmp_path / name)
    for day in days:
        _seed(store, day)
    return store


def _overlay(store: DeltaLakeStore, as_of: dt.date = DAY) -> HedgeOverlayRun:
    return compute_hedge_overlay(store, as_of=as_of)


def _plan(store: DeltaLakeStore, as_of: dt.date = DAY) -> BookPlanRun:
    return compute_book_plan(store, REQUEST, as_of=as_of)


def _model(store: DeltaLakeStore, as_of: dt.date = DAY) -> ModelPlanRun:
    return compute_model_plan(store, as_of=as_of, **MODEL)


def _answer(run: HedgeOverlayRun | BookPlanRun | ModelPlanRun) -> str:
    result = run.overlay if isinstance(run, HedgeOverlayRun) else run.plan
    return result.model_dump_json()


def _ids(run: HedgeOverlayRun | BookPlanRun | ModelPlanRun) -> dict[str, str | None]:
    if isinstance(run, ModelPlanRun):
        return {CBOE: run.cboe_snapshot_id, VIX: run.vix_snapshot_id}
    return {
        CBOE: run.cboe_snapshot_id,
        TIINGO: run.tiingo_snapshot_id,
        RATES: run.rates_snapshot_id,
    }


RUNS: dict[str, Callable[[DeltaLakeStore, dt.date], HedgeOverlayRun | BookPlanRun | ModelPlanRun]]
RUNS = {"overlay": _overlay, "plan": _plan, "model": _model}
#: What each call reads.
READS = {"overlay": (CBOE, TIINGO, RATES), "plan": (CBOE, TIINGO, RATES), "model": (CBOE, VIX)}


# --- expected answers, from the seeded frames ------------------------------------


def _closes(day: dt.date) -> dict[str, pd.Series]:
    frame = _cboe(day)
    return {
        str(s): series_from(rows, date_col="trade_date", value_col="close")
        for s, rows in frame.groupby("index_symbol")
    }


def _spy(store: DeltaLakeStore, day: dt.date) -> IndexHistory:
    return IndexHistory.from_rows(_tiingo(day), store.bronze_snapshot_id(TIINGO, day))


def _rates_read(store: DeltaLakeStore, day: dt.date) -> BronzeSnapshot:
    return BronzeSnapshot(_rates(day), store.bronze_snapshot_id(RATES, day))


def _expected_overlay(store: DeltaLakeStore, day: dt.date) -> str:
    closes = _closes(day)
    spx = closes.pop("SPX")
    programs = {s: closes[s] for s in ("PPUT", "PPUT3M", "VXTH")}
    leg = index_leg_from(_spy(store, day), spx, _rates_read(store, day), as_of=day)
    return run_hedge_overlay(spx, programs, as_of=day, leg=leg).model_dump_json()


def _expected_plan(store: DeltaLakeStore, day: dt.date) -> str:
    closes = _closes(day)
    spx = closes.pop("SPX")
    rates = _rates_read(store, day)
    leg = index_leg_from(_spy(store, day), spx, rates, as_of=day)
    plan = run_book_plan(spx, closes, rates.frame, REQUEST, as_of=day, leg=leg)
    return plan.model_dump_json()


def _expected_model(day: dt.date) -> str:
    spx = _closes(day)["SPX"]
    vix = series_from(_vix(day), date_col="date", value_col="close")
    return run_model_plan(spx, vix, as_of=day, **MODEL).model_dump_json()


def test_each_call_answers_from_the_dates_own_frames(tmp_path: Path) -> None:
    store = _lake(tmp_path, EARLY, DAY, NEXT)
    assert _answer(_overlay(store)) == _expected_overlay(store, DAY)
    assert _answer(_plan(store)) == _expected_plan(store, DAY)
    assert _answer(_model(store)) == _expected_model(DAY)


def test_the_fixture_tells_every_partition_and_series_apart() -> None:
    """Each partition's frames differ from every other's; no two Cboe series
    are the same; the quarterly dividend takes four values, repeating
    yearly, so q moves within every year; and the bill rate and VIX close
    change from date to date. A read of the wrong partition, the wrong
    series or a stale date shows in the answer."""
    for name, frame in FRAMES.items():
        a, b, c = (frame(d) for d in (EARLY, DAY, NEXT))
        assert not a.equals(b.iloc[: len(a)]) and not b.equals(c.iloc[: len(b)]), name
    closes = _closes(DAY)
    paths = [tuple(s.to_numpy()[-50:]) for s in closes.values()]
    assert len(set(paths)) == len(SYMBOLS)
    divs = _tiingo(DAY)["div_cash"]
    assert divs[divs > 0].nunique() == 4
    assert _rates(DAY)["value"].nunique() > 100 and _vix(DAY)["close"].nunique() > 100


# --- point-in-time ------------------------------------------------------------------


@pytest.mark.parametrize("call", list(RUNS))
def test_every_read_is_on_as_of_itself(tmp_path: Path, call: str) -> None:
    """Partitions on either side of DAY change nothing as of DAY: the answer
    and its citations are a DAY-only lake's, and each id names DAY's
    partition. A read a day early would find EARLY (a DAY-only lake has
    none); a day late, or at ``date.max``, NEXT."""
    run = RUNS[call]
    got = run(_lake(tmp_path, EARLY, DAY, NEXT, name="all"), DAY)
    day_only = _lake(tmp_path, DAY, name="day")
    want = run(day_only, DAY)
    assert _answer(got) == _answer(want)
    assert _ids(got) == _ids(want) == {d: day_only.bronze_snapshot_id(d, DAY) for d in READS[call]}


@pytest.mark.parametrize(
    ("call", "dataset"), [(call, dataset) for call, reads in READS.items() for dataset in reads]
)
def test_a_partition_ingested_after_as_of_never_reaches_the_answer(
    tmp_path: Path, call: str, dataset: str
) -> None:
    """A next-day partition of one dataset, on its own, changes the answer as
    of the next day -- so the call reads it -- and does not reach the answer
    as of DAY (ADR 0037's future-partition rule)."""
    run = RUNS[call]
    store = _lake(tmp_path, DAY, name="later")
    store.write_bronze(dataset, NEXT, FRAMES[dataset](NEXT))
    day_only = _lake(tmp_path, DAY, name="day")
    assert _answer(run(store, DAY)) == _answer(run(day_only, DAY))
    assert _ids(run(store, DAY)) == _ids(run(day_only, DAY))
    seen = run(store, NEXT)
    assert _answer(seen) != _answer(run(day_only, NEXT))
    assert _ids(seen)[dataset] == store.bronze_snapshot_id(dataset, NEXT)


@pytest.mark.parametrize("call", list(RUNS))
def test_nothing_is_known_before_the_first_cboe_partition(tmp_path: Path, call: str) -> None:
    store = _lake(tmp_path, DAY)
    with pytest.raises(OverlayDataMissing):
        RUNS[call](store, DAY - dt.timedelta(days=1))


# --- citations --------------------------------------------------------------------


def test_an_assumed_leg_reads_no_rates_and_cites_the_rates_known(tmp_path: Path) -> None:
    """Without Tiingo the overlay's leg is assumed and reads no rates; its
    response still names the rates partition known on the date, as it always
    has: DAY's, with a partition on either side. The plan reads rates for its
    T-bill comparator and cites that read."""
    store = _CountingStore(tmp_path)
    for day in (EARLY, DAY, NEXT):
        _seed(store, day, (CBOE, RATES))
    store.read.clear()
    overlay = _overlay(store)
    assert RATES not in store.read
    assert overlay.overlay.dividend.source == "assumed"
    assert (overlay.tiingo_snapshot_id, overlay.rates_snapshot_id) == (
        None,
        store.bronze_snapshot_id(RATES, DAY),
    )
    plan = _plan(store)
    assert plan.rates_snapshot_id == store.bronze_snapshot_id(RATES, DAY)
    assert {o.key: o.available for o in plan.plan.comparators}["bills"]


def test_a_store_bug_citing_the_fallbacks_rates_fails_loudly(tmp_path: Path) -> None:
    """The fallback's rates id is a lookup (``known_snapshot_id``). A
    ``KeyError`` there is a store bug, not an absent partition: it must
    propagate, never become a null citation beside a 200."""

    class Broken(DeltaLakeStore):
        def bronze_snapshot_id(self, dataset: str, as_of: dt.date) -> str:
            if dataset == RATES:
                raise KeyError("store bug")
            return super().bronze_snapshot_id(dataset, as_of)

    store = Broken(tmp_path)
    _seed(store, DAY, (CBOE, RATES))
    with pytest.raises(KeyError, match="store bug"):
        _overlay(store)


def test_tiingo_without_spy_is_cited_beside_an_assumed_leg(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed(store, DAY, (CBOE, RATES))
    store.write_bronze(TIINGO, DAY, _tiingo(DAY, symbol="qqq"))
    for run in (_overlay(store), _plan(store)):
        result = run.overlay if isinstance(run, HedgeOverlayRun) else run.plan
        assert result.dividend.source == "assumed"
        assert "no SPY history" in (result.dividend.assumed_reason or "")
        assert run.tiingo_snapshot_id == store.bronze_snapshot_id(TIINGO, DAY)
        assert run.rates_snapshot_id == store.bronze_snapshot_id(RATES, DAY)


def test_a_measured_leg_without_rates_cites_none(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed(store, DAY, (CBOE, TIINGO))
    for run in (_overlay(store), _plan(store)):
        result = run.overlay if isinstance(run, HedgeOverlayRun) else run.plan
        assert result.dividend.source == "measured"
        assert run.rates_snapshot_id is None
        assert result.dividend.snapshot_ids == {TIINGO: store.bronze_snapshot_id(TIINGO, DAY)}


def test_a_measured_leg_cites_the_partitions_its_basis_names(tmp_path: Path) -> None:
    store = _lake(tmp_path, DAY)
    for run in (_overlay(store), _plan(store)):
        result = run.overlay if isinstance(run, HedgeOverlayRun) else run.plan
        assert result.dividend.snapshot_ids == {
            TIINGO: run.tiingo_snapshot_id,
            RATES: run.rates_snapshot_id,
        }
        assert result.legs if isinstance(run, BookPlanRun) else result.programs


@pytest.mark.parametrize("call", list(RUNS))
def test_an_ingest_during_a_read_does_not_change_what_is_cited(tmp_path: Path, call: str) -> None:
    """Each read sees a newer partition land while it runs (resolve TTL zero,
    as when the store's 45 s window expires): Cboe, rates and the VIX during
    their partition reads, Tiingo after its frame read. The run is computed
    from what was read, so it must cite that and equal a lake the ingest
    never reached; a second lookup -- or a second read of rates -- would
    find the newer partitions."""
    later = DAY + dt.timedelta(days=2)
    SCALE[later] = 2.0
    landed: list[str] = []

    class Racing(DeltaLakeStore):
        _RESOLVE_TTL_S = 0.0

        def _read_bronze_partition(self, table_uri: str, snapshot_date: dt.date) -> pd.DataFrame:
            frame = super()._read_bronze_partition(table_uri, snapshot_date)
            dataset = table_uri.rstrip("/").rsplit("/", 1)[-1]
            if dataset in FRAMES and dataset not in landed:
                landed.append(dataset)
                self.write_bronze(dataset, later, FRAMES[dataset](later))
            return frame

        def read_bronze_columns_as_of(
            self, dataset: str, as_of: dt.date, columns: list[str]
        ) -> pd.DataFrame:
            frame = super().read_bronze_columns_as_of(dataset, as_of, columns)
            if dataset == TIINGO and TIINGO not in landed:
                landed.append(TIINGO)
                self.write_bronze(TIINGO, later, _tiingo(later))
            return frame

    try:
        racing = Racing(tmp_path / "racing")
        _seed(racing, DAY)
        truth = _lake(tmp_path, DAY, name="truth")
        run = RUNS[call]
        got = run(racing, later)
        assert sorted(landed) == sorted(READS[call])
        dividends._memo.clear()
        want = run(truth, later)
        assert _answer(got) == _answer(want)
        assert _ids(got) == _ids(want)
        assert all(f"@{DAY.isoformat()}#" in str(s) for s in _ids(got).values()), _ids(got)
        # The race happened: a lookup now finds the newer partitions.
        for dataset in READS[call]:
            assert f"@{later.isoformat()}#" in racing.bronze_snapshot_id(dataset, later), dataset
    finally:
        del SCALE[later]


# --- the log lines ------------------------------------------------------------------


def test_the_overlay_log_fields_are_the_routes_line(tmp_path: Path) -> None:
    store = _lake(tmp_path, DAY)
    run = _overlay(store)
    fields = run.log_fields(code_sha="abc1234")
    basis = run.overlay.dividend
    assert list(fields.items())[:11] == [
        ("as_of", DAY),
        ("cboe_snapshot", store.bronze_snapshot_id(CBOE, DAY)),
        ("tiingo_snapshot", store.bronze_snapshot_id(TIINGO, DAY)),
        ("rates_snapshot", store.bronze_snapshot_id(RATES, DAY)),
        ("code_sha", "abc1234"),
        ("dividend_source", "measured"),
        ("dividend_yield", "measured"),
        ("assumed_reason", "none"),
        ("conservative_reason", "none"),
        ("spans", ",".join(f"{s.source}:{s.start}..{s.end}:{s.days}d" for s in basis.spans)),
        ("unextended_gap_days", 0),
    ]
    (pput,) = (p for p in run.overlay.programs if p.index_symbol == "PPUT")
    for w in pput.windows:
        assert fields[f"PPUT_{w.key}_outcome"] == w.outcome
        assert fields[f"PPUT_{w.key}_clipped"] == w.clipped
        assert fields[f"PPUT_{w.key}_legs"] == ",".join(
            f"{leg_name(r.key)}:{r.outcome}:{r.margin:.6f}" for r in w.legs
        )
    assert [w.key for w in pput.windows] == ["cole", "full"]
    # Every program and window logs the same 20 fields, and nothing is missing.
    assert sum(1 for k in fields if k.startswith("VXTH_full_")) == 20
    assert len(fields) == 11 + 3 * 2 * 20


def test_the_overlay_log_fields_say_what_was_not_read(tmp_path: Path) -> None:
    """A lake with Cboe alone, holding SPX and PPUT from February 2016: no
    Tiingo or rates id, the assumed legs, a letter's window too short to
    test, and two programs missing -- each a field, not an absence."""
    store = DeltaLakeStore(tmp_path)
    cboe = _cboe(DAY)
    late = cboe["index_symbol"].isin(["SPX", "PPUT"]) & (cboe["trade_date"] >= "2016-02-01")
    store.write_bronze(CBOE, DAY, cboe[late])
    run = _overlay(store)
    fields = run.log_fields(code_sha="x")
    assert (fields["tiingo_snapshot"], fields["rates_snapshot"]) == ("none", "none")
    assert (fields["dividend_source"], fields["dividend_yield"]) == ("assumed", 0.019)
    assert fields["assumed_reason"] == f"no tiingo_eod snapshot known as of {DAY}"
    assert str(fields["PPUT_full_legs"]).startswith("q0.014:")
    assert fields["PPUT_full_recommended"] == "withheld"
    (pput,) = run.overlay.programs
    assert fields["PPUT_cole_unavailable"] == pput.unavailable["cole"]
    assert "common trading days" in str(fields["PPUT_cole_unavailable"])
    assert fields["PPUT3M_missing"] == fields["VXTH_missing"] == "not in the Cboe snapshot"


def test_the_plan_log_fields_are_the_routes_line(tmp_path: Path) -> None:
    store = _lake(tmp_path, DAY)
    run = compute_book_plan(store, PlanRequest("VXTH", 0.3, 5_000.0, 250.0, "CLL", 4), as_of=DAY)
    plan = run.plan
    assert plan.window is not None and plan.rolling is not None
    assert list(run.log_fields(code_sha="abc1234").items()) == [
        ("as_of", DAY),
        ("cboe_snapshot", store.bronze_snapshot_id(CBOE, DAY)),
        ("rates_snapshot", store.bronze_snapshot_id(RATES, DAY)),
        ("tiingo_snapshot", store.bronze_snapshot_id(TIINGO, DAY)),
        ("dividend_source", "measured"),
        ("code_sha", "abc1234"),
        ("program", "VXTH"),
        ("hedge_ratio", 0.3),
        ("e0", 5_000.0),
        ("monthly", 250.0),
        ("comparator", "CLL"),
        ("horizon_years", 4),
        ("start", "default"),
        ("dividend_yield", "measured"),
        ("refusal", "none"),
        ("window", f"{plan.window.start}..{plan.window.end}"),
        ("hedged_irr", plan.window.hedged.irr),
        ("comparator_irr", plan.window.comparator.irr),
        ("rolling_starts", plan.rolling.n_starts),
        ("share_ahead", plan.rolling.share_ahead),
        ("median_gap", plan.rolling.median_gap),
        ("window_outcome", plan.window.outcome),
        (
            "legs",
            ",".join(
                f"{n}:{y.share_ahead:.4f}"
                for n, y in zip(("base", "conservative"), plan.legs, strict=True)
            ),
        ),
    ]


def test_the_plan_log_fields_say_what_was_not_read(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed(store, DAY, (CBOE,))
    run = _plan(store)
    fields = run.log_fields(code_sha="x")
    assert (fields["rates_snapshot"], fields["tiingo_snapshot"]) == ("none", "none")
    assert run.plan.refusal is not None and fields["refusal"] == run.plan.refusal
    assert (fields["window"], fields["window_outcome"], fields["legs"]) == ("none",) * 3
    assert fields["dividend_yield"] == run.plan.dividend_yield


def test_the_model_log_fields_are_the_routes_line(tmp_path: Path) -> None:
    store = _lake(tmp_path, DAY)
    run = compute_model_plan(
        store,
        as_of=DAY,
        moneyness_pct=10.0,
        e0=2_000.0,
        monthly=300.0,
        horizon_years=2,
        put_share=0.4,
    )
    plan = run.plan
    assert plan.window is not None and plan.rolling is not None
    assert list(run.log_fields(code_sha="abc1234").items()) == [
        ("as_of", DAY),
        ("cboe_snapshot", store.bronze_snapshot_id(CBOE, DAY)),
        ("vix_snapshot", store.bronze_snapshot_id(VIX, DAY)),
        ("code_sha", "abc1234"),
        ("moneyness_pct", 10.0),
        ("vol_gap", 0.072),
        ("e0", 2_000.0),
        ("monthly", 300.0),
        ("put_share", 0.4),
        ("horizon_years", 2),
        ("dividend_yield", plan.dividend_yield),
        ("refusal", "none"),
        ("window", f"{plan.window.start}..{plan.window.end}"),
        ("hedged_irr", plan.window.hedged.irr),
        ("comparator_irr", plan.window.comparator.irr),
        ("rolling_starts", plan.rolling.n_starts),
        ("share_ahead", plan.rolling.share_ahead),
        ("median_gap", plan.rolling.median_gap),
    ]


# --- what the reads cost ------------------------------------------------------------


class _CountingStore(DeltaLakeStore):
    """Counts a Delta table open, a listing of its add-actions, a partition
    read and a projected read (``dividends._read``'s frame), and records
    which datasets' partitions were read."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.calls: Counter[str] = Counter()
        self.read: list[str] = []

    def _open_delta_table(self, table_uri: str) -> DeltaTable | None:
        self.calls["open"] += 1
        return super()._open_delta_table(table_uri)

    def _add_actions(self, table_uri: str) -> pa.Table | None:
        self.calls["add_actions"] += 1
        return super()._add_actions(table_uri)

    def _read_bronze_partition(self, table_uri: str, snapshot_date: dt.date) -> pd.DataFrame:
        self.calls["partition"] += 1
        self.read.append(table_uri.rstrip("/").rsplit("/", 1)[-1])
        return super()._read_bronze_partition(table_uri, snapshot_date)

    def read_bronze_columns_as_of(
        self, dataset: str, as_of: dt.date, columns: list[str]
    ) -> pd.DataFrame:
        self.calls["columns"] += 1
        return super().read_bronze_columns_as_of(dataset, as_of, columns)


_COUNTED = ("open", "add_actions", "partition", "columns")
#: Per call, cold then warm, keyed by (call, datasets in the lake): ``_COUNTED``
#: in order. ``qqq``: a Tiingo snapshot without SPY.
_COSTS: dict[tuple[str, tuple[str, ...]], list[tuple[int, int, int, int]]] = {
    ("overlay", (CBOE, TIINGO, RATES)): [(3, 3, 2, 1), (0, 0, 0, 0)],
    ("overlay", (CBOE, TIINGO)): [(3, 3, 1, 1), (1, 1, 0, 0)],
    ("overlay", (CBOE, "qqq", RATES)): [(3, 3, 1, 1), (0, 0, 0, 0)],
    ("overlay", (CBOE, "qqq")): [(3, 3, 1, 1), (1, 1, 0, 0)],
    ("overlay", (CBOE, RATES)): [(3, 3, 1, 0), (1, 1, 0, 0)],
    ("overlay", (CBOE,)): [(3, 3, 1, 0), (2, 2, 0, 0)],
    ("overlay", (TIINGO, RATES)): [(1, 1, 0, 0), (1, 1, 0, 0)],
    ("plan", (CBOE, TIINGO, RATES)): [(3, 3, 2, 1), (0, 0, 0, 0)],
    ("plan", (CBOE, TIINGO)): [(3, 3, 1, 1), (1, 1, 0, 0)],
    ("plan", (CBOE, "qqq", RATES)): [(3, 3, 2, 1), (0, 0, 0, 0)],
    ("plan", (CBOE, "qqq")): [(3, 3, 1, 1), (1, 1, 0, 0)],
    ("plan", (CBOE, RATES)): [(3, 3, 2, 0), (1, 1, 0, 0)],
    ("plan", (CBOE,)): [(3, 3, 1, 0), (2, 2, 0, 0)],
    ("plan", (TIINGO, RATES)): [(1, 1, 0, 0), (1, 1, 0, 0)],
    ("model", (CBOE, VIX)): [(2, 2, 2, 0), (0, 0, 0, 0)],
    ("model", (CBOE,)): [(2, 2, 1, 0), (1, 1, 0, 0)],
    ("model", (VIX,)): [(1, 1, 0, 0), (1, 1, 0, 0)],
}
#: The same, measured on 88f6b45's route bodies (``compute_*``, then
#: ``_snapshot`` for each id the response names). Each second lookup was free
#: when it succeeded and cost one more open each time it re-ran a failed
#: resolve (no rates, no Tiingo); the plan's leg also re-resolved a missing
#: rates. Every count above is equal or lower.
_BASE_COSTS: dict[tuple[str, tuple[str, ...]], list[tuple[int, int, int, int]]] = {
    ("overlay", (CBOE, TIINGO, RATES)): [(3, 3, 2, 1), (0, 0, 0, 0)],
    ("overlay", (CBOE, TIINGO)): [(4, 4, 1, 1), (2, 2, 0, 0)],
    ("overlay", (CBOE, "qqq", RATES)): [(3, 3, 1, 1), (0, 0, 0, 0)],
    ("overlay", (CBOE, "qqq")): [(3, 3, 1, 1), (1, 1, 0, 0)],
    ("overlay", (CBOE, RATES)): [(4, 4, 1, 0), (2, 2, 0, 0)],
    ("overlay", (CBOE,)): [(4, 4, 1, 0), (3, 3, 0, 0)],
    ("overlay", (TIINGO, RATES)): [(1, 1, 0, 0), (1, 1, 0, 0)],
    ("plan", (CBOE, TIINGO, RATES)): [(3, 3, 2, 1), (0, 0, 0, 0)],
    ("plan", (CBOE, TIINGO)): [(5, 5, 1, 1), (3, 3, 0, 0)],
    ("plan", (CBOE, "qqq", RATES)): [(3, 3, 2, 1), (0, 0, 0, 0)],
    ("plan", (CBOE, "qqq")): [(4, 4, 1, 1), (2, 2, 0, 0)],
    ("plan", (CBOE, RATES)): [(4, 4, 2, 0), (2, 2, 0, 0)],
    ("plan", (CBOE,)): [(5, 5, 1, 0), (4, 4, 0, 0)],
    ("plan", (TIINGO, RATES)): [(1, 1, 0, 0), (1, 1, 0, 0)],
    ("model", (CBOE, VIX)): [(2, 2, 2, 0), (0, 0, 0, 0)],
    ("model", (CBOE,)): [(2, 2, 1, 0), (1, 1, 0, 0)],
    ("model", (VIX,)): [(1, 1, 0, 0), (1, 1, 0, 0)],
}


def test_the_costs_pinned_are_no_higher_than_before_the_move() -> None:
    assert _COSTS.keys() == _BASE_COSTS.keys()
    for key, runs in _COSTS.items():
        for got, base in zip(runs, _BASE_COSTS[key], strict=True):
            assert all(g <= b for g, b in zip(got, base, strict=True)), (key, got, base)


@pytest.mark.parametrize(("call", "datasets"), list(_COSTS))
def test_citing_the_reads_costs_no_extra_lake_call(
    tmp_path: Path, call: str, datasets: tuple[str, ...]
) -> None:
    store = _CountingStore(tmp_path)
    for dataset in datasets:
        if dataset == "qqq":
            store.write_bronze(TIINGO, DAY, _tiingo(DAY, symbol="qqq"))
        else:
            store.write_bronze(dataset, DAY, FRAMES[dataset](DAY))
    costs = []
    for _ in range(2):
        store.calls.clear()
        try:
            RUNS[call](store, DAY)
        except OverlayDataMissing:
            assert CBOE not in datasets or VIX not in datasets
        costs.append(tuple(store.calls[k] for k in _COUNTED))
    assert costs == _COSTS[(call, datasets)]
