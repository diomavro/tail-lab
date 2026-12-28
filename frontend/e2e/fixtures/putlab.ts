// Deterministic stand-in payloads for every Put Lab endpoint, shaped exactly
// like src/api/client.ts (which in turn mirrors src/tail_lab/api/schemas.py).
//
// These exist so the UI suite can assert on *behaviour* -- which band a sweep
// cell lands in, whether a tape marker is drawn, which bake-off branch renders
// -- without a lake, a network, or a server-side backtest per screened name. Every number here
// is invented; the shapes and the relationships between fields are not.
//
// The values are chosen to exercise the edges the redesign changed:
//   * cycles include a roll with 0 < payoff < notional, so a marker filtered on
//     `payoff > 0` disagrees with hit_rate and the test can catch it;
//   * sweep cells span all three bands (loss / under-benchmark / beat);
//   * metric-screen has a beats-baseline and a nobody-beats-baseline variant.

import type {
  AccuracyResponse,
  CadenceResponse,
  DataQualityResponse,
  EquityPoint,
  MetricScreenComparison,
  PricePoint,
  PutBacktestCycle,
  PutBacktestResponse,
  PutLabLeaderboardResponse,
  RegimeTimelineView,
  RegimeVerdictResponse,
  SweepResponse,
  UniverseMember,
  VixStretchResponse,
  StrikePreview,
} from '../../src/api/client'
import type { PortfolioResponse } from '../../src/api/book'
import type { SurfaceResponse } from '../../src/api/surface'

export const NOTIONAL = 1000

const day = 86_400_000
const START = Date.parse('2022-01-03T00:00:00Z')
const iso = (t: number) => new Date(t).toISOString().slice(0, 10)

// A gently exponential underlying so the tape's log price axis has something to
// be right about: a linear axis flattens a multi-year single-name path.
export const PRICE_PATH: PricePoint[] = Array.from({ length: 240 }, (_, i) => ({
  date: iso(START + i * 6 * day),
  price: Number((320 * Math.exp(0.0022 * i) * (1 + 0.05 * Math.sin(i / 7))).toFixed(2)),
}))

// Standard normal CDF (Abramowitz-Stegun 7.1.26, |error| < 1.5e-7) -- enough
// to keep the fixtures' deltas coherent with their own inputs.
function normCdf(x: number): number {
  const t = 1 / (1 + 0.3275911 * (Math.abs(x) / Math.SQRT2))
  const y =
    1 - ((((1.061405429 * t - 1.453152027) * t + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t *
      Math.exp(-(x * x) / 2)
  return x >= 0 ? (1 + y) / 2 : (1 - y) / 2
}

/** The platform's put delta: -e^{-qT} N(-d1) (dividend-adjusted spot delta). */
export function putDelta(S: number, K: number, sigma: number, T: number, r: number, q: number): number {
  const d1 = (Math.log(S / K) + (r - q + (sigma * sigma) / 2) * T) / (sigma * Math.sqrt(T))
  return -Math.exp(-q * T) * normCdf(-d1)
}

/** Black-Scholes put, as research/option_pricer.py prices it -- the reader's check. */
export function bsPut(S: number, K: number, T: number, r: number, sigma: number, q: number): number {
  const d1 = (Math.log(S / K) + (r - q + (sigma * sigma) / 2) * T) / (sigma * Math.sqrt(T))
  const d2 = d1 - sigma * Math.sqrt(T)
  return K * Math.exp(-r * T) * normCdf(-d2) - S * Math.exp(-q * T) * normCdf(-d1)
}

// Entry brokerage as research/backtest/brokerage.py:roll_cost charges it: the
// commission per real (100-share) contract plus a half-spread on the budget, at
// brokerage.py's SPREAD_BASE_FRAC floor (a real 4-week 5% put pays more).
const COMMISSION_PER_CONTRACT = 0.65
const HALF_SPREAD_FRAC = 0.01
const rollCost = (shares: number) =>
  Number((COMMISSION_PER_CONTRACT * (shares / 100) + HALF_SPREAD_FRAC * NOTIONAL).toFixed(2))

// 12 rolls, shaped as put_roll.py builds them: `contracts` is `budget / premium`
// SHARES (never rounded, so the puts cost exactly the budget), `cost` is the
// entry brokerage charged on top, and `net = payoff - budget - cost`.
export const CYCLES: PutBacktestCycle[] = Array.from({ length: 12 }, (_, i) => {
  const spot = Number(PRICE_PATH[i * 18]!.price.toFixed(2))
  const strike = Number((spot * 0.95).toFixed(2))
  // roll 3 pays 420 -- real intrinsic value, but under the 1000 budget, so it is
  // NOT a hit; rolls 6 and 9 clear the budget and are.
  const payoff = i === 3 ? 420 : i === 6 ? 2600 : i === 9 ? 3200 : 0
  const premium = i === 11 ? 10.28 : Number((8.2 + i * 0.11).toFixed(2))
  const contracts = NOTIONAL / premium
  const cost = rollCost(contracts)
  // Roll 11's vol is solved so its 10.28 premium IS the Black-Scholes price of
  // its displayed inputs (the Workspace prints them for a reader to check).
  const sigma = i === 11 ? 0.38245 : Number((0.17 + i * 0.004).toFixed(4))
  return {
    entry_date: iso(START + i * 108 * day),
    expiry_date: iso(START + (i * 108 + 28) * day),
    spot,
    strike,
    sigma,
    // SPY's measured yield (~1.3%), read at each entry.
    q: 0.01307,
    q_source: 'measured',
    t_years: 20 / 252,
    premium_floored: false,
    // A 5% rule: the distance is fixed and the delta is what moves.
    entry_moneyness_pct: Number(((1 - strike / spot) * 100).toFixed(4)),
    entry_delta: putDelta(spot, strike, sigma, 20 / 252, 0.0421, 0.01307),
    premium,
    contracts,
    cost,
    payoff,
    net: Number((payoff - NOTIONAL - cost).toFixed(2)),
  }
})

const TOTAL_PAYOFF = CYCLES.reduce((s, c) => s + c.payoff, 0) // 6220
const TOTAL_PREMIUM = CYCLES.length * NOTIONAL // 12000
const TOTAL_BROKERAGE = Number(CYCLES.reduce((s, c) => s + c.cost, 0).toFixed(2))
const NET_PNL = TOTAL_PAYOFF - TOTAL_PREMIUM - TOTAL_BROKERAGE

const MTM_CURVE: EquityPoint[] = PRICE_PATH.map((p, i) => ({
  date: p.date,
  cum_pnl: Number((-52 * i + (i > 108 ? 2600 : 0) + (i > 162 ? 3200 : 0)).toFixed(2)),
}))

export const BACKTEST: PutBacktestResponse = {
  asset: 'spy',
  as_of: '2026-08-21',
  notional: NOTIONAL,
  moneyness_pct: 5,
  strike_rule: 'moneyness',
  target_delta: null,
  beyond_model_depth_share: 0,
  tenor_weeks: 4,
  lookback_years: 4,
  rate: 0.0421,
  spot: 512.4,
  n_cycles: CYCLES.length,
  total_premium: TOTAL_PREMIUM,
  total_payoff: TOTAL_PAYOFF,
  total_brokerage: TOTAL_BROKERAGE,
  net_pnl: NET_PNL,
  roi_on_premium: -0.4817,
  annualized_return: -0.1554,
  // The hedge loses to the plain long, so the hero spread is negative -- the
  // ordinary case for a tail hedge, and the one the copy has to survive.
  benchmark_annualized: 0.1132,
  priced_from: 'model',
  q_source: 'measured',
  dividend_snapshot: 'tiingo_eod@2026-08-15#3c9a1f0e5d7b2a64',
  // SPY is its own benchmark, so its prices are cited once, then the yields.
  snapshot_ids: ['ohlcv_spy@2026-08-21#7d41c09a2e6b5f13', 'tiingo_eod@2026-08-15#3c9a1f0e5d7b2a64'],
  code_sha: 'ws12345abcdef',
  // The latest roll's yield, laid out to be redone by hand at that roll's
  // entry (2025-04-05, spot 494.40), from the four payments before it:
  // q = -ln(1 - 6.42 / 494.40) = 0.01307.
  dividend_basis: {
    date: CYCLES[11]!.entry_date,
    q: 0.01307,
    source: 'measured',
    age_days: 0,
    close: CYCLES[11]!.spot,
    annual: 6.42,
    per_year: 4,
    payments: [
      { ex_date: '2024-06-21', cash: 1.6, adjusted: 1.6 },
      { ex_date: '2024-09-20', cash: 1.75, adjusted: 1.75 },
      { ex_date: '2024-12-20', cash: 1.53, adjusted: 1.53 },
      { ex_date: '2025-03-21', cash: 1.54, adjusted: 1.54 },
    ],
  },
  hit_rate: 2 / 12,
  biggest_payoff_mult: 3.2,
  worst_bleed_streak: 7,
  sharpe_ratio: -0.42,
  // The first points annualize a sub-year ROI and so can reach thousands of
  // percent -- +4,180%/yr here. Real data always does this, and a pane that
  // scales to it flattens every later point onto the axis.
  annualized_so_far: PRICE_PATH.filter((_, i) => i % 12 === 0 && i > 0).map((p, i) => ({
    date: p.date,
    annualized: i === 0 ? 41.8 : i === 1 ? 6.2 : Number((-0.62 + i * 0.024).toFixed(4)),
  })),
  equity_curve: CYCLES.map((c, i) => ({
    date: c.expiry_date,
    cum_pnl: CYCLES.slice(0, i + 1).reduce((s, x) => s + x.net, 0),
  })),
  mtm_curve: MTM_CURVE,
  price_path: PRICE_PATH,
  cycles: CYCLES,
}

// Strikes 5/10/15/20 x tenors 1/4/12. Benchmark is +11.32%/yr, so:
//   negative            -> loss band
//   0 <= ann < 0.1132   -> under band
//   ann >= 0.1132       -> beat band
// At least one cell of each, and the default cell (5% / 4wk) is a loss.
// 15% and 20% sit past MODEL_PRICED_MAX_MONEYNESS_PCT on purpose: those are
// the cells the grid must show and the argmax must refuse.
const SWEEP_GRID: [number, number, number][] = [
  [5, 1, -0.212],
  [5, 4, -0.1554],
  [5, 12, -0.081],
  [10, 1, -0.146],
  [10, 4, 0.042],
  [10, 12, 0.098],
  [15, 1, 0.061],
  [15, 4, 0.187],
  [15, 12, 0.244],
  [20, 1, -1],
  [20, 4, 0.126],
  [20, 12, 0.309],
  // Out to 11 columns, as the real grid is, so a phone has to fit them.
  [25, 1, 0.3],
  [25, 4, 0.35],
  [25, 12, 0.4],
  [30, 1, 0.2],
  [30, 4, 0.3],
  [30, 12, 0.45],
  [35, 1, 0.1],
  [35, 4, 0.25],
  [35, 12, 0.5],
  [40, 1, -1],
  [40, 4, 0.2],
  [40, 12, 0.5],
  [45, 1, 0.05],
  [45, 4, 0.2],
  [45, 12, 0.4],
  [50, 1, 0.0],
  [50, 4, 0.1],
  [50, 12, 0.3],
  [55, 1, 0.02],
  [55, 4, 0.1],
  [55, 12, 0.35],
]

/** Mirrors research/backtest/sweep.py's MODEL_PRICED_MAX_MONEYNESS_PCT. */
export const MODEL_PRICED_MAX = 10

export const SWEEP: SweepResponse = {
  asset: 'spy',
  as_of: '2026-08-21',
  notional: NOTIONAL,
  lookback_years: 4,
  cells: SWEEP_GRID.map(([m, t, ann]) => ({
    moneyness_pct: m,
    tenor_weeks: t,
    annualized_return: ann,
    roi_on_premium: Number((ann * 3.1).toFixed(4)),
    n_cycles: Math.round((52 * 4) / t),
  })),
  benchmark_symbol: 'SPY',
  benchmark_annualized: 0.1132,
  benchmark_total: 0.537,
  model_priced_max_moneyness_pct: MODEL_PRICED_MAX,
}

export const ACCURACY: AccuracyResponse = {
  asset: 'spy',
  as_of: '2026-08-21',
  years: 4,
  window_start: '2022-08-21',
  model: {
    expected_optimism: 0.0134,
    applicability: 'direct',
    reference: 'PPUT',
    regime_mix: [
      { regime: 'calm', n_days: 612, share: 0.61 },
      { regime: 'elevated', n_days: 291, share: 0.29 },
      { regime: 'crisis', n_days: 100, share: 0.1 },
    ],
    // Residuals FLIP SIGN across regimes -- MODEL_RESIDUAL.md's headline
    // finding. A monotonic calm->crisis ramp would get this backwards.
    residual_by_regime: { calm: 0.0219, elevated: 0.0087, crisis: -0.0146 },
    basis: 'Measured against Cboe PPUT over 2022-08-21 to 2026-08-21.',
    caveat: 'Measured on a 5% OOM monthly program; read it as indicative away from that strike.',
  },
  benchmarks: [
    { index_symbol: 'PPUT', label: 'Cboe S&P 500 5% Put Protection', total_return: 0.318, annualized: 0.0712 },
    { index_symbol: 'PPUT3M', label: 'Cboe S&P 500 3-Month Put Protection', total_return: 0.264, annualized: 0.0601 },
  ],
  data_quality_flags: 0,
  data_quality_note: 'No bad ticks or stale runs in 1003 bars of SPY data.',
  assumptions: [
    { name: 'Pricing', value: 'Black–Scholes, trailing 30d realized vol as IV proxy', leverage: 'understates crisis premiums' },
    { name: 'Brokerage', value: '$0.65 per contract', leverage: 'small at this size' },
    { name: 'Fill', value: 'mid, no slippage', leverage: 'optimistic in a dislocation' },
  ],
  // The partial-coverage case on purpose: real quotes exist for SPY and the
  // window is only half covered by them, which is the state the panel most
  // has to get right. A fixture showing "complete" would let a regression that
  // drops the gap warning pass unnoticed.
  quote_coverage: {
    priced_from: 'model',
    real_quotes_available: true,
    window_months: 49,
    months_present: 16,
    months_missing: 33,
    complete: false,
    panel_first_month: '201001',
    panel_last_month: '202312',
    note:
      'Real quotes for this name are 33 of the 49 months in this window MISSING. ' +
      'The figures on screen do NOT use them either way — the roll engine still ' +
      'prices every leg with Black-Scholes at a flat volatility (docs/adr/0004). ' +
      'Holding the data is not the same as using it.',
  },
}

export const CADENCE: CadenceResponse = {
  symbol: 'spy',
  cadence: 'weekly',
  avg_gap_days: 3.4,
  label: 'Weekly expiries',
  detail: 'SPY lists weeklies; a 4-week tenor lands on a real expiry every roll.',
}

export const DATA_QUALITY: DataQualityResponse = {
  asset: 'spy',
  as_of: '2026-08-21',
  n_bars: 1003,
  n_suspicious: 0,
  flags: [],
}

export const UNIVERSE: UniverseMember[] = [
  ['SPY', 'S&P 500', 'Broad US large cap'],
  ['QQQ', 'Nasdaq-100', 'US mega-cap tech'],
  ['IWM', 'Russell 2000', 'US small cap'],
  ['TSLA', 'Tesla', 'High-beta single name'],
  ['GLD', 'Gold', 'Metals'],
  ['EEM', 'Emerging Markets', 'EM equity'],
  ['XLF', 'Financials', 'US bank complex'],
].map(([symbol, name, label]) => ({
  symbol: symbol!,
  name: name!,
  cadence: 'weekly' as const,
  avg_gap_days: 3.4,
  label: label!,
  detail: `${symbol} lists weekly expiries.`,
}))

// `fragility_score` is a fractional rank in 0..1, exactly as
// research/backtest/ranking.py serves it -- NOT a 0-100 score. Ranked so the
// strip's top three are TSLA / IWM / XLF, and each advertises a
// DIFFERENT best cell from the currently-selected 5% / 4wk -- which is what
// makes "clicking a row lands on the cell it advertised" testable.
export const LEADERBOARD: PutLabLeaderboardResponse = {
  as_of: '2026-08-21',
  moneyness_pct: 5,
  tenor_weeks: 4,
  lookback_years: 4,
  notional: NOTIONAL,
  ranked: [
    ['tsla', 'Tesla', 0.884, 412.6, 1.62, -0.94, 4.1, 1.44, 1.31, 0.244, 10, 12, 'confirmed'],
    ['iwm', 'Russell 2000', 0.712, 214.8, 1.28, -0.61, 3.2, 1.19, 1.12, 0.118, 10, 4, 'regime_only'],
    ['xlf', 'Financials', 0.639, 48.2, 1.14, -0.44, 2.9, 1.06, 1.03, 0.061, 8, 12, 'regime_only'],
    ['eem', 'Emerging Markets', 0.551, 41.9, 0.98, -0.29, 2.6, 0.94, 0.97, -0.022, 5, 4, 'failed'],
    ['qqq', 'Nasdaq-100', 0.487, 468.1, 1.09, -0.18, 3.4, 1.02, 1.05, -0.048, 6, 12, 'failed'],
    ['spy', 'S&P 500', 0.402, 512.4, 1.0, -0.12, 3.6, 1.0, 1.0, -0.081, 5, 12, 'failed'],
    ['gld', 'Gold', 0.125, 198.3, -0.21, 0.34, 2.1, -0.18, 0.31, 0.312, 5, 1, 'confirmed'],
  ].map((r) => {
    const [asset, name, frag, spot, dnBeta, coSkew, coKurt, tailBeta, dnCap, bestAnn, bestM, bestT, verdict] =
      r as [string, string, number, number, number, number, number, number, number, number, number, number, string]
    return {
      asset,
      name,
      spot,
      downside_beta: dnBeta,
      co_skewness: coSkew,
      co_kurtosis: coKurt,
      tail_beta: tailBeta,
      downside_capture: dnCap,
      // Not a fixture column of its own -- derived from `frag` like the other
      // fields below, more negative for the more-fragile names (vol_beta is
      // fragile-when-low, same convention as co_skewness).
      vol_beta: Number((-(0.5 + frag * 3)).toFixed(2)),
      fragility_score: frag,
      roi_on_premium: bestAnn * 2.8,
      annualized_return: bestAnn - 0.03,
      // IWM's screened cell failed where its best cell paid in one regime, so a
      // table that printed the best verdict in the screened group is caught.
      verdict: (asset === 'iwm' ? 'failed' : verdict) as RegimeVerdictResponse['verdict'],
      hit_rate: 0.08 + frag / 9,
      biggest_payoff_mult: 1 + frag * 4,
      n_cycles: 52,
      // The screen never passes real quotes in today (AGENT_TODO.md, "the
      // ranked screen is still model-priced"), so every row is "model".
      priced_from: 'model',
      // The model ratio rises as realised vol falls, so calm GLD scores best
      // on it; at the ask it does not. EEM is not in the collected chain.
      convexity_ratio: Number((2 + (1 - frag) * 9).toFixed(2)),
      market_convexity_ratio: asset === 'eem' ? null : Number((0.6 + frag * 2).toFixed(2)),
      // EEM has no measured dividends here, so its row says it priced at q = 0.
      q_source: asset === 'eem' ? ('none' as const) : ('measured' as const),
      best_annualized: bestAnn,
      best_moneyness_pct: bestM,
      best_tenor_weeks: bestT,
      // Every best_* field below is measured at (bestM, bestT) -- the same
      // cell -- which is what the strip's best-return order ranks on.
      // Not one factor for every row: QQQ's differs, so a loss shade scaled
      // from this column instead of best_annualized reads differently.
      best_roi_on_premium: Number((bestAnn * (asset === 'qqq' ? 4.2 : 3.4)).toFixed(4)),
      best_hit_rate: Number((0.06 + frag / 7).toFixed(4)),
      best_biggest_payoff_mult: Number((1.4 + frag * 5).toFixed(2)),
      best_n_cycles: Math.round((52 * 4) / bestT),
      best_verdict: verdict as RegimeVerdictResponse['verdict'],
      // The best cell's own dividend basis. Deliberately NOT the screened
      // cell's on two rows, both ways round, so a view that reads the wrong
      // one is caught: EEM's best cell is measured though its screened cell
      // is not, and XLF's best cell priced at q = 0 though its screened one did not.
      best_q_source: asset === 'eem' ? ('measured' as const) : asset === 'xlf' ? ('none' as const) : ('measured' as const),
      best_priced_from: 'model' as const,
    }
  }),
  snapshot_ids: ['vix@2026-08-21', 'ohlcv_tsla@2026-08-21', 'ohlcv_iwm@2026-08-21'],
  code_sha: 'e2e0000',
  chain_session: '2026-08-21',
  // ranking.FRAGILE_HIGH, as the server serves it.
  fragile_high: {
    downside_beta: true,
    co_skewness: false,
    co_kurtosis: true,
    tail_beta: true,
    downside_capture: true,
    vol_beta: false,
  },
}

const screenEntry = (
  metric: string,
  label: string,
  assets: string[],
  roi: number,
  lift: number,
  spearman: number | null,
  verdict: RegimeVerdictResponse['verdict'],
  pvalue: number | null,
  significantCorrected: boolean,
): MetricScreenComparison['entries'][number] => ({
  metric,
  label,
  top_k_assets: assets,
  roi_on_premium: roi,
  annualized_return: roi / 3.1,
  hit_rate: 0.1 + Math.abs(lift),
  combined_max_drawdown: -4200 - Math.round(lift * 1000),
  verdict,
  regime_slices: [
    { regime: 'calm', n_cycles: 31, total_premium: 31 * NOTIONAL, roi_on_premium: roi - 0.08, paid_off: roi > 0.08, hit_rate: 0.1, biggest_payoff_mult: 6.2 },
    { regime: 'crisis', n_cycles: 7, total_premium: 7 * NOTIONAL, roi_on_premium: roi + 0.31, paid_off: true, hit_rate: 0.43, biggest_payoff_mult: 14.8 },
  ],
  spearman_vs_payoff: spearman,
  spearman_pvalue: pvalue,
  significant_raw: pvalue != null && pvalue < 0.05,
  significant_corrected: significantCorrected,
  lift_vs_baseline: lift,
})

// top_k = 5: the composite wins with real lift above the baseline. Only the
// composite survives Benjamini-Hochberg correction; downside beta clears the
// uncorrected p < 0.05 hurdle alone (the "raw only" tag), which is the exact
// raw-vs-corrected divergence the bake-off's Sig. column exists to show.
export const METRIC_SCREEN_WINNER: MetricScreenComparison = {
  as_of: '2026-08-21',
  moneyness_pct: 5,
  strike_rule: 'moneyness',
  target_delta: null,
  tenor_weeks: 4,
  lookback_years: 4,
  top_k: 5,
  universe_size: 35,
  baseline_roi: -0.241,
  n_floored_legs_excluded: 14,
  n_names_all_floored: 1,
  n_comparisons: 7,
  fdr_alpha: 0.05,
  // Its own provenance, distinct from the leaderboard's (sha, count), so a
  // line that printed the ranking's would be caught.
  snapshot_ids: ['vix@2026-08-21', 'ohlcv_spy@2026-08-21', 'ohlcv_tsla@2026-08-21', 'ohlcv_iwm@2026-08-21'],
  code_sha: 'bk00000',
  entries: [
    screenEntry('fragility_score', 'Composite fragility', ['tsla', 'iwm', 'xlf', 'eem', 'qqq'], -0.225, 0.016, 0.34, 'confirmed', 0.018, true),
    screenEntry('downside_beta', 'Downside beta', ['tsla', 'iwm', 'qqq', 'xlf', 'spy'], -0.238, 0.003, 0.21, 'regime_only', 0.041, false),
    screenEntry('co_skewness', 'Co-skewness', ['tsla', 'eem', 'iwm', 'xlf', 'gld'], -0.262, -0.021, 0.09, 'regime_only', 0.35, false),
    screenEntry('tail_beta', 'Tail beta', ['tsla', 'iwm', 'eem', 'qqq', 'xlf'], -0.271, -0.03, -0.04, 'failed', 0.82, false),
    screenEntry('downside_capture', 'Downside capture', ['tsla', 'xlf', 'iwm', 'eem', 'spy'], -0.289, -0.048, -0.12, 'failed', 0.49, false),
    screenEntry('vol_beta', 'Vol beta', ['tsla', 'iwm', 'xlf', 'qqq', 'eem'], -0.301, -0.06, 0.14, 'regime_only', 0.24, false),
    // Co-kurtosis picks the broad indices -- the index-flattering behaviour
    // MODEL_RESIDUAL.md describes, and why it is excluded from the composite.
    screenEntry('co_kurtosis', 'Co-kurtosis', ['spy', 'iwm', 'qqq', 'eem', 'xlf'], -0.316, -0.075, -0.28, 'failed', 0.06, false),
  ],
}

// top_k = 3: nothing clears the buy-everything baseline, so the honest branch
// of the verdict copy has to render instead.
export const METRIC_SCREEN_NO_WINNER: MetricScreenComparison = {
  ...METRIC_SCREEN_WINNER,
  top_k: 3,
  baseline_roi: -0.198,
  n_floored_legs_excluded: 0,
  n_names_all_floored: 0,
  entries: METRIC_SCREEN_WINNER.entries.map((e) => ({
    ...e,
    top_k_assets: e.top_k_assets.slice(0, 3),
    roi_on_premium: e.roi_on_premium - 0.06,
    lift_vs_baseline: e.roi_on_premium - 0.06 - -0.198,
  })),
}

export const REGIME_VERDICT: RegimeVerdictResponse = {
  asset: 'spy',
  as_of: '2026-08-21',
  rule_hash: 'a91f3c2e',
  priced_from: 'model',
  verdict: 'regime_only',
  slices: [
    { regime: 'calm', n_cycles: 8, total_premium: 8 * NOTIONAL, roi_on_premium: -0.72, paid_off: false, hit_rate: 0.125, biggest_payoff_mult: 1.6 },
    { regime: 'elevated', n_cycles: 3, total_premium: 3 * NOTIONAL, roi_on_premium: -0.19, paid_off: false, hit_rate: 0.33, biggest_payoff_mult: 2.4 },
    { regime: 'crisis', n_cycles: 1, total_premium: NOTIONAL, roi_on_premium: 1.86, paid_off: true, hit_rate: 1, biggest_payoff_mult: 11.3 },
  ],
}

export const REGIMES: RegimeTimelineView = {
  as_of: '2026-08-21',
  current: 'elevated',
  segments: [
    { regime: 'calm', start: '2022-08-22', end: '2023-02-14', n_days: 121 },
    { regime: 'elevated', start: '2023-02-15', end: '2023-06-30', n_days: 96 },
    { regime: 'crisis', start: '2023-07-03', end: '2023-08-18', n_days: 34 },
    { regime: 'calm', start: '2023-08-21', end: '2025-04-04', n_days: 408 },
    { regime: 'elevated', start: '2025-04-07', end: '2026-08-21', n_days: 344 },
  ],
  day_counts: { calm: 529, elevated: 440, crisis: 34 },
}

export const VIX: VixStretchResponse = {
  date: '2026-08-21',
  close: 21.42,
  rolling_mean_20d: 17.86,
  rolling_std_20d: 2.94,
  z_score: 1.21,
}

export const PORTFOLIO: PortfolioResponse = {
  as_of: '2026-08-21',
  notional: 10_000,
  lookback_years: 4,
  total_premium: 48_000,
  total_payoff: 39_400,
  net_pnl: -8_920,
  roi_on_premium: -0.1858,
  annualized_return: -0.0492,
  combined_max_drawdown: -6_240,
  sum_individual_max_drawdown: -9_810,
  verdict: 'regime_only',
  legs: [
    { asset: 'tsla', name: 'Tesla', weight: 0.5, total_premium: 24_000, net_pnl: -2_100, roi_on_premium: -0.0875, annualized_return: -0.0228, verdict: 'confirmed', n_cycles: 48 },
    { asset: 'spy', name: 'S&P 500', weight: 0.5, total_premium: 24_000, net_pnl: -6_820, roi_on_premium: -0.2842, annualized_return: -0.0781, verdict: 'failed', n_cycles: 48 },
  ],
  equity_curve: MTM_CURVE.filter((_, i) => i % 4 === 0),
  snapshot_ids: ['snap_9f21', 'snap_9f22'],
}

// ---- Surface: a fitted payload (SPY) and a payload where every fit refuses (TSLA).
export const SURFACE_FITTED: SurfaceResponse = {
  "asset": "spy",
  "as_of": "2026-10-02",
  "chain_snapshot": "v7",
  "ohlcv_snapshot": "v12",
  "code_sha": "abc1234",
  "surface": {
    "underlying": "SPY",
    "quote_date": "2026-10-02",
    "expiration": "2026-11-01",
    "t_days": 30,
    "spot": 1000.0,
    "moneyness_pct": 7.0,
    "parameterisation": "fixed moneyness: each anchor is the listed strike nearest spot*(1 - m/100); this confounds regime comparisons (docs/PRIOR_ART.md \u00a71)",
    "r": 0.04,
    "q": 0.019,
    "q_source": "assumed",
    "rate_note": "q is an assumed index-like dividend yield (this name's own yield could not be measured) and is WRONG for income names (HYG, TLT); anchor_iv, lambda_guard_ok and the Black-Scholes overlay depend on it",
    "anchor_iv": 0.346693,
    "lambda_guard_ok": true,
    "anchors": {
      "readings": [
        {
          "strike": 930.0,
          "fit": {
            "anchor": {
              "underlying": "SPY",
              "quote_date": "2026-10-02",
              "expiration": "2026-11-01",
              "spot": 1000.0,
              "strike": 930.0,
              "price": 12.5779,
              "bid": 12.3264,
              "ask": 12.8295
            },
            "alpha": 3.0,
            "rmse_log_price": 1.42671e-10,
            "n_strikes": 30,
            "strike_span": 0.15,
            "refusal": null
          },
          "refusal": null,
          "smile": {
            "slope": 1.78736e-20,
            "std_error": 8.89909e-18,
            "strikes": [
              905.0,
              910.0,
              915.0
            ],
            "refusal": null
          },
          "ceiling": {
            "anchor": {
              "underlying": "SPY",
              "quote_date": "2026-10-02",
              "expiration": "2026-11-01",
              "spot": 1000.0,
              "strike": 930.0,
              "price": 12.5779,
              "bid": 12.3264,
              "ask": 12.8295
            },
            "alpha": 2.24212,
            "market_slope": 0.241774,
            "refusal": null
          },
          "ceiling_reason": null
        },
        {
          "strike": 910.0,
          "fit": {
            "anchor": {
              "underlying": "SPY",
              "quote_date": "2026-10-02",
              "expiration": "2026-11-01",
              "spot": 1000.0,
              "strike": 910.0,
              "price": 7.54074,
              "bid": 7.38993,
              "ask": 7.69156
            },
            "alpha": 3.0,
            "rmse_log_price": 9.01716e-11,
            "n_strikes": 30,
            "strike_span": 0.15,
            "refusal": null
          },
          "refusal": null,
          "smile": {
            "slope": 0.0,
            "std_error": 7.74066e-19,
            "strikes": [
              890.0,
              895.0,
              900.0
            ],
            "refusal": null
          },
          "ceiling": {
            "anchor": {
              "underlying": "SPY",
              "quote_date": "2026-10-02",
              "expiration": "2026-11-01",
              "spot": 1000.0,
              "strike": 910.0,
              "price": 7.54074,
              "bid": 7.38993,
              "ask": 7.69156
            },
            "alpha": 2.97177,
            "market_slope": 0.169177,
            "refusal": null
          },
          "ceiling_reason": null
        },
        {
          "strike": 890.0,
          "fit": {
            "anchor": {
              "underlying": "SPY",
              "quote_date": "2026-10-02",
              "expiration": "2026-11-01",
              "spot": 1000.0,
              "strike": 890.0,
              "price": 4.99216,
              "bid": 4.89232,
              "ask": 5.09201
            },
            "alpha": 3.0,
            "rmse_log_price": 7.59845e-11,
            "n_strikes": 30,
            "strike_span": 0.15,
            "refusal": null
          },
          "refusal": null,
          "smile": {
            "slope": 0.0,
            "std_error": 7.74066e-19,
            "strikes": [
              870.0,
              875.0,
              880.0
            ],
            "refusal": null
          },
          "ceiling": {
            "anchor": {
              "underlying": "SPY",
              "quote_date": "2026-10-02",
              "expiration": "2026-11-01",
              "spot": 1000.0,
              "strike": 890.0,
              "price": 4.99216,
              "bid": 4.89232,
              "ask": 5.09201
            },
            "alpha": 3.653,
            "market_slope": 0.121533,
            "refusal": null
          },
          "ceiling_reason": null
        }
      ],
      "dispersion": 3.67597e-10,
      "dispersion_reason": null
    },
    "ladder": [
      {
        "strike": 925.0,
        "bid": 10.7157,
        "ask": 11.153,
        "paretan_price": 10.9344,
        "market_price": 10.9344,
        "black_scholes_price": 11.4108,
        "paretan_iv": 0.340662,
        "market_iv": 0.340662,
        "iv_ratio": 1.0
      },
      {
        "strike": 920.0,
        "bid": 9.39754,
        "ask": 9.78111,
        "paretan_price": 9.58932,
        "market_price": 9.58932,
        "black_scholes_price": 10.3251,
        "paretan_iv": 0.336872,
        "market_iv": 0.336872,
        "iv_ratio": 1.0
      },
      {
        "strike": 915.0,
        "bid": 8.30521,
        "ask": 8.6442,
        "paretan_price": 8.4747,
        "market_price": 8.4747,
        "black_scholes_price": 9.31791,
        "paretan_iv": 0.334798,
        "market_iv": 0.334798,
        "iv_ratio": 1.0
      },
      {
        "strike": 910.0,
        "bid": 7.38993,
        "ask": 7.69156,
        "paretan_price": 7.54074,
        "market_price": 7.54074,
        "black_scholes_price": 8.38617,
        "paretan_iv": 0.334062,
        "market_iv": 0.334062,
        "iv_ratio": 1.0
      },
      {
        "strike": 905.0,
        "bid": 6.61542,
        "ask": 6.88544,
        "paretan_price": 6.75043,
        "market_price": 6.75043,
        "black_scholes_price": 7.52664,
        "paretan_iv": 0.334386,
        "market_iv": 0.334386,
        "iv_ratio": 1.0
      },
      {
        "strike": 900.0,
        "bid": 5.95424,
        "ask": 6.19727,
        "paretan_price": 6.07576,
        "market_price": 6.07576,
        "black_scholes_price": 6.73601,
        "paretan_iv": 0.335562,
        "market_iv": 0.335562,
        "iv_ratio": 1.0
      },
      {
        "strike": 895.0,
        "bid": 5.38534,
        "ask": 5.60515,
        "paretan_price": 5.49525,
        "market_price": 5.49525,
        "black_scholes_price": 6.01091,
        "paretan_iv": 0.337433,
        "market_iv": 0.337433,
        "iv_ratio": 1.0
      },
      {
        "strike": 890.0,
        "bid": 4.89232,
        "ask": 5.09201,
        "paretan_price": 4.99216,
        "market_price": 4.99216,
        "black_scholes_price": 5.34792,
        "paretan_iv": 0.339876,
        "market_iv": 0.339876,
        "iv_ratio": 1.0
      }
    ],
    "ladder_reason": null,
    "realised": {
      "horizon_days": 30,
      "alpha": 2.4,
      "standard_error": 0.3,
      "plateau_k": 40,
      "onset": 0.02,
      "n_beyond": 64,
      "is_flat": true,
      "refusal": null,
      "log_basis": {
        "alpha": null,
        "k": null,
        "refusal": "too few losses (25) for a Hill fit",
        "note": "dismissed -- docs/adr/0026 \u00a75: log returns are not in RV_alpha"
      },
      "survival_gross": {
        "points": [
          [
            0.814326,
            0.983051
          ],
          [
            0.815747,
            0.966102
          ],
          [
            0.824098,
            0.949153
          ],
          [
            0.858428,
            0.932203
          ],
          [
            0.878183,
            0.915254
          ],
          [
            0.882233,
            0.898305
          ],
          [
            0.892698,
            0.881356
          ],
          [
            0.896073,
            0.864407
          ],
          [
            0.902138,
            0.847458
          ],
          [
            0.929206,
            0.830508
          ],
          [
            0.943169,
            0.813559
          ],
          [
            0.950684,
            0.79661
          ],
          [
            0.952778,
            0.779661
          ],
          [
            0.953948,
            0.762712
          ],
          [
            0.954414,
            0.745763
          ],
          [
            0.957781,
            0.728814
          ],
          [
            0.962612,
            0.711864
          ],
          [
            0.974036,
            0.694915
          ],
          [
            0.977578,
            0.677966
          ],
          [
            0.980763,
            0.661017
          ],
          [
            0.984403,
            0.644068
          ],
          [
            0.984588,
            0.627119
          ],
          [
            0.99277,
            0.610169
          ],
          [
            0.996612,
            0.59322
          ],
          [
            0.998845,
            0.576271
          ],
          [
            1.00411,
            0.559322
          ],
          [
            1.00663,
            0.542373
          ],
          [
            1.00816,
            0.525424
          ],
          [
            1.01235,
            0.508475
          ],
          [
            1.02192,
            0.491525
          ],
          [
            1.02303,
            0.474576
          ],
          [
            1.02962,
            0.457627
          ],
          [
            1.03106,
            0.440678
          ],
          [
            1.03514,
            0.423729
          ],
          [
            1.04324,
            0.40678
          ],
          [
            1.04452,
            0.389831
          ],
          [
            1.04604,
            0.372881
          ],
          [
            1.04835,
            0.355932
          ],
          [
            1.04844,
            0.338983
          ],
          [
            1.05455,
            0.322034
          ],
          [
            1.05927,
            0.305085
          ],
          [
            1.05941,
            0.288136
          ],
          [
            1.06025,
            0.271186
          ],
          [
            1.062,
            0.254237
          ],
          [
            1.07329,
            0.237288
          ],
          [
            1.0776,
            0.220339
          ],
          [
            1.07935,
            0.20339
          ],
          [
            1.09025,
            0.186441
          ],
          [
            1.09466,
            0.169492
          ],
          [
            1.09553,
            0.152542
          ],
          [
            1.09685,
            0.135593
          ],
          [
            1.10741,
            0.118644
          ],
          [
            1.11735,
            0.101695
          ],
          [
            1.12058,
            0.0847458
          ],
          [
            1.12158,
            0.0677966
          ],
          [
            1.13351,
            0.0508475
          ],
          [
            1.16194,
            0.0338983
          ],
          [
            1.20497,
            0.0169492
          ],
          [
            1.25342,
            0.0
          ]
        ]
      },
      "survival_loss": {
        "points": [
          [
            0.001,
            0.96
          ],
          [
            0.00125,
            0.768
          ],
          [
            0.0015625,
            0.6144
          ],
          [
            0.001953125,
            0.49152
          ],
          [
            0.00244140625,
            0.393216
          ],
          [
            0.0030517578125,
            0.31457280000000004
          ],
          [
            0.003814697265625,
            0.25165824
          ],
          [
            0.00476837158203125,
            0.20132659199999997
          ],
          [
            0.0059604644775390625,
            0.1610612736
          ],
          [
            0.007450580596923828,
            0.12884901888
          ],
          [
            0.009313225746154785,
            0.103079215104
          ],
          [
            0.011641532182693481,
            0.0824633720832
          ],
          [
            0.014551915228366852,
            0.06597069766656
          ],
          [
            0.018189894035458565,
            0.052776558133248
          ],
          [
            0.022737367544323206,
            0.0422212465065984
          ],
          [
            0.028421709430404007,
            0.03377699720527872
          ],
          [
            0.03552713678800501,
            0.027021597764222974
          ],
          [
            0.04440892098500626,
            0.02161727821137838
          ],
          [
            0.05551115123125783,
            0.017293822569102706
          ],
          [
            0.06938893903907228,
            0.013835058055282163
          ],
          [
            0.08673617379884035,
            0.01106804644422573
          ],
          [
            0.10842021724855044,
            0.008854437155380583
          ],
          [
            0.13552527156068805,
            0.007083549724304468
          ],
          [
            0.1694065894508601,
            0.005666839779443574
          ],
          [
            0.21175823681357508,
            0.004533471823554859
          ]
        ]
      }
    },
    "realised_reason": null,
    "alpha_gap": 0.6,
    "alpha_gap_reason": null
  }
}

export const SURFACE_REFUSED: SurfaceResponse = {
  "asset": "tsla",
  "as_of": "2026-10-02",
  "chain_snapshot": "v7",
  "ohlcv_snapshot": "v12",
  "code_sha": "abc1234",
  "surface": {
    "underlying": "SPY",
    "quote_date": "2026-10-02",
    "expiration": "2026-11-01",
    "t_days": 30,
    "spot": 1000.0,
    "moneyness_pct": 7.0,
    "parameterisation": "fixed moneyness: each anchor is the listed strike nearest spot*(1 - m/100); this confounds regime comparisons (docs/PRIOR_ART.md \u00a71)",
    "r": 0.04,
    "q": 0.019,
    "q_source": "assumed",
    "rate_note": "q is an assumed index-like dividend yield (this name's own yield could not be measured) and is WRONG for income names (HYG, TLT); anchor_iv, lambda_guard_ok and the Black-Scholes overlay depend on it",
    "anchor_iv": null,
    "lambda_guard_ok": null,
    "anchors": {
      "readings": [
        {
          "strike": 930.0,
          "fit": {
            "anchor": {
              "underlying": "SPY",
              "quote_date": "2026-10-02",
              "expiration": "2026-11-01",
              "spot": 1000.0,
              "strike": 930.0,
              "price": 12.5779,
              "bid": 12.3264,
              "ask": 12.8295
            },
            "alpha": null,
            "rmse_log_price": null,
            "n_strikes": 30,
            "strike_span": 0.15,
            "refusal": "fewer than 6 hygienic strikes below the anchor"
          },
          "refusal": null,
          "smile": {
            "slope": 1.78736e-20,
            "std_error": 8.89909e-18,
            "strikes": [
              905.0,
              910.0,
              915.0
            ],
            "refusal": null
          },
          "ceiling": null,
          "ceiling_reason": "no smile slope: fewer than 7 usable rows"
        },
        {
          "strike": 910.0,
          "fit": {
            "anchor": {
              "underlying": "SPY",
              "quote_date": "2026-10-02",
              "expiration": "2026-11-01",
              "spot": 1000.0,
              "strike": 910.0,
              "price": 7.54074,
              "bid": 7.38993,
              "ask": 7.69156
            },
            "alpha": null,
            "rmse_log_price": null,
            "n_strikes": 30,
            "strike_span": 0.15,
            "refusal": "fewer than 6 hygienic strikes below the anchor"
          },
          "refusal": null,
          "smile": {
            "slope": 0.0,
            "std_error": 7.74066e-19,
            "strikes": [
              890.0,
              895.0,
              900.0
            ],
            "refusal": null
          },
          "ceiling": null,
          "ceiling_reason": "no smile slope: fewer than 7 usable rows"
        },
        {
          "strike": 890.0,
          "fit": {
            "anchor": {
              "underlying": "SPY",
              "quote_date": "2026-10-02",
              "expiration": "2026-11-01",
              "spot": 1000.0,
              "strike": 890.0,
              "price": 4.99216,
              "bid": 4.89232,
              "ask": 5.09201
            },
            "alpha": null,
            "rmse_log_price": null,
            "n_strikes": 30,
            "strike_span": 0.15,
            "refusal": "fewer than 6 hygienic strikes below the anchor"
          },
          "refusal": null,
          "smile": {
            "slope": 0.0,
            "std_error": 7.74066e-19,
            "strikes": [
              870.0,
              875.0,
              880.0
            ],
            "refusal": null
          },
          "ceiling": null,
          "ceiling_reason": "no smile slope: fewer than 7 usable rows"
        }
      ],
      "dispersion": null,
      "dispersion_reason": "fewer than two anchors accepted"
    },
    "ladder": [
      {
        "strike": 925.0,
        "bid": 10.7157,
        "ask": 11.153,
        "paretan_price": 10.9344,
        "market_price": 10.9344,
        "black_scholes_price": 11.4108,
        "paretan_iv": 0.340662,
        "market_iv": 0.340662,
        "iv_ratio": 1.0
      },
      {
        "strike": 920.0,
        "bid": 9.39754,
        "ask": 9.78111,
        "paretan_price": 9.58932,
        "market_price": 9.58932,
        "black_scholes_price": 10.3251,
        "paretan_iv": 0.336872,
        "market_iv": 0.336872,
        "iv_ratio": 1.0
      },
      {
        "strike": 915.0,
        "bid": 8.30521,
        "ask": 8.6442,
        "paretan_price": 8.4747,
        "market_price": 8.4747,
        "black_scholes_price": 9.31791,
        "paretan_iv": 0.334798,
        "market_iv": 0.334798,
        "iv_ratio": 1.0
      },
      {
        "strike": 910.0,
        "bid": 7.38993,
        "ask": 7.69156,
        "paretan_price": 7.54074,
        "market_price": 7.54074,
        "black_scholes_price": 8.38617,
        "paretan_iv": 0.334062,
        "market_iv": 0.334062,
        "iv_ratio": 1.0
      },
      {
        "strike": 905.0,
        "bid": 6.61542,
        "ask": 6.88544,
        "paretan_price": 6.75043,
        "market_price": 6.75043,
        "black_scholes_price": 7.52664,
        "paretan_iv": 0.334386,
        "market_iv": 0.334386,
        "iv_ratio": 1.0
      },
      {
        "strike": 900.0,
        "bid": 5.95424,
        "ask": 6.19727,
        "paretan_price": 6.07576,
        "market_price": 6.07576,
        "black_scholes_price": 6.73601,
        "paretan_iv": 0.335562,
        "market_iv": 0.335562,
        "iv_ratio": 1.0
      },
      {
        "strike": 895.0,
        "bid": 5.38534,
        "ask": 5.60515,
        "paretan_price": 5.49525,
        "market_price": 5.49525,
        "black_scholes_price": 6.01091,
        "paretan_iv": 0.337433,
        "market_iv": 0.337433,
        "iv_ratio": 1.0
      },
      {
        "strike": 890.0,
        "bid": 4.89232,
        "ask": 5.09201,
        "paretan_price": 4.99216,
        "market_price": 4.99216,
        "black_scholes_price": 5.34792,
        "paretan_iv": 0.339876,
        "market_iv": 0.339876,
        "iv_ratio": 1.0
      }
    ],
    "ladder_reason": null,
    "realised": {
      "horizon_days": 30,
      "alpha": null,
      "standard_error": null,
      "plateau_k": null,
      "onset": null,
      "n_beyond": 0,
      "is_flat": null,
      "refusal": "no Karamata region to gate on: need at least 31 observations to claim an onset supported by 30, got 25",
      "log_basis": {
        "alpha": null,
        "k": null,
        "refusal": "too few losses (25) for a Hill fit",
        "note": "dismissed -- docs/adr/0026 \u00a75: log returns are not in RV_alpha"
      },
      "survival_gross": {
        "points": [
          [
            0.814326,
            0.983051
          ],
          [
            0.815747,
            0.966102
          ],
          [
            0.824098,
            0.949153
          ],
          [
            0.858428,
            0.932203
          ],
          [
            0.878183,
            0.915254
          ],
          [
            0.882233,
            0.898305
          ],
          [
            0.892698,
            0.881356
          ],
          [
            0.896073,
            0.864407
          ],
          [
            0.902138,
            0.847458
          ],
          [
            0.929206,
            0.830508
          ],
          [
            0.943169,
            0.813559
          ],
          [
            0.950684,
            0.79661
          ],
          [
            0.952778,
            0.779661
          ],
          [
            0.953948,
            0.762712
          ],
          [
            0.954414,
            0.745763
          ],
          [
            0.957781,
            0.728814
          ],
          [
            0.962612,
            0.711864
          ],
          [
            0.974036,
            0.694915
          ],
          [
            0.977578,
            0.677966
          ],
          [
            0.980763,
            0.661017
          ],
          [
            0.984403,
            0.644068
          ],
          [
            0.984588,
            0.627119
          ],
          [
            0.99277,
            0.610169
          ],
          [
            0.996612,
            0.59322
          ],
          [
            0.998845,
            0.576271
          ],
          [
            1.00411,
            0.559322
          ],
          [
            1.00663,
            0.542373
          ],
          [
            1.00816,
            0.525424
          ],
          [
            1.01235,
            0.508475
          ],
          [
            1.02192,
            0.491525
          ],
          [
            1.02303,
            0.474576
          ],
          [
            1.02962,
            0.457627
          ],
          [
            1.03106,
            0.440678
          ],
          [
            1.03514,
            0.423729
          ],
          [
            1.04324,
            0.40678
          ],
          [
            1.04452,
            0.389831
          ],
          [
            1.04604,
            0.372881
          ],
          [
            1.04835,
            0.355932
          ],
          [
            1.04844,
            0.338983
          ],
          [
            1.05455,
            0.322034
          ],
          [
            1.05927,
            0.305085
          ],
          [
            1.05941,
            0.288136
          ],
          [
            1.06025,
            0.271186
          ],
          [
            1.062,
            0.254237
          ],
          [
            1.07329,
            0.237288
          ],
          [
            1.0776,
            0.220339
          ],
          [
            1.07935,
            0.20339
          ],
          [
            1.09025,
            0.186441
          ],
          [
            1.09466,
            0.169492
          ],
          [
            1.09553,
            0.152542
          ],
          [
            1.09685,
            0.135593
          ],
          [
            1.10741,
            0.118644
          ],
          [
            1.11735,
            0.101695
          ],
          [
            1.12058,
            0.0847458
          ],
          [
            1.12158,
            0.0677966
          ],
          [
            1.13351,
            0.0508475
          ],
          [
            1.16194,
            0.0338983
          ],
          [
            1.20497,
            0.0169492
          ],
          [
            1.25342,
            0.0
          ]
        ]
      },
      "survival_loss": {
        "points": [
          [
            0.00115542,
            0.96
          ],
          [
            0.0033882,
            0.92
          ],
          [
            0.00722962,
            0.88
          ],
          [
            0.015412,
            0.84
          ],
          [
            0.0155968,
            0.8
          ],
          [
            0.0192367,
            0.76
          ],
          [
            0.0224224,
            0.72
          ],
          [
            0.0259639,
            0.68
          ],
          [
            0.0373883,
            0.64
          ],
          [
            0.0422187,
            0.6
          ],
          [
            0.045586,
            0.56
          ],
          [
            0.0460522,
            0.52
          ],
          [
            0.0472217,
            0.48
          ],
          [
            0.0493158,
            0.44
          ],
          [
            0.0568309,
            0.4
          ],
          [
            0.0707939,
            0.36
          ],
          [
            0.097862,
            0.32
          ],
          [
            0.103927,
            0.28
          ],
          [
            0.107302,
            0.24
          ],
          [
            0.117767,
            0.2
          ],
          [
            0.121817,
            0.16
          ],
          [
            0.141572,
            0.12
          ],
          [
            0.175902,
            0.08
          ],
          [
            0.184253,
            0.04
          ],
          [
            0.185674,
            0.0
          ]
        ]
      }
    },
    "realised_reason": null,
    "alpha_gap": null,
    "alpha_gap_reason": "no realised alpha: no Karamata region to gate on: need at least 31 observations to claim an onset supported by 30, got 25"
  }
}

// --- Strike by delta (docs/adr/0029) ---

/** K for a put delta of -target: d1 = -N^-1(target e^{qT}), by bisection. */
export function strikeForDelta(S: number, target: number, sigma: number, T: number, r: number, q: number): number {
  const scaled = target * Math.exp(q * T)
  let lo = -10
  let hi = 10
  for (let k = 0; k < 100; k++) {
    const mid = (lo + hi) / 2
    if (normCdf(mid) < scaled) lo = mid
    else hi = mid
  }
  const d1 = -(lo + hi) / 2
  return S * Math.exp(-d1 * sigma * Math.sqrt(T) + (r - q + (sigma * sigma) / 2) * T)
}

/** The same 12 rolls struck at a fixed delta: the distance now moves with
 *  each roll's vol, and every entry delta IS the target. The latest roll --
 *  the one "How the price is built" takes apart -- is repriced at its new
 *  strike, so its premium is still the Black-Scholes price of what is shown. */
export function backtestByDelta(target: number): PutBacktestResponse {
  const cycles = CYCLES.map((c, i) => {
    const strike = Number(strikeForDelta(c.spot, target, c.sigma, c.t_years!, BACKTEST.rate, c.q).toFixed(2))
    const latest = i === CYCLES.length - 1
    const premium = latest ? Number(bsPut(c.spot, strike, c.t_years!, BACKTEST.rate, c.sigma, c.q).toFixed(2)) : c.premium
    const contracts = NOTIONAL / premium
    const cost = rollCost(contracts)
    return {
      ...c,
      strike,
      entry_moneyness_pct: Number(((1 - strike / c.spot) * 100).toFixed(4)),
      entry_delta: -target,
      premium,
      contracts,
      cost,
      net: Number((c.payoff - NOTIONAL - cost).toFixed(2)),
    }
  })
  const total_brokerage = Number(cycles.reduce((s, c) => s + c.cost, 0).toFixed(2))
  return {
    ...BACKTEST,
    moneyness_pct: null,
    strike_rule: 'delta',
    target_delta: target,
    // Computed from the rolls, as the backend does (put_roll._beyond_model_depth_share).
    beyond_model_depth_share: cycles.filter((c) => c.entry_moneyness_pct > MODEL_PRICED_MAX).length / cycles.length,
    // Brokerage and net follow the delta rolls, as put_roll sums them;
    // spreading BACKTEST's would keep the moneyness run's. (ROI and the
    // annualised figures are still BACKTEST's -- no spec reads them here.)
    total_brokerage,
    net_pnl: TOTAL_PAYOFF - TOTAL_PREMIUM - total_brokerage,
    cycles,
  }
}

/** Today's strike two ways for any target, coherent under the convention:
 *  the model side at 9% realised vol (calm), the market side the listed
 *  whole-dollar strike whose delta at a 19.1% implied vol is nearest. */
export function strikePreview(target: number): StrikePreview {
  const spot = 512.4
  // The convexity ratio as strike_preview.convexity_ratio scores it.
  const ratio = (k: number, premium: number, t: number) => Math.max(k - 0.8 * spot, 0) / (premium / t)
  const r = 0.0421
  const q = 0.01307
  const model = Number(strikeForDelta(spot, target, 0.09, 20 / 252, r, q).toFixed(2))
  const tModel = 20 / 252
  const modelPremium = bsPut(spot, model, tModel, r, 0.09, q)
  const tMarket = 28 / 365
  const ask = 2.31
  let best = 400
  for (let k = 400; k <= 512; k++) {
    if (Math.abs(putDelta(spot, k, 0.191, tMarket, r, q) + target) < Math.abs(putDelta(spot, best, 0.191, tMarket, r, q) + target)) best = k
  }
  return {
    asset: 'spy',
    target_delta: target,
    tenor_weeks: 4,
    as_of: '2026-08-21',
    r,
    q,
    q_source: 'measured',
    model: {
      vol_date: '2026-08-21',
      spot,
      sigma: 0.09,
      t_years: tModel,
      strike: model,
      moneyness_pct: Number(((1 - model / spot) * 100).toFixed(4)),
      premium: modelPremium,
      convexity_ratio: ratio(model, modelPremium, tModel),
    },
    market: {
      session: '2026-08-21',
      expiration: '2026-09-18',
      spot,
      t_years: tMarket,
      strike: best,
      iv: 0.191,
      delta: Number(putDelta(spot, best, 0.191, tMarket, r, q).toFixed(4)),
      moneyness_pct: Number(((1 - best / spot) * 100).toFixed(4)),
      premium: ask,
      convexity_ratio: ratio(best, ask, tMarket),
    },
    market_status: 'quoted',
    market_is_older: false,
  }
}

// At 0.10: the model strike $497.33 (2.9% below spot), the market's $481 (6.1%).
export const STRIKE_PREVIEW: StrikePreview = strikePreview(0.1)
