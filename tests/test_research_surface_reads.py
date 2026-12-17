"""Tests for the Surface's reads (``research/surface/reads.py``).

The route-level tests (``tests/test_api_putlab.py``) pin the served bodies;
these pin what ``compute_surface`` reads: that nothing ingested after
``as_of`` reaches the chain, the closes or the yield (``docs/STANDARDS.md``
§a, ``docs/adr/0037``'s future-partition rule), when the dividend fallback is
taken, that the result cites the partitions it read and no other, and what
the reads cost. Expected readings are built from what each lake was seeded
with -- the date's own chain rows and closes, q from the seeded dividends --
never read back through the function under test.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest
from deltalake import DeltaTable
from pydantic import TypeAdapter

from tail_lab.contracts.ohlcv import dataset_id
from tail_lab.contracts.option_chain import DATASET as CHAIN
from tail_lab.contracts.tiingo_eod import DATASET as TIINGO
from tail_lab.lake.store import DataNotKnown, DeltaLakeStore
from tail_lab.research import dividends
from tail_lab.research.backtest.index_replication import DEFAULT_DIVIDEND_YIELD
from tail_lab.research.backtest.put_roll import DEFAULT_RATE
from tail_lab.research.surface.paretan import ParetanTail
from tail_lab.research.surface.reading import SurfaceReading, read_surface
from tail_lab.research.surface.reads import SurfaceRun, compute_surface
from tail_lab.transforms.dividend_yield import build_dividend_yields

DAY = dt.date(2026, 6, 30)  # a Tuesday
#: An earlier partition: a read one day before ``DAY`` resolves here.
EARLY = DAY - dt.timedelta(days=10)
#: The next day: a partition landing here is the nearest possible future.
NEXT = DAY + dt.timedelta(days=1)

#: Chain names: (tail index, spot). Each has its own, so no name's anchors
#: can stand in for another's. ``tlt`` has no OHLCV; ``nvda`` never paid.
CHAINED: dict[str, tuple[float, float]] = {
    "SPY": (3.0, 1000.0),
    "HYG": (2.4, 80.0),
    "QQQ": (3.6, 450.0),
    "TLT": (2.8, 90.0),
    "NVDA": (2.6, 120.0),
}
#: Names with OHLCV: (rng seed, daily return scale).
PRICED: dict[str, tuple[int, float]] = {"spy": (11, 0.010), "hyg": (23, 0.004), "qqq": (37, 0.02)}
#: Per partition: a scale on every chain's tail index, every name's returns
#: and every dividend, so a read of any other partition shows.
SCALE = {EARLY: 0.8, DAY: 1.0, NEXT: 1.5}
#: ``iwm`` is chained and priced only from ``NEXT``: a name known only later.
LATE = {"IWM": (2.2, 200.0)}
PARAMS = {"moneyness_pct": 5.0, "tenor_days": 30.0}


@pytest.fixture(autouse=True)
def _fresh_memo() -> None:
    # Memoised by (lake location, snapshot id); each test's lake is new, but
    # clear anyway so no test leans on another.
    dividends._memo.clear()


def _chain(day: dt.date, *, late: bool = False) -> pd.DataFrame:
    """Puts 6-39% below each name's spot at three expiries, priced on a
    Paretan tail whose index the partition scales."""
    rows = []
    for name, (alpha, spot0) in {**CHAINED, **(LATE if late else {})}.items():
        spot = spot0 * (1 + 0.01 * (day - EARLY).days)
        tail = ParetanTail(alpha=alpha * SCALE[day], karamata_l=0.05, basis="returns")
        for days_out in (14, 30, 60):
            for pct in range(94, 60, -1):
                strike = round(spot * pct / 100, 2)
                price = tail.put_price(strike=strike, spot=spot) * (1 + days_out / 300)
                rows.append(
                    {
                        "underlying": name,
                        "quote_date": pd.Timestamp(day),
                        "expiration": pd.Timestamp(day + dt.timedelta(days=days_out)),
                        "strike": strike,
                        "bid": price * 0.98,
                        "ask": price * 1.02,
                        "volume": 1,
                        "open_interest": 500,
                        "spot": spot,
                        "iv": 0.25,
                        "delta": None,
                        "theo": None,
                    }
                )
    return pd.DataFrame(rows)


def _ohlcv(symbol: str, day: dt.date, n: int = 600) -> pd.DataFrame:
    seed, sd = PRICED.get(symbol, (53, 0.015))
    rng = np.random.default_rng(seed + (day - EARLY).days)
    closes = 100 * np.exp(np.cumsum(rng.standard_t(3, size=n) * sd * SCALE[day]))
    return pd.DataFrame(
        {
            "symbol": symbol.upper(),
            "trade_date": pd.date_range(end=day, periods=n, freq="B"),
            "open": closes,
            "high": closes * 1.002,
            "low": closes * 0.998,
            "close": closes,
            "volume": np.full(n, 1_000_000, dtype=int),
            "adj_close": closes,
        }
    )


def _tiingo(day: dt.date) -> pd.DataFrame:
    """``spy`` and ``hyg`` pay quarterly, each at its own yield, scaled per
    partition; ``hyg`` also goes ex a special on the partition's last
    session, so its q on that date differs from the day before. ``tlt``'s
    rows end 40 days early (``stale``), ``nvda`` never paid (``non_payer``,
    a real zero) and ``qqq`` has no rows at all (``unknown``)."""
    n = 1300
    frames = []
    for symbol, annual, end in (
        ("spy", 0.015, day),
        ("hyg", 0.06, day),
        ("tlt", 0.035, day - dt.timedelta(days=40)),
        ("nvda", 0.0, day),
    ):
        frame = pd.DataFrame(
            {
                "symbol": symbol,
                "trade_date": pd.bdate_range(end=end, periods=n),
                "close": 100.0,
                "adj_close": 100.0,
                "div_cash": 0.0,
                "split_factor": 1.0,
            }
        )
        frame.loc[np.arange(30, n, 63), "div_cash"] = 100.0 * annual * SCALE[day] / 4
        if symbol == "hyg":
            frame.loc[n - 1, "div_cash"] = 100.0 * annual * SCALE[day]
        frames.append(frame)
    return pd.concat(frames, ignore_index=True)


def _seed(
    store: DeltaLakeStore,
    day: dt.date,
    *,
    datasets: tuple[str, ...] = ("chain", "ohlcv", "tiingo"),
) -> None:
    if "chain" in datasets:
        store.write_bronze(CHAIN, day, _chain(day, late=day == NEXT))
    if "ohlcv" in datasets:
        for symbol in (*PRICED, *(("iwm",) if day == NEXT else ())):
            store.write_bronze(dataset_id(symbol), day, _ohlcv(symbol, day))
    if "tiingo" in datasets:
        store.write_bronze(TIINGO, day, _tiingo(day))


def _lake(tmp_path: Path, *days: dt.date, name: str = "lake") -> DeltaLakeStore:
    store = DeltaLakeStore(tmp_path / name)
    for day in days:
        _seed(store, day)
    return store


def _run(store: DeltaLakeStore, asset: str, as_of: dt.date = DAY) -> SurfaceRun:
    return compute_surface(store, asset, as_of=as_of, **PARAMS)


_READING = TypeAdapter(SurfaceReading)


def _json(reading: SurfaceReading) -> bytes:
    """A reading as served (NaN-safe, field for field)."""
    return _READING.dump_json(reading)


def _closes(symbol: str, day: dt.date) -> pd.Series:
    frame = _ohlcv(symbol, day)
    return pd.Series(
        frame["close"].to_numpy(dtype=float),
        index=pd.DatetimeIndex(frame["trade_date"]),
        name=symbol.upper(),
    )


def _expected(asset: str, day: dt.date, as_of: dt.date) -> SurfaceReading:
    """``asset``'s Surface from partition ``day``'s seeded rows, as of ``as_of``."""
    own = build_dividend_yields(_tiingo(day)).get(asset)
    found = None if own is None else own.at(as_of)
    measured = found is not None and found.source != "unknown"
    reading = read_surface(
        _chain(day, late=day == NEXT),
        _closes(asset, day) if asset in PRICED or day == NEXT else None,
        underlying=asset,
        r=DEFAULT_RATE,
        q=found.q if found is not None and measured else DEFAULT_DIVIDEND_YIELD,
        q_source=found.source if found is not None and measured else "assumed",
        **PARAMS,
    )
    assert reading is not None
    return reading


# --- each name on its own reads ------------------------------------------------


@pytest.mark.parametrize("asset", ["spy", "hyg", "qqq", "tlt", "nvda"])
def test_each_name_reads_its_own_chain_closes_and_yield(tmp_path: Path, asset: str) -> None:
    store = _lake(tmp_path, EARLY, DAY)
    assert _json(_run(store, asset).reading) == _json(_expected(asset, DAY, DAY))


def test_the_fixture_tells_every_name_partition_and_date_apart() -> None:
    """Every name has its own tail, path and yield, and every partition
    rescales them, so a read of another name, partition or date shows."""
    readings = {a: _expected(a, DAY, DAY) for a in ("spy", "hyg", "qqq")}
    alphas = {
        a: r.anchors.readings[0].fit.alpha for a, r in readings.items() if r.anchors.readings[0].fit
    }
    assert len(set(alphas.values())) == 3
    assert len({_closes(a, DAY).iloc[-1] for a in PRICED}) == 3
    assert readings["spy"].q != readings["hyg"].q
    for asset in ("spy", "hyg"):
        assert _json(_expected(asset, EARLY, DAY)) != _json(_expected(asset, DAY, DAY))
        assert _json(_expected(asset, NEXT, NEXT)) != _json(_expected(asset, DAY, DAY))
    # hyg's q in DAY's partition moves between the day before and DAY itself.
    hyg = build_dividend_yields(_tiingo(DAY))["hyg"]
    assert hyg.at(DAY).q != hyg.at(DAY - dt.timedelta(days=1)).q


# --- the dividend fallback -------------------------------------------------------


def test_a_name_without_a_yield_of_its_own_is_read_at_the_assumed_yield(tmp_path: Path) -> None:
    """``qqq`` has no Tiingo rows: its q is unknown, so the Surface reads it at
    the flat index-like yield and says so. The snapshot looked in is still
    cited: that is where the absence was found."""
    store = _lake(tmp_path, DAY)
    run = _run(store, "qqq")
    assert (run.reading.q, run.reading.q_source) == (DEFAULT_DIVIDEND_YIELD, "assumed")
    assert "assumed" in run.reading.rate_note
    assert run.dividend_snapshot_id == store.bronze_snapshot_id(TIINGO, DAY)


def test_no_dividend_snapshot_reads_every_name_at_the_assumed_yield(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed(store, DAY, datasets=("chain", "ohlcv"))
    for asset in ("spy", "hyg", "nvda"):
        run = _run(store, asset)
        assert (run.reading.q, run.reading.q_source) == (DEFAULT_DIVIDEND_YIELD, "assumed")
        assert run.dividend_snapshot_id is None


@pytest.mark.parametrize(
    ("asset", "source"), [("spy", "measured"), ("nvda", "non_payer"), ("tlt", "stale")]
)
def test_a_yield_of_the_names_own_is_never_replaced(
    tmp_path: Path, asset: str, source: str
) -> None:
    """Only ``unknown`` falls back: a real zero (a name that never paid) and a
    stale carried yield are the name's own, and are served as such."""
    run = _run(_lake(tmp_path, DAY), asset)
    want = build_dividend_yields(_tiingo(DAY))[asset].at(DAY)
    assert (run.reading.q, run.reading.q_source) == (want.q, source)
    assert "assumed" not in run.reading.rate_note, run.reading.rate_note


# --- point in time ---------------------------------------------------------------


@pytest.mark.parametrize("dataset", ["chain", "ohlcv", "tiingo"])
def test_a_partition_ingested_after_as_of_never_reaches_the_surface(
    tmp_path: Path, dataset: str
) -> None:
    """A next-day partition of each dataset, on its own: it changes the
    answer as of the next day, and must not reach the answer as of DAY."""
    store = _lake(tmp_path, EARLY, DAY)
    before = {a: _json(_run(store, a).reading) for a in ("spy", "hyg")}
    _seed(store, NEXT, datasets=(dataset,))
    for asset in ("spy", "hyg"):
        assert _json(_run(store, asset).reading) == before[asset]
        later = _run(store, asset, NEXT)
        assert _json(later.reading) != before[asset], (dataset, asset)


def test_every_read_is_on_as_of_itself(tmp_path: Path) -> None:
    """Read as of DAY, with every dataset's next partition in the lake: DAY's
    chain, closes and yield, at DAY -- not EARLY's partition, and not the
    yield on any earlier date (hyg's moves on DAY itself)."""
    store = _lake(tmp_path, EARLY, DAY, NEXT)
    for asset in ("spy", "hyg", "qqq"):
        run = _run(store, asset)
        assert _json(run.reading) == _json(_expected(asset, DAY, DAY)), asset
        assert run.chain_snapshot_id == store.bronze_snapshot_id(CHAIN, DAY)
        assert run.ohlcv_snapshot_id == store.bronze_snapshot_id(dataset_id(asset), DAY)
        assert run.dividend_snapshot_id == store.bronze_snapshot_id(TIINGO, DAY)
    hyg = _run(store, "hyg")
    assert hyg.reading.q == build_dividend_yields(_tiingo(DAY))["hyg"].at(DAY).q


def test_a_name_known_only_later_is_not_known(tmp_path: Path) -> None:
    store = _lake(tmp_path, DAY, NEXT)
    with pytest.raises(DataNotKnown, match=r"^no listed expiry for iwm in the chain$"):
        _run(store, "iwm")
    run = _run(store, "iwm", NEXT)
    assert run.ohlcv_snapshot_id == store.bronze_snapshot_id(dataset_id("iwm"), NEXT)
    assert _json(run.reading) == _json(_expected("iwm", NEXT, NEXT))


def test_no_chain_known_as_of_the_date_is_not_known(tmp_path: Path) -> None:
    store = _lake(tmp_path, DAY)
    with pytest.raises(DataNotKnown, match=r"^no option chain known as of that date$"):
        _run(store, "spy", DAY - dt.timedelta(days=1))


def test_no_closes_known_refuses_the_realised_side_and_cites_none(tmp_path: Path) -> None:
    run = _run(_lake(tmp_path, DAY), "tlt")
    assert run.ohlcv_snapshot_id is None
    assert run.reading.realised is None
    assert run.reading.alpha_gap is None


# --- the ids are the reads' own ---------------------------------------------------


def test_an_ingest_during_a_read_does_not_change_what_is_cited(tmp_path: Path) -> None:
    """Each read sees a newer partition land while it runs (resolve TTL zero,
    as when the store's 45 s window expires): the chain and the closes
    during their partition reads, Tiingo during its frame read. The Surface
    is read from what was read, so it must cite that and equal a lake the
    ingest never reached; a second lookup would name the newer partitions."""
    later = DAY + dt.timedelta(days=2)
    landed: list[str] = []

    class Racing(DeltaLakeStore):
        _RESOLVE_TTL_S = 0.0

        def _read_bronze_partition(self, table_uri: str, snapshot_date: dt.date) -> pd.DataFrame:
            frame = super()._read_bronze_partition(table_uri, snapshot_date)
            uri = table_uri.rstrip("/")
            if uri.endswith(CHAIN) and "chain" not in landed:
                landed.append("chain")
                self.write_bronze(CHAIN, later, _chain(NEXT))
            elif uri.endswith(dataset_id("hyg")) and "ohlcv" not in landed:
                landed.append("ohlcv")
                self.write_bronze(dataset_id("hyg"), later, _ohlcv("hyg", NEXT))
            return frame

        def read_bronze_columns_as_of(
            self, dataset: str, as_of: dt.date, columns: list[str]
        ) -> pd.DataFrame:
            frame = super().read_bronze_columns_as_of(dataset, as_of, columns)
            if dataset == TIINGO and "tiingo" not in landed:
                landed.append("tiingo")
                self.write_bronze(TIINGO, later, _tiingo(NEXT))
            return frame

    truth = _lake(tmp_path, DAY, name="truth")
    racing = Racing(tmp_path / "racing")
    _seed(racing, DAY)

    got = _run(racing, "hyg", later)

    assert landed == ["chain", "ohlcv", "tiingo"]
    dividends._memo.clear()
    want = _run(truth, "hyg", later)
    assert _json(got.reading) == _json(want.reading)
    cited = (got.chain_snapshot_id, got.ohlcv_snapshot_id, got.dividend_snapshot_id)
    assert cited == (want.chain_snapshot_id, want.ohlcv_snapshot_id, want.dividend_snapshot_id)
    assert all(f"@{DAY.isoformat()}#" in str(s) for s in cited), cited
    # The race happened: a lookup now finds the newer partitions.
    for dataset in (CHAIN, dataset_id("hyg"), TIINGO):
        assert f"@{later.isoformat()}#" in racing.bronze_snapshot_id(dataset, later), dataset


# --- the log line ---------------------------------------------------------------


def test_the_log_fields_are_the_routes_line(tmp_path: Path) -> None:
    store = _lake(tmp_path, DAY)
    run = _run(store, "hyg")
    reading = run.reading
    assert list(run.log_fields(code_sha="abc1234").items()) == [
        ("dividend_snapshot", store.bronze_snapshot_id(TIINGO, DAY)),
        ("asset", "hyg"),
        ("as_of", DAY),
        ("moneyness_pct", 5.0),
        ("tenor_days", 30.0),
        ("expiration", DAY + dt.timedelta(days=30)),
        ("chain_snapshot", store.bronze_snapshot_id(CHAIN, DAY)),
        ("ohlcv_snapshot", store.bronze_snapshot_id(dataset_id("hyg"), DAY)),
        ("code_sha", "abc1234"),
        ("anchors", len(reading.anchors.readings)),
        ("dispersion", reading.anchors.dispersion),
        ("realised_alpha", reading.realised.alpha if reading.realised else None),
        ("alpha_gap", reading.alpha_gap),
    ]
    assert len(reading.anchors.readings) == 3


def test_the_log_fields_say_what_was_not_read(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed(store, DAY, datasets=("chain",))
    fields = _run(store, "tlt").log_fields(code_sha="x")
    assert (fields["dividend_snapshot"], fields["ohlcv_snapshot"]) == (None, None)
    assert fields["realised_alpha"] is None


# --- what the reads cost ----------------------------------------------------------


class _CountingStore(DeltaLakeStore):
    """Counts a Delta table open, a listing of its add-actions, a partition
    read and a projected read (``dividends._read``'s frame)."""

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


_COUNTED = ("open", "add_actions", "partition", "columns")
#: Per call, cold then warm, keyed by (Tiingo in the lake, asset): ``_COUNTED``
#: in order. ``tlt`` has no OHLCV; ``qqq`` no Tiingo rows of its own.
_COSTS = {
    (True, "hyg"): [(3, 3, 2, 1), (0, 0, 0, 0)],
    (True, "qqq"): [(3, 3, 2, 1), (0, 0, 0, 0)],
    (True, "tlt"): [(3, 3, 1, 1), (1, 1, 0, 0)],
    (False, "hyg"): [(3, 3, 2, 0), (1, 1, 0, 0)],
    (False, "tlt"): [(3, 3, 1, 0), (2, 2, 0, 0)],
}
#: The same, measured on 0c690d5's route body (``read_bronze_as_of`` on the
#: chain, ``load_ohlcv_series``, ``dividend_lookup``, ``read_surface``, then
#: ``bronze_snapshot_id`` twice and ``dividend_snapshot_id`` for the ids).
#: Each second lookup was free when it succeeded and cost one more open each
#: time it re-ran a failed resolve (no OHLCV, no Tiingo). Every count above
#: is equal or lower.
_BASE_COSTS = {
    (True, "hyg"): [(3, 3, 2, 1), (0, 0, 0, 0)],
    (True, "qqq"): [(3, 3, 2, 1), (0, 0, 0, 0)],
    (True, "tlt"): [(4, 4, 1, 1), (2, 2, 0, 0)],
    (False, "hyg"): [(4, 4, 2, 0), (2, 2, 0, 0)],
    (False, "tlt"): [(5, 5, 1, 0), (4, 4, 0, 0)],
}


def test_the_costs_pinned_are_no_higher_than_before_the_move() -> None:
    assert _COSTS.keys() == _BASE_COSTS.keys()
    for key, runs in _COSTS.items():
        for got, base in zip(runs, _BASE_COSTS[key], strict=True):
            assert all(g <= b for g, b in zip(got, base, strict=True)), (key, got, base)


@pytest.mark.parametrize(("tiingo", "asset"), list(_COSTS))
def test_citing_the_reads_costs_no_extra_lake_call(
    tmp_path: Path, tiingo: bool, asset: str
) -> None:
    store = _CountingStore(tmp_path)
    _seed(store, DAY, datasets=("chain", "ohlcv", "tiingo") if tiingo else ("chain", "ohlcv"))
    costs = []
    for _ in range(2):
        store.calls.clear()
        _run(store, asset)
        costs.append(tuple(store.calls[k] for k in _COUNTED))
    assert costs == _COSTS[(tiingo, asset)]


def test_no_chain_reads_nothing_else(tmp_path: Path) -> None:
    """The chain is read first; without one there is nothing to read the
    closes or the yield for."""
    store = _CountingStore(tmp_path)
    _seed(store, DAY, datasets=("ohlcv", "tiingo"))
    with pytest.raises(DataNotKnown):
        _run(store, "spy")
    assert (store.calls["partition"], store.calls["columns"]) == (0, 0)
