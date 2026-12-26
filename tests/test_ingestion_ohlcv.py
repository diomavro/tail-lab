from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import requests

import tail_lab.ingestion.ohlcv as ohlcv_module
from tail_lab.ingestion import sources
from tail_lab.ingestion.ohlcv import (
    dataset_id,
    ingest_ohlcv,
    latest_market_session,
    parse_nasdaq_historical,
    parse_yahoo_chart_ohlcv,
    validate_and_quarantine,
)
from tail_lab.lake.store import DeltaLakeStore


def _synthetic_raw(
    *,
    opens: list[float | None],
    highs: list[float | None],
    lows: list[float | None],
    closes: list[float | None],
    volumes: list[int | None],
    adjcloses: list[float | None],
    gmtoffset: int = 0,
) -> dict[str, Any]:
    n = len(closes)
    base_ts = 1767312000  # 2026-01-02T00:00:00Z
    timestamps = [base_ts + i * 86400 for i in range(n)]
    return {
        "chart": {
            "result": [
                {
                    "meta": {"gmtoffset": gmtoffset},
                    "timestamp": timestamps,
                    "indicators": {
                        "quote": [
                            {
                                "open": opens,
                                "high": highs,
                                "low": lows,
                                "close": closes,
                                "volume": volumes,
                            }
                        ],
                        "adjclose": [{"adjclose": adjcloses}],
                    },
                }
            ]
        }
    }


def test_parse_yahoo_chart_ohlcv_against_fixture(ohlcv_yahoo_sample: dict[str, Any]) -> None:
    df = parse_yahoo_chart_ohlcv("AAPL", ohlcv_yahoo_sample)

    assert list(df.columns) == [
        "symbol",
        "trade_date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "adj_close",
    ]
    assert len(df) > 0
    assert (df["symbol"] == "AAPL").all()
    # The fixture has one null bar injected — it must be dropped, not NaN.
    assert df["close"].notna().all()
    assert df["trade_date"].is_monotonic_increasing
    assert df["trade_date"].is_unique


@pytest.mark.parametrize(
    ("field", "cell"),
    [
        ("timestamp", [1]),
        ("volume", [1]),
        ("close", [1]),
        # fromtimestamp(10**18) raises OSError; pandas raises OverflowError on
        # an int past int64. Neither is caught by first_available.
        ("timestamp", 10**18),
        ("volume", 10**400),
    ],
)
def test_a_structured_yahoo_cell_is_the_named_failure(field: str, cell: object) -> None:
    """A list where a number belongs raised TypeError out of ``int()`` /
    ``float()`` / ``fromtimestamp``, which ``first_available`` no longer
    catches: the Yahoo fallback would crash the ingest instead of failing."""
    raw = _synthetic_raw(
        opens=[100.0],
        highs=[105.0],
        lows=[99.0],
        closes=[104.0],
        volumes=[1_000],
        adjcloses=[104.0],
    )
    result = raw["chart"]["result"][0]
    if field == "timestamp":
        result["timestamp"][0] = cell
    else:
        result["indicators"]["quote"][0][field][0] = cell

    with pytest.raises(ValueError, match=field):
        parse_yahoo_chart_ohlcv("aapl", raw)


def test_parse_yahoo_chart_ohlcv_drops_null_bars() -> None:
    raw = _synthetic_raw(
        opens=[100.0, None, 102.0],
        highs=[105.0, None, 106.0],
        lows=[99.0, None, 101.0],
        closes=[104.0, None, 105.0],
        volumes=[1_000, None, 1_200],
        adjcloses=[104.0, None, 105.0],
    )
    df = parse_yahoo_chart_ohlcv("aapl", raw)
    assert len(df) == 2
    assert df["close"].tolist() == [104.0, 105.0]
    # symbol is upper-cased regardless of the case passed in.
    assert (df["symbol"] == "AAPL").all()


def test_validate_and_quarantine_splits_bad_rows() -> None:
    df = pd.DataFrame(
        {
            "symbol": ["AAPL", "AAPL", "AAPL"],
            "trade_date": pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-06"]),
            "open": [100.0, -5.0, 102.0],
            "high": [105.0, 106.0, 106.0],
            "low": [99.0, 100.0, 101.0],
            "close": [104.0, 105.0, 105.0],
            "volume": [1_000, 1_100, 1_200],
            "adj_close": [104.0, 105.0, 105.0],
        }
    )
    valid, quarantined = validate_and_quarantine(df)
    assert len(valid) == 2
    assert len(quarantined) == 1
    assert quarantined["open"].iloc[0] == -5.0
    assert set(valid["open"]) == {100.0, 102.0}


def test_dataset_id_is_one_per_symbol() -> None:
    assert dataset_id("AAPL") == "ohlcv_aapl"
    assert dataset_id("msft") == "ohlcv_msft"


def test_ingest_ohlcv_commits_bronze_and_quarantines_bad_rows(tmp_path: Any) -> None:
    store = DeltaLakeStore(tmp_path)
    raw = _synthetic_raw(
        opens=[100.0, -5.0, 102.0],
        highs=[105.0, 106.0, 106.0],
        lows=[99.0, 100.0, 101.0],
        closes=[104.0, 105.0, 105.0],
        volumes=[1_000, 1_100, 1_200],
        adjcloses=[104.0, 105.0, 105.0],
    )
    ingest_date = dt.date(2026, 1, 6)
    result = ingest_ohlcv(store, "AAPL", ingest_date=ingest_date, raw=raw)

    assert result.valid_rows == 2
    assert result.quarantined_rows == 1
    assert result.quarantine_path is not None

    bronze = store.read_bronze_as_of("ohlcv_aapl", ingest_date)
    assert len(bronze) == 2
    assert -5.0 not in bronze["open"].tolist()

    # Quarantined rows are committed through the store (backend-agnostic —
    # never a raw filesystem write), readable back through the same abstraction.
    quarantined = store.read_bronze_as_of("ohlcv_aapl__quarantine", ingest_date)
    assert len(quarantined) == 1
    assert -5.0 in quarantined["open"].tolist()


def test_ingest_ohlcv_keeps_symbols_in_separate_datasets(tmp_path: Any) -> None:
    store = DeltaLakeStore(tmp_path)
    raw = _synthetic_raw(
        opens=[100.0],
        highs=[105.0],
        lows=[99.0],
        closes=[104.0],
        volumes=[1_000],
        adjcloses=[104.0],
    )
    ingest_date = dt.date(2026, 1, 6)
    ingest_ohlcv(store, "AAPL", ingest_date=ingest_date, raw=raw)
    ingest_ohlcv(store, "MSFT", ingest_date=ingest_date, raw=raw)

    aapl = store.read_bronze_as_of("ohlcv_aapl", ingest_date)
    msft = store.read_bronze_as_of("ohlcv_msft", ingest_date)
    assert aapl["symbol"].tolist() == ["AAPL"]
    assert msft["symbol"].tolist() == ["MSFT"]


# --- Nasdaq primary source (2026-08-21: Yahoo demoted to fallback) -------


def test_parse_nasdaq_against_real_fixture(nasdaq_ohlcv_sample: dict[str, Any]) -> None:
    df = parse_nasdaq_historical("SPY", nasdaq_ohlcv_sample)

    assert list(df.columns) == [
        "symbol",
        "trade_date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "adj_close",
    ]
    assert (df["symbol"] == "SPY").all()
    assert df["trade_date"].is_monotonic_increasing
    assert df["trade_date"].is_unique
    assert (df["volume"] > 0).all()
    # Pinned against the real row: 08/20/2026 close 762.60, volume 45,520,300.
    row = df.loc[df["trade_date"] == pd.Timestamp("2026-08-20")]
    assert len(row) == 1
    assert row["close"].iloc[0] == pytest.approx(762.60)
    assert int(row["volume"].iloc[0]) == 45_520_300


def test_parse_nasdaq_strips_dollar_signs_and_separators() -> None:
    """Nasdaq renders stock prices as ``$345.13`` and volume as
    ``30,766,360``. Feeding those to float() raises, so the stripping is
    load-bearing, not cosmetic."""
    raw = {
        "data": {
            "tradesTable": {
                "rows": [
                    {
                        "date": "08/20/2026",
                        "close": "$345.13",
                        "volume": "30,766,360",
                        "open": "$346.20",
                        "high": "$347.50",
                        "low": "$338.96",
                    }
                ]
            }
        }
    }
    df = parse_nasdaq_historical("TSLA", raw)

    assert len(df) == 1
    assert df["close"].iloc[0] == pytest.approx(345.13)
    assert df["open"].iloc[0] == pytest.approx(346.20)
    assert int(df["volume"].iloc[0]) == 30_766_360


def test_parse_nasdaq_sets_adj_close_equal_to_close() -> None:
    """Nasdaq gives no dividend-adjusted series. Setting adj_close = close is
    a deliberate, documented limitation (splits only); inventing a dividend
    adjustment would be a lie in the data. The basis is recorded on the
    IngestResult so a consumer can tell the two apart."""
    raw = {
        "data": {
            "tradesTable": {
                "rows": [
                    {
                        "date": "08/20/2026",
                        "close": "762.60",
                        "volume": "1",
                        "open": "760",
                        "high": "765",
                        "low": "759",
                    }
                ]
            }
        }
    }
    df = parse_nasdaq_historical("SPY", raw)
    assert df["adj_close"].iloc[0] == df["close"].iloc[0]


def test_parse_nasdaq_drops_rows_missing_a_field() -> None:
    raw = {
        "data": {
            "tradesTable": {
                "rows": [
                    {
                        "date": "08/20/2026",
                        "close": "762.60",
                        "volume": "1",
                        "open": "760",
                        "high": "765",
                        "low": "759",
                    },
                    {
                        "date": "08/19/2026",
                        "close": "--",
                        "volume": "1",
                        "open": "760",
                        "high": "765",
                        "low": "759",
                    },
                ]
            }
        }
    }
    df = parse_nasdaq_historical("SPY", raw)
    assert len(df) == 1


def test_parse_nasdaq_empty_payload_returns_typed_empty_frame() -> None:
    df = parse_nasdaq_historical("SPY", {"data": {"tradesTable": {"rows": []}}})
    assert df.empty
    assert "adj_close" in df.columns


def test_ingest_prefers_nasdaq_and_records_source_and_basis(tmp_path: Any) -> None:
    store = DeltaLakeStore(tmp_path)
    nasdaq_raw = {
        "data": {
            "tradesTable": {
                "rows": [
                    {
                        "date": "01/02/2026",
                        "close": "100.0",
                        "volume": "5",
                        "open": "99",
                        "high": "101",
                        "low": "98",
                    }
                ]
            }
        }
    }
    result = ingest_ohlcv(store, "SPY", ingest_date=dt.date(2026, 1, 6), nasdaq_raw=nasdaq_raw)

    assert result.source_id == "nasdaq"
    assert result.adjustment_basis == "splits_only"
    assert result.valid_rows == 1


def test_ingest_falls_back_to_yahoo_and_flags_the_richer_basis(tmp_path: Any) -> None:
    """When Nasdaq yields nothing the chain must degrade to Yahoo -- and the
    recorded adjustment basis must change with it, because the two are not
    on the same footing."""
    store = DeltaLakeStore(tmp_path)
    yahoo_raw = {
        "chart": {
            "result": [
                {
                    "meta": {"gmtoffset": 0},
                    "timestamp": [1767312000],
                    "indicators": {
                        "quote": [
                            {
                                "open": [99.0],
                                "high": [101.0],
                                "low": [98.0],
                                "close": [100.0],
                                "volume": [5],
                            }
                        ],
                        "adjclose": [{"adjclose": [97.5]}],
                    },
                }
            ]
        }
    }
    result = ingest_ohlcv(
        store,
        "SPY",
        ingest_date=dt.date(2026, 1, 6),
        nasdaq_raw={"data": {"tradesTable": {"rows": []}}},
        raw=yahoo_raw,
    )

    assert result.source_id == "yahoo"
    assert result.adjustment_basis == "splits_and_dividends"
    bronze = store.read_bronze_as_of("ohlcv_spy", dt.date(2026, 1, 6))
    assert bronze["adj_close"].iloc[0] == pytest.approx(97.5)


def test_injecting_one_source_never_reaches_the_network_for_the_other(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression guard. The first cut of the source chain let a caller who
    injected only the Yahoo payload still perform a live Nasdaq fetch --
    breaking docs/STANDARDS.md's "tests never touch the network" silently.
    Injection must be hermetic."""
    import tail_lab.ingestion.ohlcv as mod

    def _explode(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("network fetch attempted during an injected run")

    monkeypatch.setattr(mod, "fetch_nasdaq_raw", _explode)
    monkeypatch.setattr(mod, "fetch_ohlcv_raw", _explode)

    store = DeltaLakeStore(tmp_path)
    yahoo_raw = {
        "chart": {
            "result": [
                {
                    "meta": {"gmtoffset": 0},
                    "timestamp": [1767312000],
                    "indicators": {
                        "quote": [
                            {
                                "open": [99.0],
                                "high": [101.0],
                                "low": [98.0],
                                "close": [100.0],
                                "volume": [5],
                            }
                        ],
                        "adjclose": [{"adjclose": [97.5]}],
                    },
                }
            ]
        }
    }
    result = ingest_ohlcv(store, "SPY", ingest_date=dt.date(2026, 1, 6), raw=yahoo_raw)
    assert result.source_id == "yahoo"


# ---- the market-session witness ----------------------------------------------


def _nasdaq(*days: str) -> dict[str, Any]:
    """Nasdaq's historical payload, newest first as the live API serves it."""
    rows = [
        {
            "date": dt.date.fromisoformat(d).strftime("%m/%d/%Y"),
            "close": "$500.00",
            "volume": "1,000",
            "open": "$499.00",
            "high": "$501.00",
            "low": "$498.00",
        }
        for d in days
    ]
    return {"data": {"tradesTable": {"rows": rows}}}


def test_latest_market_session_is_the_newest_completed_bar() -> None:
    assert latest_market_session(lambda: _nasdaq("2026-09-23", "2026-09-22")) == dt.date(
        2026, 9, 23
    )


def test_an_unreadable_reference_skips_the_check_rather_than_failing_the_sweep() -> None:
    """The witness guards the sweep; it must never be the thing that costs it.
    Retrying a transient fault is ``fetch_nasdaq_raw``'s job (see the tests
    below), not this function's -- an injected ``fetch`` that raises is
    reported and skipped on the first failure."""

    def boom() -> dict[str, Any]:
        raise requests.exceptions.ConnectionError("nasdaq down")

    assert latest_market_session(boom) is None
    assert latest_market_session(lambda: {"data": {"tradesTable": {"rows": []}}}) is None


# ---- fetch_nasdaq_raw's per-request retry ------------------------------------


class _Resp:
    def __init__(self, status: int, payload: dict[str, Any] | None = None) -> None:
        self.status_code = status
        self._payload = payload or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(response=self)  # type: ignore[arg-type]

    def json(self) -> dict[str, Any]:
        return self._payload


def _scripted_get(monkeypatch: pytest.MonkeyPatch, responses: list[_Resp]) -> list[str]:
    """Records each request's ``assetclass`` -- the URL is the same for both
    classes, so recording it could not tell a retry from a fall-through."""
    calls: list[str] = []

    def fake_get(url: str, **kw: Any) -> _Resp:
        calls.append(kw["params"]["assetclass"])
        return responses.pop(0)

    monkeypatch.setattr(ohlcv_module.requests, "get", fake_get)
    monkeypatch.setattr(sources.time, "sleep", lambda _s: None)
    return calls


def test_a_transient_nasdaq_fault_is_retried_not_escalated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Measured 2026-09-25 05:01 UTC: a resume-time DNS failure made the
    market-session witness's single attempt give up, silently skipping the
    frozen-feed check -- while Cboe's own fetch recovered the same fault by
    retrying. The witness asks the shared fetcher for retries."""
    payload = _nasdaq("2026-09-24", "2026-09-23")
    calls = _scripted_get(monkeypatch, [_Resp(503), _Resp(200, payload)])
    sleeps: list[float] = []
    monkeypatch.setattr(sources.time, "sleep", sleeps.append)

    assert ohlcv_module.fetch_nasdaq_raw("SPY", attempts=ohlcv_module._FETCH_ATTEMPTS) == payload
    assert calls == ["etf", "etf"]  # the same class again, not a fall-through
    # A real pause: an immediate retry into a resolver that is still coming up
    # after resume fails the same way.
    assert sleeps == [ohlcv_module._FETCH_BACKOFF_S] and sleeps[0] > 0


def test_a_persistent_nasdaq_fault_still_fails_after_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _scripted_get(monkeypatch, [_Resp(503)] * (2 * ohlcv_module._FETCH_ATTEMPTS))

    with pytest.raises(ValueError, match="no usable data"):
        ohlcv_module.fetch_nasdaq_raw("SPY", attempts=ohlcv_module._FETCH_ATTEMPTS)
    assert len(calls) == 2 * ohlcv_module._FETCH_ATTEMPTS


def test_a_nasdaq_refusal_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 400 means Nasdaq does not recognize the asset class -- see
    ``_NASDAQ_ASSET_CLASSES`` -- not a blip; retrying it only burns the
    backoff before falling through to the next class."""
    payload = _nasdaq("2026-09-24")
    calls = _scripted_get(monkeypatch, [_Resp(400), _Resp(200, payload)])

    # With retries ON: a refusal must still fall straight through.
    assert ohlcv_module.fetch_nasdaq_raw("SPY", attempts=ohlcv_module._FETCH_ATTEMPTS) == payload
    assert calls == ["etf", "stocks"]


def test_the_ingest_path_does_not_retry_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """At the ingest path's 30s timeout, retrying would raise its hang worst
    case from 60s to 220s per symbol -- ~187 extra minutes across the daily
    refresh's 70 symbols (scripts/ohlcv_freshness.py --list), past the unit's
    330-minute budget (docs/systemd/tail-lab-refresh.service)."""
    calls = _scripted_get(monkeypatch, [_Resp(503), _Resp(503)])

    with pytest.raises(ValueError, match="no usable data"):
        ohlcv_module.fetch_nasdaq_raw("SPY")
    assert calls == ["etf", "stocks"]  # one per asset class, no retries


def test_the_witness_asks_for_retries_with_its_short_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake(symbol: str, **kw: Any) -> dict[str, Any]:
        seen.update(kw)
        return _nasdaq("2026-09-24")

    monkeypatch.setattr(ohlcv_module, "fetch_nasdaq_raw", fake)

    assert latest_market_session() == dt.date(2026, 9, 24)
    assert seen["attempts"] == ohlcv_module._FETCH_ATTEMPTS > 1
    assert seen["timeout"] == ohlcv_module._WITNESS_TIMEOUT_S


def test_ingest_ohlcv_itself_asks_for_no_retries(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default alone proves nothing if the ingest caller passes its own
    ``attempts``: that one argument is the 220s-per-symbol regression."""
    calls: list[dict[str, Any]] = []

    def fake(symbol: str, **kw: Any) -> dict[str, Any]:
        calls.append(kw)
        return _nasdaq("2026-09-24", "2026-09-23")

    monkeypatch.setattr(ohlcv_module, "fetch_nasdaq_raw", fake)

    ingest_ohlcv(DeltaLakeStore(tmp_path), "SPY", ingest_date=dt.date(2026, 9, 25))
    assert len(calls) == 1, "ingest_ohlcv no longer reaches fetch_nasdaq_raw -- this test is blind"
    assert calls[0].get("attempts", 1) == 1


@pytest.mark.parametrize(
    "payload",
    [["not", "an", "object"], {"data": "a string"}, {"data": {"tradesTable": {"rows": [None]}}}],
)
def test_a_malformed_nasdaq_payload_is_a_named_failure(
    monkeypatch: pytest.MonkeyPatch, payload: object
) -> None:
    """A payload of the wrong shape is ``ValueError`` ("no usable data"), the
    one failure callers catch -- never a stray AttributeError."""
    monkeypatch.setattr(ohlcv_module.requests, "get", lambda *_a, **_k: _Resp(200, payload))  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="no usable data"):
        ohlcv_module.fetch_nasdaq_raw("SPY")


def test_a_bug_inside_the_witness_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """The witness survives network and data faults (it returns None); a
    programming error is not one of those and must not be hidden."""

    def buggy() -> dict[str, object]:
        raise KeyError("a bug")

    with pytest.raises(KeyError):
        latest_market_session(buggy)


def test_a_bug_in_the_nasdaq_fetch_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    def buggy(*_a: object, **_k: object) -> object:
        raise KeyError("a bug")

    monkeypatch.setattr(ohlcv_module.requests, "get", buggy)

    with pytest.raises(KeyError):
        ohlcv_module.fetch_nasdaq_raw("SPY")


def test_a_non_mapping_witness_payload_is_unavailable_not_a_crash() -> None:
    """``dict(raw)`` on a bare number raises TypeError (a list would raise
    ValueError instead): a failed cross-check, so None, not a crash."""
    assert latest_market_session(lambda: 42) is None  # type: ignore[arg-type,return-value]


def test_an_infinite_volume_on_the_only_bar_makes_the_witness_unavailable() -> None:
    """``int(inf)`` in the parser raises OverflowError; before this it escaped
    the witness and killed the --post sweep with its records unsent. With
    older good bars present the witness falls back to the newest of those
    instead -- that is the parser dropping the bar, not this test's subject."""
    payload = _nasdaq("2026-09-24")
    payload["data"]["tradesTable"]["rows"][0]["volume"] = "Infinity"  # type: ignore[index]

    assert latest_market_session(lambda: payload) is None


def test_a_trades_table_of_the_wrong_shape_is_a_named_failure() -> None:
    with pytest.raises(ValueError, match="tradesTable"):
        ohlcv_module._nasdaq_rows({"data": {"tradesTable": "a string"}})


@pytest.mark.parametrize("cell", ["Infinity", "1e400", "nan", "$inf"])
def test_a_non_finite_cell_is_unparseable_not_a_crash(cell: str) -> None:
    """``int(inf)`` in the parser raised OverflowError out of every caller --
    the witness, the verifier's check C, the OHLCV ingest. A non-finite cell
    is unparseable, so its bar is dropped like any other bad cell."""
    payload = _nasdaq("2026-09-24", "2026-09-23")
    payload["data"]["tradesTable"]["rows"][0]["volume"] = cell  # type: ignore[index]

    bars = parse_nasdaq_historical("SPY", payload)

    assert len(bars) == 1  # the bad bar dropped, the good one kept


@pytest.mark.parametrize("field", ["volume", "close"])
@pytest.mark.parametrize("cell", ["N/A", "nan", "Infinity", "--"])
def test_a_day_with_an_unreadable_number_is_still_a_trading_day(field: str, cell: str) -> None:
    """The verifier's whole-session check asks WHICH days traded. Built on the
    OHLCV parser it lost any day whose volume read "N/A", and a partition
    missing on that day passed as complete (round-3 review, 2026-09-26)."""
    payload = _nasdaq("2026-09-24", "2026-09-23")
    payload["data"]["tradesTable"]["rows"][1][field] = cell  # type: ignore[index]

    assert ohlcv_module.nasdaq_trading_days(payload) == {
        dt.date(2026, 9, 24),
        dt.date(2026, 9, 23),
    }


def test_trading_days_keep_the_bar_nasdaq_really_served_with_na_volume() -> None:
    """Verbatim the row Nasdaq's live SPY page carried on 2026-09-26: prices
    unprefixed and all equal, volume "N/A". The parser drops it; the
    trading-day list must not."""
    payload = _nasdaq("2026-04-21")
    payload["data"]["tradesTable"]["rows"].append(  # type: ignore[index]
        {
            "date": "04/20/2026",
            "close": "710.14",
            "volume": "N/A",
            "open": "710.14",
            "high": "710.14",
            "low": "710.14",
        }
    )

    assert dt.date(2026, 4, 20) in ohlcv_module.nasdaq_trading_days(payload)
    assert list(parse_nasdaq_historical("SPY", payload)["trade_date"].dt.date) == [
        dt.date(2026, 4, 21)
    ]


def test_trading_days_drop_an_unreadable_date_and_refuse_a_bad_envelope() -> None:
    payload = _nasdaq("2026-09-24", "2026-09-23")
    payload["data"]["tradesTable"]["rows"][1]["date"] = "Sept 23"  # type: ignore[index]

    assert ohlcv_module.nasdaq_trading_days(payload) == {dt.date(2026, 9, 24)}
    with pytest.raises(ValueError, match="tradesTable"):
        ohlcv_module.nasdaq_trading_days({"data": {"tradesTable": "a string"}})


def test_a_junk_nasdaq_payload_falls_through_to_yahoo(tmp_path: Path) -> None:
    yahoo_raw = {
        "chart": {
            "result": [
                {
                    "meta": {"gmtoffset": 0},
                    "timestamp": [1767312000],
                    "indicators": {
                        "quote": [
                            {
                                "open": [99.0],
                                "high": [101.0],
                                "low": [98.0],
                                "close": [100.0],
                                "volume": [5],
                            }
                        ],
                        "adjclose": [{"adjclose": [100.0]}],
                    },
                }
            ]
        }
    }
    result = ingest_ohlcv(
        DeltaLakeStore(tmp_path),
        "SPY",
        ingest_date=dt.date(2026, 1, 6),
        nasdaq_raw={"data": "a string"},
        raw=yahoo_raw,
    )
    assert result.source_id == "yahoo"


@pytest.mark.parametrize(
    "junk",
    [{"chart": {"result": [None]}}, {"chart": {"result": [{"indicators": {}}]}}, 42],
)
def test_a_junk_yahoo_ohlcv_payload_is_a_named_failure(junk: object) -> None:
    with pytest.raises(ValueError):
        parse_yahoo_chart_ohlcv("SPY", junk)


def test_nasdaq_request_sends_the_user_agent_nasdaq_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nasdaq never answers the browser-like and bot User-Agents these
    adapters might otherwise send (``sources.NASDAQ_HEADERS``); the request
    just times out. Pin the literal string, so a "nicer" one fails here."""
    seen: list[object] = []

    class _Ok:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return {}

    def fake_get(_url: str, **kwargs: object) -> _Ok:
        seen.append(kwargs.get("headers"))
        return _Ok()

    monkeypatch.setattr(ohlcv_module.requests, "get", fake_get)
    ohlcv_module._get_nasdaq_json("spy", {}, 1.0)
    assert seen == [{"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)", "Accept": "application/json"}]
