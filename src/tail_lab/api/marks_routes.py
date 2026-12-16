"""The Marks surface's route: where the lake holds a real put quote
(``research/quote_coverage.py``).

The grid moves only when a quote source does -- the optionsDX archive is one
fixed partition, the forward sweep adds a session a day -- so a result is
memoised per (symbol, as_of) for a plain TTL: a pinned past date for hours,
today (or later) for half an hour, since the 21:30 UTC sweep adds to it. Both
memos are bounded, because ``as_of`` is caller-chosen and every value is a
new key. Builds run one at a time across all keys: each scans a quote table
inside DuckDB, and two at once is the kind of doubled peak that has OOMed the
1 GB machine before (``OptionsDxQuoteSource``).
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
import time

import duckdb
from fastapi import APIRouter, HTTPException

from tail_lab.api.deps import AsOfDep, AssetQuery, LakeStoreDep, NowDep
from tail_lab.api.memo import RefreshingMemo
from tail_lab.lake.store import LAKE_READ_ERRORS, LakeStore
from tail_lab.observability import log_event
from tail_lab.research.quote_coverage import (
    COVERAGE_SYMBOLS,
    QuoteCoverage,
    compute_quote_coverage,
)

router = APIRouter()
logger = logging.getLogger("tail_lab.api.marks")

#: A pinned past as_of never changes; it is held for hours.
_TTL_PINNED_S = 6 * 3600.0
#: "Today" gains a partition at the 21:30 UTC sweep, so it is re-read soon.
_TTL_TODAY_S = 1800.0
#: A lake fault: the Delta/Arrow/OS families, plus DuckDB's own scan errors.
_READ_ERRORS: tuple[type[Exception], ...] = (*LAKE_READ_ERRORS, duckdb.Error)

type _Key = tuple[str, dt.date]

# fresh_s == serve_stale_s: a plain TTL, never served stale. The old single
# memo held 32 entries of any kind; a walk over past dates now keeps 24.
_PINNED: RefreshingMemo[_Key, QuoteCoverage] = RefreshingMemo(
    name="putlab.marks.pinned",
    fresh_s=_TTL_PINNED_S,
    serve_stale_s=_TTL_PINNED_S,
    max_entries=24,
)
_TODAY: RefreshingMemo[_Key, QuoteCoverage] = RefreshingMemo(
    name="putlab.marks.today",
    fresh_s=_TTL_TODAY_S,
    serve_stale_s=_TTL_TODAY_S,
    max_entries=8,
)
#: Held for the length of one build, across both memos.
_BUILD_SLOT = threading.Lock()


def _memo_for(as_of: dt.date, today: dt.date) -> RefreshingMemo[_Key, QuoteCoverage]:
    # By the date read, not by how it was asked for: an explicit as_of of
    # today shares the key, and must not pin today's grid for hours.
    return _TODAY if as_of >= today else _PINNED


def _build(store: LakeStore, name: str, as_of: dt.date) -> QuoteCoverage:
    with _BUILD_SLOT:
        started = time.monotonic()
        coverage = compute_quote_coverage(store, symbol=name, as_of=as_of)
    log_event(
        logger,
        "putlab.marks.computed",
        symbol=name,
        as_of=as_of,
        sources=[s.source for s in coverage.sources],
        sessions=sum(s.sessions for s in coverage.sources),
        seconds=round(time.monotonic() - started, 2),
    )
    return coverage


@router.get("/api/putlab/marks")
def putlab_marks(
    symbol: AssetQuery, as_of: AsOfDep, now: NowDep, store: LakeStoreDep
) -> QuoteCoverage:
    """Sessions of usable put quotes by month, depth out of the money and
    tenor, and by the regime each session was in."""
    if symbol not in COVERAGE_SYMBOLS:
        raise HTTPException(status_code=422, detail=f"no quote coverage for {symbol!r}")
    try:
        return _memo_for(as_of, now.date()).get(
            (symbol, as_of), lambda: _build(store, symbol, as_of)
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except _READ_ERRORS as exc:
        log_event(logger, "putlab.marks.read_failed", symbol=symbol, as_of=as_of, error=repr(exc))
        raise HTTPException(status_code=503, detail="the quote lake could not be read") from exc
