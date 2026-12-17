// The Surface tab's two reads (docs/adr/0038 batch 5), with their response
// types: the Paretan Surface and the Smile. They mirror ADR 0037's `surface`
// router, which is the Surface and `vol-surface`; today the first is served by
// api/putlab_routes.py (its model api/schemas.SurfaceResponse) and the second
// by api/vol_surface_routes.py (research/vol_surface/read.VolSurface), by hand.

import { getJson } from './http'

// ---- Surface (GET /api/putlab/surface) -- mirrors api/schemas.SurfaceResponse.
// Every fit and ceiling that can refuse carries a `refusal` string beside a null
// number; the view renders that as the word REFUSED, never as a blank or a zero.

export interface SurfaceAnchorQuote {
  underlying: string
  quote_date: string
  expiration: string
  spot: number
  strike: number
  price: number
  bid: number
  ask: number
}

export interface SurfaceImpliedFit {
  anchor: SurfaceAnchorQuote
  alpha: number | null
  rmse_log_price: number | null
  n_strikes: number
  strike_span: number
  refusal: string | null
}

export interface SurfaceSmile {
  slope: number | null
  std_error: number | null
  strikes: number[]
  refusal: string | null
}

export interface SurfaceCeiling {
  anchor: SurfaceAnchorQuote
  alpha: number | null
  market_slope: number | null
  refusal: string | null
}

export interface SurfaceAnchorReading {
  strike: number
  fit: SurfaceImpliedFit | null
  refusal: string | null
  smile: SurfaceSmile | null
  ceiling: SurfaceCeiling | null
  ceiling_reason: string | null
}

export interface SurfaceRung {
  strike: number
  bid: number | null
  ask: number | null
  paretan_price: number
  market_price: number | null
  black_scholes_price: number | null
  paretan_iv: number | null
  market_iv: number | null
  iv_ratio: number | null
}

export interface SurfaceSurvivalCurve {
  points: [number, number][]
}

export interface SurfaceLogBasis {
  alpha: number | null
  k: number | null
  refusal: string | null
  note: string
}

export interface SurfaceRealised {
  horizon_days: number
  alpha: number | null
  standard_error: number | null
  plateau_k: number | null
  onset: number | null
  n_beyond: number
  is_flat: boolean | null
  refusal: string | null
  log_basis: SurfaceLogBasis
  survival_gross: SurfaceSurvivalCurve | null
  survival_loss: SurfaceSurvivalCurve | null
}

export interface SurfaceReading {
  underlying: string
  quote_date: string
  expiration: string
  t_days: number
  spot: number
  moneyness_pct: number
  parameterisation: string
  r: number
  q: number
  /** Where q came from: a measured-yield source, or 'assumed' (flat index-like fallback). */
  q_source: string
  rate_note: string
  anchor_iv: number | null
  lambda_guard_ok: boolean | null
  anchors: {
    readings: SurfaceAnchorReading[]
    dispersion: number | null
    dispersion_reason: string | null
  }
  ladder: SurfaceRung[]
  ladder_reason: string | null
  realised: SurfaceRealised | null
  realised_reason: string | null
  alpha_gap: number | null
  alpha_gap_reason: string | null
}

export interface SurfaceResponse {
  asset: string
  as_of: string
  chain_snapshot: string | null
  ohlcv_snapshot: string | null
  code_sha: string
  surface: SurfaceReading
}

export function fetchSurface(
  params: { asset: string; moneyness_pct: number; tenor_days: number },
  signal?: AbortSignal,
): Promise<SurfaceResponse> {
  const query = new URLSearchParams({
    asset: params.asset,
    moneyness_pct: String(params.moneyness_pct),
    tenor_days: String(params.tenor_days),
  })
  return getJson<SurfaceResponse>('/api/putlab/surface', { query, signal })
}

// ---- Smile (GET /api/putlab/vol-surface) -- mirrors research/vol_surface/read.VolSurface.

export interface SmilePoint {
  k: number
  iv: number
  right: 'P' | 'C'
}

export interface SviParams {
  a: number
  b: number
  rho: number
  m: number
  sigma: number
}

export interface SmileSlice {
  expiration: string
  t_years: number
  forward: number
  forward_source: 'parity' | 'carry' | 'carry_q0'
  parity_refusal: string | null
  points: SmilePoint[]
  fit: 'svi' | 'one_wing_quadratic' | null
  svi: SviParams | null
  rmse_vol_points: number | null
  atm_vol: number | null
  atm_skew: number | null
  atm_curvature: number | null
  risk_reversal_25: number | null
  butterfly_ok: boolean | null
  butterfly_min_g: number | null
  butterfly_n_invalid: number | null
  lee_ok: boolean | null
  refusal: string | null
}

export interface VolSurfaceResponse {
  symbol: string
  as_of: string
  session: string | null
  spot: number | null
  r: number
  q: number
  q_source: string
  two_wing: boolean
  one_wing_reason: string | null
  slices: SmileSlice[]
  calendar_violations: [number, number][]
  refusal: string | null
}

export function fetchVolSurface(symbol: string, signal?: AbortSignal): Promise<VolSurfaceResponse> {
  return getJson<VolSurfaceResponse>('/api/putlab/vol-surface', { query: new URLSearchParams({ symbol }), signal })
}
