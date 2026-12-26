"""The Nasdaq gap fill (``docs/adr/0039``): parser, contract, write route and
script. Every route test overrides the store with a tmp one."""

from __future__ import annotations

import datetime as dt
import importlib.util
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import httpx
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from tail_lab.api import deps
from tail_lab.api.main import app
from tail_lab.config import Settings
from tail_lab.contracts.option_chain import DATASET
from tail_lab.contracts.option_chain_nasdaq import MIN_ROWS, dataset_id, validate_and_quarantine
from tail_lab.ingestion import option_chain_nasdaq as adapter
from tail_lab.lake.store import DeltaLakeStore

SESSION = dt.date(2026, 12, 24)  # a Thursday
EVENING = dt.datetime(2026, 12, 24, 21, 30, tzinfo=dt.UTC)
TOKEN = "gap-token"


def _data(strikes: int = 30, *, as_of: str = "DEC 24, 2026") -> dict[str, object]:
    rows: list[dict[str, object]] = [{"expirygroup": "January 15, 2027", "strike": None}]
    for i in range(strikes):
        strike = 1000 + i
        rows.append(
            {
                "strike": f"{strike}.00",
                "drillDownURL": f"/x/anet---270115c{strike * 1000:08d}",
                "c_Bid": "1,001.50",
                "c_Ask": "1,002.00",
                "c_Last": "--",
                "c_Volume": "--",
                "c_Openinterest": "8",
                "p_Bid": "--",
                "p_Ask": "2.13",
                "p_Last": None,
                "p_Volume": "3",
                "p_Openinterest": "--",
            }
        )
    return {"lastTrade": f"LAST TRADE: $1,234.50 (AS OF {as_of})", "table": {"rows": rows}}


def test_parser_reads_both_sides_and_keeps_absences_null() -> None:
    session, rows = adapter.parse_nasdaq_chain(_data(1), "anet")
    assert session == SESSION
    call, put = rows
    assert call == {
        "underlying": "ANET",
        "quote_date": "2026-12-24",
        "expiration": "2027-01-15",
        "strike": 1000.0,
        "right": "C",
        "bid": 1001.5,
        "ask": 1002.0,
        "last": None,
        "volume": None,
        "open_interest": 8.0,
        "spot": 1234.5,
    }
    assert (put["right"], put["bid"], put["ask"], put["volume"]) == ("P", None, 2.13, 3.0)


@pytest.mark.parametrize(
    "data",
    [
        {"lastTrade": "LAST TRADE: N/A", "table": {"rows": []}},
        {
            "lastTrade": "LAST TRADE: $1.00 (AS OF DEC 24, 2026)",
            "table": {"rows": [{"strike": "1.00", "drillDownURL": None}]},
        },
    ],
)
def test_parser_refuses_what_it_cannot_date_or_identify(data: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="no "):
        adapter.parse_nasdaq_chain(data, "anet")


def test_fetch_falls_through_to_the_etf_class(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, object]] = []

    class _Reply:
        def __init__(self, data: object) -> None:
            self.data = data

        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return {"data": self.data}

    def fake_get(_url: str, **kwargs: object) -> _Reply:
        params = kwargs["params"]
        assert isinstance(params, dict)
        asked.append((params["assetclass"], kwargs["headers"]))
        return _Reply(_data() if params["assetclass"] == "etf" else None)

    monkeypatch.setattr(adapter.requests, "get", fake_get)
    assert adapter.fetch_nasdaq_chain("xbi") == _data()
    assert [a for a, _ in asked] == ["stocks", "etf"]
    assert asked[0][1] == {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}


def test_fetch_raises_when_neither_class_has_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "_get", lambda *_a: {"data": None})
    with pytest.raises(ValueError, match="no option chain"):
        adapter.fetch_nasdaq_chain("xbi")


def _frame(rows: list[dict[str, object]]) -> pd.DataFrame:
    frame = pd.DataFrame(rows)
    frame["quote_date"] = pd.to_datetime(frame["quote_date"])
    frame["expiration"] = pd.to_datetime(frame["expiration"])
    return frame


def test_contract_quarantines_bad_rows_only() -> None:
    frame = _frame(adapter.parse_nasdaq_chain(_data(3), "anet")[1])
    frame.loc[0, "bid"] = -1.0
    frame.loc[1, "expiration"] = pd.Timestamp("2026-12-01")
    valid, bad = validate_and_quarantine(frame)
    assert (len(valid), len(bad)) == (4, 2)


class Gap:
    def __init__(self, root: Path) -> None:
        self.store = DeltaLakeStore(root)
        self.now = EVENING
        self.client = TestClient(app)

    def post(self, rows: list[dict[str, object]], symbol: str = "anet") -> httpx.Response:
        return self.client.post(
            f"/api/ingest/option-chain-nasdaq/{symbol}",
            json={"rows": rows},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )


@pytest.fixture
def gap(tmp_path: Path) -> Iterator[Gap]:
    lake = Gap(tmp_path)
    lake.store.write_bronze(DATASET, SESSION, pd.DataFrame({"quote_date": [pd.Timestamp(SESSION)]}))
    app.dependency_overrides[deps.get_lake_store] = lambda: lake.store
    app.dependency_overrides[deps.get_settings] = lambda: Settings(feedback_token=TOKEN)
    app.dependency_overrides[deps.get_now] = lambda: lake.now
    yield lake
    app.dependency_overrides.clear()


def _rows(strikes: int = 30, **kw: str) -> list[dict[str, object]]:
    return adapter.parse_nasdaq_chain(_data(strikes, **kw), "anet")[1]


def test_route_commits_once_per_symbol(gap: Gap) -> None:
    first = gap.post(_rows())
    assert first.status_code == 200, first.text
    assert first.json()["committed"] is True
    assert gap.post(_rows(40)).json()["committed"] is False
    stored = gap.store.read_bronze_as_of(dataset_id("anet"), SESSION)
    assert len(stored) == 60


def test_route_keeps_bad_rows_in_quarantine(gap: Gap) -> None:
    rows = _rows()
    rows[0]["bid"] = -1.0
    assert gap.post(rows).json()["quarantined"] == 1
    assert len(gap.store.read_bronze_as_of(f"{dataset_id('anet')}__quarantine", SESSION)) == 1


@pytest.mark.parametrize(
    ("rows", "symbol", "status"),
    [
        (_rows(), "zzzz", 404),
        (_rows(as_of="DEC 23, 2026"), "anet", 409),
        (_rows(), "vrt", 422),
        (_rows(MIN_ROWS // 2 - 1), "anet", 422),
    ],
)
def test_route_refuses_and_writes_nothing(
    gap: Gap, rows: list[dict[str, object]], symbol: str, status: int
) -> None:
    assert gap.post(rows, symbol).status_code == status
    assert gap.store.bronze_ingest_dates(dataset_id(symbol)) == []


@pytest.mark.parametrize(
    ("now", "status"),
    [
        (dt.datetime(2026, 12, 25, 13, 29, tzinfo=dt.UTC), 200),
        (dt.datetime(2026, 12, 25, 13, 30, tzinfo=dt.UTC), 409),
    ],
)
def test_route_closes_when_the_market_can_reopen(gap: Gap, now: dt.datetime, status: int) -> None:
    gap.now = now
    assert gap.post(_rows()).status_code == status


def test_route_needs_a_cboe_session(gap: Gap) -> None:
    gap.now = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    assert gap.post(_rows()).status_code == 409


def _script() -> ModuleType:
    path = Path(__file__).parents[1] / "scripts" / "nasdaq_gap_fill.py"
    spec = importlib.util.spec_from_file_location("nasdaq_gap_fill", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Response:
    def __init__(self, body: object, status: int = 200) -> None:
        self.body, self.status_code, self.ok = body, status, status < 400
        self.text = str(body)

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self.body


@pytest.mark.parametrize(
    ("as_of", "status", "code"),
    [("DEC 24, 2026", 200, 0), ("DEC 23, 2026", 200, 1), ("DEC 24, 2026", 500, 1)],
)
def test_script_is_red_unless_every_missing_name_lands(
    monkeypatch: pytest.MonkeyPatch, as_of: str, status: int, code: int
) -> None:
    script = _script()
    posted: list[str] = []
    state = {
        "last_quote_date": "2026-12-24",
        "missing_symbols": ["ANET"],
        "calls": {"missing_symbols": ["ANET", "VRT"]},
    }

    def fake_post(url: str, **_k: object) -> _Response:
        posted.append(url)
        return _Response({"committed": True, "rows": 60, "quarantined": 0}, status)

    monkeypatch.setattr(script.requests, "get", lambda *_a, **_k: _Response(state))
    monkeypatch.setattr(script.requests, "post", fake_post)
    monkeypatch.setattr(script, "fetch_nasdaq_chain", lambda _s: _data(as_of=as_of))
    monkeypatch.setattr(script.time, "sleep", lambda _s: None)
    assert script.main(["--base", "http://app/", "--token", TOKEN]) == code
    stale = as_of != "DEC 24, 2026"
    assert posted == (
        [] if stale else [f"http://app/api/ingest/option-chain-nasdaq/{s}" for s in ("anet", "vrt")]
    )
