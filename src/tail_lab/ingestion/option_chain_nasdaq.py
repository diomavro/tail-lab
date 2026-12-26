"""Fetch and parse one symbol's option chain from Nasdaq's quote page API
(``docs/adr/0039``, ``docs/DATA_CONTRACTS.md`` #17). Unofficial and keyless.

Only ``scripts/nasdaq_gap_fill.py`` calls this; the app does the write.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Mapping
from functools import partial

import requests

from tail_lab.ingestion.json_payload import json_list, json_object
from tail_lab.ingestion.sources import NASDAQ_HEADERS, retry_transient

__all__ = ["fetch_nasdaq_chain", "parse_nasdaq_chain"]

NASDAQ_CHAIN_URL = "https://api.nasdaq.com/api/quote/{symbol}/option-chain"
#: Nasdaq answers 200 with no data for the wrong class, so both are tried.
_ASSET_CLASSES = ("stocks", "etf")

_LAST_TRADE = re.compile(r"\$([\d,.]+) \(AS OF ([A-Z]{3} \d{1,2}, \d{4})\)")
#: The contract id ending a row's drill-down link: ``xbi---261231c00085000``,
#: the root padded to six with dashes.
_CONTRACT = re.compile(r"/([a-z0-9]+)-*(\d{6})[cp](\d{8})$")


def _get(symbol: str, asset_class: str, timeout: float) -> object:
    response = requests.get(
        NASDAQ_CHAIN_URL.format(symbol=symbol.upper()),
        params={
            "assetclass": asset_class,
            "limit": "20000",
            "fromdate": "2000-01-01",
            "todate": "2100-01-01",
            "excode": "oprac",
            "callput": "callput",
            "money": "all",
            "type": "all",
        },
        headers=NASDAQ_HEADERS,
        timeout=timeout,
    )
    response.raise_for_status()
    payload: object = response.json()
    return payload


def fetch_nasdaq_chain(symbol: str, *, timeout: float = 90.0) -> Mapping[str, object]:
    """The payload's ``data`` object. Network -- never in CI. Raises
    ``ValueError`` when no asset class answers with rows."""
    for asset_class in _ASSET_CLASSES:
        payload = retry_transient(
            partial(_get, symbol, asset_class, timeout),
            attempts=3,
            backoff_s=10.0,
            event="ingestion.option_chain_nasdaq.retry",
            symbol=symbol.upper(),
        )
        data = json_object(payload, "Nasdaq chain payload").get("data")
        table = data.get("table") if isinstance(data, dict) else None
        if isinstance(data, dict) and isinstance(table, dict) and table.get("rows"):
            return data
    raise ValueError(f"Nasdaq returned no option chain for {symbol!r}")


def _number(value: object) -> float | None:
    """``--`` and null are absences. Anything else unparseable is a fault."""
    if value is None or value == "--":
        return None
    return float(str(value).replace(",", ""))


def parse_nasdaq_chain(
    data: Mapping[str, object], symbol: str
) -> tuple[dt.date, list[dict[str, object]]]:
    """``(session, rows)``: one row per side of each strike. Pure. The session
    is the date Nasdaq stamps on the underlying's last trade."""
    stamp = _LAST_TRADE.search(str(data.get("lastTrade")))
    if stamp is None:
        raise ValueError(f"no last-trade stamp for {symbol!r}: {data.get('lastTrade')!r}")
    spot = float(stamp.group(1).replace(",", ""))
    session = dt.datetime.strptime(stamp.group(2).title(), "%b %d, %Y").date()
    table = json_object(data.get("table"), "Nasdaq chain 'table'")
    listed = json_list(table.get("rows"), "Nasdaq chain 'rows'")
    total = data.get("totalRecord")
    if not isinstance(total, int) or len(listed) < total:
        raise ValueError(f"truncated chain for {symbol!r}: {len(listed)} of {total!r} rows")
    rows: list[dict[str, object]] = []
    for item in listed:
        row = json_object(item, "Nasdaq chain row")
        if row.get("strike") is None:
            continue  # the header row that names the expiry group
        contract = _CONTRACT.search(str(row.get("drillDownURL")))
        if contract is None:
            raise ValueError(f"no contract id in {row.get('drillDownURL')!r}")
        expiration = dt.datetime.strptime(contract.group(2), "%y%m%d").date()
        for side, right in (("c", "C"), ("p", "P")):
            rows.append(
                {
                    "underlying": symbol.upper(),
                    "root": contract.group(1).upper(),
                    "quote_date": session.isoformat(),
                    "expiration": expiration.isoformat(),
                    "strike": int(contract.group(3)) / 1000,
                    "right": right,
                    "bid": _number(row.get(f"{side}_Bid")),
                    "ask": _number(row.get(f"{side}_Ask")),
                    "last": _number(row.get(f"{side}_Last")),
                    "volume": _number(row.get(f"{side}_Volume")),
                    "open_interest": _number(row.get(f"{side}_Openinterest")),
                    "spot": spot,
                }
            )
    return session, rows
