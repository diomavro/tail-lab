"""Assembling a session's surface from chain rows (ADR 0036).

Why these matter: this is where real quotes become the served smile. The
synthetic chain is priced from a KNOWN smile on a known forward, so the
assertions are analytic: parity must find the forward, the SVI fit must give
back the smile's ATM vol, and a session without the call wing must be fitted
as one wing and say so -- never pretend it saw the right side.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from tail_lab.contracts.option_chain import CALL_DATASET, DATASET
from tail_lab.contracts.tiingo_eod import DATASET as TIINGO
from tail_lab.lake.store import DeltaLakeStore
from tail_lab.research import dividends
from tail_lab.research.backtest.marks import MIN_OPEN_INTEREST
from tail_lab.research.option_pricer import DAYS_PER_YEAR, BlackScholesPricer
from tail_lab.research.vol_surface import read, svi
from tail_lab.transforms.dividend_yield import build_dividend_yields
from tests.test_research_surface_reads import _COUNTED, _CountingStore

SESSION = dt.date(2026, 11, 4)
EXPIRY = dt.date(2027, 1, 15)
S, R, Q = 500.0, 0.04, 0.012
T = (EXPIRY - SESSION).days / DAYS_PER_YEAR
F = S * math.exp((R - Q) * T)
SMILE = svi.RawSvi(a=0.004, b=0.05, rho=-0.7, m=0.02, sigma=0.1)
PRICER = BlackScholesPricer()


def _vol(strike: float) -> float:
    return math.sqrt(float(SMILE.w(np.array([math.log(strike / F)]))[0]) / T)


def _put(strike: float) -> float:
    # Black-76 on F: spot F e^{-rT}, no yield.
    return PRICER.price_put(
        spot=F * math.exp(-R * T), strike=strike, t_years=T, r=R, sigma=_vol(strike), q=0.0
    )


def _call(strike: float) -> float:
    return _put(strike) + math.exp(-R * T) * (F - strike)


def _rows(strikes: np.ndarray, price, session: dt.date = SESSION) -> pd.DataFrame:  # type: ignore[no-untyped-def]
    mids = np.array([price(float(k)) for k in strikes])
    return pd.DataFrame(
        {
            "underlying": "SPY",
            "quote_date": pd.Timestamp(session),
            "expiration": pd.Timestamp(EXPIRY),
            "strike": strikes,
            "bid": mids * 0.99,
            "ask": mids * 1.01,
            "volume": 10,
            "open_interest": 100,
            "spot": S,
            "iv": np.nan,
            "delta": np.nan,
            "theo": np.nan,
        }
    )


PUT_STRIKES = np.arange(0.70 * S, 1.05 * S, 5.0)
CALL_STRIKES = np.arange(0.95 * S, 1.30 * S, 5.0)


def _surface(calls: pd.DataFrame, symbol: str = "spy") -> read.VolSurface:
    return read.surface_from_frames(
        _rows(PUT_STRIKES, _put), calls, symbol=symbol, as_of=SESSION, r=R, q=Q, q_source="measured"
    )


def test_two_wings_find_the_forward_by_parity_and_fit_the_smile() -> None:
    surface = _surface(_rows(CALL_STRIKES, _call))
    assert surface.two_wing and surface.refusal is None
    (slice_,) = surface.slices
    assert slice_.forward_source == "parity"
    assert slice_.forward == pytest.approx(F, rel=1e-6)
    assert slice_.fit == "svi" and slice_.refusal is None
    assert slice_.atm_vol == pytest.approx(
        math.sqrt(float(SMILE.w(np.array([0.0]))[0]) / T), abs=2e-3
    )
    assert slice_.atm_skew is not None and slice_.atm_skew < 0
    assert slice_.butterfly_ok and slice_.lee_ok
    assert slice_.rmse_vol_points is not None and slice_.rmse_vol_points < 0.5


def test_only_out_of_the_money_quotes_enter_a_two_wing_smile() -> None:
    surface = _surface(_rows(CALL_STRIKES, _call))
    (slice_,) = surface.slices
    assert all((p.k < 0) == (p.right == "P") for p in slice_.points)


def test_a_session_without_calls_is_fitted_as_one_wing_and_says_so() -> None:
    surface = _surface(pd.DataFrame())
    assert not surface.two_wing
    (slice_,) = surface.slices
    assert slice_.fit == "one_wing_quadratic"
    assert slice_.svi is None and slice_.risk_reversal_25 is None and slice_.butterfly_ok is None
    assert slice_.forward_source == "carry"
    assert slice_.atm_vol == pytest.approx(_vol(F), abs=5e-3)


def test_a_thin_call_wing_refuses_rather_than_fits() -> None:
    surface = _surface(_rows(np.array([1.10 * S, 1.15 * S]), _call))
    (slice_,) = surface.slices
    assert slice_.fit is None
    assert slice_.refusal is not None and slice_.refusal.startswith("too_few_strikes")


def test_vix_is_refused_by_name() -> None:
    surface = _surface(pd.DataFrame(), symbol="vix")
    assert surface.slices == [] and surface.refusal is not None and "futures" in surface.refusal


def test_an_unknown_dividend_labels_the_carry_forward() -> None:
    surface = read.surface_from_frames(
        _rows(PUT_STRIKES, _put),
        pd.DataFrame(),
        symbol="spy",
        as_of=SESSION,
        r=R,
        q=0.0,
        q_source="unknown",
    )
    assert surface.slices[0].forward_source == "carry_q0"


def test_the_read_is_point_in_time(tmp_path: Path) -> None:
    """A session ingested after ``as_of`` must be invisible."""
    store = DeltaLakeStore(tmp_path)
    later = SESSION + dt.timedelta(days=1)
    store.write_bronze(DATASET, SESSION, _rows(PUT_STRIKES, _put))
    store.write_bronze(CALL_DATASET, SESSION, _rows(CALL_STRIKES, _call))
    store.write_bronze(DATASET, later, _rows(PUT_STRIKES, _put, session=later))
    early = read.read_vol_surface(store, "SPY", SESSION).surface
    assert early.session == SESSION and early.two_wing
    late = read.read_vol_surface(store, "spy", later)
    assert late.surface.session == later
    # The call partition for `later` was never written: one wing, not a mix.
    assert not late.surface.two_wing
    # ...and the run cites the call partition it did read, SESSION's.
    assert (late.put_snapshot_id, late.call_snapshot_id) == (
        store.bronze_snapshot_id(DATASET, later),
        store.bronze_snapshot_id(CALL_DATASET, SESSION),
    )


def test_an_empty_lake_is_a_refusal_not_an_error(tmp_path: Path) -> None:
    run = read.read_vol_surface(DeltaLakeStore(tmp_path), "spy", SESSION)
    assert run.surface.refusal is not None and run.surface.slices == []
    assert run.snapshot_ids == ()
    assert run.log_fields()["snapshots"] is None


def test_unmarkable_quotes_never_enter_the_smile() -> None:
    """The marks bar: bid > 0, open interest >= MIN_OPEN_INTEREST and a
    relative spread within MAX_RELATIVE_SPREAD. A zero bid, a 100%-wide quote
    and a contract nobody holds must be dropped."""
    puts = _rows(PUT_STRIKES, _put)
    zero_bid, wide, no_oi = 0.80 * S, 0.85 * S, 0.75 * S
    puts.loc[puts["strike"] == zero_bid, "bid"] = 0.0
    puts.loc[puts["strike"] == no_oi, "open_interest"] = MIN_OPEN_INTEREST - 1
    wide_mid = puts.loc[puts["strike"] == wide, "ask"].iloc[0] / 1.01
    puts.loc[puts["strike"] == wide, ["bid", "ask"]] = [wide_mid * 0.5, wide_mid * 1.5]
    surface = read.surface_from_frames(
        puts, _rows(CALL_STRIKES, _call), symbol="spy", as_of=SESSION, r=R, q=Q, q_source="measured"
    )
    ks = {round(p.k, 9) for p in surface.slices[0].points}
    f = surface.slices[0].forward
    assert round(math.log(zero_bid / f), 9) not in ks
    assert round(math.log(wide / f), 9) not in ks
    assert round(math.log(no_oi / f), 9) not in ks
    assert round(math.log(0.90 * S / f), 9) in ks


def test_the_fit_error_is_reported_in_vol_points() -> None:
    """Recompute the RMSE from the served points and parameters: a units slip
    (fraction vs points) is a 100x error that a loose bound cannot see."""
    rng = np.random.default_rng(0)
    puts = _rows(PUT_STRIKES, _put)
    calls = _rows(CALL_STRIKES, _call)
    for frame in (puts, calls):
        bump = 1 + rng.normal(0, 0.01, len(frame))
        frame["bid"] *= bump
        frame["ask"] *= bump
    (slice_,) = read.surface_from_frames(
        puts, calls, symbol="spy", as_of=SESSION, r=R, q=Q, q_source="measured"
    ).slices
    assert slice_.svi is not None and slice_.rmse_vol_points is not None
    fit = svi.RawSvi(**slice_.svi.model_dump())
    ks = np.array([p.k for p in slice_.points])
    ivs = np.array([p.iv for p in slice_.points])
    expected = float(np.sqrt(np.mean((np.sqrt(fit.w(ks) / slice_.t_years) - ivs) ** 2))) * 100
    assert slice_.rmse_vol_points == pytest.approx(expected, rel=1e-9)
    assert slice_.rmse_vol_points > 0.01


def test_a_too_short_expiry_is_reported_not_dropped() -> None:
    near = SESSION + dt.timedelta(days=1)
    puts = pd.concat(
        [_rows(PUT_STRIKES, _put), _rows(PUT_STRIKES, _put).assign(expiration=pd.Timestamp(near))]
    )
    surface = read.surface_from_frames(
        puts, _rows(CALL_STRIKES, _call), symbol="spy", as_of=SESSION, r=R, q=Q, q_source="measured"
    )
    short = next(s for s in surface.slices if s.expiration == near)
    assert short.refusal == f"tenor_below_{read.MIN_TENOR_DAYS}_days" and short.fit is None
    assert short.t_years == pytest.approx(1 / DAYS_PER_YEAR)
    assert short.forward == pytest.approx(S * math.exp((R - Q) / DAYS_PER_YEAR))


def test_a_one_wing_session_says_why() -> None:
    surface = _surface(pd.DataFrame())
    assert surface.one_wing_reason == f"no call quotes for the {SESSION} session"
    assert _surface(_rows(CALL_STRIKES, _call)).one_wing_reason is None


def test_a_calendar_arbitrage_between_expiries_reaches_the_response() -> None:
    """Price a LONGER expiry off a smile with less total variance than the
    shorter one's: the surface must report the pair."""
    far = dt.date(2027, 3, 19)
    t_far = (far - SESSION).days / DAYS_PER_YEAR
    f_far = S * math.exp((R - Q) * t_far)
    thin = svi.RawSvi(a=0.001, b=0.02, rho=-0.7, m=0.02, sigma=0.1)

    def vol(strike: float) -> float:
        return math.sqrt(float(thin.w(np.array([math.log(strike / f_far)]))[0]) / t_far)

    def put(strike: float) -> float:
        return PRICER.price_put(
            spot=f_far * math.exp(-R * t_far),
            strike=strike,
            t_years=t_far,
            r=R,
            sigma=vol(strike),
            q=0.0,
        )

    def call(strike: float) -> float:
        return put(strike) + math.exp(-R * t_far) * (f_far - strike)

    puts = pd.concat(
        [_rows(PUT_STRIKES, _put), _rows(PUT_STRIKES, put).assign(expiration=pd.Timestamp(far))]
    )
    calls = pd.concat(
        [_rows(CALL_STRIKES, _call), _rows(CALL_STRIKES, call).assign(expiration=pd.Timestamp(far))]
    )
    surface = read.surface_from_frames(
        puts, calls, symbol="spy", as_of=SESSION, r=R, q=Q, q_source="measured"
    )
    assert len(surface.calendar_violations) == 1
    t_short, t_long = surface.calendar_violations[0]
    assert t_short == pytest.approx(T) and t_long == pytest.approx(t_far)


# --- what read_vol_surface reads and cites (ADR 0037 batch 6.4) -----------------

#: The next session: a partition landing here is the nearest possible future.
NEXT = SESSION + dt.timedelta(days=1)


def _tiingo(day: dt.date, annual: float) -> pd.DataFrame:
    """SPY pays ``annual`` quarterly at a flat 100, and goes ex a special on
    ``day`` itself, so its q on ``day`` differs from the day before."""
    n = 1300
    frame = pd.DataFrame(
        {
            "symbol": "spy",
            "trade_date": pd.bdate_range(end=day, periods=n),
            "close": 100.0,
            "adj_close": 100.0,
            "div_cash": 0.0,
            "split_factor": 1.0,
        }
    )
    frame.loc[np.arange(30, n, 63), "div_cash"] = 100.0 * annual / 4
    frame.loc[n - 1, "div_cash"] = 100.0 * annual
    return frame


def _priced(scale: float, price: Callable[[float], float]) -> Callable[[float], float]:
    return lambda strike: scale * price(strike)


def _seed(store: DeltaLakeStore, day: dt.date, datasets: tuple[str, ...], scale: float) -> None:
    if "puts" in datasets:
        store.write_bronze(DATASET, day, _rows(PUT_STRIKES, _priced(scale, _put), session=day))
    if "calls" in datasets:
        store.write_bronze(
            CALL_DATASET, day, _rows(CALL_STRIKES, _priced(scale, _call), session=day)
        )
    if "tiingo" in datasets:
        store.write_bronze(TIINGO, day, _tiingo(day, 0.02 * scale))


ALL = ("puts", "calls", "tiingo")


@pytest.fixture
def _fresh_dividends() -> None:
    dividends._memo.clear()


@pytest.mark.usefixtures("_fresh_dividends")
@pytest.mark.parametrize("dataset", ALL)
def test_a_partition_ingested_after_as_of_never_reaches_the_surface(
    tmp_path: Path, dataset: str
) -> None:
    """A next-session partition of each dataset, on its own: it changes the
    surface as of that session, and must not reach the one as of SESSION."""
    store = DeltaLakeStore(tmp_path)
    _seed(store, SESSION, ALL, 1.0)
    before = read.read_vol_surface(store, "spy", SESSION)
    _seed(store, NEXT, (dataset,), 1.3)
    again = read.read_vol_surface(store, "spy", SESSION)
    assert again == before
    assert read.read_vol_surface(store, "spy", NEXT).surface != before.surface


@pytest.mark.usefixtures("_fresh_dividends")
def test_the_yield_is_read_on_as_of_itself(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed(store, SESSION, ALL, 1.0)
    yields = build_dividend_yields(_tiingo(SESSION, 0.02))["spy"]
    assert yields.at(SESSION).q != yields.at(SESSION - dt.timedelta(days=1)).q
    surface = read.read_vol_surface(store, "spy", SESSION).surface
    assert (surface.q, surface.q_source) == (yields.at(SESSION).q, yields.at(SESSION).source)


@pytest.mark.usefixtures("_fresh_dividends")
def test_the_run_cites_each_partition_it_read(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed(store, SESSION, ALL, 1.0)
    _seed(store, NEXT, ALL, 1.3)
    run = read.read_vol_surface(store, "spy", SESSION)
    want = tuple(store.bronze_snapshot_id(d, SESSION) for d in (TIINGO, DATASET, CALL_DATASET))
    assert run.snapshot_ids == want
    assert (run.dividend_snapshot_id, run.put_snapshot_id, run.call_snapshot_id) == want
    # Without a Tiingo snapshot q is unknown (0) and nothing is cited for it.
    bare = DeltaLakeStore(tmp_path / "bare")
    _seed(bare, SESSION, ("puts", "calls"), 1.0)
    dividends._memo.clear()
    run = read.read_vol_surface(bare, "spy", SESSION)
    assert (run.dividend_snapshot_id, run.surface.q_source) == (None, "unknown")
    assert len(run.snapshot_ids) == 2


@pytest.mark.usefixtures("_fresh_dividends")
def test_an_ingest_during_a_read_does_not_change_what_is_cited(tmp_path: Path) -> None:
    """Each read sees a newer partition land while it runs (resolve TTL zero,
    as when the store's 45 s window expires): Tiingo during its frame read,
    each chain dataset during its partition read. The run must cite what it
    read and equal a lake the ingest never reached."""
    later = SESSION + dt.timedelta(days=2)
    landed: list[str] = []

    class Racing(DeltaLakeStore):
        _RESOLVE_TTL_S = 0.0

        def _read_bronze_partition(self, table_uri: str, snapshot_date: dt.date) -> pd.DataFrame:
            frame = super()._read_bronze_partition(table_uri, snapshot_date)
            for dataset, name in ((CALL_DATASET, "calls"), (DATASET, "puts")):
                if table_uri.rstrip("/").endswith(dataset) and name not in landed:
                    landed.append(name)
                    _seed(self, later, (name,), 1.3)
                    break
            return frame

        def read_bronze_columns_as_of(
            self, dataset: str, as_of: dt.date, columns: list[str]
        ) -> pd.DataFrame:
            frame = super().read_bronze_columns_as_of(dataset, as_of, columns)
            if dataset == TIINGO and "tiingo" not in landed:
                landed.append("tiingo")
                _seed(self, later, ("tiingo",), 1.3)
            return frame

    truth = DeltaLakeStore(tmp_path / "truth")
    _seed(truth, SESSION, ALL, 1.0)
    racing = Racing(tmp_path / "racing")
    _seed(racing, SESSION, ALL, 1.0)

    got = read.read_vol_surface(racing, "spy", later)

    assert landed == ["tiingo", "puts", "calls"]
    dividends._memo.clear()
    want = read.read_vol_surface(truth, "spy", later)
    assert got.surface == want.surface
    assert got.snapshot_ids == want.snapshot_ids
    assert all(f"@{SESSION.isoformat()}#" in s for s in got.snapshot_ids), got.snapshot_ids
    for dataset in (TIINGO, DATASET, CALL_DATASET):
        assert f"@{later.isoformat()}#" in racing.bronze_snapshot_id(dataset, later), dataset


@pytest.mark.usefixtures("_fresh_dividends")
def test_the_log_fields_are_the_routes_line(tmp_path: Path) -> None:
    store = DeltaLakeStore(tmp_path)
    _seed(store, SESSION, ALL, 1.0)
    run = read.read_vol_surface(store, "SPY", SESSION)
    assert list(run.log_fields().items()) == [
        ("symbol", "spy"),
        ("as_of", SESSION),
        ("session", SESSION),
        ("two_wing", True),
        ("slices", 1),
        ("fitted", 1),
        ("calendar_violations", 0),
        ("q_source", "measured"),
        ("refusal", None),
        ("snapshots", ";".join(run.snapshot_ids)),
    ]
    assert len(run.snapshot_ids) == 3


#: (open, add_actions, partition, projected read) per call, cold then warm,
#: keyed by the datasets in the lake. Measured equal on 0c690d5's
#: ``read_vol_surface``, which read the same partitions through
#: ``read_bronze_as_of`` and cited none: citing them costs no lake call.
_COSTS = {
    ALL: [(3, 3, 2, 1), (0, 0, 0, 0)],
    ("puts", "calls"): [(3, 3, 2, 0), (1, 1, 0, 0)],
    ("puts", "tiingo"): [(3, 3, 1, 1), (1, 1, 0, 0)],
    (): [(3, 3, 0, 0), (3, 3, 0, 0)],
}


@pytest.mark.usefixtures("_fresh_dividends")
@pytest.mark.parametrize("datasets", list(_COSTS))
def test_citing_the_reads_costs_no_extra_lake_call(
    tmp_path: Path, datasets: tuple[str, ...]
) -> None:
    store = _CountingStore(tmp_path)
    _seed(store, SESSION, datasets, 1.0)
    costs = []
    for _ in range(2):
        store.calls.clear()
        read.read_vol_surface(store, "spy", SESSION)
        costs.append(tuple(store.calls[k] for k in _COUNTED))
    assert costs == _COSTS[datasets]
