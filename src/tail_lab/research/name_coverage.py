"""The per-name page's data-coverage grid: how many of the sessions a name
should have, it has, per calendar year and dataset.

Cheap by construction -- three small bronze reads and one memoised snapshot,
no scan of a quote table. In particular it never reads ``option_chain_snapshot``
or the optionsDX panel (so, unlike the backtests, it reads OHLCV alone, not
``load_asof_series``, whose SPY/QQQ pre-history splice consults the panel):
whether a name has collected *quotes* is a membership test, and the depth of
those quotes is the Marks surface's job (``research/quote_coverage.py``).

"Expected" is SPY's sessions in that year, from the same OHLCV snapshot, so a
name listed mid-year or missing a stretch shows as present < expected. A name
session SPY lacks is not counted (present never exceeds expected).

Point-in-time: every read is an as-of read on the one date given -- OHLCV
through ``load_ohlcv_prices_cited`` (the closes ``load_ohlcv_series`` reads),
Tiingo through the memoised ``tiingo_eod`` snapshot (``research/dividends.py``),
VIX through ``load_vix_close_cited`` -- so a partition ingested after ``as_of``
is never counted. The result names the partitions it read
(:attr:`NameCoverage.snapshot_ids`). The OHLCV and VIX reads return the id of
the partition they read from the same resolution, so no id comes from a second
lookup that could resolve to a partition ingested since. Tiingo's id is the one
``research/dividends.py`` memoises its snapshot under; that module takes the id
and the frame from two resolutions, so an ingest landing between them can
leave the two apart (``AGENT_TODO.md``, "``dividends._read`` can cite one
partition and store another"). The route logs the ids but does
not serve them: the response shape predates them (``docs/adr/0037`` Decision 5).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import pandas as pd
from pydantic import BaseModel

from tail_lab.lake.store import DataNotKnown, LakeStore
from tail_lab.research.backtest.put_roll import load_ohlcv_prices_cited
from tail_lab.research.dividends import session_dates
from tail_lab.research.quote_coverage import COVERAGE_SYMBOLS
from tail_lab.research.regimes.timeline import load_vix_close_cited

#: The calendar every name is measured against.
REFERENCE_SYMBOL = "spy"


class CoverageYear(BaseModel):
    year: int
    sessions_present: int
    #: SPY's session count for the year, or ``None`` when SPY's own OHLCV
    #: does not cover the WHOLE year (before its history starts, or the
    #: partial first year) -- there is then no honest denominator, and the
    #: year is shown as "present, no reference" rather than as complete.
    sessions_expected: int | None


class SymbolCoverage(BaseModel):
    symbol: str
    as_of: dt.date
    #: Per calendar year, oldest first; empty when the lake holds no rows.
    ohlcv: list[CoverageYear]
    tiingo_eod: list[CoverageYear]
    #: Shared by every name: the volatility index the regimes come from.
    vix: list[CoverageYear]
    #: Whether the lake collects put quotes for this name (see the Marks
    #: route for their depth); membership only, no quote table is read.
    quotes_collected: bool


@dataclass(frozen=True)
class NameCoverage:
    """The grid the route serves, plus what was read to build it."""

    coverage: SymbolCoverage
    has_ohlcv: bool
    has_tiingo: bool
    #: Every bronze snapshot read, in read order: SPY's OHLCV, the name's own
    #: OHLCV (when it is not SPY and has one), ``tiingo_eod`` (when a snapshot
    #: is known, whether or not it lists the name) and VIX (when known).
    snapshot_ids: tuple[str, ...]

    def log_fields(self) -> dict[str, object]:
        """The ``putlab.coverage`` log line's fields, in its order; the ids
        ``;``-joined as ``snapshots``, as the other run logs write them."""
        return {
            "symbol": self.coverage.symbol,
            "as_of": self.coverage.as_of,
            "has_ohlcv": self.has_ohlcv,
            "has_tiingo": self.has_tiingo,
            "quotes_collected": self.coverage.quotes_collected,
            "snapshots": ";".join(self.snapshot_ids),
        }


def _full_reference_years(reference: pd.DatetimeIndex) -> set[int]:
    """Years SPY's OHLCV covers from their first week: its first year is
    partial (history starts mid-year) unless it starts in early January."""
    years = set(int(y) for y in reference.year.unique())
    first = reference.min()
    if first.month > 1 or first.day > 7:
        years.discard(int(first.year))
    return years


def _by_year(dates: pd.DatetimeIndex | None, reference: pd.DatetimeIndex) -> list[CoverageYear]:
    """Per calendar year the dataset OR SPY covers, oldest first.

    Where SPY covers the whole year, ``present`` counts the dataset's dates on
    SPY sessions (so it can never exceed ``expected``). Where it does not (the
    dataset reaches back before SPY's OHLCV, or SPY's partial first year),
    ``present`` is the dataset's own date count and ``expected`` is ``None``:
    the grid must show history the lake holds, not cut it at SPY's start.
    ``None`` (no rows at all) is an empty grid."""
    if dates is None:
        return []
    full = _full_reference_years(reference)
    expected = reference.year.value_counts()
    on_reference = dates.intersection(reference).year.value_counts()
    own = dates.year.value_counts()
    years = sorted(full | set(int(y) for y in own.index))
    return [
        CoverageYear(
            year=year,
            sessions_present=int(on_reference.get(year, 0) if year in full else own.get(year, 0)),
            sessions_expected=int(expected[year]) if year in full else None,
        )
        for year in years
    ]


def _ohlcv_sessions(
    store: LakeStore, symbol: str, as_of: dt.date
) -> tuple[pd.DatetimeIndex, str] | None:
    """The sessions of ``symbol``'s OHLCV snapshot and its id, or ``None``."""
    try:
        prices, snapshot_id = load_ohlcv_prices_cited(store, symbol, as_of)
    except LookupError:
        return None
    return pd.DatetimeIndex(prices.index), snapshot_id


def compute_name_coverage(store: LakeStore, *, symbol: str, as_of: dt.date) -> NameCoverage:
    """Sessions present vs expected per calendar year for ``symbol``'s OHLCV
    and Tiingo end-of-day rows, plus the shared VIX row, as of ``as_of``.

    Raises :class:`DataNotKnown` when the lake holds no SPY calendar, or
    neither dataset for the name."""
    name = symbol.lower()
    spy = _ohlcv_sessions(store, REFERENCE_SYMBOL, as_of)
    if spy is None:
        raise DataNotKnown("no SPY calendar known as of that date")
    reference, spy_snapshot = spy
    snapshot_ids = [spy_snapshot]
    own: pd.DatetimeIndex | None = reference
    if name != REFERENCE_SYMBOL:
        read = _ohlcv_sessions(store, name, as_of)
        own = None if read is None else read[0]
        if read is not None:
            snapshot_ids.append(read[1])
    tiingo = session_dates(store, name, as_of)
    if own is None and tiingo.dates is None:
        raise DataNotKnown(f"no OHLCV or Tiingo rows for {name!r}")
    if tiingo.snapshot_id is not None:
        snapshot_ids.append(tiingo.snapshot_id)
    try:
        vix_close, vix_snapshot = load_vix_close_cited(store, as_of=as_of)
    except LookupError:
        vix: pd.DatetimeIndex | None = None
    else:
        vix = pd.DatetimeIndex(vix_close.index)
        snapshot_ids.append(vix_snapshot)
    return NameCoverage(
        coverage=SymbolCoverage(
            symbol=name,
            as_of=as_of,
            ohlcv=_by_year(own, reference),
            tiingo_eod=_by_year(tiingo.dates, reference),
            vix=_by_year(vix, reference),
            quotes_collected=name in COVERAGE_SYMBOLS,
        ),
        has_ohlcv=own is not None,
        has_tiingo=tiingo.dates is not None,
        snapshot_ids=tuple(snapshot_ids),
    )
