import type { SmileSlice, SviParams } from '../api/surface'

/* The Smile's pure pieces (docs/adr/0038 batch 5), moved out of
 * SmileSection.tsx: which slices the chart draws, the SVI curve through them,
 * and the words and figures the table prints, moved verbatim. */

/** Tenors (days) the chart draws, nearest available slice to each. */
export const CHART_TENORS = [30, 90, 180]

export const days = (s: SmileSlice) => Math.round(s.t_years * 365.25)
export const pct = (v: number | null, d = 1) => (v == null ? '—' : `${(v * 100).toFixed(d)}%`)
export const num = (v: number | null, d = 2) => (v == null ? '—' : v.toFixed(d))

/** The 25-delta risk reversal, a difference of two vols, in vol points. */
export const rrPts = (v: number | null) => (v == null ? '—' : `${(v * 100).toFixed(1)} pts`)

export function sviVol(p: SviParams, k: number, t: number): number {
  const x = k - p.m
  const w = p.a + p.b * (p.rho * x + Math.sqrt(x * x + p.sigma * p.sigma))
  return Math.sqrt(Math.max(w, 0) / t)
}

export function pickSlices(slices: SmileSlice[]): SmileSlice[] {
  const fitted = slices.filter((s) => s.fit !== null && s.points.length > 0)
  const out: SmileSlice[] = []
  for (const target of CHART_TENORS) {
    const best = fitted.reduce<SmileSlice | null>(
      (acc, s) => (acc === null || Math.abs(days(s) - target) < Math.abs(days(acc) - target) ? s : acc),
      null,
    )
    if (best && !out.includes(best)) out.push(best)
  }
  return out
}

export function forwardWords(s: SmileSlice): string {
  if (s.forward_source === 'parity') return 'parity'
  return s.forward_source === 'carry_q0' ? 'carry, q unknown' : 'carry'
}
