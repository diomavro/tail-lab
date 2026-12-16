"""The DeltaLakeStore in-process read cache (Phase 0 perf): snapshot-keyed,
self-invalidating, copy-on-read."""

from __future__ import annotations

import datetime as dt
import threading
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

import pandas as pd

from tail_lab.lake.store import DeltaLakeStore


def _frame(vals: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {"date": pd.date_range("2026-01-01", periods=len(vals), freq="D"), "close": vals}
    )


def _count_partition_reads(store: DeltaLakeStore, monkeypatch) -> list[int]:
    calls = [0]
    original = store._read_bronze_partition

    def counting(table_uri: str, snapshot_date: dt.date) -> pd.DataFrame:
        calls[0] += 1
        return original(table_uri, snapshot_date)

    monkeypatch.setattr(store, "_read_bronze_partition", counting)
    return calls


def test_second_read_is_a_cache_hit(tmp_path: Path, monkeypatch) -> None:
    store = DeltaLakeStore(tmp_path)
    store.write_bronze("vix", dt.date(2026, 3, 1), _frame([10.0, 11.0, 12.0]))
    calls = _count_partition_reads(store, monkeypatch)

    a = store.read_bronze_as_of("vix", dt.date(2026, 3, 1))
    b = store.read_bronze_as_of("vix", dt.date(2026, 3, 1))
    # bronze_snapshot_id reuses the same cached frame, no extra partition read.
    store.bronze_snapshot_id("vix", dt.date(2026, 3, 1))

    assert calls[0] == 1  # one physical read, the rest served from cache
    pd.testing.assert_frame_equal(a, b)


def test_cache_returns_a_copy(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    store.write_bronze("vix", dt.date(2026, 3, 1), _frame([10.0, 11.0]))
    first = store.read_bronze_as_of("vix", dt.date(2026, 3, 1))
    first.loc[0, "close"] = 999.0  # mutate the returned frame
    second = store.read_bronze_as_of("vix", dt.date(2026, 3, 1))
    assert second.loc[0, "close"] == 10.0  # cache uncorrupted


def test_new_snapshot_invalidates(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    store._RESOLVE_TTL_S = -1.0  # re-resolve every call, so a new ingest is seen immediately
    store.write_bronze("vix", dt.date(2026, 3, 1), _frame([10.0, 11.0]))

    as_of = dt.date(2026, 3, 5)
    first = store.read_bronze_as_of("vix", as_of)
    assert list(first["close"]) == [10.0, 11.0]

    # A later snapshot resolves to a NEW snapshot_date -> cache miss -> fresh data.
    store.write_bronze("vix", dt.date(2026, 3, 3), _frame([20.0, 21.0, 22.0]))
    second = store.read_bronze_as_of("vix", as_of)
    assert list(second["close"]) == [20.0, 21.0, 22.0]


def test_snapshot_id_stable_and_data_consistent(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    store.write_bronze("vix", dt.date(2026, 3, 1), _frame([10.0, 11.0, 12.0]))
    sid1 = store.bronze_snapshot_id("vix", dt.date(2026, 3, 1))
    sid2 = store.bronze_snapshot_id("vix", dt.date(2026, 3, 1))
    assert sid1 == sid2
    assert sid1.startswith("vix@2026-03-01#")


class _EvictDuringGet(OrderedDict[tuple[str, str], pd.DataFrame]):
    """An LRU whose first ``get`` hit hands the CPU to another thread that
    evicts that very key, and waits (up to a bound) for it to finish -- the
    interleaving a shared store sees under concurrent requests, forced."""

    def __init__(self, evict: Callable[[], object]) -> None:
        super().__init__()
        self.evictor = threading.Thread(target=evict)

    def get(self, key: tuple[str, str], default: pd.DataFrame | None = None) -> pd.DataFrame | None:
        value = super().get(key, default)
        if value is not None and self.evictor.ident is None:
            self.evictor.start()
            self.evictor.join(timeout=0.5)  # with a lock, the evictor is parked behind it
        return value


def test_a_hit_survives_a_concurrent_eviction_of_its_key(tmp_path: Path) -> None:
    # Unlocked, the other thread's popitem lands between get and move_to_end
    # and the hit raises KeyError -- a 500 on a perfectly good read.
    store = DeltaLakeStore(tmp_path)
    day = dt.date(2026, 3, 1)
    store.write_bronze("a", day, _frame([1.0]))
    store.write_bronze("b", day, _frame([2.0]))
    store._FRAME_CACHE_MAX = 1
    store.read_bronze_as_of("b", day)  # resolve "b" now, so the evictor only reads
    store.read_bronze_as_of("a", day)  # "a" is the one resident frame
    lru = _EvictDuringGet(lambda: store.read_bronze_as_of("b", day))  # a miss: evicts "a"
    lru.update(store._frame_cache)
    store._frame_cache = lru
    got = store.read_bronze_as_of("a", day)
    lru.evictor.join(timeout=5)
    assert list(got["close"]) == [1.0]
    assert list(store._frame_cache) == [("b", "2026-03-01")]  # the evictor did run


class _MustHoldLock[K, V](OrderedDict[K, V]):
    """An LRU that fails any touch made without the store's lock held. The
    tests below are single-threaded, so ``locked()`` means this thread holds
    it: an unlocked hit, insert or eviction is caught without a race."""

    def __init__(self, store: DeltaLakeStore) -> None:
        super().__init__()
        self._store = store

    def _check(self) -> None:
        assert self._store._lru_lock.locked(), "LRU touched outside _lru_lock"

    def get(self, key: K, default: V | None = None) -> V | None:
        self._check()
        return super().get(key, default)

    def move_to_end(self, key: K, last: bool = True) -> None:
        self._check()
        super().move_to_end(key, last)

    def popitem(self, last: bool = True) -> tuple[K, V]:
        self._check()
        return super().popitem(last)

    def __setitem__(self, key: K, value: V) -> None:
        self._check()
        super().__setitem__(key, value)


def test_the_frame_lru_is_only_touched_under_the_lock(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    day = dt.date(2026, 3, 1)
    for name in ("a", "b"):
        store.write_bronze(name, day, _frame([1.0]))
    store._FRAME_CACHE_MAX = 1
    lru: _MustHoldLock[tuple[str, str], pd.DataFrame] = _MustHoldLock(store)
    store._frame_cache = lru
    store.read_bronze_as_of("a", day)  # miss, insert
    store.read_bronze_as_of("a", day)  # hit
    store.read_bronze_as_of("b", day)  # miss, insert, evict "a"
    assert list(lru) == [("b", "2026-03-01")]


def test_the_history_lru_is_only_touched_under_the_lock(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    day = dt.date(2026, 3, 1)
    store.write_bronze("h", day, pd.DataFrame({"k": ["x"], "v": [1.0]}))
    store._HISTORY_CACHE_MAX = 1
    lru: _MustHoldLock[
        tuple[str, tuple[dt.date, ...], tuple[str, ...], tuple[tuple[str, str], ...]], pd.DataFrame
    ] = _MustHoldLock(store)
    store._history_cache = lru
    store.read_bronze_history_as_of("h", day, columns=["v"], equals={"k": "x"})  # miss
    store.read_bronze_history_as_of("h", day, columns=["v"], equals={"k": "x"})  # hit
    store.read_bronze_history_as_of("h", day, columns=["k"], equals={"k": "x"})  # evict
    assert len(lru) == 1
