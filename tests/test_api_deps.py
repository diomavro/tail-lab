"""Tests for the shared API dependencies (``api/deps.py``): the point-in-time
clock, the ticker check, and that the process has one store and one settings
object rather than one per request."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from pathlib import Path

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tail_lab.api import deps, ingest_routes, marks_routes, putlab_routes
from tail_lab.api import main as api_main
from tail_lab.api.deps import AsOfDep, AssetQuery, SettingsDep
from tail_lab.api.main import app
from tail_lab.lake.store import DeltaLakeStore, LakeStore

# ---- AsOfDep: the ADR 0009 clock -------------------------------------------


def test_the_clock_is_utc_and_aware() -> None:
    now = deps.get_now()
    assert now.tzinfo is dt.UTC
    assert abs(now - dt.datetime.now(dt.UTC)) < dt.timedelta(seconds=5)


def test_an_absent_as_of_is_the_clocks_utc_date() -> None:
    # 23:30 UTC on 1 March is already 2 March east of Greenwich: the date is
    # the UTC one the clock reports, never a local one.
    late = dt.datetime(2026, 3, 1, 23, 30, tzinfo=dt.UTC)
    assert deps.resolve_as_of(late) == dt.date(2026, 3, 1)


def test_an_explicit_as_of_is_used_as_given() -> None:
    now = dt.datetime(2026, 3, 1, 12, tzinfo=dt.UTC)
    assert deps.resolve_as_of(now, dt.date(2019, 6, 3)) == dt.date(2019, 6, 3)


# ---- AssetQuery ---------------------------------------------------------------

_probe = FastAPI()


@_probe.get("/probe")
def _echo(symbol: AssetQuery, as_of: AsOfDep) -> dict[str, str]:
    return {"symbol": symbol, "as_of": as_of.isoformat()}


def test_overriding_the_clock_moves_the_default_as_of() -> None:
    _probe.dependency_overrides[deps.get_now] = lambda: dt.datetime(2024, 7, 9, 3, tzinfo=dt.UTC)
    try:
        resp = TestClient(_probe).get("/probe", params={"symbol": "spy"})
    finally:
        _probe.dependency_overrides.clear()
    assert resp.json() == {"symbol": "spy", "as_of": "2024-07-09"}


@pytest.mark.parametrize("raw", ["SPY", "spy", "Brk.B", "bf-b", "x", "abcdefghij"])
def test_a_ticker_is_accepted_and_lowercased(raw: str) -> None:
    resp = TestClient(_probe).get("/probe", params={"symbol": raw, "as_of": "2026-01-02"})
    assert resp.status_code == 200
    assert resp.json() == {"symbol": raw.lower(), "as_of": "2026-01-02"}


@pytest.mark.parametrize(
    "raw",
    ["../../outside", "a/b", "spy/../vix", "..", ".spy", "1spy", "", "abcdefghijk", "spy ", "s p"],
)
def test_anything_else_is_a_422(raw: str) -> None:
    assert TestClient(_probe).get("/probe", params={"symbol": raw}).status_code == 422


def test_a_path_in_the_ticker_never_reaches_the_lake(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    touched: list[str] = []

    def spy(lake: LakeStore, *, symbol: str, as_of: dt.date) -> object:
        touched.append(symbol)
        raise AssertionError("unreachable")

    monkeypatch.setattr(marks_routes, "compute_quote_coverage", spy)
    app.dependency_overrides[deps.get_lake_store] = lambda: DeltaLakeStore(tmp_path)
    try:
        resp = TestClient(app).get("/api/putlab/marks", params={"symbol": "../../outside"})
    finally:
        app.dependency_overrides.pop(deps.get_lake_store, None)
    assert resp.status_code == 422
    assert touched == []
    assert not (tmp_path / "outside").exists()


# ---- one store, one settings object ------------------------------------------


@pytest.fixture
def configured_lake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A real configured lake (no dependency override), with the providers'
    caches emptied before and after so no other test sees this root."""
    monkeypatch.setenv("TAIL_LAB_LAKE_BACKEND", "local")
    monkeypatch.setenv("TAIL_LAB_LAKE_ROOT", str(tmp_path))
    deps.get_lake_store.cache_clear()
    marks_routes._PINNED.clear()
    marks_routes._TODAY.clear()
    try:
        yield tmp_path
    finally:
        deps.get_lake_store.cache_clear()
        marks_routes._PINNED.clear()
        marks_routes._TODAY.clear()


def test_every_request_gets_the_same_store(
    configured_lake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    DeltaLakeStore(configured_lake).write_bronze(
        "vix",
        dt.date(2026, 1, 1),
        pd.DataFrame({"date": [pd.Timestamp("2020-03-02")], "close": [20.0]}),
    )
    seen: list[LakeStore] = []

    def record(lake: LakeStore, *, symbol: str, as_of: dt.date) -> object:
        seen.append(lake)
        raise LookupError("nothing here")  # a 404, never memoised: each request builds

    monkeypatch.setattr(marks_routes, "compute_quote_coverage", record)
    client = TestClient(app)
    for day in ("2026-01-02", "2026-01-02", "2026-01-03"):
        assert (
            client.get("/api/putlab/marks", params={"symbol": "spy", "as_of": day}).status_code
            == 404
        )
    assert len(seen) == 3
    assert all(s is seen[0] for s in seen)
    assert Path(seen[0].location) == configured_lake.resolve()
    # The Put Lab routes read through the same store, so its caches are shared.
    assert putlab_routes.get_lake_store() is seen[0]


@_probe.get("/probe/settings")
def _settings(settings: SettingsDep) -> dict[str, str]:
    return {"lake_root": str(settings.lake_root)}


def test_settings_are_read_fresh_on_every_request(monkeypatch: pytest.MonkeyPatch) -> None:
    # One settings policy with auth: a changed env (a rotated secret) is seen
    # by the next request, with no restart.
    client = TestClient(_probe)
    monkeypatch.setenv("TAIL_LAB_LAKE_ROOT", "/first")
    assert client.get("/probe/settings").json() == {"lake_root": "/first"}
    monkeypatch.setenv("TAIL_LAB_LAKE_ROOT", "/second")
    assert client.get("/probe/settings").json() == {"lake_root": "/second"}


# ---- one provider, so one override reaches every router ---------------------


def test_every_cached_store_provider_is_the_deps_one() -> None:
    # Overrides key on the function object: one object means one store per
    # process, and a test overriding any of these names overrides them all.
    assert putlab_routes.get_lake_store is deps.get_lake_store
    assert api_main.get_lake_store is deps.get_lake_store
    assert ingest_routes.get_lake_store is deps.get_lake_store


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/api/putlab/marks", {"symbol": "spy", "as_of": "2026-01-02"}),
        ("/api/putlab/regimes", {"as_of": "2026-01-02"}),
        ("/api/ingest/option-chain/status", {}),
        ("/api/vix/stretch", {"as_of": "2026-01-02"}),
    ],
    ids=["marks", "putlab", "ingest", "main"],
)
def test_one_override_reaches_every_router(
    tmp_path: Path, path: str, params: dict[str, str]
) -> None:
    served: list[LakeStore] = []
    empty = DeltaLakeStore(tmp_path)

    def counting() -> LakeStore:
        served.append(empty)
        return empty

    marks_routes._PINNED.clear()
    app.dependency_overrides[putlab_routes.get_lake_store] = counting
    try:
        resp = TestClient(app, raise_server_exceptions=False).get(path, params=params)
    finally:
        app.dependency_overrides.pop(putlab_routes.get_lake_store, None)
        marks_routes._PINNED.clear()
    assert served == [empty]  # the route asked for its store through the override
    assert resp.status_code < 500
