"""The write route for the Nasdaq gap fill (``docs/adr/0039``).

Same seam as the Cboe chain (``api/ingest_routes``): the workflow fetches with
no credentials and the app, which holds the lake keys, writes. One symbol per
request and one dataset per symbol, so one name's failure costs only itself.
"""

from __future__ import annotations

import datetime as dt
import logging
import threading

import pandas as pd
from fastapi import APIRouter, HTTPException

from tail_lab.api.auth import RequireToken
from tail_lab.api.deps import LakeStoreDep, NowDep
from tail_lab.api.schemas import (
    NasdaqChainHeld,
    NasdaqChainRequest,
    NasdaqChainResponse,
)
from tail_lab.contracts.option_chain import DATASET, DEFAULT_SNAPSHOT_SYMBOLS
from tail_lab.contracts.option_chain_nasdaq import (
    MAX_QUARANTINE_SHARE,
    MIN_QUOTED_SHARE,
    MIN_ROWS,
    dataset_id,
    validate_and_quarantine,
)
from tail_lab.lake.store import LakeStore
from tail_lab.observability import log_event

router = APIRouter()

_LOGGER = logging.getLogger(__name__)

#: ``write_bronze`` is check-then-append, so two retried POSTs must not
#: overlap. Holds within one process; the deploy is a single machine.
_LOCK = threading.Lock()

#: The US open in summer time; in winter it is an hour later, so this errs early.
_EARLIEST_US_OPEN = dt.time(13, 30, tzinfo=dt.UTC)


def _reopens(session: dt.date) -> dt.datetime:
    """The first moment after ``session`` that US quotes can be live again:
    the next weekday's open. Holidays are not known here, so before one a
    name not captured by then is refused although the market is still shut."""
    day = session + dt.timedelta(days=1)
    while day.weekday() >= 5:
        day += dt.timedelta(days=1)
    return dt.datetime.combine(day, _EARLIEST_US_OPEN)


def _latest_cboe_session(store: LakeStore, today: dt.date) -> dt.date:
    try:
        frame = store.read_bronze_as_of(DATASET, today)
    except LookupError as exc:
        raise HTTPException(status_code=409, detail="no Cboe session to fill") from exc
    latest: dt.date = frame["quote_date"].max().date()
    return latest


@router.get("/api/ingest/option-chain-nasdaq/held/{session}")
def nasdaq_chain_held(session: dt.date, store: LakeStoreDep) -> NasdaqChainHeld:
    """Which names need no fetch for ``session``. Public, like the chain's own
    freshness status."""
    return NasdaqChainHeld(
        session=session,
        symbols=tuple(
            sorted(
                s.upper()
                for s in DEFAULT_SNAPSHOT_SYMBOLS
                if store.bronze_partition_exists(dataset_id(s), session)
            )
        ),
    )


@router.post("/api/ingest/option-chain-nasdaq/{symbol}", dependencies=[RequireToken])
def ingest_nasdaq_chain(
    symbol: str, body: NasdaqChainRequest, store: LakeStoreDep, now: NowDep
) -> NasdaqChainResponse:
    """Commit one symbol's Nasdaq chain for the newest Cboe session.

    Only that session is accepted, and only until the market can reopen. The
    Cboe writer refuses a session that is still trading, and after the next
    open Nasdaq's quotes are no longer that session's.
    """
    name = symbol.lower()
    if name not in {s.lower() for s in DEFAULT_SNAPSHOT_SYMBOLS}:
        raise HTTPException(status_code=404, detail=f"{symbol!r} is not collected")
    frame = pd.DataFrame([row.model_dump() for row in body.rows])
    frame["quote_date"] = pd.to_datetime(frame["quote_date"])
    frame["expiration"] = pd.to_datetime(frame["expiration"])
    dataset = dataset_id(name)
    with _LOCK:
        session = _latest_cboe_session(store, now.date())
        if set(frame["quote_date"].dt.date) != {session}:
            raise HTTPException(
                status_code=409, detail=f"rows are not all for the {session} session"
            )
        if set(frame["underlying"].str.lower()) != {name}:
            raise HTTPException(status_code=422, detail=f"rows are not all {symbol.upper()}")
        if now >= _reopens(session):
            raise HTTPException(
                status_code=409, detail=f"the market may have reopened since {session}"
            )
        valid, quarantined = validate_and_quarantine(frame)
        quoted = valid[["bid", "ask"]].notna().any(axis=1).sum()
        if (
            len(valid) < MIN_ROWS
            or len(quarantined) > MAX_QUARANTINE_SHARE * len(frame)
            or quoted < MIN_QUOTED_SHARE * len(valid)
        ):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"broken chain: {len(valid)} valid rows, {quoted} with a quote, "
                    f"{len(quarantined)} quarantined"
                ),
            )
        committed = not store.bronze_partition_exists(dataset, session)
        # Quarantine FIRST: if a write fails, the bronze partition is still
        # absent and the retry writes both. The other order loses the bad rows.
        if committed and not quarantined.empty:
            store.write_bronze(f"{dataset}__quarantine", session, quarantined)
        path = store.write_bronze(dataset, session, valid)
    response = NasdaqChainResponse(
        dataset=dataset,
        quote_date=session,
        rows=len(valid),
        quarantined=len(quarantined),
        committed=committed,
        bronze_path=path,
    )
    log_event(_LOGGER, "api.ingest.option_chain_nasdaq", **response.model_dump(mode="json"))
    return response
