"""Tests for the Marks route (``api/marks_routes.py``): status codes for a
name it cannot draw versus a name the lake has nothing for, and that a second
request is served from the memo rather than re-scanning the quote table."""

from __future__ import annotations

import datetime as dt
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from tail_lab.api import deps, marks_routes
from tail_lab.api.main import app
from tail_lab.lake.store import DeltaLakeStore

AS_OF = "2026-01-02"


@pytest.fixture
def store(tmp_path: Path) -> DeltaLakeStore:
    lake = DeltaLakeStore(tmp_path)
    day = pd.Timestamp("2020-03-02")
    lake.write_bronze("vix", dt.date(2026, 1, 1), pd.DataFrame({"date": [day], "close": [20.0]}))
    quote = {
        "underlying": "spy",
        "quote_date": day,
        "expiration": day + pd.Timedelta(days=30),
        "strike": 90.0,
        "bid": 1.0,
        "ask": 1.1,
        "volume": 3,
        "spot": 100.0,
    }
    lake.write_bronze("optionsdx_quotes_spy", dt.date(2026, 1, 1), pd.DataFrame([quote]))
    return lake


@pytest.fixture
def client(store: DeltaLakeStore) -> Iterator[TestClient]:
    _clear_memos()
    app.dependency_overrides[deps.get_lake_store] = lambda: store
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(deps.get_lake_store, None)
        _clear_memos()


def _clear_memos() -> None:
    marks_routes._PINNED.clear()
    marks_routes._TODAY.clear()


def test_serves_the_grid(client: TestClient) -> None:
    body = client.get("/api/putlab/marks", params={"symbol": "SPY", "as_of": AS_OF}).json()
    assert body["symbol"] == "spy"
    assert body["bands"] == ["<=2w", "2-6w", "6-17w"]
    (source,) = body["sources"]
    assert source["cells"] == [[0, 10, 1, 1, 1]]
    assert body["regime_sessions"] == {"calm": 0, "elevated": 1, "crisis": 0}


def test_a_name_without_a_depth_axis_is_422_and_an_empty_one_404(client: TestClient) -> None:
    assert (
        client.get("/api/putlab/marks", params={"symbol": "vix", "as_of": AS_OF}).status_code == 422
    )
    assert (
        client.get("/api/putlab/marks", params={"symbol": "qqq", "as_of": AS_OF}).status_code == 404
    )


def test_a_repeat_request_is_served_from_the_memo(
    client: TestClient, store: DeltaLakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real = marks_routes.compute_quote_coverage

    def counting(lake: DeltaLakeStore, *, symbol: str, as_of: dt.date) -> object:
        calls.append(symbol)
        return real(lake, symbol=symbol, as_of=as_of)

    monkeypatch.setattr(marks_routes, "compute_quote_coverage", counting)
    for _ in range(2):
        assert (
            client.get("/api/putlab/marks", params={"symbol": "spy", "as_of": AS_OF}).status_code
            == 200
        )
    assert calls == ["spy"]


@pytest.mark.parametrize(
    ("start", "cap"),
    [(dt.date(2026, 1, 2), 24), (dt.date(2027, 1, 1), 8)],
    ids=["past-dates-24", "today-or-later-8"],
)
def test_each_memo_holds_exactly_its_cap(
    client: TestClient,
    store: DeltaLakeStore,
    monkeypatch: pytest.MonkeyPatch,
    start: dt.date,
    cap: int,
) -> None:
    # as_of is caller-chosen, so every date is a new key: past its cap a memo
    # must drop the oldest entry, or a crawler walking the calendar grows the
    # process without limit -- and below it, nothing may be dropped early.
    grid = marks_routes.compute_quote_coverage(store, symbol="spy", as_of=dt.date(2026, 1, 2))
    built: list[dt.date] = []

    def canned(lake: DeltaLakeStore, *, symbol: str, as_of: dt.date) -> object:
        built.append(as_of)
        return grid

    monkeypatch.setattr(marks_routes, "compute_quote_coverage", canned)
    app.dependency_overrides[deps.get_now] = lambda: dt.datetime(2026, 6, 1, 12, tzinfo=dt.UTC)
    days = [start + dt.timedelta(days=i) for i in range(cap + 1)]

    def ask(day: dt.date) -> None:
        assert (
            client.get(URL, params={"symbol": "spy", "as_of": day.isoformat()}).status_code == 200
        )

    try:
        for _ in range(2):
            for day in days[:cap]:
                ask(day)
        assert len(built) == cap  # all held: the second pass built nothing
        ask(days[cap])  # one past the cap...
        ask(days[1])  # (the second-oldest is still held)
        ask(days[0])  # ...evicted the oldest
    finally:
        app.dependency_overrides.pop(deps.get_now, None)
    assert built == [*days[:cap], days[cap], days[0]]


def test_a_lake_that_cannot_be_read_is_a_logged_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(lake: DeltaLakeStore, *, symbol: str, as_of: dt.date) -> object:
        raise OSError("log unreadable")

    monkeypatch.setattr(marks_routes, "compute_quote_coverage", broken)
    with caplog.at_level("INFO", logger="tail_lab.api.marks"):
        resp = client.get("/api/putlab/marks", params={"symbol": "spy", "as_of": AS_OF})
    assert resp.status_code == 503
    assert "putlab.marks.read_failed" in caplog.text
    assert "log unreadable" in caplog.text


def test_a_corrupt_quote_table_is_a_503_not_a_crash(
    client: TestClient, store: DeltaLakeStore
) -> None:
    # A real DuckDB scan failure, not a mocked one: the parquet bytes are junk.
    files = list(Path(store.location).rglob("optionsdx_quotes_spy/**/*.parquet"))
    assert files
    for f in files:
        f.write_bytes(b"not parquet")
    assert (
        client.get("/api/putlab/marks", params={"symbol": "spy", "as_of": AS_OF}).status_code == 503
    )


# ---- Characterization (2026-12-16), written before the move onto api/deps.py.
# They pin what the route does today -- statuses, details, what shares a memo
# entry, how long an entry lives, and that builds never overlap -- so the
# refactor can be checked against them.

URL = "/api/putlab/marks"


class _Counting:
    """Wraps the real compute: counts calls, records the as_of it was given,
    and tracks the most builds ever running at once."""

    def __init__(self, delay_s: float = 0.0) -> None:
        self.calls: list[tuple[str, dt.date]] = []
        self.active = 0
        self.peak = 0
        self._delay_s = delay_s
        self._lock = threading.Lock()
        self._real = marks_routes.compute_quote_coverage

    def __call__(self, lake: DeltaLakeStore, *, symbol: str, as_of: dt.date) -> object:
        with self._lock:
            self.calls.append((symbol, as_of))
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self._delay_s)
            return self._real(lake, symbol=symbol, as_of=as_of)
        finally:
            with self._lock:
                self.active -= 1


@pytest.fixture
def counting(monkeypatch: pytest.MonkeyPatch) -> _Counting:
    spy = _Counting()
    monkeypatch.setattr(marks_routes, "compute_quote_coverage", spy)
    return spy


def test_error_details_are_pinned(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    vix = client.get(URL, params={"symbol": "VIX", "as_of": AS_OF})
    assert (vix.status_code, vix.json()) == (422, {"detail": "no quote coverage for 'vix'"})
    qqq = client.get(URL, params={"symbol": "qqq", "as_of": AS_OF})
    assert (qqq.status_code, qqq.json()) == (
        404,
        {"detail": "no put quotes for qqq as of 2026-01-02"},
    )

    def broken(lake: DeltaLakeStore, *, symbol: str, as_of: dt.date) -> object:
        raise OSError("gone")

    monkeypatch.setattr(marks_routes, "compute_quote_coverage", broken)
    down = client.get(URL, params={"symbol": "spy", "as_of": AS_OF})
    assert (down.status_code, down.json()) == (503, {"detail": "the quote lake could not be read"})


def test_missing_symbol_or_malformed_as_of_is_a_validation_422(client: TestClient) -> None:
    assert client.get(URL, params={"as_of": AS_OF}).status_code == 422
    assert client.get(URL, params={"symbol": "spy", "as_of": "not-a-date"}).status_code == 422


def test_the_memo_key_is_the_lowercased_name(client: TestClient, counting: _Counting) -> None:
    for symbol in ("SPY", "spy", "Spy"):
        assert client.get(URL, params={"symbol": symbol, "as_of": AS_OF}).status_code == 200
    assert counting.calls == [("spy", dt.date(2026, 1, 2))]


def test_an_absent_as_of_is_utc_today_and_shares_its_entry(
    client: TestClient, counting: _Counting
) -> None:
    today = dt.datetime.now(dt.UTC).date()
    assert client.get(URL, params={"symbol": "spy"}).status_code == 200
    assert client.get(URL, params={"symbol": "spy", "as_of": today.isoformat()}).status_code == 200
    assert counting.calls == [("spy", today)]


def test_each_as_of_is_its_own_entry(client: TestClient, counting: _Counting) -> None:
    client.get(URL, params={"symbol": "spy", "as_of": "2026-01-02"})
    client.get(URL, params={"symbol": "spy", "as_of": "2026-01-03"})
    assert [d for _, d in counting.calls] == [dt.date(2026, 1, 2), dt.date(2026, 1, 3)]


def test_a_failed_build_is_not_remembered(client: TestClient, counting: _Counting) -> None:
    for _ in range(2):
        assert client.get(URL, params={"symbol": "qqq", "as_of": AS_OF}).status_code == 404
    assert len(counting.calls) == 2


def test_a_build_is_logged_once_and_a_hit_not_at_all(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO", logger="tail_lab.api.marks"):
        for _ in range(3):
            client.get(URL, params={"symbol": "spy", "as_of": AS_OF})
    assert caplog.text.count("putlab.marks.computed") == 1


def _concurrently(client: TestClient, params: list[dict[str, str]]) -> list[int]:
    statuses: list[int] = [0] * len(params)
    barrier = threading.Barrier(len(params))

    def run(i: int) -> None:
        barrier.wait()
        statuses[i] = client.get(URL, params=params[i]).status_code

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(params))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return statuses


def test_concurrent_requests_for_one_key_build_once(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = _Counting(delay_s=0.3)
    monkeypatch.setattr(marks_routes, "compute_quote_coverage", spy)
    assert _concurrently(client, [{"symbol": "spy", "as_of": AS_OF}] * 4) == [200] * 4
    assert len(spy.calls) == 1


def test_builds_for_different_keys_never_overlap(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each build scans a quote table in DuckDB; two at once has OOMed the 1 GB VM.
    spy = _Counting(delay_s=0.3)
    monkeypatch.setattr(marks_routes, "compute_quote_coverage", spy)
    days = ["2026-01-02", "2026-01-03", "2026-01-04"]
    assert _concurrently(client, [{"symbol": "spy", "as_of": d} for d in days]) == [200] * 3
    assert len(spy.calls) == 3
    assert spy.peak == 1


class _Clock:
    def __init__(self) -> None:
        self.now = 10_000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """The memo's clock, stepped by hand. The one test seam tied to the
    implementation: it names the clock the memo reads."""
    fake = _Clock()
    for memo in (marks_routes._PINNED, marks_routes._TODAY):
        monkeypatch.setattr(memo, "_clock", fake.monotonic)
    return fake


@pytest.mark.parametrize(
    ("as_of", "ttl_s"),
    [
        (AS_OF, 6 * 3600.0),
        (None, 1800.0),
        (dt.datetime.now(dt.UTC).date().isoformat(), 1800.0),
        ("2999-01-01", 1800.0),
    ],
    ids=["past-pinned-6h", "today-30min", "explicit-today-30min", "future-30min"],
)
def test_an_entry_lives_exactly_its_ttl(
    client: TestClient, counting: _Counting, clock: _Clock, as_of: str | None, ttl_s: float
) -> None:
    params = {"symbol": "spy"} if as_of is None else {"symbol": "spy", "as_of": as_of}
    client.get(URL, params=params)
    clock.now += ttl_s - 1
    client.get(URL, params=params)
    assert len(counting.calls) == 1
    clock.now += 1
    client.get(URL, params=params)
    assert len(counting.calls) == 2


def test_today_is_whatever_the_api_clock_says(
    client: TestClient, counting: _Counting, clock: _Clock
) -> None:
    # One clock (deps.get_now) decides both the default as_of and which TTL
    # applies: moved to AS_OF, an absent as_of reads AS_OF on the 30-min TTL.
    app.dependency_overrides[deps.get_now] = lambda: dt.datetime(2026, 1, 2, 12, tzinfo=dt.UTC)
    try:
        client.get(URL, params={"symbol": "spy"})
        clock.now += 1800
        client.get(URL, params={"symbol": "spy"})
    finally:
        app.dependency_overrides.pop(deps.get_now, None)
    assert counting.calls == [("spy", dt.date(2026, 1, 2))] * 2
