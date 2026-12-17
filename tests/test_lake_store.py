"""The two invariants that matter most (README "hard principles"):
point-in-time correctness and bronze immutability.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pytest

from tail_lab.lake.store import BronzeSnapshotMissing, DataNotKnown, DeltaLakeStore

DATASET = "vix"


def _frame(dates: list[str], closes: list[float]) -> pd.DataFrame:
    return pd.DataFrame({"date": pd.to_datetime(dates), "close": closes})


def test_no_look_ahead(tmp_path: Path) -> None:
    """A backtest reading as-of an earlier date must never see a snapshot
    ingested later — the #1 invariant (README)."""
    store = DeltaLakeStore(tmp_path)

    day1 = dt.date(2026, 1, 5)
    day2 = dt.date(2026, 1, 6)

    snapshot_day1 = _frame(["2026-01-02", "2026-01-05"], [15.0, 16.0])
    snapshot_day2 = _frame(["2026-01-02", "2026-01-05", "2026-01-06"], [15.0, 16.0, 17.0])

    store.write_bronze(DATASET, day1, snapshot_day1)
    store.write_bronze(DATASET, day2, snapshot_day2)

    as_of_day1 = store.read_bronze_as_of(DATASET, day1)
    assert dt.date(2026, 1, 6) not in set(as_of_day1["date"].dt.date)
    assert len(as_of_day1) == 2

    as_of_day2 = store.read_bronze_as_of(DATASET, day2)
    assert len(as_of_day2) == 3

    # Reading as of a date strictly before any snapshot exists must fail
    # loudly, not silently return the wrong (future) data.
    with pytest.raises(LookupError):
        store.read_bronze_as_of(DATASET, dt.date(2026, 1, 1))


def test_restated_value_does_not_leak_into_earlier_asof_read(tmp_path: Path) -> None:
    """A restated/revised observation (docs/adr/0009: 'restated events are a
    new bronze write with a later timestamp') must not change an as-of read
    of the original ingest date -- even though the *same calendar date* is
    revised, not just extended with new dates. Adversarial: the revision is
    constructed so it WOULD change the answer if it leaked."""
    store = DeltaLakeStore(tmp_path)

    day1 = dt.date(2026, 1, 5)
    day2 = dt.date(2026, 1, 6)  # a later ingest that restates 2026-01-02

    original = _frame(["2026-01-02", "2026-01-05"], [15.0, 16.0])
    restated = _frame(["2026-01-02", "2026-01-05"], [999.0, 16.0])  # 2026-01-02 revised

    store.write_bronze(DATASET, day1, original)
    store.write_bronze(DATASET, day2, restated)

    as_of_day1 = store.read_bronze_as_of(DATASET, day1)
    close_by_date = dict(zip(as_of_day1["date"].dt.date, as_of_day1["close"], strict=True))
    assert close_by_date[dt.date(2026, 1, 2)] == 15.0  # the original value, not 999.0
    assert 999.0 not in as_of_day1["close"].tolist()

    # The restatement IS visible once the simulation clock reaches day2.
    as_of_day2 = store.read_bronze_as_of(DATASET, day2)
    assert (
        dict(zip(as_of_day2["date"].dt.date, as_of_day2["close"], strict=True))[dt.date(2026, 1, 2)]
        == 999.0
    )


def test_bronze_is_immutable(tmp_path: Path) -> None:
    """Re-ingesting the same day must never mutate the existing bronze
    partition. Verified at the Delta transaction-log level (the physical
    equivalent of the old "raw file bytes/mtime unchanged" check): a no-op
    write issues no new Delta commit, so the table version and the resolved
    partition's file listing are byte-for-byte identical before and after."""
    from deltalake import DeltaTable

    store = DeltaLakeStore(tmp_path)
    ingest_date = dt.date(2026, 1, 5)
    table_uri = str(tmp_path / "bronze" / DATASET)

    original = _frame(["2026-01-05"], [16.0])
    location = store.write_bronze(DATASET, ingest_date, original)

    table_after_first_write = DeltaTable(table_uri)
    version_after_first_write = table_after_first_write.version()
    files_after_first_write = sorted(
        table_after_first_write.get_add_actions(flatten=True).column("path").to_pylist()
    )

    # A second ingest for the same day, with DIFFERENT data, must be a no-op:
    # no new Delta commit, same location, same files on disk.
    different = _frame(["2026-01-05"], [999.0])
    second_location = store.write_bronze(DATASET, ingest_date, different)

    table_after_second_write = DeltaTable(table_uri)
    assert second_location == location
    assert table_after_second_write.version() == version_after_first_write
    assert (
        sorted(table_after_second_write.get_add_actions(flatten=True).column("path").to_pylist())
        == files_after_first_write
    )

    stored = store.read_bronze_as_of(DATASET, ingest_date)
    assert stored["close"].iloc[0] == 16.0


def test_bronze_snapshot_id_is_stable_and_content_addressed(tmp_path: Path) -> None:
    """Reproducibility (docs/adr/0012): the snapshot id must be stable for the
    same resolved snapshot, and must change when the snapshot content changes
    — this is what a result cites in place of a lakeFS commit id."""
    store = DeltaLakeStore(tmp_path)
    day1 = dt.date(2026, 1, 5)
    day2 = dt.date(2026, 1, 6)

    store.write_bronze(DATASET, day1, _frame(["2026-01-05"], [16.0]))

    snapshot_id_1 = store.bronze_snapshot_id(DATASET, day1)
    snapshot_id_1_again = store.bronze_snapshot_id(DATASET, day1)
    assert snapshot_id_1 == snapshot_id_1_again
    assert snapshot_id_1.startswith(f"{DATASET}@2026-01-05#")

    # A later, different snapshot must resolve to a different id.
    store.write_bronze(DATASET, day2, _frame(["2026-01-06"], [17.0]))
    snapshot_id_2 = store.bronze_snapshot_id(DATASET, day2)
    assert snapshot_id_2 != snapshot_id_1
    assert snapshot_id_2.startswith(f"{DATASET}@2026-01-06#")

    # Reading as of day1 must still resolve to the day1 snapshot id, even
    # though a later snapshot now exists (no-look-ahead applies to the id too).
    assert store.bronze_snapshot_id(DATASET, day1) == snapshot_id_1

    with pytest.raises(LookupError):
        store.bronze_snapshot_id(DATASET, dt.date(2026, 1, 1))


def test_silver_and_gold_round_trip(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    df = _frame(["2026-01-02", "2026-01-05"], [15.0, 16.0])

    store.write_silver(DATASET, df)
    assert store.read_silver(DATASET).equals(df)

    store.write_gold(DATASET, df)
    assert store.read_gold(DATASET).equals(df)


def test_as_of_ignores_non_date_bronze_partition_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partition value that isn't a parseable ISO date must be ignored by
    as-of resolution, not crash it -- the Delta-backed equivalent of the old
    "stray non-date subdirectory" defensive test. Under Delta the
    transaction log is authoritative, so a stray value can't land there
    through the public API; this exercises the same defensive parsing
    (`dt.date.fromisoformat` inside a try/except) directly by injecting one
    via the partition-listing seam."""
    store = DeltaLakeStore(tmp_path)
    ingest_date = dt.date(2026, 1, 5)
    store.write_bronze(DATASET, ingest_date, _frame(["2026-01-05"], [16.0]))

    real = store._existing_bronze_ingest_date_strings
    monkeypatch.setattr(
        store,
        "_existing_bronze_ingest_date_strings",
        lambda table_uri: real(table_uri) | {"not-a-date"},
    )

    result = store.read_bronze_as_of(DATASET, ingest_date)
    assert result["close"].iloc[0] == 16.0


def test_read_missing_dataset_raises(tmp_path: Path) -> None:
    """Each absence is a ``DataNotKnown``, the one type the API maps to 404
    (``docs/adr/0037`` Decision 2), never a bare ``LookupError``."""
    store = DeltaLakeStore(tmp_path)
    with pytest.raises(DataNotKnown):
        store.read_bronze_as_of("nonexistent", dt.date(2026, 1, 1))
    with pytest.raises(DataNotKnown, match="no silver data"):
        store.read_silver("nonexistent")
    with pytest.raises(DataNotKnown, match="no gold data"):
        store.read_gold("nonexistent")


class _NoFilesToHash(DeltaLakeStore):
    """A partition the log lists but no file of which the digest can find."""

    def _digest_snapshot_id(
        self,
        dataset: str,
        snapshot_date: dt.date,
        actions: pa.Table,
    ) -> str | None:
        return None


def test_a_partition_with_no_files_has_no_snapshot_id(tmp_path: Path) -> None:
    """A dataset-independent constant would look like provenance, so the id
    is refused, as data not known."""
    store = _NoFilesToHash(tmp_path)
    day = dt.date(2026, 1, 5)
    store.write_bronze(DATASET, day, _frame(["2026-01-02"], [15.0]))
    with pytest.raises(DataNotKnown, match="no files in the 2026-01-05 partition of 'vix'"):
        store.bronze_snapshot_id(DATASET, day)


def test_data_not_known_is_a_lookup_error_and_the_bronze_absence_is_one() -> None:
    """Every existing ``except LookupError`` must still catch the new type, and
    ``BronzeSnapshotMissing`` reaches the 404 handler through it."""
    assert issubclass(DataNotKnown, LookupError)
    assert issubclass(BronzeSnapshotMissing, DataNotKnown)
    # A missing column (KeyError) is a LookupError but never "not known as of".
    assert not issubclass(KeyError, DataNotKnown)


def test_query_via_duckdb(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    df = _frame(["2026-01-02", "2026-01-05"], [15.0, 16.0])
    location = store.write_silver(DATASET, df)

    result = store.query(f"SELECT COUNT(*) AS n FROM delta_scan('{Path(location).as_posix()}')")
    assert int(result["n"].iloc[0]) == 2


def test_bronze_snapshot_id_is_addressed_on_content_not_on_the_write(tmp_path: Path) -> None:
    """Same rows must give the same id, in a lake that has never seen the other.

    This is the direction `docs/adr/0012` depends on -- the id stands in for a
    lakeFS commit and must prove "this result was computed from exactly this
    data", which only works if the id can be recomputed from any copy of the
    rows. A first version of the log-based digest hashed the add-action `path`,
    which carries a write-time UUID, so byte-identical data written twice gave
    two different ids and neither could be checked against anything but that one
    live table. Nothing caught it, because the only test compared ids whose DATE
    prefixes already differed.
    """
    rows = pd.DataFrame({"a": [1, 2, 3], "b": ["x", "y", "z"]})
    first = DeltaLakeStore(tmp_path / "lake_a")
    second = DeltaLakeStore(tmp_path / "lake_b")
    for store in (first, second):
        store.write_bronze("probe", dt.date(2026, 1, 5), rows)

    assert first.bronze_snapshot_id("probe", dt.date(2026, 1, 5)) == second.bronze_snapshot_id(
        "probe", dt.date(2026, 1, 5)
    )


def test_bronze_snapshot_id_changes_when_the_ROWS_change(tmp_path: Path) -> None:
    """Same dataset, same ingest date, one different value.

    The complementary direction, and the one a digest of nothing would pass:
    replacing the whole computation with a hardcoded constant kept the previous
    tests green, because they only ever compared ids that differed in their date
    prefix anyway.
    """
    same_date = dt.date(2026, 1, 5)
    first = DeltaLakeStore(tmp_path / "one")
    second = DeltaLakeStore(tmp_path / "two")
    first.write_bronze("probe", same_date, pd.DataFrame({"a": [1, 2, 3]}))
    second.write_bronze("probe", same_date, pd.DataFrame({"a": [1, 2, 9]}))

    assert first.bronze_snapshot_id("probe", same_date) != second.bronze_snapshot_id(
        "probe", same_date
    )


def test_bronze_snapshot_id_does_not_read_the_partition(tmp_path: Path) -> None:
    """The whole point: it must cost the log, not the data.

    `docs/STANDARDS.md` §f puts this on the hot path of every backtest, so a
    full read here means a 3.28M-row quote panel materialised and pinned in
    `_frame_cache` -- which evicts by COUNT and never releases it.
    """
    store = DeltaLakeStore(tmp_path)
    store.write_bronze("probe", dt.date(2026, 1, 5), pd.DataFrame({"a": [1, 2, 3]}))

    reads: list[str] = []
    original = store._read_bronze_partition

    def spy(*args: object, **kwargs: object) -> pd.DataFrame:
        reads.append("read")
        return original(*args, **kwargs)  # type: ignore[arg-type]

    store._read_bronze_partition = spy  # type: ignore[method-assign]
    store.bronze_snapshot_id("probe", dt.date(2026, 1, 5))
    assert reads == [], "the snapshot id read the partition's data"


def test_a_filtered_frame_does_not_leak_its_index_into_the_schema(tmp_path: Path) -> None:
    """A second write of a frame whose index survived a filter must not fail.

    pyarrow serialises a non-``RangeIndex`` as a ``__index_level_0__`` **data
    column**, so a frame that has been filtered -- which is what
    ``validate_and_quarantine`` returns whenever it quarantines even one row --
    carries an extra field into a table that does not have it, and
    ``write_deltalake`` rejects it with
    ``SchemaMismatchError: number of fields does not match: N+1 vs N``.

    That message names the schema, not the index, so it reads as a data-contract
    change rather than the plumbing bug it is. Measured 2026-09-19 against the
    production lake, it silently blocked **7 of the 70** universe symbols --
    iwm, xlf, xle, jpm, ba, xom, pltr, exactly those with a quarantined row --
    from ingesting at all, for as long as their bronze tables had existed.
    """
    store = DeltaLakeStore(tmp_path)
    store.write_bronze("ohlcv_test", dt.date(2026, 1, 1), _frame(["2026-01-02"], [1.0]))

    # Any non-default index leaks, so the store's contract is simply "write the
    # frame you were given, whatever its index". The precondition is asserted
    # through pyarrow rather than through the index TYPE, because that is the
    # real mechanism and because pandas collapses most integer indexes back to
    # a RangeIndex -- which does not leak -- so an index-type assertion would
    # pass while testing nothing. (In production the trigger was
    # `validate_and_quarantine` returning a plain `Index` after quarantining a
    # row; pandas 3.0.5 normalises integer indexes aggressively enough that a
    # string index is the stable way to reproduce the same leak here.)
    filtered = _frame(["2026-01-02", "2026-01-03"], [1.0, 2.0]).set_index(pd.Index(["a", "b"]))
    assert "__index_level_0__" in pa.Table.from_pandas(filtered).schema.names, (
        "the fixture must actually leak an index column, or this tests nothing"
    )

    store.write_bronze("ohlcv_test", dt.date(2026, 1, 2), filtered)

    read_back = store.read_bronze_as_of("ohlcv_test", as_of=dt.date(2026, 1, 2))
    assert "__index_level_0__" not in read_back.columns
    assert len(read_back) == 2


def test_bronze_relation_as_of_is_one_snapshot_or_every_partition_up_to_it(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    store.write_bronze(DATASET, dt.date(2026, 1, 2), _frame(["2026-01-02"], [15.0]))
    store.write_bronze(DATASET, dt.date(2026, 1, 5), _frame(["2026-01-05"], [16.0]))
    store.write_bronze(DATASET, dt.date(2026, 1, 9), _frame(["2026-01-09"], [17.0]))

    def closes(history: bool) -> list[float]:
        rel = store.bronze_relation_as_of(DATASET, dt.date(2026, 1, 6), history=history)
        return sorted(store.query(f"SELECT close FROM {rel}")["close"].tolist())

    # The snapshot read_bronze_as_of would resolve -- and, with history, every
    # partition on or before as_of. The 01-09 partition is never in either.
    assert closes(history=False) == [16.0]
    assert closes(history=True) == [15.0, 16.0]
    with pytest.raises(LookupError):
        store.bronze_relation_as_of(DATASET, dt.date(2025, 12, 31))


def test_bronze_ingest_dates_lists_every_partition_sorted(tmp_path: Path) -> None:
    """The Deribit status route counts gaps from this, and the write plan
    asks it whether ANY earlier partition exists -- neither is answerable
    through as-of resolution, which names only the latest snapshot."""
    store = DeltaLakeStore(tmp_path)
    assert store.bronze_ingest_dates("nothing_here") == []
    for day in (dt.date(2026, 10, 30), dt.date(2026, 10, 27), dt.date(2026, 10, 28)):
        store.write_bronze("ds", day, pd.DataFrame({"x": [1]}))
    assert store.bronze_ingest_dates("ds") == [
        dt.date(2026, 10, 27),
        dt.date(2026, 10, 28),
        dt.date(2026, 10, 30),
    ]


def test_earliest_in_partition_ms_reads_exactly_that_partition(tmp_path: Path) -> None:
    """Partition D's own minimum -- not D - 1's smaller one (an as-of read
    over history) nor D + 1's (a read of the newest partition)."""
    from tail_lab.lake.store import earliest_in_partition_ms

    store = DeltaLakeStore(tmp_path)
    day = dt.date(2026, 10, 30)
    for offset, first in (
        (-1, "2026-10-29 09:00"),
        (0, "2026-10-30 12:00"),
        (1, "2026-10-31 08:30"),
    ):
        stamps = pd.to_datetime([first, "2026-10-31 23:00"])
        store.write_bronze("ds", day + dt.timedelta(days=offset), pd.DataFrame({"t": stamps}))
    expected = int(pd.Timestamp("2026-10-30 12:00").value // 1_000_000)
    assert earliest_in_partition_ms(store, "ds", day, "t", event="test") == expected


def test_snapshot_id_after_a_resolving_read_opens_no_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolving the as-of partition already fetches the add-actions the id is
    hashed from, so identifying what was just read must not open the table
    again (it cost ~1.3 s per name on Tigris), and must give the id a cold
    store computes the long way."""
    from tail_lab.lake import store as store_module

    day = dt.date(2026, 1, 5)
    DeltaLakeStore(tmp_path).write_bronze(DATASET, day, _frame(["2026-01-02"], [15.0]))
    opens: list[str] = []

    class CountingTable(store_module.DeltaTable):  # type: ignore[misc]
        def __init__(self, table_uri: str, *args: object, **kwargs: object) -> None:
            opens.append(table_uri)
            super().__init__(table_uri, *args, **kwargs)

    monkeypatch.setattr(store_module, "DeltaTable", CountingTable)
    store = DeltaLakeStore(tmp_path)
    store.read_bronze_as_of(DATASET, day)
    after_read = len(opens)
    snapshot_id = store.bronze_snapshot_id(DATASET, day)
    assert len(opens) == after_read  # no second open for the id
    monkeypatch.undo()
    cold = DeltaLakeStore(tmp_path)
    assert cold.bronze_snapshot_id(DATASET, day) == snapshot_id


def test_read_bronze_snapshot_as_of_is_the_read_and_its_id(tmp_path: Path) -> None:
    """The frame :meth:`read_bronze_as_of` returns, and the id
    :meth:`bronze_snapshot_id` gives for that same partition; absence is the
    same ``LookupError``."""
    store = DeltaLakeStore(tmp_path)
    day, later = dt.date(2026, 1, 5), dt.date(2026, 1, 9)
    store.write_bronze(DATASET, day, _frame(["2026-01-02"], [15.0]))
    store.write_bronze(DATASET, later, _frame(["2026-01-02", "2026-01-08"], [15.0, 22.0]))
    for as_of in (day, later):
        read = store.read_bronze_snapshot_as_of(DATASET, as_of)
        pd.testing.assert_frame_equal(read.frame, store.read_bronze_as_of(DATASET, as_of))
        assert read.snapshot_id == store.bronze_snapshot_id(DATASET, as_of)
    assert store.read_bronze_snapshot_as_of(DATASET, day).snapshot_id.startswith(
        f"{DATASET}@{day.isoformat()}#"
    )
    with pytest.raises(BronzeSnapshotMissing):
        store.read_bronze_snapshot_as_of(DATASET, day - dt.timedelta(days=1))
    # A copy: mutating the returned frame cannot corrupt the cached partition.
    store.read_bronze_snapshot_as_of(DATASET, day).frame.loc[0, "close"] = -1.0
    assert store.read_bronze_as_of(DATASET, day).loc[0, "close"] == 15.0


def test_an_ingest_during_a_read_does_not_change_the_id_it_cites(tmp_path: Path) -> None:
    """The id comes from the resolution the read used. With a zero resolve TTL
    and a new partition landing while the first is being read, a second lookup
    (``bronze_snapshot_id``) names the new partition; the read's own id must
    still name the partition whose rows it returned."""
    day, later = dt.date(2026, 6, 30), dt.date(2026, 7, 2)

    class Racing(DeltaLakeStore):
        _RESOLVE_TTL_S = 0.0

        def _read_bronze_partition(self, table_uri: str, snapshot_date: dt.date) -> pd.DataFrame:
            frame = super()._read_bronze_partition(table_uri, snapshot_date)
            if not self.bronze_partition_exists(DATASET, later):
                self.write_bronze(DATASET, later, _frame(["2026-07-01"], [30.0]))
            return frame

    store = Racing(tmp_path)
    store.write_bronze(DATASET, day, _frame(["2026-06-29"], [15.0]))
    read = store.read_bronze_snapshot_as_of(DATASET, later)
    assert read.frame["close"].tolist() == [15.0]  # the partition it counted
    assert read.snapshot_id.startswith(f"{DATASET}@{day.isoformat()}#")
    # The race is real: a second lookup now resolves to the new partition.
    assert store.bronze_snapshot_id(DATASET, later).startswith(f"{DATASET}@{later.isoformat()}#")
