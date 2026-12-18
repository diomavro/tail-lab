// The book router's fetchers (docs/adr/0037's `book`: `hedge-overlay`, both
// `book-plan` routes and `portfolio`), with their response types. The Book's
// three reads moved here in docs/adr/0038 batch 1, the Portfolio's run in
// batch 8. They mirror the backend's pydantic models by hand: api/schemas.py,
// and research/backtest/portfolio.py for the Portfolio's result.

import type { EquityPoint, Verdict } from './client'
import { getJson, postJson } from './http'

/** A plan's inputs as the query string its fetcher sends, every field. The
 *  Book's resources key on it too, so a cached plan is always the answer to
 *  exactly the request that would be sent. */
export function planQuery(params: BookPlanParams | ModelPlanParams): URLSearchParams {
  return new URLSearchParams(Object.entries(params).map(([k, v]) => [k, String(v)]))
}

// ---- Book (GET /api/putlab/hedge-overlay) -- mirrors api/schemas.HedgeOverlayResponse.

export interface OverlayWeightPoint {
  weight: number
  cagr: number
  volatility: number
  max_drawdown: number
  cagr_per_vol: number | null
}

/** Which index leg a per-leg row was computed on: a measured leg (base =
 *  SPY total return + dated fee add-back; conservative = base + SPY's
 *  dividend cash drag) or, in the fallback, one assumed flat yield.
 *  Mirrors research/backtest/index_leg.LegKey. */
export type LegKey =
  | { kind: 'leg'; leg: 'base' | 'conservative' }
  | { kind: 'assumed_yield'; dividend_yield: number }

/** The growth verdict re-run on one index leg. */
export interface OverlayLegRow {
  key: LegKey
  best_weight: number
  margin: number
  outcome: OverlayOutcome
}

export interface DividendSpan {
  start: string
  end: string
  source: 'spy_total_return' | 'spx_price_only' | 'assumed_yield'
  days: number
}

export interface FeeRow {
  effective: string
  annual_fee: number
  citation: string
}

/** What the Book's index leg is made of (index_leg.DividendBasis; renamed
 *  here because DividendBasis already names a roll's q basis above). */
export interface BookDividendBasis {
  source: 'measured' | 'assumed'
  assumed_yield: number | null
  assumed_reason: string | null
  spans: DividendSpan[]
  first_date: string | null
  fee_table_version: string | null
  fees: FeeRow[]
  unextended_gap_days: number
  unextended_reason: 'missed_runs' | 'no_spx_anchor' | null
  conservative_from: string | null
  conservative_reason: string | null
  bill_point_in_time_from: string | null
  snapshot_ids: Record<string, string>
}

/** How much of the book to hold in one program over one window
 *  (hedge_sizing.SizingAnswer). Growth figures and margins are CAGR. */
export interface SizingAnswer {
  /** null: withheld (degraded inputs); 0: the hedge earns no place. */
  recommended_ratio: number | null
  reason: string
  /** w* at the cap of 1 (the backend's own test): 50% is a cap, never half-Kelly. */
  at_cap: boolean
  w_star_grid: number
  w_star: number
  g0: number
  g_star: number
  g_half: number
  half_keeps: number | null
  break_even: number | null
  break_even_status: 'found' | 'beyond_1' | 'none'
  naive_kelly: number | null
  /** Keys: 'base', 'conservative', or 'assumed' in the fallback. */
  margin_by_leg: Record<string, number>
  grid_note: string | null
  halves: { start: string; end: string; w_star: number }[]
  decisive_months: { month: string; w_star_without: number; delta: number }[]
  curve: { weight: number; cagr: number }[]
}

/** holds / fails: the best interior mix beats / trails the better end by more
 *  than 1bp/yr; inconclusive: within 1bp either way. */
export type OverlayOutcome = 'holds' | 'inconclusive' | 'fails'

export interface OverlayWindow {
  key: string
  label: string
  requested_start: string
  requested_end: string
  start: string
  end: string
  clipped: boolean
  years: number
  points: OverlayWeightPoint[]
  best_weight: number
  margin: number
  outcome: OverlayOutcome
  best_weight_risk_adjusted: number | null
  outcome_risk_adjusted: OverlayOutcome | null
  legs: OverlayLegRow[]
  sizing: SizingAnswer
}

export interface ProgramOverlay {
  index_symbol: string
  description: string
  first_date: string
  windows: OverlayWindow[]
  unavailable: Record<string, string>
}

export interface HedgeOverlayResponse {
  cboe_snapshot: string | null
  tiingo_snapshot: string | null
  rates_snapshot: string | null
  code_sha: string
  overlay: {
    as_of: string
    /** The assumed flat yield in the fallback; null when measured. */
    dividend_yield: number | null
    dividend: BookDividendBasis
    weights: number[]
    programs: ProgramOverlay[]
    missing: Record<string, string>
  }
}

export function fetchHedgeOverlay(signal?: AbortSignal): Promise<HedgeOverlayResponse> {
  // A 404 carries the reason (no snapshot, or a snapshot without SPX); http.ts
  // keeps it, so the page never guesses which one it was.
  return getJson<HedgeOverlayResponse>('/api/putlab/hedge-overlay', { signal })
}

// ---- Book plan (GET /api/putlab/book-plan) -- mirrors api/schemas.BookPlanResponse.

export interface PlanArm {
  label: string
  contributed: number
  terminal_wealth: number
  irr: number
  max_drawdown: number
}

export interface PlanWindow {
  start: string
  end: string
  years: number
  hedged: PlanArm
  comparator: PlanArm
  irr_gap: number
  outcome: OverlayOutcome
}

export interface RollingSummary {
  horizon_years: number
  n_starts: number
  first_start: string
  last_start: string
  share_ahead: number
  share_behind: number
  share_inconclusive: number
  median_gap: number
  p10_gap: number
  p90_gap: number
  worst_gap: number
  best_gap: number
}

export interface ComparatorOption {
  key: string
  label: string
  available: boolean
  reason: string | null
}

/** The rolling share re-run on one index leg. */
export interface PlanLegRow {
  key: LegKey
  share_ahead: number
  median_gap: number
}

export interface BookPlanResponse {
  cboe_snapshot: string | null
  rates_snapshot: string | null
  tiingo_snapshot: string | null
  code_sha: string
  plan: {
    as_of: string
    program: string
    hedge_ratio: number
    e0: number
    monthly: number
    horizon_years: number
    /** The assumed flat yield in the fallback; null when measured. */
    dividend_yield: number | null
    dividend: BookDividendBasis
    comparator: string
    comparators: ComparatorOption[]
    window: PlanWindow | null
    rolling: RollingSummary | null
    legs: PlanLegRow[]
    refusal: string | null
  }
}

export interface BookPlanParams {
  program: string
  hedge_ratio: number
  e0: number
  monthly: number
  comparator: string
  horizon_years: number
}

export function fetchBookPlan(params: BookPlanParams, signal?: AbortSignal): Promise<BookPlanResponse> {
  return getJson<BookPlanResponse>('/api/putlab/book-plan', { query: planQuery(params), signal })
}

// ---- Book model plan (GET /api/putlab/book-plan/model) -- mirrors api/schemas.ModelPlanResponse.

export interface ModelPlanResponse {
  cboe_snapshot: string | null
  vix_snapshot: string | null
  code_sha: string
  plan: {
    as_of: string
    accounting: string
    moneyness_pct: number
    e0: number
    monthly: number
    put_share: number
    horizon_years: number
    dividend_yield: number
    accuracy: {
      moneyness_pct: number
      vol_gap: number
      calm_ratio: number
      stress_ratio: number
      statement: string
    }
    window: PlanWindow | null
    rolling: RollingSummary | null
    refusal: string | null
  }
}

export interface ModelPlanParams {
  moneyness_pct: number
  e0: number
  monthly: number
  put_share: number
  horizon_years: number
}

export function fetchModelPlan(params: ModelPlanParams, signal?: AbortSignal): Promise<ModelPlanResponse> {
  return getJson<ModelPlanResponse>('/api/putlab/book-plan/model', { query: planQuery(params), signal })
}

// ---- Portfolio (POST /api/putlab/portfolio) -- mirrors api/schemas.PortfolioRequest
// and research/backtest/portfolio.PortfolioResult.

export interface PortfolioLeg {
  asset: string
  moneyness_pct: number
  tenor_weeks: number
  weight: number
}

/** The POST body. The schema's optional `as_of` is never sent: the server
 *  resolves the date itself (docs/adr/0038, point-in-time rules). */
export interface PortfolioRequest {
  legs: PortfolioLeg[]
  notional: number
  years: number
}

export interface PortfolioLegResult {
  asset: string
  name: string
  weight: number
  total_premium: number
  net_pnl: number
  roi_on_premium: number
  annualized_return: number
  verdict: Verdict
  n_cycles: number
}

export interface PortfolioResponse {
  as_of: string
  notional: number
  lookback_years: number
  total_premium: number
  total_payoff: number
  net_pnl: number
  roi_on_premium: number
  annualized_return: number
  combined_max_drawdown: number
  sum_individual_max_drawdown: number
  verdict: Verdict
  legs: PortfolioLegResult[]
  equity_curve: EquityPoint[]
  snapshot_ids: string[]
}

export function fetchPortfolio(body: PortfolioRequest, signal?: AbortSignal): Promise<PortfolioResponse> {
  return postJson<PortfolioResponse>('/api/putlab/portfolio', body, { signal })
}
