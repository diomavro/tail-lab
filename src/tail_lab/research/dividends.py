"""Point-in-time dividend yields for pricing: the one place research reads
``tiingo_eod`` (`docs/DATA_CONTRACTS.md` #14).

Every pricing entry point that holds the store -- a single backtest, the
universe ranking, a portfolio, the metric screen, the sweep, the roll
schedule, the Surface -- asks :func:`dividend_lookup` for a symbol and passes
the returned callable down to the pure pricing code. The Book's index leg
asks :func:`index_history` for SPY's rows (it needs ``adj_close``) and SPY's
yields, from the same memoised snapshot. One reader, so the headline and its
siblings can never price on different dividend bases.

Reading cost: one projected bronze read per snapshot, then every symbol's
:class:`~tail_lab.transforms.dividend_yield.DividendYields` is built once and
memoised on the lake and snapshot id (the store's own snapshot-id cache makes
that lookup cheap), rather than copying the ~400k-row frame per request.

Absence is a value, never an error: before the first Tiingo ingest (no key,
CI, test lakes) or for a symbol ingestion withheld, every date reads
``q = 0`` labelled ``unknown``. A store *bug* is not absence -- see
:func:`_read`.
"""

from __future__ import annotations

import datetime as dt
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import pandas as pd

from tail_lab.contracts.tiingo_eod import DATASET
from tail_lab.lake.store import LakeStore
from tail_lab.transforms.dividend_yield import (
    DividendYield,
    DividendYields,
    build_dividend_yields,
)

__all__ = [
    "INDEX_SYMBOL",
    "UNKNOWN",
    "DividendLookup",
    "IndexHistory",
    "SymbolDividends",
    "SymbolSessions",
    "dividend_lookup",
    "dividend_snapshot_id",
    "index_history",
    "session_dates",
]

#: ``q`` on a date for one symbol.
DividendLookup = Callable[[dt.date], DividendYield]

UNKNOWN = DividendYield(0.0, "unknown", 0, (), None)

#: The symbol the Book's unhedged S&P 500 leg is built from.
INDEX_SYMBOL = "spy"

_COLUMNS = ["symbol", "trade_date", "close", "adj_close", "div_cash", "split_factor"]
#: Two, not more: only the newest snapshot serves today's prices, and each
#: holds a ~60 MB table plus its session cache on a 1 GB VM. The second
#: covers a request for an as_of before the latest weekly ingest.
_MEMO_MAX = 2
_lock = threading.Lock()
#: Never pruned, on purpose: a pruned key's old lock can still be held by a
#: thread that fetched it before the prune, so a re-request on a fresh lock
#: would build the same snapshot twice at once (review round 6 reproduced it).
#: Unpruned, this grows by one tiny lock per (lake, weekly snapshot) seen.
_build_locks: dict[tuple[str, str], threading.Lock] = {}
#: Keyed on (lake location, snapshot id): a snapshot id is unique within one
#: lake only -- its digest is column statistics, and two lakes (tests, or a
#: scratch lake beside production) can share one.
_memo: dict[tuple[str, str], _Snapshot] = {}


@dataclass(frozen=True)
class IndexHistory:
    """SPY's Tiingo rows (``trade_date``, ``close``, ``adj_close``,
    ``div_cash``, ``split_factor``) and its yields, from one snapshot.
    ``rows`` is shared by every caller of the memo: never mutate it."""

    rows: pd.DataFrame
    yields: DividendYields
    snapshot_id: str | None

    @classmethod
    def from_rows(cls, rows: pd.DataFrame, snapshot_id: str | None = None) -> IndexHistory:
        """Rows already in hand (tests, and the memo's own build)."""
        return cls(rows, DividendYields(INDEX_SYMBOL, rows), snapshot_id)


@dataclass(frozen=True)
class _Snapshot:
    """What one ``tiingo_eod`` snapshot memoises: every symbol's yields
    (built without ``adj_close``), plus SPY's rows, ``adj_close`` included,
    for the Book (small: one symbol's ~8,500 sessions, under 0.5 MB)."""

    yields: Mapping[str, DividendYields]
    index_rows: pd.DataFrame


@dataclass(frozen=True)
class SymbolDividends:
    """A symbol's yield lookup plus the snapshot it came from (for a
    result's ``snapshot_ids``; ``None`` when there was no snapshot)."""

    lookup: DividendLookup
    snapshot_id: str | None


def _key_lock(key: tuple[str, str]) -> threading.Lock:
    with _lock:
        return _build_locks.setdefault(key, threading.Lock())


def _unknown(_day: dt.date) -> DividendYield:
    return UNKNOWN


def _build(frame: pd.DataFrame) -> _Snapshot:
    """``frame`` is this build's own fresh read (the store returns a copy),
    and is consumed: only SPY's rows keep ``adj_close``. Each symbol's yields
    hold numpy views of its float block, so building them on a frame still
    carrying ``adj_close`` kept every symbol's copy alive in the memo (+27%);
    dropping it in place, not via a copy, also keeps the build's peak down."""
    rows = frame[frame["symbol"] == INDEX_SYMBOL].reset_index(drop=True)
    del frame["adj_close"]
    return _Snapshot(build_dividend_yields(frame), rows)


def _read(store: LakeStore, as_of: dt.date) -> tuple[_Snapshot, str] | None:
    try:
        snapshot_id = store.bronze_snapshot_id(DATASET, as_of)
    except KeyError:
        # A LookupError subclass, but a store bug (a missing column), not an
        # absent snapshot: never let it become a silent q = 0.
        raise
    except LookupError:
        return None
    key = (store.location, snapshot_id)
    with _lock:
        cached = _memo.get(key)
    if cached is None:
        # Single flight: the universe ranking asks from 8 threads at once, and
        # on a cold cache (every deploy, every weekly ingest) each would read
        # and build the ~400k-row table -- measured +562 MB peak on a 1 GB VM.
        # One builds; the rest wait on this key's lock and then find it
        # memoised. Per key, so a cold read for one lake or snapshot never
        # queues behind another's slow S3 read.
        with _key_lock(key):
            with _lock:
                cached = _memo.get(key)
            if cached is None:
                frame = store.read_bronze_columns_as_of(DATASET, as_of, _COLUMNS)
                cached = _build(frame)
                with _lock:
                    if len(_memo) >= _MEMO_MAX:
                        _memo.pop(next(iter(_memo)))
                    _memo[key] = cached
    return cached, snapshot_id


def dividend_snapshot_id(store: LakeStore, as_of: dt.date) -> str | None:
    """The ``tiingo_eod`` snapshot known on ``as_of`` (``None`` without one),
    for a result's ``snapshot_ids``."""
    found = _read(store, as_of)
    return None if found is None else found[1]


def dividend_lookup(store: LakeStore, symbol: str, as_of: dt.date) -> SymbolDividends:
    """``symbol``'s point-in-time yield lookup from the snapshot known on
    ``as_of``. Dates after ``as_of`` are never answered from rows past it:
    the snapshot itself ends at or before ``as_of``, and
    :meth:`DividendYields.at` reads only rows on or before the date asked."""
    found = _read(store, as_of)
    if found is None:
        return SymbolDividends(_unknown, None)
    snapshot, snapshot_id = found
    series = snapshot.yields.get(symbol.lower())
    if series is None:
        return SymbolDividends(_unknown, snapshot_id)
    return SymbolDividends(series.at, snapshot_id)


@dataclass(frozen=True)
class SymbolSessions:
    """A symbol's ``tiingo_eod`` sessions plus the id of the snapshot they
    are memoised under (``None`` when there was no snapshot). ``_read`` takes
    that id and the frame from two resolutions, so an ingest between them can
    leave the two apart (``AGENT_TODO.md``)."""

    #: ``None`` when there is no snapshot or it lacks the symbol.
    dates: pd.DatetimeIndex | None
    snapshot_id: str | None


def session_dates(store: LakeStore, symbol: str, as_of: dt.date) -> SymbolSessions:
    """The sessions ``symbol`` has a ``tiingo_eod`` row for in the snapshot
    known on ``as_of``, read from the memoised snapshot (never re-read per
    symbol), and the id that snapshot is memoised under -- returned with
    it, so a caller citing it needs no second lookup. (``_read`` itself
    resolves the id and the frame separately; see ``SymbolSessions``.)"""
    found = _read(store, as_of)
    if found is None:
        return SymbolSessions(None, None)
    snapshot, snapshot_id = found
    series = snapshot.yields.get(symbol.lower())
    return SymbolSessions(None if series is None else series.session_dates, snapshot_id)


def index_history(store: LakeStore, as_of: dt.date) -> IndexHistory | None:
    """SPY's rows and yields from the ``tiingo_eod`` snapshot known on
    ``as_of`` -- the Book's index leg reads ``tiingo_eod`` only through here.
    ``None`` when no snapshot is known; empty ``rows`` when it lacks SPY."""
    found = _read(store, as_of)
    if found is None:
        return None
    snapshot, snapshot_id = found
    yields = snapshot.yields.get(INDEX_SYMBOL)
    if yields is None:
        yields = DividendYields(INDEX_SYMBOL, snapshot.index_rows)
    return IndexHistory(snapshot.index_rows, yields, snapshot_id)
