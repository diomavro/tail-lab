"""The Surface's reads: what one name's Paretan Surface is read from.

``reading.read_surface`` is pure; this module is the I/O around it. For one
name on one date it reads the ``option_chain_snapshot`` session, the name's
OHLCV closes (never the optionsDX panel, whose load would exhaust the 1 GB
VM) and its dividend yield, then applies the Surface's dividend fallback:
a name whose own yield is ``unknown`` is read at the flat index-like
``DEFAULT_DIVIDEND_YIELD``, labelled ``"assumed"``
(``reading.rate_note_for`` says why that is wrong for income names).

Point-in-time: every read is an as-of read on the one date given --
``read_bronze_snapshot_as_of`` for the chain, ``put_roll.load_ohlcv_prices_cited``
for the closes, ``dividends.dividend_lookup`` for q -- so a partition
ingested after ``as_of`` is never read.

The ids a result cites come from those reads' own resolutions, never a
second lookup: the chain's and the closes' from their partition reads, the
``tiingo_eod`` id from the ``dividend_lookup`` q came from
(``dividends._read`` resolves that id and its frame separately, see
``AGENT_TODO.md``).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import pandas as pd

from tail_lab.contracts.option_chain import DATASET as OPTION_CHAIN_DATASET
from tail_lab.lake.store import DataNotKnown, LakeStore
from tail_lab.research.backtest.index_replication import DEFAULT_DIVIDEND_YIELD
from tail_lab.research.backtest.put_roll import DEFAULT_RATE, load_ohlcv_prices_cited
from tail_lab.research.dividends import dividend_lookup
from tail_lab.research.surface.reading import SurfaceReading, read_surface

__all__ = ["SurfaceRun", "compute_surface"]


@dataclass(frozen=True)
class SurfaceRun:
    """One name's Surface, the request it answers, and the snapshots it was
    read from: the chain session's id, the OHLCV id (``None`` when no closes
    were known as of the date, and the realised side refuses) and the
    ``tiingo_eod`` id q was looked up in (``None`` without a snapshot)."""

    asset: str
    as_of: dt.date
    moneyness_pct: float
    tenor_days: float
    reading: SurfaceReading
    chain_snapshot_id: str
    ohlcv_snapshot_id: str | None
    dividend_snapshot_id: str | None

    def log_fields(self, *, code_sha: str) -> dict[str, object]:
        """The ``api.putlab.surface`` line's fields, in the order the route
        logs them. ``code_sha`` is the deploy's, which ``research/`` cannot
        read."""
        reading = self.reading
        return {
            "dividend_snapshot": self.dividend_snapshot_id,
            "asset": self.asset,
            "as_of": self.as_of,
            "moneyness_pct": self.moneyness_pct,
            "tenor_days": self.tenor_days,
            "expiration": reading.expiration,
            "chain_snapshot": self.chain_snapshot_id,
            "ohlcv_snapshot": self.ohlcv_snapshot_id,
            "code_sha": code_sha,
            "anchors": len(reading.anchors.readings),
            "dispersion": reading.anchors.dispersion,
            "realised_alpha": reading.realised.alpha if reading.realised else None,
            "alpha_gap": reading.alpha_gap,
        }


def compute_surface(
    store: LakeStore, asset: str, *, as_of: dt.date, moneyness_pct: float, tenor_days: float
) -> SurfaceRun:
    """``asset``'s Surface from the chain session, closes and dividend yield
    known on ``as_of``.

    Raises :class:`DataNotKnown` when no chain is known as of the date, or
    the session lists no expiry for ``asset``: there is nothing to read.
    With no closes known the realised side refuses (``read_surface``); with
    no yield of the name's own, q is the assumed flat yield."""
    try:
        chain = store.read_bronze_snapshot_as_of(OPTION_CHAIN_DATASET, as_of)
    except LookupError as exc:
        raise DataNotKnown("no option chain known as of that date") from exc
    prices: pd.Series | None
    ohlcv_snapshot_id: str | None
    try:
        prices, ohlcv_snapshot_id = load_ohlcv_prices_cited(store, asset, as_of)
    except LookupError:
        prices, ohlcv_snapshot_id = None, None
    dividends = dividend_lookup(store, asset, as_of)
    dividend = dividends.lookup(as_of)
    measured = dividend.source != "unknown"
    reading = read_surface(
        chain.frame,
        prices,
        underlying=asset,
        moneyness_pct=moneyness_pct,
        tenor_days=tenor_days,
        r=DEFAULT_RATE,
        q=dividend.q if measured else DEFAULT_DIVIDEND_YIELD,
        q_source=dividend.source if measured else "assumed",
    )
    if reading is None:
        raise DataNotKnown(f"no listed expiry for {asset} in the chain")
    return SurfaceRun(
        asset=asset,
        as_of=as_of,
        moneyness_pct=moneyness_pct,
        tenor_days=tenor_days,
        reading=reading,
        chain_snapshot_id=chain.snapshot_id,
        ohlcv_snapshot_id=ohlcv_snapshot_id,
        dividend_snapshot_id=dividends.snapshot_id,
    )
