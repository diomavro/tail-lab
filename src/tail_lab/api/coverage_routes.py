"""The per-name page's data-coverage grid (``research/name_coverage.py``):
how many of the sessions a name should have, it has, per calendar year and
dataset. A 404 when the lake holds no SPY calendar, or neither dataset for
the name, comes from :class:`~tail_lab.lake.store.DataNotKnown`'s handler.
"""

from __future__ import annotations

import logging
import time
from typing import Annotated

from fastapi import APIRouter, Path

from tail_lab.api.deps import TICKER_PATTERN, AsOfDep, LakeStoreDep
from tail_lab.observability import log_event
from tail_lab.research.name_coverage import SymbolCoverage, compute_name_coverage

router = APIRouter()
logger = logging.getLogger("tail_lab.api.coverage")


@router.get("/api/putlab/coverage/{symbol}")
def putlab_coverage(
    symbol: Annotated[str, Path(pattern=TICKER_PATTERN)],
    resolved: AsOfDep,
    store: LakeStoreDep,
) -> SymbolCoverage:
    """Sessions present vs expected per calendar year for ``symbol``'s OHLCV
    and Tiingo end-of-day rows, plus the shared VIX row. 404 when the lake
    holds neither dataset for the name (or has no SPY calendar to compare to)."""
    started = time.monotonic()
    result = compute_name_coverage(store, symbol=symbol, as_of=resolved)
    log_event(
        logger,
        "putlab.coverage",
        **result.log_fields(),
        seconds=round(time.monotonic() - started, 3),
    )
    return result.coverage
