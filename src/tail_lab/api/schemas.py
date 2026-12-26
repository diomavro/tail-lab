"""Typed API request/response models."""

from __future__ import annotations

import datetime as dt

from pydantic import BaseModel, ConfigDict, Field

from tail_lab.contracts.deribit_options import MS_MAX, MS_MIN
from tail_lab.feedback.store import FeedbackKind, FeedbackRecord
from tail_lab.memory.store import RegimeOutcome
from tail_lab.research.backtest.contribution_plan import BookPlanResult
from tail_lab.research.backtest.hedge_overlay import HedgeOverlayResult
from tail_lab.research.backtest.model_plan import ModelPlanResult
from tail_lab.research.backtest.portfolio import PortfolioLeg
from tail_lab.research.backtest.sweep import SweepPoint
from tail_lab.research.surface.reading import SurfaceReading


class HealthResponse(BaseModel):
    status: str


class VixStretchResponse(BaseModel):
    date: dt.date
    close: float
    rolling_mean_20d: float
    rolling_std_20d: float
    z_score: float


class SweepResponse(BaseModel):
    """The strike x tenor sweep plus the S&P 500 hurdle it's judged against.

    ``benchmark_*`` describe a buy-and-hold of ``benchmark_symbol`` over the
    same lookback window (return on capital, not on premium — a rough hurdle,
    not a like-for-like base). ``None`` when the benchmark's price history is
    missing as of ``as_of``."""

    asset: str
    as_of: dt.date
    notional: float
    lookback_years: float
    cells: list[SweepPoint]
    benchmark_symbol: str
    benchmark_annualized: float | None
    benchmark_total: float | None
    #: The strike depth past which this platform's premium stops being a price
    #: (research/backtest/sweep.py). The grid deliberately runs deeper, so the
    #: client needs the threshold to mark those cells -- served rather than
    #: hard-coded client-side so the two copies cannot drift. See docs/adr/0018.
    model_priced_max_moneyness_pct: float


class PortfolioRequest(BaseModel):
    """POST body for /api/putlab/portfolio: a weighted mix of OOM-put legs."""

    legs: list[PortfolioLeg] = Field(min_length=1)
    notional: float = Field(default=10000.0, gt=0, le=10_000_000)
    years: float = Field(default=4.0, gt=0, le=20)
    as_of: dt.date | None = None


class RecordedRegime(BaseModel):
    regime: str
    run_count: int


class MemoryRecordResponse(BaseModel):
    """What POST /api/putlab/memory/record recorded for one rule."""

    rule_hash: str
    verdict: str
    recorded: list[RecordedRegime]


class MemoryPriorArtSection(BaseModel):
    """One dividend basis's record of a rule: its hash, aggregate verdict and
    per-regime outcomes, with a note saying what basis it was priced on."""

    rule_hash: str
    verdict: str
    outcomes: list[RegimeOutcome]
    note: str


class MemoryPriorArt(BaseModel):
    """What GET /api/putlab/memory knows about a rule.

    The top level is the rule priced with **measured dividends** (empty
    ``outcomes`` => no measured run recorded yet, ``verdict == "untested"``).
    ``legacy`` is the same rule's record from runs priced without dividends
    (every record before 2026-10, and any run that priced a roll at an unknown
    q = 0) -- kept readable, never merged into the measured verdict, and
    ``None`` when there is none."""

    rule_hash: str
    verdict: str
    outcomes: list[RegimeOutcome]
    legacy: MemoryPriorArtSection | None = None


class FeedbackCreateRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    kind: FeedbackKind


class FeedbackListResponse(BaseModel):
    """The daily agent's ``GET /api/feedback`` view: standing (``big_picture``)
    directives it honors every run, and transient ``issue``s it can pick up
    and resolve. Both lists are open records only — see
    ``tail_lab.feedback.store.FeedbackStore.list_open``."""

    standing: list[FeedbackRecord]
    issues: list[FeedbackRecord]


class OptionChainSnapshotRow(BaseModel):
    """One sliced quote (either wing) in transit from the scheduled sweep to
    bronze.

    Mirrors ``contracts/option_chain.OptionChainSnapshotSchema`` field for
    field; the call wing (``docs/adr/0031``) uses the same row and is
    validated server-side against ``OptionCallChainSnapshotSchema``. The
    three greek columns are optional because Cboe zero-fills what it cannot
    compute and the adapter maps that to a typed absence — an
    omitted ``iv`` here means "the exchange did not publish one", never zero.
    """

    underlying: str
    quote_date: dt.date
    expiration: dt.date
    strike: float
    bid: float
    ask: float
    volume: int
    open_interest: int
    spot: float
    iv: float | None = None
    delta: float | None = None
    theo: float | None = None


class OptionChainSnapshotRequest(BaseModel):
    """One day's sweep. ``ingest_date`` is the bronze partition; leave it
    unset and the server derives it from the session the rows themselves
    elect (``contracts.option_chain.session_from_quotes``) -- the safe
    default. A supplied value that disagrees with that session is refused
    (``IngestDateMismatch``, 400), not honoured: the whole reason the
    partition is derived from the quotes rather than the wall clock is that
    a caller-supplied date can silently misfile a batch under the wrong key.
    ``quote_date`` on each row is the session the quotes belong to; an
    ``ingest_date`` that disagrees with the session the quotes elect is
    rejected with a 400 rather than filed under the wrong key."""

    rows: list[OptionChainSnapshotRow]
    ingest_date: dt.date | None = None
    #: Every symbol the sweep ASKED for, not just those that answered -- the
    #: only way the server can apply the symbol floor
    #: (``contracts.option_chain.MIN_SYMBOL_FRACTION``) to a sweep whose
    #: failures never reach it as rows.
    symbols: list[str] = Field(min_length=1)
    #: Newest completed US session per a source independent of Cboe, or
    #: ``None`` when the sweep could not read one. See
    #: ``contracts.option_chain.plan_session_write``.
    market_session: dt.date | None = None


class OptionChainSnapshotResponse(BaseModel):
    """What landed, echoed back so the workflow can assert on it rather than
    trusting a 200."""

    dataset: str
    ingest_date: dt.date
    rows: int
    quarantined: int = 0
    symbols: int
    quote_date: dt.date
    bronze_path: str
    #: False when the session was already captured and nothing was written.
    #: Before this field the endpoint echoed ``rows`` either way, so a re-run
    #: read exactly like a fresh capture in the workflow log.
    committed: bool = True
    symbols_failed: tuple[str, ...] = ()
    symbols_off_session: tuple[str, ...] = ()
    #: Symbols quarantined whole for carrying the other wing's delta signs
    #: (``Wing.split``, ``docs/adr/0031``). They are in ``symbols_failed``
    #: too; this names the cause. Defaulted, so an older app's answer still
    #: validates.
    symbols_misrouted: tuple[str, ...] = ()


class NasdaqChainRow(BaseModel):
    """One Nasdaq quote in transit to bronze; mirrors
    ``contracts/option_chain_nasdaq.NasdaqChainSchema`` (``docs/adr/0039``)."""

    underlying: str
    root: str
    quote_date: dt.date
    expiration: dt.date
    strike: float
    right: str
    bid: float | None
    ask: float | None
    last: float | None
    volume: float | None
    open_interest: float | None
    spot: float


class NasdaqChainRequest(BaseModel):
    rows: list[NasdaqChainRow] = Field(min_length=1, max_length=50_000)


class NasdaqChainHeld(BaseModel):
    """Symbols whose Nasdaq capture for ``session`` is already in bronze."""

    session: dt.date
    symbols: tuple[str, ...]


class NasdaqChainResponse(BaseModel):
    dataset: str
    quote_date: dt.date
    rows: int
    quarantined: int
    #: False when this symbol's session was already captured.
    committed: bool
    bronze_path: str


class OptionChainWingStatus(BaseModel):
    """Freshness of one wing of the forward collection. ``last_quote_date``
    is ``None`` only before that wing's very first sweep; after that,
    ``stale_days`` climbing past a long weekend means sessions are being lost
    permanently.

    ``missing_symbols`` names anyone in
    ``contracts.option_chain.DEFAULT_SNAPSHOT_SYMBOLS`` absent from the last
    partition -- a partial loss that ``stale_days`` alone cannot see, since a
    sweep that landed 23 of 24 chains is not stale. Before this field existed
    that loss was visible only as a ``::warning::`` in a scheduled workflow's
    log, which nobody reads (``AGENT_TODO.md``); this is the same freshness
    check the daily agent already runs, so a partial day is now as loud as a
    stale one."""

    dataset: str
    last_quote_date: dt.date | None
    rows: int
    symbols: int
    stale_days: int | None
    missing_symbols: tuple[str, ...] = ()


class OptionChainSnapshotStatus(OptionChainWingStatus):
    """The put wing's freshness at the top level -- what every existing reader
    of this route already parses -- with the call wing beside it in ``calls``
    (``docs/adr/0031``). The wings are separate datasets written by separate
    POSTs, so one can land while the other is lost; before ``calls`` existed
    a calls-only loss showed up only as a red ``daily-chain-snapshot`` run."""

    calls: OptionChainWingStatus


class SurfaceResponse(BaseModel):
    """One name's Surface with its provenance (results are never shown without it).

    ``chain_snapshot`` / ``ohlcv_snapshot`` are the bronze snapshot ids read
    (``None`` when that dataset was not known as of ``as_of``)."""

    asset: str
    as_of: dt.date
    chain_snapshot: str | None
    ohlcv_snapshot: str | None
    code_sha: str
    surface: SurfaceReading


class HedgeOverlayResponse(BaseModel):
    """The Book's hedge-ratio test and sizing with its provenance: the Cboe
    strategy snapshot every program was read from, the ``tiingo_eod``
    snapshot SPY's total return (the index leg) came from, and the ``rates``
    snapshot behind the conservative leg's T-bills -- each ``None`` when the
    lake has none (the Book then says what it could not do)."""

    cboe_snapshot: str | None
    tiingo_snapshot: str | None
    rates_snapshot: str | None
    code_sha: str
    overlay: HedgeOverlayResult


class BookPlanResponse(BaseModel):
    """The Book's contributions plan with its provenance: the Cboe snapshot
    every series was read from; the rates snapshot (``None`` when there is
    none, which disables the T-bill comparator AND withholds the conservative
    leg's row); and the ``tiingo_eod`` snapshot behind the measured index leg
    (``None``: the plan falls back to the labelled assumed yield)."""

    cboe_snapshot: str | None
    rates_snapshot: str | None
    tiingo_snapshot: str | None
    code_sha: str
    plan: BookPlanResult


class ModelPlanResponse(BaseModel):
    """The Book's model-priced plan with its provenance (SPX from the Cboe
    snapshot, the VIX that priced every put)."""

    cboe_snapshot: str | None
    vix_snapshot: str | None
    code_sha: str
    plan: ModelPlanResult


class DeribitOptionRow(BaseModel):
    """One Deribit option on the wire (``docs/adr/0032``): the contract's
    ``DeribitRecord``, field for field -- a test pins the names AND the types,
    so the two definitions cannot drift.

    ``extra="forbid"``: with every field defaulted to ``None``, a renamed key
    would otherwise arrive silently as a null. ``allow_inf_nan=False``: a NaN
    literal is refused, never committed as a null quote (over HTTP that is a
    500 with nothing written -- FastAPI's 422 handler cannot echo a NaN --
    and the script cannot send one, since ``requests`` refuses NaN). Only the
    creation timestamp is bounded to the 2016..2100 window here; an
    out-of-window expiry is quarantined row by row by the contract.
    """

    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    instrument_name: str
    creation_timestamp_ms: int = Field(ge=MS_MIN, lt=MS_MAX)
    expiration_timestamp_ms: int | None = Field(default=None, ge=-(2**63), lt=2**63)
    underlying: str | None = None
    premium_currency: str | None = None
    strike: float | None = None
    strike_currency: str | None = None
    right: str | None = None
    contract_size: float | None = None
    tick_size: float | None = None
    min_trade_amount: float | None = None
    bid: float | None = None
    ask: float | None = None
    mark: float | None = None
    mark_iv_pct: float | None = None
    underlying_price: float | None = None
    underlying_index: str | None = None
    index_price: float | None = None
    interest_rate: float | None = None
    open_interest: float | None = None
    volume: float | None = None
    volume_usd: float | None = None
    invalid_fields: list[str] | None = None


class DeribitSnapshotRequest(BaseModel):
    """One book's capture: the joined rows, and every name ``get_instruments``
    listed (the coverage rule's witness)."""

    model_config = ConfigDict(extra="forbid")

    rows: list[DeribitOptionRow] = Field(min_length=1)
    listed: list[str] = Field(min_length=1)


class DeribitSnapshotResponse(BaseModel):
    """What the app did with one book. ``rows`` is 0 and ``bronze_path``
    ``None`` unless the dataset was committed. On already-captured,
    ``quarantined``/``expired_dropped`` are 0 and ``quarantine_share`` is
    ``None``: the plan returned before computing them.
    ``quarantine_written`` is ``None`` when nothing was quarantined; ``False``
    means the rows exist only in the app's log, and the script exits 1."""

    dataset: str
    snapshot_date: dt.date
    rows: int
    quarantined: int
    quarantine_key: str | None
    quarantine_written: bool | None
    bronze_path: str | None
    expired_dropped: int
    committed: bool
    already_captured: bool
    previous_partition_exists: bool | None
    quarantine_share: float | None
    #: On already-captured only: the STORED partition's earliest
    #: ``observed_at`` (ms). Inside this body's own range of
    #: ``creation_timestamp_ms`` only if one of this run's attempts landed it
    #: (not necessarily at its minimum: the rows at the body's earliest
    #: millisecond may all have been quarantined or expired); outside it, an
    #: earlier run captured the day. ``None`` otherwise, on a read failure, or
    #: from an older app -- which the script treats as "may be this run's".
    captured_observed_at_ms: int | None = None


class DeribitBookStatus(BaseModel):
    """One book's forward collection. ``missing_days`` (last - first + 1 -
    partitions) is information: a past gap cannot be filled."""

    first_snapshot_date: dt.date | None
    last_snapshot_date: dt.date | None
    stale_days: int | None
    partitions: int
    missing_days: int | None


class DeribitSnapshotStatus(BaseModel):
    """Keyed by the lowercase book: ``btc``, ``eth``, ``usdc``."""

    books: dict[str, DeribitBookStatus]
