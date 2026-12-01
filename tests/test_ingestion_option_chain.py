from __future__ import annotations

import datetime as dt
import math
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import requests
from deltalake.exceptions import SchemaMismatchError

from tail_lab.contracts.option_chain import (
    CALL_DATASET,
    CALL_QUARANTINE_DATASET,
    DATASET,
    DEFAULT_SNAPSHOT_SYMBOLS,
    MAX_TENOR_DAYS,
    WINGS,
    Right,
    SessionInProgress,
    session_in_progress,
)
from tail_lab.ingestion import option_chain as option_chain_module
from tail_lab.ingestion.option_chain import (
    _FETCH_ATTEMPTS,
    MIN_SYMBOL_FRACTION,
    QUARANTINE_DATASET,
    IncompleteSweepError,
    IngestResult,
    _fetch_with_retry,
    cboe_symbol,
    fetch_chains,
    parse_cboe_chain,
    parse_osi_symbol,
    sweep_to_records,
)
from tail_lab.ingestion.option_chain import ingest_option_chain as _ingest_payloads
from tail_lab.lake.store import DeltaLakeStore, LakeStore


def _ingest_with_fetch(
    store: LakeStore,
    symbols: list[str],
    *,
    fetch: Callable[[str], Mapping[str, object]] | None = None,
    payloads: Mapping[str, Mapping[str, object]] | None = None,
    ingest_date: dt.date | None = None,
    min_symbol_fraction: float = MIN_SYMBOL_FRACTION,
    market_session: dt.date | None = None,
    now: dt.datetime | None = None,
    right: Right = "P",
) -> IngestResult:
    """The ingest, fed the way production feeds it: ``fetch_chains`` turns a
    canned ``fetch`` into payloads (one fetch per symbol, with its retry and
    failure boundary), unless a test hands the payloads over itself."""
    if payloads is None:
        payloads = fetch_chains(symbols, fetch)
    return _ingest_payloads(
        store,
        symbols,
        payloads=payloads,
        ingest_date=ingest_date,
        min_symbol_fraction=min_symbol_fraction,
        market_session=market_session,
        now=now,
        right=right,
    )


# A quote session, and an expiry 30 days out that every well-formed row uses.
QUOTE_DAY = "2026-08-26"
NEAR_EXPIRY = "260925"  # 2026-09-25, 30 days out
SPOT = 100.0


def _contract(osi: str, **overrides: Any) -> dict[str, Any]:
    """One Cboe contract record, shaped exactly like the live CDN's."""
    row: dict[str, Any] = {
        "option": osi,
        "bid": 1.20,
        "ask": 1.30,
        "iv": 0.2415,
        "open_interest": 811.0,
        "volume": 42.0,
        "delta": -0.19,
        "gamma": 0.01,
        "vega": 0.08,
        "theta": -0.04,
        "rho": -0.01,
        "theo": 1.25,
    }
    row.update(overrides)
    return row


def _payload(
    *contracts: dict[str, Any],
    symbol: str = "SPY",
    spot: float = SPOT,
    day: str = QUOTE_DAY,
) -> dict[str, Any]:
    """``day`` exists so a test can serve a STALE session for one symbol, the
    way Cboe's CDN really does over a holiday weekend."""
    return {
        "timestamp": f"{day} 20:30:28",
        "symbol": symbol,
        "data": {
            "symbol": symbol,
            "security_type": "stock",
            "current_price": spot,
            "close": spot,
            "last_trade_time": f"{day}T16:00:00",
            "options": list(contracts),
        },
    }


def _put(strike: float, expiry: str = NEAR_EXPIRY, **overrides: Any) -> dict[str, Any]:
    return _contract(f"SPY{expiry}P{int(strike * 1000):08d}", **overrides)


def _call(strike: float, expiry: str = NEAR_EXPIRY, **overrides: Any) -> dict[str, Any]:
    return _contract(f"SPY{expiry}C{int(strike * 1000):08d}", **overrides)


# ---- OSI symbol parsing ----------------------------------------------------


def test_parse_osi_symbol_splits_a_real_contract() -> None:
    assert parse_osi_symbol("SPY260826P00500000") == ("SPY", dt.date(2026, 8, 26), "P", 500.0)


def test_parse_osi_symbol_handles_a_fractional_strike_and_long_root() -> None:
    """Strikes carry three implied decimals, and roots are variable-length —
    parsing from the left would mis-split either one."""
    assert parse_osi_symbol("GOOGL270115P00187500") == (
        "GOOGL",
        dt.date(2027, 1, 15),
        "P",
        187.5,
    )


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "garbage",
        "SPY260826X00500000",  # not a call or a put
        "SPY2608AAP00500000",  # non-numeric date
        "SPY260826P0050000A",  # non-numeric strike
        "SPY261332P00500000",  # month 13
        "260826P00500000",  # no root
    ],
)
def test_parse_osi_symbol_returns_none_for_garbage(bad: str) -> None:
    """A garbled contract must be countable, not fatal: the sweep has one
    chance a day and a single bad row cannot be allowed to end it."""
    assert parse_osi_symbol(bad) is None


def test_cboe_symbol_underscores_cash_indices_only() -> None:
    assert cboe_symbol("SPX") == "_SPX"
    assert cboe_symbol("^VIX") == "_VIX"
    assert cboe_symbol("SPY") == "SPY"
    assert cboe_symbol("aapl") == "AAPL"


# ---- slicing ---------------------------------------------------------------


def test_parse_keeps_puts_and_drops_calls() -> None:
    frame, unparsed = parse_cboe_chain(_payload(_put(95.0), _call(95.0)))
    assert unparsed == 0
    assert len(frame) == 1
    assert frame.iloc[0]["strike"] == 95.0


def test_parse_drops_strikes_outside_the_moneyness_band() -> None:
    """0.40-1.05 of spot. A $20 strike on a $100 name is a lottery ticket
    nobody prices; a $130 strike is discounted stock."""
    frame, _ = parse_cboe_chain(
        _payload(_put(20.0), _put(45.0), _put(100.0), _put(105.0), _put(130.0))
    )
    assert sorted(frame["strike"].tolist()) == [45.0, 100.0, 105.0]


def test_parse_drops_tenors_past_the_cap_but_keeps_the_boundary() -> None:
    quote = dt.date.fromisoformat(QUOTE_DAY)
    at_cap = (quote + dt.timedelta(days=MAX_TENOR_DAYS)).strftime("%y%m%d")
    past_cap = (quote + dt.timedelta(days=MAX_TENOR_DAYS + 1)).strftime("%y%m%d")
    frame, _ = parse_cboe_chain(_payload(_put(95.0, expiry=at_cap), _put(96.0, expiry=past_cap)))
    assert frame["strike"].tolist() == [95.0]


def test_parse_drops_already_expired_contracts() -> None:
    """An expiry before the quote session is a stale row in the CDN, not a
    negative-tenor option."""
    stale = (dt.date.fromisoformat(QUOTE_DAY) - dt.timedelta(days=1)).strftime("%y%m%d")
    frame, _ = parse_cboe_chain(_payload(_put(95.0, expiry=stale), _put(96.0)))
    assert frame["strike"].tolist() == [96.0]


def test_quote_date_comes_from_the_payload_not_the_clock() -> None:
    """Point-in-time correctness (docs/adr/0009) starts here: a sweep that
    runs at 02:00 UTC must still stamp the *session* the quotes came from,
    or every downstream as-of read is off by a day."""
    frame, _ = parse_cboe_chain(_payload(_put(95.0)))
    assert frame.iloc[0]["quote_date"] == pd.Timestamp(QUOTE_DAY)


def test_zero_iv_is_read_as_absence_and_takes_its_greeks_with_it() -> None:
    """Cboe zero-fills the greek block when it cannot compute one. A listed
    put cannot have 0.0 implied vol, so storing the zero as a number is the
    exact error docs/DATA_VERDICTS.md caught in the vendor file — it must
    arrive typed as missing, and delta/theo alongside it, because Cboe
    computes the three together."""
    frame, _ = parse_cboe_chain(_payload(_put(95.0, iv=0.0, delta=0.0, theo=0.0), _put(96.0)))
    dead = frame[frame["strike"] == 95.0].iloc[0]
    live = frame[frame["strike"] == 96.0].iloc[0]
    assert pd.isna(dead["iv"]) and pd.isna(dead["delta"]) and pd.isna(dead["theo"])
    assert live["iv"] == pytest.approx(0.2415)
    assert live["delta"] == pytest.approx(-0.19)


@pytest.mark.parametrize("cell", [None, [1], {"a": 1}])
def test_a_null_or_structured_greek_is_absent_for_that_row_not_the_symbol(cell: object) -> None:
    """``float(None)`` raises TypeError, which the narrowed ``except ValueError``
    in ``_greek`` would no longer catch: one bad greek beside a LIVE iv would
    then fail the whole symbol's chain in the sweep, whose sessions cannot be
    recaptured (docs/adr/0020). It must cost only that cell."""
    frame, _ = parse_cboe_chain(_payload(_put(95.0, delta=cell), _put(96.0)))
    bad = frame[frame["strike"] == 95.0].iloc[0]
    assert len(frame) == 2
    assert pd.isna(bad["delta"])
    assert bad["iv"] == pytest.approx(0.2415)


def test_parse_counts_unparseable_contracts_without_dropping_the_rest() -> None:
    frame, unparsed = parse_cboe_chain(_payload(_contract("!!broken!!"), _put(95.0)))
    assert unparsed == 1
    assert len(frame) == 1


def test_an_unparseable_iv_nulls_that_rows_greek_block_without_dropping_it() -> None:
    """Cboe is expected to zero-fill a greek block it cannot compute, not
    send text -- but ``to_float("N/A", "iv")`` raising used to propagate
    uncaught out of ``parse_cboe_chain``, so the caller's per-symbol
    ``except Exception`` counted the WHOLE symbol as failed for one bad
    cell, costing it a session nobody sells back (docs/adr/0020). Found by
    adversarial review 2026-09-26."""
    frame, unparsed = parse_cboe_chain(_payload(_put(95.0, iv="N/A"), _put(96.0)))
    assert unparsed == 1
    assert len(frame) == 2
    dead = frame[frame["strike"] == 95.0].iloc[0]
    live = frame[frame["strike"] == 96.0].iloc[0]
    assert pd.isna(dead["iv"]) and pd.isna(dead["delta"]) and pd.isna(dead["theo"])
    assert live["iv"] == pytest.approx(0.2415)
    assert live["delta"] == pytest.approx(-0.19)


def test_a_chain_where_every_iv_is_text_still_writes_every_row() -> None:
    """The failure this guards against is total: every contract on the chain
    carrying a bad ``iv`` must still leave the symbol's quotes on the table,
    just with a null greek block throughout -- not an empty frame that reads
    as a dead chain."""
    frame, unparsed = parse_cboe_chain(_payload(_put(95.0, iv="N/A"), _put(96.0, iv="N/A")))
    assert unparsed == 2
    assert len(frame) == 2
    assert frame["iv"].isna().all()
    assert frame["delta"].isna().all()


def test_parse_returns_empty_for_a_payload_missing_its_spot() -> None:
    """No spot means no moneyness, so every filter is undefined. Better an
    honest empty frame the sweep counts as a failure than rows sliced
    against a guess."""
    payload = _payload(_put(95.0))
    payload["data"]["current_price"] = None
    frame, _ = parse_cboe_chain(payload)
    assert frame.empty


# ---- validation ------------------------------------------------------------


def test_a_row_with_no_ask_is_quarantined_not_kept() -> None:
    """A zero *bid* is a real market state (nobody bids for a far-OTM put);
    a row with no ask is not a quote at all."""
    frame, _ = parse_cboe_chain(_payload(_put(95.0, bid=0.0, ask=0.0), _put(96.0)))
    valid, quarantined, _, _ = WINGS["P"].split(frame)
    assert valid["strike"].tolist() == [96.0]
    assert quarantined["strike"].tolist() == [95.0]


def test_valid_rows_survive_validation_untouched() -> None:
    frame, _ = parse_cboe_chain(_payload(_put(95.0), _put(96.0)))
    valid, quarantined, _, _ = WINGS["P"].split(frame)
    assert len(valid) == 2
    assert quarantined.empty


# ---- orchestration ---------------------------------------------------------


def _fetcher(**by_symbol: dict[str, Any]) -> Any:
    def fetch(symbol: str) -> dict[str, Any]:
        try:
            return by_symbol[symbol.upper()]
        except KeyError as exc:
            raise RuntimeError(f"chain unavailable for {symbol}") from exc

    return fetch


# ---- per-symbol fetch retry -------------------------------------------------


def _http_error(status_code: int) -> requests.exceptions.HTTPError:
    response = requests.Response()
    response.status_code = status_code
    return requests.exceptions.HTTPError(response=response)


@pytest.fixture(autouse=True)
def _no_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    """The backoff is real in production and pointless in a test."""
    import tail_lab.ingestion.sources as sources_module

    monkeypatch.setattr(sources_module.time, "sleep", lambda _s: None)


def test_a_transient_fault_is_retried_and_the_symbol_is_saved() -> None:
    """The exact shape of a 2026-09-04-style blip, one seam earlier than the
    POST retry: a 500 on the first attempt, success on the second."""
    calls: list[int] = []

    def flaky(_symbol: str) -> dict[str, Any]:
        calls.append(1)
        if len(calls) == 1:
            raise _http_error(500)
        return _payload(_put(95.0), symbol="SPY")

    result = _fetch_with_retry(flaky, "SPY")
    assert result["data"]["symbol"] == "SPY"
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("exc", "expected_calls"),
    [
        # A 4xx (other than 429) means Cboe understood and refused -- most
        # often a root this host does not list. Re-sending the identical GET
        # cannot change that answer.
        (_http_error(404), 1),
        # A 5xx means Cboe failed to answer a request it might answer next
        # time, so it gets the full attempt budget.
        (_http_error(503), _FETCH_ATTEMPTS),
        (requests.exceptions.ConnectionError("dns"), _FETCH_ATTEMPTS),
    ],
)
def test_only_faults_a_retry_could_fix_are_retried(exc: Exception, expected_calls: int) -> None:
    """Asserted as a CONTRAST, deliberately, mirroring
    ``test_scripts_chain_snapshot_retry.py``: "a 404 is fetched once" also
    passes with no retry loop at all, so only the 1-vs-N call count actually
    detects the loop's presence."""
    calls: list[int] = []

    def always_fails(_symbol: str) -> dict[str, Any]:
        calls.append(1)
        raise exc

    with pytest.raises(type(exc)):
        _fetch_with_retry(always_fails, "SPY")
    assert len(calls) == expected_calls


def test_a_non_network_error_from_an_injected_fetcher_is_not_retried() -> None:
    """A test/local ``fetch`` callable never raises a ``requests`` exception,
    so it is never mistaken for a transient fault -- one attempt, same as
    before this retry existed."""
    calls: list[int] = []

    def broken(_symbol: str) -> dict[str, Any]:
        calls.append(1)
        raise RuntimeError("chain unavailable")

    with pytest.raises(RuntimeError):
        _fetch_with_retry(broken, "BROKEN")
    assert len(calls) == 1


def test_a_transient_blip_no_longer_costs_the_symbol_its_whole_session(
    tmp_path: Path,
) -> None:
    """End to end through ``ingest_option_chain``: a symbol that fails once
    and then answers now lands in the sweep instead of ``symbols_failed``."""
    store = DeltaLakeStore(tmp_path)
    calls: list[int] = []

    def by_symbol(symbol: str) -> dict[str, Any]:
        if symbol.upper() == "SPY":
            calls.append(1)
            if len(calls) == 1:
                raise _http_error(500)
            return _payload(_put(95.0), symbol="SPY")
        return _payload(_put(95.0), symbol="QQQ")

    result = _ingest_with_fetch(store, ["SPY", "QQQ"], fetch=by_symbol)

    assert result.symbols_ok == ("SPY", "QQQ")
    assert result.symbols_failed == ()


def test_ingest_commits_one_partition_for_the_whole_universe(tmp_path: Path) -> None:
    """One partition per day, not one per symbol: a half-finished sweep must
    not look complete to an as-of read (docs/adr/0009)."""
    store = DeltaLakeStore(tmp_path)
    result = _ingest_with_fetch(
        store,
        ["SPY", "QQQ"],
        ingest_date=dt.date(2026, 8, 26),
        fetch=_fetcher(
            SPY=_payload(_put(95.0), _put(96.0), symbol="SPY"),
            QQQ=_payload(_put(95.0), symbol="QQQ"),
        ),
    )

    assert result.valid_rows == 3
    assert result.symbols_ok == ("SPY", "QQQ")
    assert result.quote_date == dt.date.fromisoformat(QUOTE_DAY)
    stored = store.read_bronze_as_of(DATASET, dt.date(2026, 8, 26))
    assert sorted(stored["underlying"].unique()) == ["QQQ", "SPY"]


def test_a_symbol_with_one_unparseable_iv_still_lands_in_symbols_ok(tmp_path: Path) -> None:
    """Before the fix, this exact repro fell into ``ingest_option_chain``'s
    per-symbol ``except Exception`` clause: one bad ``iv`` cell raised out of
    ``parse_cboe_chain`` and cost SPY its entire session, indistinguishable
    from a genuinely dead chain."""
    store = DeltaLakeStore(tmp_path)
    result = _ingest_with_fetch(
        store,
        ["SPY"],
        ingest_date=dt.date(2026, 8, 26),
        fetch=_fetcher(SPY=_payload(_put(95.0, iv="N/A"), _put(96.0), symbol="SPY")),
    )
    assert result.symbols_ok == ("SPY",)
    assert result.symbols_failed == ()
    assert result.valid_rows == 2
    assert result.unparsed_contracts == 1


def test_one_dead_chain_does_not_cost_the_others_their_snapshot(tmp_path: Path) -> None:
    """The whole point of the schedule is that today's quotes are only
    available today — a single failing symbol must not abort the sweep.

    The universe SIZE is load-bearing since ``MIN_SYMBOL_FRACTION`` landed,
    and this test used to pass three symbols. The floor is a fraction, so
    "one dead chain" is only tolerable against a realistic universe: at
    production's 24 names one failure is 4.2%, inside the 10% allowed, while
    at three names it is 33% and the floor correctly refuses. The three-symbol
    version was the toy universe misrepresenting the invariant — the docstring
    this test defends says "the other sixty-nine", not the other two — so the
    fix is a representative universe, not a weaker floor. The competing
    invariant is pinned directly below.
    """
    live = [f"SYM{i:02d}" for i in range(23)]
    store = DeltaLakeStore(tmp_path)
    result = _ingest_with_fetch(
        store,
        [*live, "BROKEN"],
        ingest_date=dt.date(2026, 8, 26),
        fetch=_fetcher(**{name: _payload(_put(95.0), symbol=name) for name in live}),
    )

    assert result.symbols_ok == tuple(live)
    assert result.symbols_failed == ("BROKEN",)
    assert result.valid_rows == 23
    assert result.committed is True


def test_the_floor_tolerates_exactly_three_lost_chains_at_the_real_universe() -> None:
    """The two tests around this one pull in opposite directions — "one dead
    chain must not abort the sweep" against "a partial sweep must not define
    the session" — and only ``MIN_SYMBOL_FRACTION`` keeps both true at once.

    An earlier version asserted ``required <= 23 and required > 15`` and
    claimed in its docstring that a future change to the constant would fail
    here. That claim was false: those bounds admit any fraction from 0.626 to
    0.958, i.e. anything tolerating 1 to 8 dead chains. It also hardcoded 24,
    so widening the universe would have left it asserting about a size that no
    longer existed.

    So: read the real universe, and pin the tolerated count exactly. Changing
    either the constant or the universe fails this test by design — go read
    the two invariants below and decide deliberately rather than drifting.
    """
    universe = len(DEFAULT_SNAPSHOT_SYMBOLS)
    tolerated = universe - max(1, math.ceil(universe * MIN_SYMBOL_FRACTION))
    # Re-pinned 2026-11-05 from (24, 2) when the chip cohort widened the sweep
    # to 38. Both invariants still hold there: one dead chain is 2.6% of 38,
    # and the 2026-09-19 shape -- 9 of 24 lost, 37.5% -- scales to ~14 of 38,
    # far past 3.
    assert (universe, tolerated) == (38, 3), (
        f"universe={universe}, fraction={MIN_SYMBOL_FRACTION} tolerates {tolerated} lost "
        "chains. Both invariants below depend on this number: one dead chain must still "
        "commit the rest, and the 15-of-24 sweep Cboe really served must be refused."
    )


def test_a_small_hand_run_universe_refuses_on_a_single_dead_chain(tmp_path: Path) -> None:
    """The behaviour change the floor introduced for HAND runs, pinned so it
    is a decision rather than a surprise.

    ``ceil`` means a universe below ten tolerates zero losses, so
    ``make ingest-option-chain CHAIN_SYMBOLS=spy,qqq`` with one chain dead now
    writes nothing where it used to write the survivor. That is the intended
    direction — a two-symbol partition would permanently define the session
    with half the data, and the operator can simply re-run — but it IS a
    change, it is reachable from a documented entry point, and no test covered
    it after the three-symbol case was reframed to a realistic universe.
    """
    store = DeltaLakeStore(tmp_path)
    with pytest.raises(IncompleteSweepError):
        _ingest_with_fetch(
            store,
            ["SPY", "BROKEN", "QQQ"],
            ingest_date=dt.date(2026, 8, 26),
            fetch=_fetcher(
                SPY=_payload(_put(95.0), symbol="SPY"),
                QQQ=_payload(_put(95.0), symbol="QQQ"),
            ),
        )


def test_a_partial_sweep_refuses_to_create_the_partition(tmp_path: Path) -> None:
    """The competing invariant to the test above, and the reason the floor
    counts SYMBOLS rather than rows.

    Bronze is immutable, so the first write of a session is the only one: a
    partial sweep does not under-report, it permanently *defines* that
    session. Measured 2026-09-19 on the workstation, Cboe 429'd 9 of 24
    symbols and the run still exited 0 on 14,091 rows — far above the driving
    script's 200-row floor, which counts rows and therefore cannot see a
    missing symbol at all. Every one of the 24 chains clears 200 rows alone
    (thinnest: FXI at 213), so that floor tolerated losing 23 of 24 names.

    Refusing leaves the session recoverable until the next US open; writing
    does not. Hence: no partition at all, and a loud exception.
    """
    live = [f"SYM{i:02d}" for i in range(15)]
    dead = [f"DEAD{i:02d}" for i in range(9)]
    store = DeltaLakeStore(tmp_path)

    with pytest.raises(IncompleteSweepError, match="15 of 24"):
        _ingest_with_fetch(
            store,
            [*live, *dead],
            ingest_date=dt.date(2026, 8, 26),
            fetch=_fetcher(**{name: _payload(_put(95.0), symbol=name) for name in live}),
        )

    # The point is not merely that it raised — it must not have written.
    with pytest.raises(LookupError):
        store.bronze_snapshot_id(DATASET, dt.date(2026, 8, 26))


def test_the_floor_does_not_fire_when_the_session_is_already_captured(tmp_path: Path) -> None:
    """A re-run, a weekend or a holiday resolves to a session already in the
    lake, where the write is a no-op anyway. Raising there would turn a
    correct, benign outcome into a red alert on a job whose alerts must stay
    trustworthy — so the floor is checked only when the run would CREATE the
    partition."""
    live = [f"SYM{i:02d}" for i in range(24)]
    store = DeltaLakeStore(tmp_path)
    full = _fetcher(**{name: _payload(_put(95.0), symbol=name) for name in live})
    first = _ingest_with_fetch(store, live, ingest_date=dt.date(2026, 8, 26), fetch=full)
    assert first.committed is True

    # Same session, now with only 3 of 24 chains answering: far below the
    # floor, but the partition exists, so this is a no-op and not a refusal.
    partial = _fetcher(**{name: _payload(_put(95.0), symbol=name) for name in live[:3]})
    second = _ingest_with_fetch(store, live, ingest_date=dt.date(2026, 8, 26), fetch=partial)
    assert second.committed is False


def test_a_no_op_write_does_not_report_rows_it_did_not_commit(tmp_path: Path) -> None:
    """``write_bronze`` returns the same path string whether it wrote or
    short-circuited on an existing ingest_date, so before ``committed`` no
    caller could tell the two apart — and every one printed ``valid_rows``
    regardless. Measured 2026-09-19: two runs reported "committed 14091 rows"
    and "committed 19525 rows" against a partition already holding 19,572;
    the Delta log gained no version and neither wrote a byte. A monitor that
    cannot distinguish "captured" from "did nothing" is not a monitor.
    """
    live = [f"SYM{i:02d}" for i in range(24)]
    store = DeltaLakeStore(tmp_path)
    fetch = _fetcher(**{name: _payload(_put(95.0), symbol=name) for name in live})

    first = _ingest_with_fetch(store, live, ingest_date=dt.date(2026, 8, 26), fetch=fetch)
    second = _ingest_with_fetch(store, live, ingest_date=dt.date(2026, 8, 26), fetch=fetch)

    assert first.committed is True
    assert second.committed is False
    # Both still report the same in-memory row count and the same path, which
    # is exactly why the flag has to exist rather than the caller inferring it.
    assert second.valid_rows == first.valid_rows
    assert second.bronze_path == first.bronze_path


def test_committed_is_correct_when_an_EARLIER_partition_already_exists(tmp_path: Path) -> None:
    """Regression: the first version of this check went through
    ``bronze_snapshot_id``, which is as-of resolution and is memoised for
    ``_RESOLVE_TTL_S`` (45 s) WITHOUT being invalidated by a write. With an
    empty lake the lookup raised ``LookupError`` before anything was cached,
    so the bug was invisible; add any earlier partition and the second ingest
    re-read the pre-write answer and reported ``committed=True`` on a run that
    wrote nothing — the exact lie the flag exists to kill.

    The seeded 08-25 partition is the whole point of this test. Do not
    simplify it away.
    """
    live = [f"SYM{i:02d}" for i in range(24)]
    store = DeltaLakeStore(tmp_path)
    _ingest_with_fetch(
        store,
        live,
        ingest_date=dt.date(2026, 8, 25),
        fetch=_fetcher(**{n: _payload(_put(95.0), symbol=n, day="2026-08-25") for n in live}),
    )
    fresh = _fetcher(**{n: _payload(_put(95.0), symbol=n) for n in live})
    first = _ingest_with_fetch(store, live, ingest_date=dt.date(2026, 8, 26), fetch=fresh)
    second = _ingest_with_fetch(store, live, ingest_date=dt.date(2026, 8, 26), fetch=fresh)

    assert first.committed is True
    assert second.committed is False


def test_one_symbol_with_no_last_trade_time_cannot_elect_the_session(tmp_path: Path) -> None:
    """Regression for the worst defect this module has had.

    ``parse_cboe_chain`` falls back to the payload's ``timestamp`` when a
    symbol carries no ``last_trade_time`` -- and that field is Cboe's CDN
    **wall clock**, not a session. Measured live 2026-09-21: ``timestamp``
    read ``2026-09-21 09:11:43`` while the real session was ``2026-09-18``,
    three days apart.

    While the session was ``max(quote_date)``, one such symbol elected a
    session no symbol traded in, and the off-session split then quarantined
    all 23 CORRECT symbols: a one-row partition stamped with a future date,
    permanent by immutability, which also pre-claimed the next session's key
    so the next real sweep no-opped. Exit 0, no alert, two sessions lost.
    Measured before the fix: ``ok=1 stale=23``.

    A majority vote makes the outlier the outlier, whichever direction it
    points. Do NOT reintroduce ``max()`` here.
    """
    live = [f"SYM{i:02d}" for i in range(24)]
    rogue = live[0]
    payloads = {n: _payload(_put(95.0), symbol=n) for n in live}
    # The rogue payload has NO last_trade_time, so parsing falls back to the
    # CDN wall clock -- a LATER date than the session every other symbol
    # reports. This is the shape the live CDN actually serves.
    rogue_payload = _payload(_put(95.0), symbol=rogue)
    del rogue_payload["data"]["last_trade_time"]
    rogue_payload["timestamp"] = "2026-08-27 06:06:48"
    payloads[rogue] = rogue_payload

    store = DeltaLakeStore(tmp_path)
    result = _ingest_with_fetch(store, live, fetch=_fetcher(**payloads))

    assert result.quote_date == dt.date.fromisoformat(QUOTE_DAY), "the majority session must win"
    assert result.symbols_off_session == (rogue,), "the outlier is the rogue, not the other 23"
    assert len(result.symbols_ok) == 23
    landed = store.read_bronze_as_of(DATASET, dt.date.fromisoformat(QUOTE_DAY))
    assert len(set(landed["underlying"])) == 23


@pytest.mark.parametrize(
    ("label", "split"),
    [
        ("12/12 tie", 12),
        ("8/8/8 three-way", 8),
    ],
)
def test_a_session_without_a_majority_is_refused(tmp_path: Path, label: str, split: int) -> None:
    """A plurality is not enough to name a partition after.

    The majority vote fixed the ONE-outlier case, but with a plurality rule
    the degenerate distributions still wrote tiny partitions, and an earlier
    tie-break preferred the LATER date -- precisely the side the wall-clock
    fallback makes bogus. Measured at 24 symbols under that rule: a 12/12 tie
    wrote 12 rows stamped to the wall clock, an 8/8/8 split wrote 8, and 24
    distinct dates wrote 1. Each named a partition for a future session,
    which bronze immutability then makes permanent AND which pre-claims the
    next session's key, so the next real sweep no-ops.

    Requiring MORE than half makes the winner unique, so it removes the
    tie-break instead of repairing it. When no session has a majority this
    sweep cannot say which session it captured, and that is exactly when
    writing an immutable partition is unforgivable.
    """
    live = [f"SYM{i:02d}" for i in range(24)]
    days = ["2026-08-27", QUOTE_DAY, "2026-08-25"]
    payloads = {
        name: _payload(_put(95.0), symbol=name, day=days[min(i // split, len(days) - 1)])
        for i, name in enumerate(live)
    }
    with pytest.raises(IncompleteSweepError, match="majority"):
        _ingest_with_fetch(DeltaLakeStore(tmp_path), live, fetch=_fetcher(**payloads))


def test_every_symbol_on_its_own_date_is_refused(tmp_path: Path) -> None:
    """The degenerate limit of the case above: 24 symbols, 24 dates, so the
    'winner' has one vote. Under the plurality rule this wrote a ONE-symbol
    partition and exited 0."""
    live = [f"SYM{i:02d}" for i in range(24)]
    base = dt.date.fromisoformat(QUOTE_DAY)
    payloads = {
        name: _payload(_put(95.0), symbol=name, day=(base - dt.timedelta(days=i)).isoformat())
        for i, name in enumerate(live)
    }
    with pytest.raises(IncompleteSweepError, match="majority"):
        _ingest_with_fetch(DeltaLakeStore(tmp_path), live, fetch=_fetcher(**payloads))


def test_a_symbol_whose_rows_all_fail_validation_is_not_counted_as_captured(
    tmp_path: Path,
) -> None:
    """``symbols_ok`` is appended on PARSE success, before validation.

    So a symbol whose every row failed the schema counted as captured, counted
    toward the floor, and was printed as part of the completeness number --
    while contributing nothing. Measured: nine symbols served with a null ask
    reported ``symbols_ok=24`` on a partition holding 15 names. That is the
    same 15-of-24 outcome the floor refuses by the fetch route, reached
    silently by the validation route.

    Such a symbol is RECOVERABLE (a re-run may return usable rows), so it
    belongs with the fetch failures and must count against the floor.
    """
    live = [f"SYM{i:02d}" for i in range(24)]

    def with_duds(duds: list[str]) -> dict[str, dict[str, Any]]:
        """Built from an explicit LIST, never a set.

        The first version of this test reused one payload dict and reset the
        duds via ``list(set_of_duds)[1:]``. Set iteration order is not stable
        across runs, so whether the asserted symbol stayed a dud depended on
        the hash seed and the test passed or failed at random -- observed
        both ways on identical source.
        """
        return {
            name: _payload(
                _put(95.0, bid=0.0, ask=0.0) if name in duds else _put(95.0), symbol=name
            )
            for name in live
        }

    with pytest.raises(IncompleteSweepError):
        _ingest_with_fetch(DeltaLakeStore(tmp_path), live, fetch=_fetcher(**with_duds(live[:9])))

    # Below the floor it refuses; at ONE bad symbol it must still commit, and
    # must not claim the dud among the captured names.
    result = _ingest_with_fetch(
        DeltaLakeStore(tmp_path / "one"), live, fetch=_fetcher(**with_duds([live[0]]))
    )
    assert live[0] in result.symbols_failed
    assert live[0] not in result.symbols_ok
    assert len(result.symbols_ok) == 23


def test_a_stale_majority_cannot_silently_discard_a_fresher_session(tmp_path: Path) -> None:
    """The one case where the majority rule is worse than the ``max()`` it
    replaced, refused explicitly rather than rebalanced.

    Cboe serves per-symbol CDN snapshots of wildly different ages — measured
    2026-09-21, the ``timestamp`` field spanned ten hours across the universe.
    So on a slow evening most chains can still be serving YESTERDAY while a
    minority already carry today. The majority then elects yesterday,
    ``write_bronze`` no-ops on its existing partition, and the run reports
    "already captured" and exits 0 — today gone, silently, with the fresh
    chains discarded as "off-session" and the warning naming the *fresh*
    symbols as the problem.

    Measured at 24 symbols with yesterday already in the lake: 13 stale chains
    lost the day and 20 stale chains lost the day, both exit 0. The signal is
    unambiguous — a no-op whose off-session rows are NEWER than the elected
    session — so it refuses, and the session stays recoverable until the next
    US open.
    """
    live = [f"SYM{i:02d}" for i in range(24)]
    yesterday, today = "2026-08-25", QUOTE_DAY
    store = DeltaLakeStore(tmp_path)
    _ingest_with_fetch(
        store,
        live,
        fetch=_fetcher(**{n: _payload(_put(95.0), symbol=n, day=yesterday) for n in live}),
    )

    stale = set(live[:20])
    with pytest.raises(IncompleteSweepError, match="already captured"):
        _ingest_with_fetch(
            store,
            live,
            fetch=_fetcher(
                **{
                    n: _payload(_put(95.0), symbol=n, day=yesterday if n in stale else today)
                    for n in live
                }
            ),
        )


def test_an_off_session_symbol_is_not_also_reported_as_failed(tmp_path: Path) -> None:
    """``failed`` gains symbols that parsed but landed no valid rows. An
    off-session symbol also lands no rows in ``valid`` — because the split
    already moved them to quarantine — so without the ``off_set`` guard it
    would be reported in BOTH lists, and the caller prints two contradictory
    warnings about the same names: "no quotes for X" beside "off-session
    quotes for X"."""
    live = [f"SYM{i:02d}" for i in range(24)]
    lagging = set(live[:2])
    result = _ingest_with_fetch(
        DeltaLakeStore(tmp_path),
        live,
        fetch=_fetcher(
            **{
                n: _payload(_put(95.0), symbol=n, day="2026-08-25" if n in lagging else QUOTE_DAY)
                for n in live
            }
        ),
    )
    assert set(result.symbols_off_session) == {n.upper() for n in lagging}
    assert not set(result.symbols_off_session) & set(result.symbols_failed)


def test_laggards_do_not_cost_the_healthy_chains_their_session(tmp_path: Path) -> None:
    """A fetch failure and a laggard must not share a denominator.

    A 429 is recoverable — re-run before the next US open and the chain
    arrives — so refusing to write is free and protects the session from being
    permanently defined by a partial sweep. A laggard, where Cboe serves a
    previous session, is NOT recoverable: the re-run returns the same stale
    chain. Counting laggards against the floor therefore discards every
    healthy chain alongside them, permanently, in exchange for nothing.

    Measured before the fix: three laggards refused a sweep whose other 21
    chains were fresh, and no re-run could ever have recovered them.
    """
    live = [f"SYM{i:02d}" for i in range(24)]
    lagging = set(live[:3])
    store = DeltaLakeStore(tmp_path)
    result = _ingest_with_fetch(
        store,
        live,
        fetch=_fetcher(
            **{
                n: _payload(_put(95.0), symbol=n, day="2026-08-25" if n in lagging else QUOTE_DAY)
                for n in live
            }
        ),
    )

    assert result.committed is True
    assert len(result.symbols_off_session) == 3
    assert len(result.symbols_ok) == 21

    # The other half of the contract: a genuine FETCH failure at the same
    # count must still refuse, or the floor has been neutered rather than
    # corrected.
    other = DeltaLakeStore(tmp_path / "second")
    with pytest.raises(IncompleteSweepError):
        _ingest_with_fetch(
            other,
            live,
            fetch=_fetcher(**{n: _payload(_put(95.0), symbol=n) for n in live[3:]}),
        )


def test_a_stale_symbol_is_quarantined_not_filed_under_the_wrong_session(
    tmp_path: Path,
) -> None:
    """Regression for a defect that is already in the production lake.

    ``session`` is ``max(quote_date)``, so when Cboe keeps serving one name's
    previous session its rows get filed under a session it never traded in.
    Live: ``ingest_date=2026-09-08`` holds 412 ARKK rows stamped 2026-09-04
    (ARKK's last trade before Labor Day). ARKK's 2026-09-08 session was never
    captured, and nothing noticed, because ``.max()`` reads the 23 current
    symbols and the partition looks healthy in aggregate.

    The stale rows must not be counted as that session's quotes. They go to
    quarantine — they are real quotes, just not this session's — and the
    symbol is named in ``symbols_off_session`` so the operator learns it has no
    quotes for the day rather than silently getting the wrong ones.
    """
    fresh = [f"SYM{i:02d}" for i in range(23)]
    store = DeltaLakeStore(tmp_path)
    payloads = {name: _payload(_put(95.0), symbol=name) for name in fresh}
    payloads["ARKK"] = _payload(_put(95.0), symbol="ARKK", day="2026-08-25")

    result = _ingest_with_fetch(
        store,
        [*fresh, "ARKK"],
        ingest_date=dt.date(2026, 8, 26),
        fetch=_fetcher(**payloads),
    )

    assert result.symbols_off_session == ("ARKK",)
    assert "ARKK" not in result.symbols_ok
    assert result.quote_date == dt.date(2026, 8, 26)
    # The committed partition carries only the session it is named for. Note
    # this holds because `ingest_date` was DERIVED from the quotes: the split
    # equalises rows against max(quote_date), not against an explicitly passed
    # `ingest_date`, so passing a mismatched one can still name a partition
    # after a session it contains none of. No production caller passes it.
    landed = store.read_bronze_as_of(DATASET, dt.date(2026, 8, 26))
    assert set(landed["quote_date"].dt.date.unique()) == {dt.date(2026, 8, 26)}
    assert "ARKK" not in set(landed["underlying"])
    # ...and the stale rows are preserved rather than dropped.
    held = store.read_bronze_as_of(QUARANTINE_DATASET, dt.date(2026, 8, 26))
    assert "ARKK" in set(held["underlying"])


def test_quarantined_rows_are_persisted_for_inspection(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    result = _ingest_with_fetch(
        store,
        ["SPY"],
        ingest_date=dt.date(2026, 8, 26),
        fetch=_fetcher(SPY=_payload(_put(95.0, bid=0.0, ask=0.0), _put(96.0), symbol="SPY")),
    )

    assert result.valid_rows == 1
    assert result.quarantined_rows == 1
    quarantined = store.read_bronze_as_of(QUARANTINE_DATASET, dt.date(2026, 8, 26))
    assert quarantined["strike"].tolist() == [95.0]


def test_sweep_to_records_emits_json_ready_rows() -> None:
    """The credential-free half of the scheduled sweep (docs/adr/0020): the
    workflow produces these, the app writes them."""
    records, calls = sweep_to_records(
        ["SPY"], fetch=_fetcher(SPY=_payload(_put(95.0), symbol="SPY"))
    )
    assert calls == []
    assert len(records) == 1
    assert records[0]["quote_date"] == QUOTE_DAY
    assert records[0]["expiration"] == "2026-09-25"
    assert records[0]["underlying"] == "SPY"


def test_sweep_to_records_skips_a_failing_symbol() -> None:
    records, calls = sweep_to_records(["SPY", "BROKEN"], fetch=_fetcher(SPY=_both("SPY")))
    assert [r["underlying"] for r in records] == ["SPY"]
    assert [r["underlying"] for r in calls] == ["SPY"]


def test_the_partition_is_the_session_not_the_clock(tmp_path: Path) -> None:
    """A scheduled runner drifts. GitHub ran the 21:30 cron at 00:57 the next
    day on the very first sweep, and a clock-derived partition turned that
    into two bugs at once: the session landed under tomorrow's key, and
    tomorrow's real sweep would then no-op against it (bronze is immutable)
    and be lost. The quotes know which session they are."""
    store = DeltaLakeStore(tmp_path)
    result = _ingest_with_fetch(
        store, ["SPY"], fetch=_fetcher(SPY=_payload(_put(95.0), symbol="SPY"))
    )

    session = dt.date.fromisoformat(QUOTE_DAY)
    assert result.quote_date == session
    assert f"ingest_date={QUOTE_DAY}" in result.bronze_path
    # And it is readable as of that session, not only as of "today".
    assert len(store.read_bronze_as_of(DATASET, session)) == 1


def test_a_late_rerun_of_the_same_session_no_ops(tmp_path: Path) -> None:
    """Immutability doing its job: the delayed run and the on-time run carry
    the same session, so the second is a no-op rather than a second partition
    that shadows the first."""
    store = DeltaLakeStore(tmp_path)
    payload = _payload(_put(95.0), symbol="SPY")
    first = _ingest_with_fetch(store, ["SPY"], fetch=_fetcher(SPY=payload))
    second = _ingest_with_fetch(store, ["SPY"], fetch=_fetcher(SPY=payload))

    assert first.bronze_path == second.bronze_path
    assert len(store.read_bronze_as_of(DATASET, dt.date.fromisoformat(QUOTE_DAY))) == 1


def test_a_failed_quarantine_write_does_not_fail_the_sweep(tmp_path: Path) -> None:
    """The session is committed BEFORE quarantine, and bronze is immutable, so
    a quarantine failure cannot be undone by re-running — it can only no-op.

    Raising there turned a correct capture into a non-zero exit, which fires
    the chain-loss alert and tells the operator to re-run. Measured in
    production 2026-09-23: xbi lagged, its rows were correctly quarantined and
    the other 23 chains correctly committed, and the sweep still exited 2
    because the quarantine table carries a stale `__index_level_0__` column
    that a clean frame no longer matches.

    Quarantine is diagnostic. It must never hold the session hostage.
    """
    live = [f"SYM{i:02d}" for i in range(24)]
    lagging = live[0]
    payloads = {n: _payload(_put(95.0), symbol=n) for n in live}
    payloads[lagging] = _payload(_put(95.0), symbol=lagging, day="2026-08-25")

    class _QuarantineIsBroken(DeltaLakeStore):
        def write_bronze(self, dataset: str, ingest_date: dt.date, df: pd.DataFrame) -> str:
            if dataset.endswith("__quarantine"):
                raise SchemaMismatchError(
                    "SchemaMismatchError: number of fields does not match: 13 vs 14"
                )
            return super().write_bronze(dataset, ingest_date, df)

    result = _ingest_with_fetch(_QuarantineIsBroken(tmp_path), live, fetch=_fetcher(**payloads))

    assert result.committed is True, "the session must still be captured"
    assert len(result.symbols_ok) == 23
    assert result.symbols_off_session == (lagging.upper(),)
    assert result.quarantine_path is None, "the failure is recorded as an absent path"


# ---- a frozen feed ---------------------------------------------------------


def test_a_wholly_frozen_feed_is_refused_not_no_opped(tmp_path: Path) -> None:
    """The silent loss with no fresh minority to give it away.

    Measured 2026-09-23..24: Cboe's old CDN host froze at 03:55 UTC on the
    23rd (it had moved to a new one), so EVERY chain kept reporting session 2026-09-22. That session
    was already captured, so each sweep no-opped and exited 0 while the 23rd
    was lost for good -- the stale-majority guard above cannot fire, because
    there is no off-session row at all. Only a witness outside Cboe can see
    it: the market completed a newer session than anything Cboe is serving.
    """
    live = [f"SYM{i:02d}" for i in range(24)]
    store = DeltaLakeStore(tmp_path)
    frozen = _fetcher(**{n: _payload(_put(95.0), symbol=n, day="2026-08-25") for n in live})
    _ingest_with_fetch(store, live, fetch=frozen)

    with pytest.raises(IncompleteSweepError, match="Cboe's feed is behind"):
        _ingest_with_fetch(store, live, fetch=frozen, market_session=dt.date(2026, 8, 26))


def test_a_market_holiday_is_still_a_quiet_no_op(tmp_path: Path) -> None:
    """The reason the witness is a market data source rather than a calendar
    or the wall clock: on a holiday (Labor Day 2026-09-07 served 2026-09-04
    all day) the reference did not trade either, so it agrees with Cboe and
    the re-run stays green. An alarm that fires every holiday is one people
    learn to ignore, on one of the two jobs whose alarms must be believed."""
    live = [f"SYM{i:02d}" for i in range(24)]
    store = DeltaLakeStore(tmp_path)
    friday = _fetcher(**{n: _payload(_put(95.0), symbol=n, day="2026-09-04") for n in live})
    _ingest_with_fetch(store, live, fetch=friday)

    rerun = _ingest_with_fetch(store, live, fetch=friday, market_session=dt.date(2026, 9, 4))

    assert rerun.committed is False


def test_a_behind_feed_still_captures_a_session_the_lake_lacks(tmp_path: Path) -> None:
    """Cboe lagging the market is only fatal when it makes the write a no-op.
    If the session it serves is NOT yet in the lake, those are real quotes for
    a real session and refusing them would lose it twice over."""
    live = [f"SYM{i:02d}" for i in range(24)]
    store = DeltaLakeStore(tmp_path)
    behind = _fetcher(**{n: _payload(_put(95.0), symbol=n, day="2026-08-25") for n in live})

    result = _ingest_with_fetch(store, live, fetch=behind, market_session=dt.date(2026, 8, 26))

    assert result.committed is True
    assert result.quote_date == dt.date(2026, 8, 25)


def test_a_lagging_witness_cannot_raise_an_alarm(tmp_path: Path) -> None:
    """Nasdaq may post a session's bar after Cboe serves its chains. Then the
    witness is OLDER than Cboe's session, which says nothing about Cboe being
    behind -- even when that older session's partition is genuinely missing
    (as 2026-09-23's is in production). Only a witness strictly AHEAD of Cboe
    may refuse; anything else is a false alarm with a backwards message."""
    live = [f"SYM{i:02d}" for i in range(24)]
    store = DeltaLakeStore(tmp_path)
    today = _fetcher(**{n: _payload(_put(95.0), symbol=n, day="2026-08-26") for n in live})
    _ingest_with_fetch(store, live, fetch=today)

    rerun = _ingest_with_fetch(store, live, fetch=today, market_session=dt.date(2026, 8, 25))

    assert rerun.committed is False


def test_a_partial_cdn_rollback_after_capture_is_not_an_alarm(tmp_path: Path) -> None:
    """The stale-majority guard's rollback twin: most chains step back to an
    already-captured session while a few still carry the newer one -- which
    is ALSO already captured. Nothing is discarded, so refusing would claim a
    loss that did not happen."""
    live = [f"SYM{i:02d}" for i in range(24)]
    store = DeltaLakeStore(tmp_path)
    _ingest_with_fetch(
        store,
        live,
        fetch=_fetcher(**{n: _payload(_put(95.0), symbol=n, day="2026-08-25") for n in live}),
    )
    _ingest_with_fetch(
        store,
        live,
        fetch=_fetcher(**{n: _payload(_put(95.0), symbol=n, day="2026-08-26") for n in live}),
    )
    rolled_back = set(live[:21])
    mixed = _fetcher(
        **{
            n: _payload(
                _put(95.0), symbol=n, day="2026-08-25" if n in rolled_back else "2026-08-26"
            )
            for n in live
        }
    )

    rerun = _ingest_with_fetch(store, live, fetch=mixed)

    assert rerun.committed is False


def test_a_cdn_rollback_after_the_newer_session_landed_is_not_an_alarm(tmp_path: Path) -> None:
    """Cboe's per-symbol CDN snapshots vary in age by hours; if it briefly
    serves an older snapshot AFTER the newer session was captured, nothing is
    lost. Refusing there would raise an alert whose message ("the session is
    lost") is false -- and a false alarm on this job teaches people to ignore
    the true one."""
    live = [f"SYM{i:02d}" for i in range(24)]
    store = DeltaLakeStore(tmp_path)
    older = _fetcher(**{n: _payload(_put(95.0), symbol=n, day="2026-08-25") for n in live})
    newer = _fetcher(**{n: _payload(_put(95.0), symbol=n, day="2026-08-26") for n in live})
    _ingest_with_fetch(store, live, fetch=older)
    _ingest_with_fetch(store, live, fetch=newer)

    rerun = _ingest_with_fetch(store, live, fetch=older, market_session=dt.date(2026, 8, 26))

    assert rerun.committed is False


# ---- a sweep that lands mid-session --------------------------------------------

_UTC = dt.UTC


def _live(day: str, expiry: str = NEAR_EXPIRY) -> Any:
    live = [f"SYM{i:02d}" for i in range(24)]
    return live, _fetcher(**{n: _payload(_put(95.0, expiry), symbol=n, day=day) for n in live})


def test_a_mid_session_catch_up_writes_nothing_when_the_previous_session_is_safe(
    tmp_path: Path,
) -> None:
    """systemd fires a missed timer the moment the laptop wakes, so a catch-up
    can land at 15:00 UTC with Cboe serving the session in progress. Writing
    it filed intraday quotes as the day's close, and the post-close sweep then
    no-opped against them (adversarial review, 2026-09-25)."""
    store = DeltaLakeStore(tmp_path)
    live, yesterday = _live("2026-09-24")
    _ingest_with_fetch(store, live, fetch=yesterday)
    _, today = _live("2026-09-25")

    with pytest.raises(SessionInProgress):
        _ingest_with_fetch(
            store,
            live,
            fetch=today,
            market_session=dt.date(2026, 9, 24),
            now=dt.datetime(2026, 9, 25, 15, 0, tzinfo=_UTC),
        )
    assert not store.bronze_partition_exists("option_chain_snapshot", dt.date(2026, 9, 25))

    after_close = _ingest_with_fetch(
        store,
        live,
        fetch=today,
        market_session=dt.date(2026, 9, 24),
        now=dt.datetime(2026, 9, 25, 21, 35, tzinfo=_UTC),
    )
    assert after_close.committed is True


@pytest.mark.parametrize("witness", [dt.date(2026, 9, 24), None])
def test_a_mid_session_catch_up_alarms_when_the_previous_session_may_be_lost(
    tmp_path: Path, witness: dt.date | None
) -> None:
    """Cboe has moved on, so if the previous session never landed it is gone:
    that is the red case, not the benign skip -- and an unreadable witness
    cannot vouch for it either."""
    store = DeltaLakeStore(tmp_path)
    live, today = _live("2026-09-25")

    with pytest.raises(IncompleteSweepError, match="could not be confirmed in the lake") as err:
        _ingest_with_fetch(
            store,
            live,
            fetch=today,
            market_session=witness,
            now=dt.datetime(2026, 9, 25, 15, 0, tzinfo=_UTC),
        )
    assert not isinstance(err.value, SessionInProgress)


@pytest.mark.parametrize(
    ("now_utc", "in_progress"),
    [
        (dt.datetime(2026, 9, 25, 20, 29, tzinfo=_UTC), True),  # 16:29 EDT
        (dt.datetime(2026, 9, 25, 20, 30, tzinfo=_UTC), False),  # 16:30 EDT
        (dt.datetime(2026, 12, 7, 21, 29, tzinfo=_UTC), True),  # 16:29 EST
        (dt.datetime(2026, 12, 7, 21, 35, tzinfo=_UTC), False),  # the local sweep, winter
        (dt.datetime(2026, 9, 26, 3, 0, tzinfo=_UTC), False),  # 23:00 EDT, same NY date
    ],
)
def test_settlement_is_judged_in_new_york_time_across_dst(
    now_utc: dt.datetime, in_progress: bool
) -> None:
    session = now_utc.astimezone(ZoneInfo("America/New_York")).date()
    assert session_in_progress(session, now_utc) is in_progress


def test_yesterdays_session_is_never_in_progress() -> None:
    assert not session_in_progress(
        dt.date(2026, 9, 24), dt.datetime(2026, 9, 25, 14, 0, tzinfo=_UTC)
    )


def test_a_total_outage_is_a_floor_refusal_not_a_session_in_progress(tmp_path: Path) -> None:
    """With no quotes the session is only a clock fallback. Reading it as
    "still trading" turned a dead feed at 05:00 UTC into a green skip, or into
    a false "lost for good" while the session was still recoverable
    (adversarial review, 2026-09-25). The symbol floor's re-run advice is the
    right answer."""
    store = DeltaLakeStore(tmp_path)
    live, yesterday = _live("2026-09-24")
    _ingest_with_fetch(store, live, fetch=yesterday)

    def dead(_symbol: str) -> dict[str, Any]:
        raise ValueError("cboe down")

    with pytest.raises(IncompleteSweepError, match="Re-run before the") as err:
        _ingest_with_fetch(
            store,
            live,
            fetch=dead,
            market_session=dt.date(2026, 9, 24),
            now=dt.datetime(2026, 9, 25, 5, 0, tzinfo=_UTC),
        )
    assert not isinstance(err.value, SessionInProgress)


def test_an_early_close_wake_skips_only_when_the_lake_vouches(tmp_path: Path) -> None:
    """On an early-close day (13:00 ET) a 14:00 ET wake still sees quotes
    before the 16:30 ET settle time, and must not write them: Nasdaq listing
    the equity bar does not make 15-minute-delayed options quotes final.

    Whether the skip is green depends only on the LAKE: with the previous
    session (11-25) confirmed it is benign; with a witness that already lists
    today there is no earlier date to check, so nothing has vouched for the
    previous session and it is red (round-3 review: an unchecked "the previous
    session is safe" green could hide a missed day)."""
    store = DeltaLakeStore(tmp_path)
    live, previous = _live("2026-11-25", expiry="261218")
    _ingest_with_fetch(store, live, fetch=previous)
    _, early_close = _live("2026-11-27", expiry="261218")
    wake = dt.datetime(2026, 11, 27, 19, 0, tzinfo=_UTC)  # 14:00 EST

    with pytest.raises(SessionInProgress):
        _ingest_with_fetch(
            store, live, fetch=early_close, market_session=dt.date(2026, 11, 25), now=wake
        )
    with pytest.raises(IncompleteSweepError, match="could not be confirmed") as err:
        _ingest_with_fetch(
            store, live, fetch=early_close, market_session=dt.date(2026, 11, 27), now=wake
        )
    assert not isinstance(err.value, SessionInProgress)

    evening = _ingest_with_fetch(
        store,
        live,
        fetch=early_close,
        market_session=dt.date(2026, 11, 27),
        now=dt.datetime(2026, 11, 27, 21, 35, tzinfo=_UTC),
    )
    assert evening.committed is True


def test_a_future_dated_session_never_names_a_partition(tmp_path: Path) -> None:
    """Cboe's fallback ``timestamp`` is UTC-dated, so between 00:00 and 04:00
    UTC a fallback majority can elect tomorrow's New York date -- a partition
    that would pre-claim the next real session."""
    store = DeltaLakeStore(tmp_path)
    live, previous = _live("2026-09-24")
    _ingest_with_fetch(store, live, fetch=previous)  # the previous session IS safe
    _, tomorrow = _live("2026-09-26", expiry="261016")

    with pytest.raises(IncompleteSweepError, match="has not begun in New York") as err:
        _ingest_with_fetch(
            store,
            live,
            fetch=tomorrow,
            market_session=dt.date(2026, 9, 24),
            now=dt.datetime(2026, 9, 26, 2, 0, tzinfo=_UTC),  # 22:00 EDT on 09-25
        )
    assert not isinstance(err.value, SessionInProgress)  # red, even with the previous one safe
    assert not store.bronze_partition_exists("option_chain_snapshot", dt.date(2026, 9, 26))


def test_a_witness_naming_this_session_never_vouches_even_if_its_partition_exists(
    tmp_path: Path,
) -> None:
    """Only the API's ``ingest_date`` override can create today's partition
    before it settles. Treating that partition as "the previous session"
    printed a green skip that named the current session as the previous one
    and promised a post-close sweep that would then no-op (round-4 review)."""
    store = DeltaLakeStore(tmp_path)
    live, today = _live("2026-09-24")
    _ingest_with_fetch(store, live, fetch=today)  # stands in for the override write

    with pytest.raises(IncompleteSweepError, match="could not be confirmed") as err:
        _ingest_with_fetch(
            store,
            live,
            fetch=today,
            market_session=dt.date(2026, 9, 24),
            now=dt.datetime(2026, 9, 24, 20, 15, tzinfo=_UTC),  # 16:15 EDT
        )
    assert not isinstance(err.value, SessionInProgress)


def test_a_bug_in_the_quarantine_write_is_not_swallowed(tmp_path: Path) -> None:
    """Rule 14: the survivable failures are lake-write errors only."""
    live = [f"SYM{i:02d}" for i in range(24)]
    payloads = {n: _payload(_put(95.0), symbol=n) for n in live}
    payloads[live[0]] = _payload(_put(95.0), symbol=live[0], day="2026-08-25")

    class _QuarantineHasABug(DeltaLakeStore):
        def write_bronze(self, dataset: str, ingest_date: dt.date, df: pd.DataFrame) -> str:
            if dataset.endswith("__quarantine"):
                raise KeyError("a bug, not a lake failure")
            return super().write_bronze(dataset, ingest_date, df)

    with pytest.raises(KeyError):
        _ingest_with_fetch(_QuarantineHasABug(tmp_path), live, fetch=_fetcher(**payloads))


@pytest.mark.parametrize(
    "payload",
    [{"data": "a string"}, {"data": {"options": {"not": "a list"}}}],
)
def test_a_chain_envelope_of_the_wrong_shape_is_a_named_failure(payload: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="Cboe chain"):
        parse_cboe_chain(payload)


def test_a_non_object_contract_is_a_named_failure() -> None:
    payload = _payload(_put(95.0), symbol="SPY")
    payload["data"]["options"].append(None)  # type: ignore[index]
    with pytest.raises(ValueError, match="Cboe chain contract"):
        parse_cboe_chain(payload)


def test_a_bug_in_one_symbol_costs_that_symbol_not_the_session(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The per-symbol handler is DELIBERATELY broad -- Rule 14's process
    boundary. This loop is the only capture of a session nobody sells back
    (docs/adr/0020): a bug that fires on one symbol's payload must cost that
    symbol, logged with its traceback, never the other symbols' quotes. A
    narrowed handler would let the KeyError end the sweep before the write."""

    def fetch(symbol: str) -> dict[str, object]:
        if symbol.upper() == "QQQ":
            raise KeyError("a bug that only QQQ's payload trips")
        return _payload(_put(95.0), symbol=symbol.upper())

    symbols = [f"S{i}" for i in range(20)] + ["QQQ"]
    with caplog.at_level("ERROR"):
        result = _ingest_with_fetch(store := DeltaLakeStore(tmp_path), symbols, fetch=fetch)

    assert result.committed
    assert tuple(result.symbols_failed) == ("QQQ",)
    assert len(result.symbols_ok) == 20
    assert store.bronze_partition_exists(DATASET, result.quote_date)
    failure = next(r for r in caplog.records if "symbol_failed" in r.getMessage())
    assert failure.exc_info is not None and failure.exc_info[0] is KeyError


# ---- the call wing (docs/adr/0031) -------------------------------------------
#
# One fetch per symbol, two parses: the put wing (unchanged) and the call wing,
# each validated against its own contract and committed to its own dataset. A
# call-side fault must never cost the puts their session, and vice versa.


def test_the_call_parse_keeps_only_in_band_calls_within_the_tenor_cap(
    cboe_chain_calls_sample: dict[str, object],
) -> None:
    """Against real contracts straddling every filter (see the fixture): the
    0.80 floor (610 out), the 2.50 cap (1913 in, 1914 out), the 180-day tenor
    cap (2027-04-30 out), and the right itself (both puts out)."""
    frame, unparsed = parse_cboe_chain(cboe_chain_calls_sample, right="C")
    assert not frame.empty, "a vacuous call frame proves nothing"
    assert unparsed == 0
    assert list(zip(frame["expiration"].dt.date.astype(str), frame["strike"], strict=True)) == [
        ("2026-10-26", 615.0),
        ("2026-11-20", 650.0),
        ("2026-11-20", 660.0),
        ("2026-11-20", 765.0),
        ("2026-11-20", 800.0),
        ("2026-11-20", 850.0),
        ("2026-11-20", 1000.0),
        ("2026-11-20", 1913.0),
    ]
    assert (frame["delta"].dropna() >= 0).all()


def test_a_zero_filled_call_takes_its_greeks_with_it(
    cboe_chain_calls_sample: dict[str, object],
) -> None:
    """The house rule is unchanged on the call side: an iv of 0 nulls delta
    and theo too, even where Cboe printed a plausible delta beside it (the ITM
    660 call's 0.85) -- the block is computed together, so it dies together."""
    frame, _ = parse_cboe_chain(cboe_chain_calls_sample, right="C")
    for strike in (615.0, 660.0):
        row = frame[frame["strike"] == strike].iloc[0]
        assert pd.isna(row["iv"]) and pd.isna(row["delta"]) and pd.isna(row["theo"])
    live = frame[frame["strike"] == 765.0].iloc[0]
    assert live["delta"] == pytest.approx(0.5426)


def test_zero_filled_fixture_calls_land_valid_not_quarantined(
    tmp_path: Path, cboe_chain_calls_sample: dict[str, object]
) -> None:
    """Null greeks are a typed absence, not a defect: the 0DTE 615 and the
    iv-0 660 call must commit as rows, or every session loses ~1,100 calls."""
    store = DeltaLakeStore(tmp_path)
    result = _ingest_with_fetch(
        store, ["SPY"], payloads={"SPY": cboe_chain_calls_sample}, right="C"
    )
    assert (result.valid_rows, result.quarantined_rows) == (8, 0)
    stored = store.read_bronze_as_of(CALL_DATASET, result.quote_date)
    for strike in (615.0, 660.0):
        row = stored[stored["strike"] == strike].iloc[0]
        assert pd.isna(row["delta"]) and pd.isna(row["iv"])


def test_the_put_parse_is_unchanged_by_the_call_wing(
    cboe_chain_calls_sample: dict[str, object],
) -> None:
    """Regression pin, values as the pre-0031 parser produced them: the
    default is the put wing, and it ignores every call in the payload."""
    default, unparsed = parse_cboe_chain(cboe_chain_calls_sample)
    explicit, _ = parse_cboe_chain(cboe_chain_calls_sample, right="P")
    pd.testing.assert_frame_equal(default, explicit)
    assert unparsed == 0
    assert default["strike"].tolist() == [700.0, 765.0]
    assert default["delta"].tolist() == [-0.0764, -0.469]
    assert default["iv"].tolist() == [0.2496, 0.148]
    assert set(default["expiration"].dt.date.astype(str)) == {"2026-11-20"}


def test_the_call_band_is_inclusive_at_both_edges() -> None:
    frame, _ = parse_cboe_chain(
        _payload(
            _call(79.0, delta=0.9),
            _call(80.0, delta=0.9),
            _call(250.0, delta=0.01),
            _call(251.0, delta=0.01),
            _put(95.0),
        ),
        right="C",
    )
    assert frame["strike"].tolist() == [80.0, 250.0]


def test_the_put_band_is_inclusive_at_both_edges() -> None:
    """0.40 and 1.05 of spot are kept; just past either is not."""
    frame, _ = parse_cboe_chain(_payload(_put(39.0), _put(40.0), _put(105.0), _put(106.0)))
    assert frame["strike"].tolist() == [40.0, 105.0]


def test_the_put_band_still_drops_a_strike_the_call_band_keeps() -> None:
    """The bands are per right: a 2.0 x spot put is discounted stock, a 2.0 x
    spot call is a far-OTM wing."""
    payload = _payload(_put(200.0), _call(200.0, delta=0.01))
    puts, _ = parse_cboe_chain(payload)
    calls, _ = parse_cboe_chain(payload, right="C")
    assert puts.empty
    assert calls["strike"].tolist() == [200.0]


def _counting(
    **by_symbol: dict[str, object],
) -> tuple[Callable[[str], dict[str, object]], list[str]]:
    seen: list[str] = []
    inner = _fetcher(**by_symbol)

    def fetch(symbol: str) -> dict[str, object]:
        seen.append(symbol)
        return inner(symbol)

    return fetch, seen


def _both(symbol: str) -> dict[str, object]:
    return _payload(
        _contract(f"{symbol}{NEAR_EXPIRY}P00095000"),
        _contract(f"{symbol}{NEAR_EXPIRY}C00105000", delta=0.3),
        symbol=symbol,
    )


def test_the_post_sweep_fetches_each_chain_once_for_both_wings() -> None:
    """A second fetch loop would repeat 2026-09-19 (48 requests, 429 on 9 of
    24) and draw the wings from different CDN snapshots."""
    fetch, seen = _counting(SPY=_both("SPY"), QQQ=_both("QQQ"))
    puts, calls = sweep_to_records(["SPY", "QQQ"], fetch=fetch)
    assert seen == ["SPY", "QQQ"]
    assert [(r["underlying"], r["strike"]) for r in puts] == [("SPY", 95.0), ("QQQ", 95.0)]
    assert [(r["underlying"], r["strike"]) for r in calls] == [("SPY", 105.0), ("QQQ", 105.0)]
    assert calls[0]["quote_date"] == QUOTE_DAY and calls[0]["expiration"] == "2026-09-25"


def test_fetch_chains_fetches_each_chain_once_and_drops_a_dead_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The ``--local`` half of the same rule. A failed symbol is absent, and
    logged with its traceback under the event the ingest loop always used."""
    fetch, seen = _counting(SPY=_both("SPY"))
    with caplog.at_level("ERROR"):
        payloads = fetch_chains(["SPY", "DEAD"], fetch=fetch)
    assert seen == ["SPY", "DEAD"]
    assert set(payloads) == {"SPY"}
    failure = next(r for r in caplog.records if "symbol_failed" in r.getMessage())
    assert "DEAD" in failure.getMessage()
    assert failure.exc_info is not None


def test_ingest_from_prefetched_payloads_never_fetches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Given ``payloads``, the ingest parses what it was handed. A symbol the
    fetch lost counts as failed exactly as a fetch failure always did -- and
    is logged as one named line, not a second traceback that reads like a
    parse bug (fetch_chains already logged the real cause)."""
    import tail_lab.ingestion.option_chain as module

    def no_network(symbol: str) -> dict[str, object]:
        raise AssertionError(f"fetched {symbol} although payloads were given")

    monkeypatch.setattr(module, "fetch_chain_raw", no_network)
    symbols = [f"S{i}" for i in range(20)]
    payloads = {s: _both(s) for s in symbols[:19]}
    with caplog.at_level("WARNING"):
        result = _ingest_with_fetch(DeltaLakeStore(tmp_path), symbols, payloads=payloads, right="C")
    assert result.symbols_failed == ("S19",)
    assert len(result.symbols_ok) == 19
    unfetched = [r for r in caplog.records if "symbol_unfetched symbol=S19" in r.getMessage()]
    assert len(unfetched) == 1
    assert unfetched[0].exc_info is None
    # The per-wing field ADR 0031 §4 advertises: which wing lost the symbol.
    assert f"dataset={CALL_DATASET}" in unfetched[0].getMessage()
    assert not [r for r in caplog.records if "symbol_failed" in r.getMessage()]


def test_a_call_ingest_writes_only_the_call_dataset(tmp_path: Path) -> None:
    """Dataset isolation, against a real lake: every reader of
    ``option_chain_snapshot`` assumes a put, so a call ingest must add nothing
    to it -- or to its quarantine -- and must file under its own name."""
    store = DeltaLakeStore(tmp_path)
    payload = _payload(
        _call(105.0, delta=0.3),
        _call(106.0, delta=0.2, bid=0.0, ask=0.0),  # quarantined: no offer
        _put(95.0),
        symbol="SPY",
    )
    result = _ingest_with_fetch(store, ["SPY"], payloads={"SPY": payload}, right="C")
    day = dt.date.fromisoformat(QUOTE_DAY)

    assert result.dataset == CALL_DATASET
    assert (result.valid_rows, result.quarantined_rows) == (1, 1)
    assert store.bronze_partition_exists(CALL_DATASET, day)
    assert store.bronze_partition_exists(CALL_QUARANTINE_DATASET, day)
    assert not store.bronze_partition_exists(DATASET, day)
    assert not store.bronze_partition_exists(QUARANTINE_DATASET, day)
    assert store.read_bronze_as_of(CALL_DATASET, day)["strike"].tolist() == [105.0]


def test_a_failed_call_quarantine_write_logs_the_call_dataset(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """STANDARDS §f: the --local sweep's audit line for a lost quarantine
    write must name the wing it lost. Logging the put quarantine's name on a
    call failure would send whoever reads it to the wrong table."""

    class _QuarantineIsBroken(DeltaLakeStore):
        def write_bronze(self, dataset: str, ingest_date: dt.date, df: pd.DataFrame) -> str:
            if dataset.endswith("__quarantine"):
                raise SchemaMismatchError("SchemaMismatchError: 13 vs 14")
            return super().write_bronze(dataset, ingest_date, df)

    payload = _payload(_call(105.0, delta=0.3), _call(106.0, delta=0.2, ask=0.0), symbol="SPY")
    with caplog.at_level("ERROR"):
        result = _ingest_with_fetch(
            _QuarantineIsBroken(tmp_path), ["SPY"], payloads={"SPY": payload}, right="C"
        )

    assert result.committed is True
    assert result.quarantine_path is None
    failure = next(r for r in caplog.records if "quarantine_write_failed" in r.getMessage())
    assert failure.getMessage().startswith(
        f"event=ingestion.option_chain.quarantine_write_failed dataset={CALL_QUARANTINE_DATASET} "
    )


def test_a_call_ingest_validates_against_the_call_contract(tmp_path: Path) -> None:
    """Under the put contract every call fails its delta sign and the whole
    wing would land in quarantine."""
    result = _ingest_with_fetch(
        DeltaLakeStore(tmp_path),
        ["SPY"],
        payloads={"SPY": _payload(_call(105.0, delta=0.3), _call(110.0, delta=0.1))},
        right="C",
    )
    assert (result.valid_rows, result.quarantined_rows) == (2, 0)


def test_a_put_ingest_still_writes_the_put_dataset(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    result = _ingest_with_fetch(store, ["SPY"], fetch=_fetcher(SPY=_both("SPY")))
    day = dt.date.fromisoformat(QUOTE_DAY)
    assert result.dataset == DATASET
    assert store.read_bronze_as_of(DATASET, day)["strike"].tolist() == [95.0]
    assert not store.bronze_partition_exists(CALL_DATASET, day)


def test_each_wing_logs_its_own_audit_record(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """STANDARDS §f: one ``ingestion.option_chain.run`` per right, each naming
    its dataset. ``unparsed_contracts`` = OSI-unparseable symbols (counted
    before the right filter, so on both records) plus THIS right's rows with
    an unparseable iv (counted after it)."""
    payload = _payload(
        _contract("!!broken!!"),
        _put(95.0),
        _call(105.0, delta=0.3),
        _call(106.0, iv="N/A"),
        symbol="SPY",
    )
    store = DeltaLakeStore(tmp_path)
    with caplog.at_level("INFO"):
        puts = _ingest_with_fetch(store, ["SPY"], payloads={"SPY": payload})
        calls = _ingest_with_fetch(store, ["SPY"], payloads={"SPY": payload}, right="C")
    assert (puts.unparsed_contracts, calls.unparsed_contracts) == (1, 2)
    runs = [
        r.getMessage() for r in caplog.records if "ingestion.option_chain.run" in r.getMessage()
    ]
    assert len(runs) == 2
    assert f"dataset={DATASET} " in runs[0]
    assert f"dataset={CALL_DATASET} " in runs[1]
    assert "unparsed_contracts=1 " in runs[0]
    assert "unparsed_contracts=2 " in runs[1]


def test_unparsed_contracts_sum_across_symbols(tmp_path: Path) -> None:
    """The audit count is the SWEEP's, not the last symbol's: one broken
    OSI symbol in each of two chains is two unparsed contracts."""
    payloads = {
        name: _payload(
            _contract("!!broken!!"), _contract(f"{name}{NEAR_EXPIRY}P00095000"), symbol=name
        )
        for name in ("SPY", "QQQ")
    }
    result = _ingest_with_fetch(DeltaLakeStore(tmp_path), ["SPY", "QQQ"], payloads=payloads)
    assert result.symbols_ok == ("SPY", "QQQ")
    assert result.unparsed_contracts == 2


def test_one_chains_wrong_signs_cost_that_chain_on_the_local_path_too(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The same rule the route runs (``Wing.split``): a chain carrying the
    other wing's delta sign is quarantined whole -- its zero-filled
    (null-delta) put too, which the contract alone would commit -- and the
    other 23 land. Two writers must agree on what misrouting costs."""
    live = [f"SYM{i:02d}" for i in range(23)]
    payloads = {name: _payload(_put(95.0), symbol=name) for name in live}
    payloads["XLE"] = _payload(_put(95.0, delta=0.3), _put(96.0, iv=0.0), symbol="XLE")
    store = DeltaLakeStore(tmp_path)
    with caplog.at_level("INFO"):
        result = _ingest_with_fetch(store, [*live, "XLE"], payloads=payloads)

    assert result.symbols_failed == ("XLE",)
    assert result.symbols_misrouted == ("XLE",)
    assert (result.valid_rows, result.quarantined_rows) == (23, 2)
    assert result.committed is True
    assert any(
        "ingestion.option_chain.misrouted" in r.getMessage()
        and "symbols=XLE rows=2" in r.getMessage()
        for r in caplog.records
    )
    (run,) = (
        r.getMessage() for r in caplog.records if "ingestion.option_chain.run" in r.getMessage()
    )
    assert "symbols_misrouted=XLE " in run


def test_a_local_refusal_names_misrouted_chains_apart_from_missing_ones(
    tmp_path: Path,
) -> None:
    """The route's twin (test_api_ingest): three chains past the share are
    quarantined whole and the floor refuses -- but they had quotes, so the
    error must not list them as "Missing" under advice to re-run, which
    fetches the same chains."""
    names = [f"SYM{i:02d}" for i in range(21)] + ["FXI", "HYG", "TLT"]
    payloads = {
        name: _payload(
            *(
                _put(80.0 + k, delta=0.3 if name in {"FXI", "HYG", "TLT"} and k < 10 else -0.3)
                for k in range(20)
            ),
            symbol=name,
        )
        for name in names
    }
    store = DeltaLakeStore(tmp_path)
    with pytest.raises(IncompleteSweepError) as refused:
        _ingest_with_fetch(store, names, payloads=payloads)

    message = str(refused.value)
    assert "Missing" not in message.replace("not missing", "")
    assert "Re-run before" not in message
    assert "DEFAULT_SNAPSHOT_SYMBOLS" not in message
    assert "Misrouted, not missing: FXI, HYG, TLT" in message


def test_a_sign_glitch_on_three_chains_costs_their_bad_rows_on_the_local_path(
    tmp_path: Path,
) -> None:
    """Review A6: one call-signed put in each of three 20-put chains (5%)
    must cost those three rows, as the contract alone (without the
    misrouting guard) would -- not the three chains, which
    the floor would then count lost and refuse the session over."""
    names = [f"SYM{i:02d}" for i in range(21)] + ["FXI", "HYG", "TLT"]
    payloads = {
        name: _payload(
            *(
                _put(80.0 + k, delta=0.3 if name in {"FXI", "HYG", "TLT"} and k == 0 else -0.3)
                for k in range(20)
            ),
            symbol=name,
        )
        for name in names
    }
    result = _ingest_with_fetch(DeltaLakeStore(tmp_path), names, payloads=payloads)

    assert (result.symbols_failed, result.symbols_misrouted) == ((), ())
    assert (result.valid_rows, result.quarantined_rows) == (24 * 20 - 3, 3)
    assert result.committed is True


def test_a_chain_with_no_in_band_calls_is_a_failed_symbol_for_the_call_wing(
    tmp_path: Path,
) -> None:
    """A chain listing only puts slices to nothing on the call wing. That is a
    failed symbol for the calls, not an OK one with zero rows."""
    live = [f"SYM{i:02d}" for i in range(23)]
    payloads = {name: _payload(_call(105.0, delta=0.3), symbol=name) for name in live}
    payloads["PUTONLY"] = _payload(_put(95.0), symbol="PUTONLY")
    result = _ingest_with_fetch(
        DeltaLakeStore(tmp_path), [*live, "PUTONLY"], payloads=payloads, right="C"
    )

    assert result.symbols_failed == ("PUTONLY",)
    assert result.per_symbol_rows == {name: 1 for name in live}
    assert result.valid_rows == 23


def _break_the_call_band(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the call parse raise (a TypeError comparing against a str bound)
    while the put parse is untouched."""
    import dataclasses

    from tail_lab.contracts.option_chain import WINGS

    monkeypatch.setitem(WINGS, "C", dataclasses.replace(WINGS["C"], moneyness_min="boom"))


def test_a_call_parse_bug_costs_the_calls_not_the_puts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Three failure boundaries, not one: a call-only bug must never push the
    put session under MIN_SYMBOL_FRACTION. Merging the parse ``try`` blocks
    makes this red."""
    fetch = _fetcher(SPY=_both("SPY"), QQQ=_both("QQQ"))
    baseline_puts, _ = sweep_to_records(["SPY", "QQQ"], fetch=fetch)

    _break_the_call_band(monkeypatch)
    with caplog.at_level("ERROR"):
        puts, calls = sweep_to_records(["SPY", "QQQ"], fetch=fetch)

    assert puts == baseline_puts
    assert calls == []
    failures = [
        r
        for r in caplog.records
        if "symbol_failed" in r.getMessage() and f"dataset={CALL_DATASET}" in r.getMessage()
    ]
    assert len(failures) == 2
    assert all(r.exc_info is not None for r in failures)


def test_a_call_record_conversion_bug_costs_the_calls_not_the_puts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``to_dict``/``.date()`` loop used to sit outside the try: a bug
    there must stay inside the call wing's boundary too."""
    import tail_lab.ingestion.option_chain as module

    fetch = _fetcher(SPY=_both("SPY"))
    baseline_puts, _ = sweep_to_records(["SPY"], fetch=fetch)
    real_parse = module.parse_cboe_chain

    def call_frame_without_timestamps(
        payload: Mapping[str, object], right: str = "P"
    ) -> tuple[pd.DataFrame, int]:
        frame, unparsed = real_parse(payload, right=right)  # type: ignore[arg-type]
        if right == "C":
            frame["quote_date"] = "not a timestamp"
        return frame, unparsed

    monkeypatch.setattr(module, "parse_cboe_chain", call_frame_without_timestamps)
    puts, calls = sweep_to_records(["SPY"], fetch=fetch)
    assert puts == baseline_puts
    assert calls == []


def test_a_put_parse_bug_costs_the_puts_not_the_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses

    from tail_lab.contracts.option_chain import WINGS

    fetch = _fetcher(SPY=_both("SPY"))
    _, baseline_calls = sweep_to_records(["SPY"], fetch=fetch)
    monkeypatch.setitem(WINGS, "P", dataclasses.replace(WINGS["P"], moneyness_min="boom"))
    puts, calls = sweep_to_records(["SPY"], fetch=fetch)
    assert puts == []
    assert calls == baseline_calls
    assert calls


def test_a_call_parse_bug_in_the_local_ingest_leaves_the_put_commit_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--local`` runs one ingest per right over the same payloads, so the
    put commit is the no-calls baseline whatever the call side does."""
    symbols = [f"S{i}" for i in range(20)]
    payloads = {s: _both(s) for s in symbols}
    baseline = _ingest_with_fetch(DeltaLakeStore(tmp_path / "a"), symbols, payloads=payloads)

    _break_the_call_band(monkeypatch)
    store = DeltaLakeStore(tmp_path / "b")
    puts = _ingest_with_fetch(store, symbols, payloads=payloads)
    with pytest.raises(IncompleteSweepError):
        _ingest_with_fetch(store, symbols, payloads=payloads, right="C")

    assert (puts.valid_rows, puts.symbols_ok, puts.committed) == (
        baseline.valid_rows,
        baseline.symbols_ok,
        True,
    )
    day = dt.date.fromisoformat(QUOTE_DAY)
    assert store.bronze_partition_exists(DATASET, day)
    assert not store.bronze_partition_exists(CALL_DATASET, day)


def test_captured_puts_do_not_make_the_first_call_ingest_a_no_op(tmp_path: Path) -> None:
    """Each wing asks ITS OWN dataset whether the session is captured. Asking
    the put dataset would read "already captured" on the first call session
    and write nothing -- silently, every day, forever."""
    store = DeltaLakeStore(tmp_path)
    payloads = {"SPY": _both("SPY")}
    assert _ingest_with_fetch(store, ["SPY"], payloads=payloads).committed
    calls = _ingest_with_fetch(store, ["SPY"], payloads=payloads, right="C")
    assert calls.committed
    assert store.bronze_partition_exists(CALL_DATASET, dt.date.fromisoformat(QUOTE_DAY))
    again = _ingest_with_fetch(store, ["SPY"], payloads=payloads, right="C")
    assert not again.committed


def test_an_injected_fetch_is_not_paced_by_default() -> None:
    """A test or replay has no rate limit; only the real network is paced."""
    pauses: list[float] = []
    fetch, _ = _counting(SPY=_both("SPY"), QQQ=_both("QQQ"))
    fetch_chains(["SPY", "QQQ"], fetch=fetch, sleep=pauses.append)
    assert pauses == []


def test_the_real_network_is_paced_between_symbols(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cboe 429'd 9 of 24 names on a 48-request burst (2026-09-19); at 38 names
    the sweep pauses between symbols. Never before the first, so a one-name
    hand run pays nothing."""
    pauses: list[float] = []
    monkeypatch.setattr(
        option_chain_module, "fetch_chain_raw", lambda symbol: _both(symbol.upper())
    )
    fetch_chains(["SPY", "QQQ", "IWM"], sleep=pauses.append)
    pause = option_chain_module.PER_SYMBOL_PAUSE_S
    assert pauses == [pause, pause]


def test_chain_fetch_sends_a_cboe_referer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cloudflare in front of Cboe's CDN answers 403 to a request without a
    cboe.com Referer, whatever the User-Agent; dropping the header cost every
    sweep from 2026-11-20 to 12-01. Pinned here because only a live fetch,
    never CI, would otherwise notice it gone."""
    seen: dict[str, object] = {}

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"data": {}}

    def fake_get(url: str, *, headers: Mapping[str, str], timeout: int) -> _Response:
        seen.update(url=url, headers=dict(headers))
        return _Response()

    monkeypatch.setattr(option_chain_module.requests, "get", fake_get)
    option_chain_module.fetch_chain_raw("spy")
    headers = seen["headers"]
    assert isinstance(headers, dict)
    assert str(headers.get("Referer", "")).startswith("https://www.cboe.com")
    assert seen["url"] == option_chain_module.CBOE_CHAIN_URL.format(symbol="SPY")
