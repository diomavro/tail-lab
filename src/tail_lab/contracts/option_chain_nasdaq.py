"""Contract for the Nasdaq **gap fill** of the option chain (``docs/adr/0039``).

Cboe's CDN serves some symbols a chain that is days or weeks old, so the sweep
quarantines them and their session is lost. Nasdaq's quote page still quotes
them. These rows are kept in their own dataset per symbol and are never unioned
with the Cboe datasets: Nasdaq publishes no implied volatility or greeks, and
the two venues' quotes are not one series.

This module is a LEAF: it imports nothing else from ``tail_lab``.
"""

from __future__ import annotations

from typing import ClassVar, Final

import pandas as pd
import pandera.pandas as pa
from pandera.errors import SchemaErrors
from pandera.typing import Series

__all__ = [
    "MAX_QUARANTINE_SHARE",
    "MIN_QUOTED_SHARE",
    "MIN_ROWS",
    "NasdaqChainSchema",
    "dataset_id",
    "validate_and_quarantine",
]

#: Three signs of a broken payload, each refused because bronze is immutable
#: and a written partition can never be replaced. The eight chains measured on
#: 2026-12-26 had 1,156 to 6,792 rows, none invalid, and 53% to 92% with a bid.
MIN_ROWS: Final = 200
MAX_QUARANTINE_SHARE: Final = 0.01
MIN_QUOTED_SHARE: Final = 0.25


def dataset_id(symbol: str) -> str:
    """One dataset per symbol, so each name's write can be retried on its own."""
    return f"option_chain_nasdaq_{symbol.lower()}"


class NasdaqChainSchema(pa.DataFrameModel):
    """One side of one strike. A null price or size means Nasdaq printed
    ``--``: nothing to report, never zero."""

    underlying: Series[str]
    #: The listing root. An adjusted contract (``ANET1``) shares its expiry
    #: and strike with the standard one and differs only here.
    root: Series[str]
    quote_date: Series[pd.Timestamp]
    expiration: Series[pd.Timestamp]
    strike: Series[float] = pa.Field(gt=0, lt=float("inf"))
    right: Series[str] = pa.Field(isin=["C", "P"])
    bid: Series[float] = pa.Field(ge=0, lt=float("inf"), nullable=True)
    ask: Series[float] = pa.Field(ge=0, lt=float("inf"), nullable=True)
    last: Series[float] = pa.Field(ge=0, lt=float("inf"), nullable=True)
    volume: Series[float] = pa.Field(ge=0, lt=float("inf"), nullable=True)
    open_interest: Series[float] = pa.Field(ge=0, lt=float("inf"), nullable=True)
    spot: Series[float] = pa.Field(gt=0, lt=float("inf"))

    class Config:
        coerce: ClassVar[bool] = True
        strict: ClassVar[bool] = True
        unique: ClassVar[list[str]] = ["root", "expiration", "strike", "right"]


def validate_and_quarantine(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Split ``df`` into rows that satisfy the contract and rows that do not."""
    if df.empty:
        return df, df
    expired = df["expiration"] < df["quote_date"]
    if expired.any():
        valid, bad = validate_and_quarantine(df[~expired])
        return valid, pd.concat([bad, df[expired]])
    try:
        return NasdaqChainSchema.validate(df, lazy=True), df.iloc[0:0]
    except SchemaErrors as exc:
        index = exc.failure_cases["index"]
        if index.isna().any():
            # A column-level fault names no row: nothing here can be trusted.
            return df.iloc[0:0], df
        faulty = df.index.isin(index.astype(int))
        return NasdaqChainSchema.validate(df[~faulty], lazy=True), df[faulty]
