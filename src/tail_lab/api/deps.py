"""The dependencies the API routers share, in ``Annotated`` style.

One place for what every router used to resolve for itself: the lake store,
the settings, the wall clock, the point-in-time date and the ticker a caller names. A test
replaces any of them with ``app.dependency_overrides[<provider>]``, keyed on
the provider function below (``get_lake_store``, ``get_settings``, ...).

The Marks route uses all of it except ``SettingsDep``. ``get_lake_store`` is also the provider
``putlab_routes``, ``main`` and ``ingest_routes`` import, and ``coverage`` and
``vol_surface`` reach it through ``putlab_routes``. The rest of the routers
move onto it one batch at a time.
"""

from __future__ import annotations

import datetime as dt
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, Query
from pydantic import AfterValidator

from tail_lab.config import Settings
from tail_lab.config import get_lake_store as _configured_lake_store
from tail_lab.config import get_settings as _load_settings
from tail_lab.lake.store import LakeStore

#: A ticker as the lake names it: a letter, then up to nine letters, digits,
#: dots or dashes (``brk.b``, ``bf-b``). No slash, so a name cannot leave its
#: table's directory (``asset=../../outside`` reached ``_table_uri`` before).
TICKER_PATTERN = r"^[A-Za-z][A-Za-z0-9.\-]{0,9}$"


def get_settings() -> Settings:
    """The settings, read fresh on every call (``.env`` included), so a
    rotated secret takes effect without a restart -- the one settings policy,
    shared with ``api/auth.py``. The exception is the cached lake store: it
    keeps the storage credentials it was built with, so a rotated storage key
    still needs a restart."""
    return _load_settings()


@lru_cache(maxsize=1)
def get_lake_store() -> LakeStore:
    """The one lake store per process, so its read caches survive requests.

    A store built per request throws those caches away each time, which cost
    3.9-5.1 s a request on Tigris (``coverage_routes``).
    """
    return _configured_lake_store(get_settings())


def get_now() -> dt.datetime:
    """The API's one wall clock, in UTC: the as-of clock must agree with the
    ingest clock, which stamps snapshots in UTC, or point-in-time reads
    mismatch (``docs/adr/0009``). Override this to move time in a test."""
    return dt.datetime.now(dt.UTC)


NowDep = Annotated[dt.datetime, Depends(get_now)]


def resolve_as_of(
    now: NowDep,
    as_of: Annotated[
        dt.date | None, Query(description="Simulation date; defaults to today (UTC).")
    ] = None,
) -> dt.date:
    """The point-in-time clock: the date asked for, else today in UTC."""
    if as_of is not None:
        return as_of
    return now.date()


SettingsDep = Annotated[Settings, Depends(get_settings)]
LakeStoreDep = Annotated[LakeStore, Depends(get_lake_store)]
AsOfDep = Annotated[dt.date, Depends(resolve_as_of)]
#: A ticker query parameter, checked against :data:`TICKER_PATTERN` and
#: lower-cased, which is how every table and memo key spells it.
AssetQuery = Annotated[
    str,
    Query(pattern=TICKER_PATTERN, description="Underlying ticker, e.g. spy."),
    AfterValidator(str.lower),
]
