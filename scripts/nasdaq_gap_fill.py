#!/usr/bin/env python3
"""Fill the names Cboe's sweep missed from Nasdaq (``docs/adr/0039``).

Asks the app which symbols the newest Cboe session lacks, fetches each from
Nasdaq and hands the rows back to the app. Exits non-zero while any missing
symbol is still uncollected, which is what turns a silent gap into a red run.
"""

from __future__ import annotations

import argparse
import sys
import time

import requests

from tail_lab.ingestion.option_chain_nasdaq import fetch_nasdaq_chain, parse_nasdaq_chain
from tail_lab.observability import configure_logging

_PAUSE_S = 2.0


def _missing(base: str) -> tuple[str, list[str]]:
    response = requests.get(f"{base}/api/ingest/option-chain/status", timeout=120)
    response.raise_for_status()
    status = response.json()
    names = set(status["missing_symbols"]) | set(status["calls"]["missing_symbols"])
    session = str(status["last_quote_date"])
    return session, sorted(names - _held(base, session))


def _held(base: str, session: str) -> set[str]:
    """Names already captured: after the next open Nasdaq has moved on, and
    refetching them would go red over data that is safe. Only a saving, since
    the write is idempotent, so a failure here must not stop the fill."""
    try:
        held = requests.get(f"{base}/api/ingest/option-chain-nasdaq/held/{session}", timeout=300)
        held.raise_for_status()
        return set(held.json()["symbols"])
    except (requests.RequestException, ValueError, KeyError) as exc:
        print(f"::warning::held names unknown, fetching every missing one: {exc!r}")
        return set()


def _fill(base: str, token: str, symbol: str, session: str) -> str:
    found, rows = parse_nasdaq_chain(fetch_nasdaq_chain(symbol), symbol)
    if found.isoformat() != session:
        raise ValueError(f"Nasdaq is on {found}, the session to fill is {session}")
    response = requests.post(
        f"{base}/api/ingest/option-chain-nasdaq/{symbol.lower()}",
        json={"rows": rows},
        headers={"Authorization": f"Bearer {token}"},
        timeout=300,
    )
    if not response.ok:
        raise ValueError(f"app answered {response.status_code}: {response.text[:300]}")
    body = response.json()
    verb = "committed" if body["committed"] else "already had"
    return f"{verb} {body['rows']} rows ({body['quarantined']} quarantined)"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--token", required=True)
    args = parser.parse_args(argv)
    configure_logging()
    base = str(args.base).rstrip("/")

    session, names = _missing(base)
    failed: list[str] = []
    for index, symbol in enumerate(names):
        if index:
            time.sleep(_PAUSE_S)
        try:
            print(f"{symbol}: {_fill(base, args.token, symbol, session)}", flush=True)
        except (requests.RequestException, ValueError, KeyError) as exc:
            print(f"::error::{symbol}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            failed.append(symbol)
    print(f"{session}: {len(names) - len(failed)}/{len(names)} uncollected names filled")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
