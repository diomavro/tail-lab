"""Tests for the per-name data-coverage grid (``research/name_coverage.py``).

The route-level tests (``tests/test_api_coverage.py``) pin the served body;
these pin what the research function reads: that nothing ingested after
``as_of`` is counted (``docs/STANDARDS.md`` §a, ``docs/adr/0037``'s
future-partition rule), that the result cites every snapshot it read, and
the per-year arithmetic at its edges. Expected counts are derived from the
dates each dataset was seeded with, never read back from the function.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pytest
from deltalake import DeltaTable

from tail_lab.contracts.ohlcv import dataset_id
from tail_lab.lake.store import DataNotKnown, DeltaLakeStore
from tail_lab.research import dividends
from tail_lab.research.dividends import DATASET as TIINGO_DATASET
from tail_lab.research.name_coverage import (
    CoverageYear,
    _by_year,
    compute_name_coverage,
)
from tail_lab.research.regimes.timeline import VIX_DATASET
from tests.test_api_putlab import _seed_ohlcv, _seed_vix
from tests.test_research_dividends import seed_tiingo_eod

DAY = dt.date(2026, 6, 30)  # a Tuesday
#: The next session: a partition landing here is the nearest possible future.
NEXT = DAY + dt.timedelta(days=1)
SPY_N = 320
SHORT_N = 100


@pytest.fixture(autouse=True)
def _fresh_dividend_memo() -> None:
    # The tiingo_eod snapshot is memoised by (lake location, snapshot id);
    # each test's lake is new, but clear anyway so no test leans on another.
    dividends._memo.clear()


def _seed_day(store: DeltaLakeStore, day: dt.date, *, n: int) -> None:
    """Everything the grid reads, ingested on ``day``."""
    _seed_ohlcv(store, "spy", day, n=n)
    _seed_ohlcv(store, "aapl", day, n=SHORT_N)
    _seed_vix(store, day, n=n)
    seed_tiingo_eod(store, ["spy", "aapl", "dia"], day, n=n)


def _per_year(dates: pd.DatetimeIndex) -> dict[int, int]:
    return {int(y): int(c) for y, c in dates.year.value_counts().items()}


@pytest.fixture
def store(tmp_path: Path) -> DeltaLakeStore:
    s = DeltaLakeStore(tmp_path)
    _seed_day(s, DAY, n=SPY_N)
    return s


# --- point in time -----------------------------------------------------------


def test_a_partition_ingested_after_as_of_is_never_seen(tmp_path: Path) -> None:
    """The adversarial look-ahead test. ``both`` holds the ``DAY`` partition
    plus a later one on the very next day -- more SPY history, a session
    past ``DAY``, a different VIX and Tiingo, and a name (MSFT) that exists
    only there. Asked as of ``DAY``, it must answer exactly as a lake that
    never received the later partition, cite only ``DAY``'s snapshots, and
    not know MSFT. Asked as of the next day, it must answer differently,
    or the test would pass on a later partition the reads cannot tell apart."""
    truth, both = DeltaLakeStore(tmp_path / "truth"), DeltaLakeStore(tmp_path / "both")
    _seed_day(truth, DAY, n=SPY_N)
    _seed_day(both, DAY, n=SPY_N)
    _seed_day(both, NEXT, n=SPY_N + 200)
    _seed_ohlcv(both, "msft", NEXT, n=SPY_N)

    for name in ("spy", "aapl", "dia"):
        want = compute_name_coverage(truth, symbol=name, as_of=DAY)
        got = compute_name_coverage(both, symbol=name, as_of=DAY)
        assert got == want, name
        assert got.snapshot_ids  # the comparison below is not vacuous
        assert all(f"@{DAY.isoformat()}#" in s for s in got.snapshot_ids), got.snapshot_ids
        later = compute_name_coverage(both, symbol=name, as_of=NEXT)
        assert later.coverage.model_dump(exclude={"as_of"}) != got.coverage.model_dump(
            exclude={"as_of"}
        ), name

    with pytest.raises(DataNotKnown):
        compute_name_coverage(both, symbol="msft", as_of=DAY)
    assert compute_name_coverage(both, symbol="msft", as_of=NEXT).has_ohlcv


def test_it_reads_the_partition_landing_on_as_of_itself(store: DeltaLakeStore) -> None:
    """The as-of bound is inclusive: a read of any date before ``DAY`` finds
    no partition at all, so the grid would be a 404."""
    result = compute_name_coverage(store, symbol="aapl", as_of=DAY)
    assert result.has_ohlcv and result.has_tiingo
    assert result.coverage.vix  # VIX was found on DAY too
    with pytest.raises(DataNotKnown):
        compute_name_coverage(store, symbol="aapl", as_of=DAY - dt.timedelta(days=1))


# --- what it cites -----------------------------------------------------------


def test_the_result_cites_every_snapshot_it_read_in_read_order(store: DeltaLakeStore) -> None:
    result = compute_name_coverage(store, symbol="AAPL", as_of=DAY)
    assert result.snapshot_ids == (
        store.bronze_snapshot_id(dataset_id("spy"), DAY),
        store.bronze_snapshot_id(dataset_id("aapl"), DAY),
        store.bronze_snapshot_id(TIINGO_DATASET, DAY),
        store.bronze_snapshot_id(VIX_DATASET, DAY),
    )


def test_spy_cites_its_ohlcv_once(store: DeltaLakeStore) -> None:
    ids = compute_name_coverage(store, symbol="spy", as_of=DAY).snapshot_ids
    assert ids == (
        store.bronze_snapshot_id(dataset_id("spy"), DAY),
        store.bronze_snapshot_id(TIINGO_DATASET, DAY),
        store.bronze_snapshot_id(VIX_DATASET, DAY),
    )


def test_a_dataset_not_read_is_not_cited(tmp_path: Path) -> None:
    """DIA has Tiingo rows but no OHLCV, and this lake has no VIX: neither is
    cited. A Tiingo snapshot that lacks the name (XLK) was still read, so it
    is cited."""
    s = DeltaLakeStore(tmp_path)
    _seed_ohlcv(s, "spy", DAY, n=SPY_N)
    _seed_ohlcv(s, "xlk", DAY, n=SPY_N)
    seed_tiingo_eod(s, ["spy", "dia"], DAY, n=SPY_N)
    spy_id = s.bronze_snapshot_id(dataset_id("spy"), DAY)
    tiingo_id = s.bronze_snapshot_id(TIINGO_DATASET, DAY)

    dia = compute_name_coverage(s, symbol="dia", as_of=DAY)
    assert (dia.has_ohlcv, dia.has_tiingo) == (False, True)
    assert dia.coverage.vix == []
    assert dia.snapshot_ids == (spy_id, tiingo_id)

    xlk = compute_name_coverage(s, symbol="xlk", as_of=DAY)
    assert (xlk.has_ohlcv, xlk.has_tiingo) == (True, False)
    assert xlk.snapshot_ids == (spy_id, s.bronze_snapshot_id(dataset_id("xlk"), DAY), tiingo_id)


def test_a_lake_with_no_tiingo_snapshot_cites_only_ohlcv(tmp_path: Path) -> None:
    s = DeltaLakeStore(tmp_path)
    _seed_ohlcv(s, "spy", DAY, n=SPY_N)
    _seed_ohlcv(s, "aapl", DAY, n=SHORT_N)
    result = compute_name_coverage(s, symbol="aapl", as_of=DAY)
    assert (result.has_ohlcv, result.has_tiingo) == (True, False)
    assert result.snapshot_ids == (
        s.bronze_snapshot_id(dataset_id("spy"), DAY),
        s.bronze_snapshot_id(dataset_id("aapl"), DAY),
    )


def test_the_log_fields_carry_the_result(store: DeltaLakeStore) -> None:
    result = compute_name_coverage(store, symbol="aapl", as_of=DAY)
    assert result.log_fields() == {
        "symbol": "aapl",
        "as_of": DAY,
        "has_ohlcv": True,
        "has_tiingo": True,
        "quotes_collected": True,
        "snapshots": ";".join(result.snapshot_ids),
    }


# --- refusals ----------------------------------------------------------------


def test_no_spy_calendar_is_data_not_known(tmp_path: Path) -> None:
    s = DeltaLakeStore(tmp_path)
    _seed_ohlcv(s, "aapl", DAY, n=SHORT_N)
    # The message is the 404's body, byte for byte.
    with pytest.raises(DataNotKnown) as refused:
        compute_name_coverage(s, symbol="aapl", as_of=DAY)
    assert str(refused.value) == "no SPY calendar known as of that date"


def test_a_name_with_neither_dataset_is_data_not_known(store: DeltaLakeStore) -> None:
    with pytest.raises(DataNotKnown) as refused:
        compute_name_coverage(store, symbol="NOPE", as_of=DAY)
    assert str(refused.value) == "no OHLCV or Tiingo rows for 'nope'"


# --- the per-year arithmetic -------------------------------------------------


def test_counts_follow_each_datasets_own_dates(store: DeltaLakeStore) -> None:
    result = compute_name_coverage(store, symbol="aapl", as_of=DAY)
    spy = pd.bdate_range(end=DAY, periods=SPY_N)
    short = pd.bdate_range(end=DAY, periods=SHORT_N)
    first = int(spy.min().year)  # SPY's history starts mid-year: partial
    want_ohlcv = [
        CoverageYear(year=y, sessions_present=n_short, sessions_expected=_per_year(spy)[y])
        for y, n_short in sorted(_per_year(short).items())
    ]
    assert first not in _per_year(short)
    # AAPL's 100 sessions all fall in SPY's one full year; SPY's partial
    # first year holds no AAPL rows, so it is not listed at all.
    assert result.coverage.ohlcv == want_ohlcv
    # Tiingo runs the full SPY_N sessions; its first year has no denominator.
    assert result.coverage.tiingo_eod == [
        CoverageYear(
            year=y, sessions_present=n, sessions_expected=None if y == first else _per_year(spy)[y]
        )
        for y, n in sorted(_per_year(spy).items())
    ]
    assert result.coverage.quotes_collected is True


def test_no_dates_is_an_empty_grid() -> None:
    assert _by_year(None, pd.bdate_range(end=DAY, periods=SPY_N)) == []


def test_a_reference_starting_in_the_first_week_of_january_counts_that_year() -> None:
    reference = pd.bdate_range("2025-01-02", "2026-06-30")
    rows = _by_year(reference, reference)
    assert rows[0] == CoverageYear(
        year=2025,
        sessions_present=len(reference[reference.year == 2025]),
        sessions_expected=len(reference[reference.year == 2025]),
    )


def test_a_reference_starting_after_the_first_week_leaves_that_year_unreferenced() -> None:
    reference = pd.bdate_range("2025-01-09", "2026-06-30")
    rows = _by_year(reference, reference)
    assert rows[0] == CoverageYear(
        year=2025, sessions_present=len(reference[reference.year == 2025]), sessions_expected=None
    )
    assert rows[1].sessions_expected == len(reference[reference.year == 2026])


def test_a_date_off_the_reference_calendar_never_pushes_present_past_expected() -> None:
    reference = pd.bdate_range("2025-01-02", "2025-12-31")
    saturday = pd.DatetimeIndex([pd.Timestamp("2025-03-08")])
    rows = _by_year(reference.union(saturday), reference)
    assert rows == [
        CoverageYear(year=2025, sessions_present=len(reference), sessions_expected=len(reference))
    ]


def test_history_before_the_reference_keeps_its_own_count() -> None:
    reference = pd.bdate_range("2025-01-02", "2025-12-31")
    dates = pd.bdate_range("2023-01-02", "2025-12-31")
    rows = {r.year: r for r in _by_year(dates, reference)}
    assert rows[2023] == CoverageYear(
        year=2023, sessions_present=len(dates[dates.year == 2023]), sessions_expected=None
    )
    assert rows[2025].sessions_expected == len(reference)


# --- the ids are the reads' own, at no extra cost -------------------------------


class _CountingStore(DeltaLakeStore):
    """Counts the store's three expensive operations: a Delta table open,
    a listing of its add-actions and a partition read."""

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


#: (open, add_actions, partition) per call, cold then warm, measured on the
#: route before the move (db9d0db), when no snapshot id was gathered at all.
#: Citing the reads must not cost one more open: with no ``tiingo_eod``
#: snapshot a second lookup re-ran the failed resolve (~1.3 s on Tigris).
_BASE_COSTS = {
    (True, "aapl"): [(4, 4, 3), (0, 0, 0)],
    (True, "spy"): [(3, 3, 2), (0, 0, 0)],
    (False, "aapl"): [(4, 4, 3), (1, 1, 0)],
    (False, "spy"): [(3, 3, 2), (1, 1, 0)],
}


@pytest.mark.parametrize(("tiingo", "name"), list(_BASE_COSTS))
def test_citing_the_reads_costs_no_extra_lake_call(tmp_path: Path, tiingo: bool, name: str) -> None:
    store = _CountingStore(tmp_path)
    _seed_ohlcv(store, "spy", DAY, n=SPY_N)
    _seed_ohlcv(store, "aapl", DAY, n=SHORT_N)
    _seed_vix(store, DAY, n=SPY_N)
    if tiingo:
        seed_tiingo_eod(store, ["spy", "aapl"], DAY, n=SPY_N)
    costs = []
    for _ in range(2):
        store.calls.clear()
        result = compute_name_coverage(store, symbol=name, as_of=DAY)
        costs.append((store.calls["open"], store.calls["add_actions"], store.calls["partition"]))
    assert costs == _BASE_COSTS[(tiingo, name)]
    assert len(result.snapshot_ids) == (name != "spy") + 2 + tiingo


def test_an_ingest_during_a_read_does_not_change_what_is_cited(tmp_path: Path) -> None:
    """Every partition read here sees a newer partition of its dataset land
    while it is being read (resolve TTL zero, as at the moment the store's
    45 s window expires). The grid counts the partition it read, so it must
    cite that one: it must equal the grid of a lake the ingest never reached,
    ids included. ``tiingo_eod`` is not raced: it is read projected, through
    ``research/dividends.py``'s own memo, not through a partition read."""
    later = DAY + dt.timedelta(days=2)
    landed: list[str] = []

    class Racing(DeltaLakeStore):
        _RESOLVE_TTL_S = 0.0

        def _read_bronze_partition(self, table_uri: str, snapshot_date: dt.date) -> pd.DataFrame:
            frame = super()._read_bronze_partition(table_uri, snapshot_date)
            dataset = table_uri.rstrip("/").rsplit("/", 1)[-1]
            if dataset not in landed:
                landed.append(dataset)
                if dataset == VIX_DATASET:
                    _seed_vix(self, later, n=SPY_N + 2)
                else:
                    _seed_ohlcv(self, dataset.removeprefix("ohlcv_"), later, n=SPY_N + 2)
            return frame

    truth = DeltaLakeStore(tmp_path / "truth")
    _seed_day(truth, DAY, n=SPY_N)
    racing = Racing(tmp_path / "racing")
    _seed_day(racing, DAY, n=SPY_N)

    got = compute_name_coverage(racing, symbol="aapl", as_of=later)
    assert sorted(landed) == sorted([dataset_id("spy"), dataset_id("aapl"), VIX_DATASET])
    assert got == compute_name_coverage(truth, symbol="aapl", as_of=later)
    assert all(f"@{DAY.isoformat()}#" in s for s in got.snapshot_ids), got.snapshot_ids
    # The race happened: a lookup now finds the newer partitions.
    assert racing.bronze_snapshot_id(VIX_DATASET, later).startswith(f"vix@{later.isoformat()}#")
