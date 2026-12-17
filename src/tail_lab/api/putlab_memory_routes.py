"""Hypothesis-memory routes for the Put Lab (``docs/adr/0015``).

- ``POST /api/putlab/memory/record`` — token-gated (the daily agent's write
  path; the agent has no lake credentials, so it records through the live app
  exactly as it pulls feedback). Computes the authoritative regime verdict
  server-side and records each per-regime outcome, so the agent can't fabricate
  a verdict — it only asks "record what this rule actually did."
- ``GET /api/putlab/memory`` — public read: the stored prior art for a rule
  priced with measured dividends (aggregate verdict + every per-regime outcome,
  with ``run_count``; empty ``outcomes`` when no measured run was recorded),
  plus a separate ``legacy`` section for the same rule priced without dividends.
  Memory is addressed by hash only, so this is the one read path that keeps the
  pre-dividend records reachable.

The write is gated by ``api/auth.py``'s ``RequireToken``, as ``feedback_routes``
is (unset -> 404, wrong -> 401, constant-time compare); it reuses
``feedback_token`` since a single operator holds one token for both write
paths.
"""

from __future__ import annotations

import logging
from functools import partial
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from tail_lab.api.auth import RequireToken
from tail_lab.api.deps import AsOfDep, LakeStoreDep, MemoryDep
from tail_lab.api.schemas import (
    MemoryPriorArt,
    MemoryPriorArtSection,
    MemoryRecordResponse,
    RecordedRegime,
)
from tail_lab.config import get_settings
from tail_lab.contracts.hypothesis import rule_spec_for
from tail_lab.contracts.ohlcv import dataset_id
from tail_lab.observability import log_event
from tail_lab.research.backtest.quote_fills import panel_snapshot_id
from tail_lab.research.backtest.regime_verdict import compute_regime_verdict
from tail_lab.research.backtest.strike_rule import ByMoneyness

router = APIRouter()
logger = logging.getLogger("tail_lab.api.putlab.memory")

#: Fixed notional for recorded verdicts — the verdict (regime_only/confirmed)
#: is scale-invariant, so a canonical budget keeps one rule_hash per
#: asset/strike/tenor/lookback regardless of position size.
RECORD_NOTIONAL = 1000.0


#: The rule's parameters, shared by the write and the read. ``asset`` is not
#: ``AssetQuery``: it is hashed as given into the rule's memory address, and
#: lower-casing it would move an existing record.
_Asset = Annotated[str, Query(description="Underlying ticker, e.g. spy.")]
_Moneyness = Annotated[float, Query(gt=0, lt=100)]
_TenorWeeks = Annotated[float, Query(gt=0, le=52)]
_Years = Annotated[float, Query(gt=0, le=20)]


@router.post("/api/putlab/memory/record", dependencies=[RequireToken])
def record_verdict(
    asset: _Asset,
    moneyness_pct: _Moneyness,
    tenor_weeks: _TenorWeeks,
    years: _Years,
    resolved: AsOfDep,
    store: LakeStoreDep,
    memory: MemoryDep,
) -> MemoryRecordResponse:
    try:
        verdict = compute_regime_verdict(
            store,
            asset=asset,
            as_of=resolved,
            notional=RECORD_NOTIONAL,
            # Memory records moneyness rules only (docs/adr/0029).
            rule=ByMoneyness(moneyness_pct),
            tenor_weeks=tenor_weeks,
            years=years,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    # The verdict's own spec: its dividend basis is the run's, so a run that
    # priced any roll at an unknown q = 0 is stored under the "none" hash.
    spec = verdict.rule_spec
    if spec is None:  # a moneyness verdict always carries its spec
        raise RuntimeError("regime verdict for a moneyness rule came back without a RuleSpec")
    # run_id ties this recording to the exact data version it saw (§f provenance).
    try:
        ohlcv_snap = store.bronze_snapshot_id(dataset_id(asset), resolved)
    except LookupError:
        ohlcv_snap = "unknown"
    # ...and the dividend basis: a re-record after a new Tiingo snapshot priced
    # with a different q, so it is a different run.
    run_id = f"{resolved.isoformat()}#{ohlcv_snap}#{verdict.dividend_snapshot or 'no-dividends'}"
    # ...and the optionsDX panel, where the price path's prehistory came from it.
    panel_snap = panel_snapshot_id(store, asset, resolved)
    if panel_snap is not None:
        run_id = f"{run_id}#{panel_snap}"

    recorded: list[RecordedRegime] = []
    for sl in verdict.slices:
        outcome = memory.record(
            spec,
            sl.regime,
            roi_on_premium=sl.roi_on_premium,
            n_cycles=sl.n_cycles,
            hit_rate=sl.hit_rate,
            biggest_payoff_mult=sl.biggest_payoff_mult,
            run_id=run_id,
        )
        recorded.append(RecordedRegime(regime=sl.regime, run_count=outcome.run_count))

    log_event(
        logger,
        "putlab.memory.record",
        asset=asset,
        as_of=resolved,
        moneyness_pct=moneyness_pct,
        tenor_weeks=tenor_weeks,
        years=years,
        rule_hash=spec.rule_hash(),
        dividends=spec.dividends,
        ohlcv_snapshot=ohlcv_snap,
        dividend_snapshot=verdict.dividend_snapshot,
        code_sha=get_settings().code_sha,
        verdict=verdict.verdict,
        n_recorded=len(recorded),
    )
    return MemoryRecordResponse(
        rule_hash=spec.rule_hash(), verdict=verdict.verdict, recorded=recorded
    )


@router.get("/api/putlab/memory")
def prior_art(
    asset: _Asset,
    moneyness_pct: _Moneyness,
    tenor_weeks: _TenorWeeks,
    years: _Years,
    memory: MemoryDep,
) -> MemoryPriorArt:
    spec_for = partial(
        rule_spec_for,
        asset=asset,
        moneyness_pct=moneyness_pct,
        tenor_weeks=tenor_weeks,
        years=years,
    )
    measured = spec_for(q_source="measured").rule_hash()
    legacy = spec_for(q_source=None).rule_hash()
    legacy_outcomes = memory.outcomes_for_rule(legacy)
    return MemoryPriorArt(
        rule_hash=measured,
        verdict=memory.verdict_for_rule(measured),
        outcomes=memory.outcomes_for_rule(measured),
        legacy=MemoryPriorArtSection(
            rule_hash=legacy,
            verdict=memory.verdict_for_rule(legacy),
            outcomes=legacy_outcomes,
            note="priced without dividends (q = 0)",
        )
        if legacy_outcomes
        else None,
    )
