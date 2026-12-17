"""``GET /api/putlab/vol-surface`` serves the session's smiles (ADR 0036).

Why these matter: the route is what the Surface tab's Smile section reads. It
must answer a refusal with a 200 and its reason (an uncollected name is an
answer, not an error), resolve ``as_of`` point-in-time, and log one audit
line per computed surface (STANDARDS §f).
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tail_lab.api import deps, vol_surface_routes
from tail_lab.api.main import app
from tail_lab.api.memo import reset_all
from tail_lab.contracts.option_chain import CALL_DATASET, DATASET
from tail_lab.lake.store import DeltaLakeStore, LakeStore
from tail_lab.research.vol_surface.read import VolSurfaceRun
from tests.test_research_vol_surface_read import (
    CALL_STRIKES,
    PUT_STRIKES,
    SESSION,
    _call,
    _put,
    _rows,
)


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    store = DeltaLakeStore(tmp_path)
    store.write_bronze(DATASET, SESSION, _rows(PUT_STRIKES, _put))
    store.write_bronze(CALL_DATASET, SESSION, _rows(CALL_STRIKES, _call))
    reset_all()
    app.dependency_overrides[deps.get_lake_store] = lambda: store
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(deps.get_lake_store, None)
        reset_all()


def test_it_serves_a_fitted_two_wing_surface(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO"):
        resp = client.get(
            "/api/putlab/vol-surface", params={"symbol": "SPY", "as_of": SESSION.isoformat()}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbol"] == "spy" and body["two_wing"] is True and body["refusal"] is None
    (slice_,) = body["slices"]
    assert slice_["fit"] == "svi" and slice_["forward_source"] == "parity"
    assert any(
        r.getMessage().startswith("event=api.putlab.vol_surface ") and "fitted=1" in r.getMessage()
        for r in caplog.records
    )


def test_an_uncollected_name_is_a_200_with_its_reason(client: TestClient) -> None:
    resp = client.get(
        "/api/putlab/vol-surface", params={"symbol": "xlk", "as_of": SESSION.isoformat()}
    )
    assert resp.status_code == 200
    assert resp.json()["refusal"].startswith("no xlk put quotes")


def test_vix_is_refused(client: TestClient) -> None:
    resp = client.get(
        "/api/putlab/vol-surface", params={"symbol": "vix", "as_of": SESSION.isoformat()}
    )
    assert resp.status_code == 200 and "futures" in resp.json()["refusal"]


@pytest.mark.parametrize("symbol", ["../../outside", "spy/../vix", "1spy", "abcdefghijk"])
def test_a_ticker_that_fails_the_pattern_is_a_422_and_reads_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, symbol: str
) -> None:
    """``symbol`` is an ``AssetQuery``: a path in the ticker is refused before
    it can name a table or take a memo slot."""
    calls: list[str] = []
    monkeypatch.setattr(
        vol_surface_routes, "read_vol_surface", lambda _store, name, _as_of: calls.append(name)
    )
    resp = client.get(
        "/api/putlab/vol-surface", params={"symbol": symbol, "as_of": SESSION.isoformat()}
    )
    assert resp.status_code == 422
    assert calls == []


def test_it_makes_one_research_call_and_logs_what_it_read(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The route is deps, one memoised ``read_vol_surface`` call and its log
    (ADR 0037 Decision 5); the line names the snapshots read (STANDARDS §f),
    from the run, and a memo repeat neither reads nor logs again."""
    store = app.dependency_overrides[deps.get_lake_store]()
    real = vol_surface_routes.read_vol_surface
    calls: list[str] = []

    def counted(store_: LakeStore, name: str, as_of: dt.date) -> VolSurfaceRun:
        calls.append(name)
        return real(store_, name, as_of)

    monkeypatch.setattr(vol_surface_routes, "read_vol_surface", counted)
    params = {"symbol": "SPY", "as_of": SESSION.isoformat()}
    with caplog.at_level("INFO", logger="tail_lab.api.vol_surface"):
        body = client.get("/api/putlab/vol-surface", params=params).json()
        assert client.get("/api/putlab/vol-surface", params=params).json() == body
    assert calls == ["spy"]
    (line,) = [r.getMessage() for r in caplog.records if r.name == "tail_lab.api.vol_surface"]
    puts = store.bronze_snapshot_id(DATASET, SESSION)
    calls_id = store.bronze_snapshot_id(CALL_DATASET, SESSION)
    assert re.fullmatch(
        f"event=api.putlab.vol_surface symbol=spy as_of={SESSION} session={SESSION} "
        f"two_wing=true slices=1 fitted=1 calendar_violations=0 q_source=unknown "
        f"snapshots={re.escape(puts)};{re.escape(calls_id)} duration_s=[0-9.]+",
        line,
    ), line
