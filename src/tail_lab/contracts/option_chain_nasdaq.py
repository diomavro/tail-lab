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

__all__ = ["MIN_ROWS", "NasdaqChainSchema", "dataset_id", "validate_and_quarantine"]

#: Below this many valid rows the payload is taken to be broken, not a small
#: chain: the smallest listed chain the sweep follows has over a thousand.
MIN_ROWS: Final = 50


def dataset_id(symbol: str) -> str:
    """One dataset per symbol, so each name's write can be retried on its own."""
    return f"option_chain_nasdaq_{symbol.lower()}"


class NasdaqChainSchema(pa.DataFrameModel):
    """One side of one strike. A null price or size means Nasdaq printed
    ``--``: nothing to report, never zero."""

    underlying: Series[str]
    quote_date: Series[pd.Timestamp]
    expiration: Series[pd.Timestamp]
    strike: Series[float] = pa.Field(gt=0)
    right: Series[str] = pa.Field(isin=["C", "P"])
    bid: Series[float] = pa.Field(ge=0, nullable=True)
    ask: Series[float] = pa.Field(ge=0, nullable=True)
    last: Series[float] = pa.Field(ge=0, nullable=True)
    volume: Series[float] = pa.Field(ge=0, nullable=True)
    open_interest: Series[float] = pa.Field(ge=0, nullable=True)
    spot: Series[float] = pa.Field(gt=0)

    class Config:
        coerce: ClassVar[bool] = True
        strict: ClassVar[bool] = True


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
