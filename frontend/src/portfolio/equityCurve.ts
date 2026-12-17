import type { EquityPoint, PutBacktestCycle } from '../api/client'

/* EquityCurve's geometry, lifted out of EquityCurve.tsx (docs/adr/0038 batch
 * 8): the same curve always maps to the same path, ticks and hover point. */

export const W = 1000
export const H = 200
export const PAD = 8

export interface CurvePoint {
  t: number
  v: number
  date: string
}

export interface CurveModel {
  pts: CurvePoint[]
  X: (t: number) => number
  Y: (v: number) => number
  line: string
  area: string
  ticks: number[]
  zeroY: number
  first: string
  last: string
}

/** The curve drawn: the daily mark-to-model curve when there is one, else
 *  the realized curve (the Portfolio's combined view has no daily MTM). */
export function curveShown(
  equityCurve: EquityPoint[],
  mtmCurve: EquityPoint[] | undefined,
): { isDaily: boolean; curve: EquityPoint[] } {
  return mtmCurve !== undefined && mtmCurve.length > 0
    ? { isDaily: true, curve: mtmCurve }
    : { isDaily: false, curve: equityCurve }
}

/** The curve in the W x H box, PAD in from each edge. The y-range always
 *  holds 0 (and reaches at least 1), so the zero line is on the chart and a
 *  flat curve still has a range; a one-date curve still has a time span. */
export function curveModel(curve: EquityPoint[]): CurveModel | null {
  if (curve.length === 0) return null
  const pts = curve.map((p) => ({ t: Date.parse(p.date), v: p.cum_pnl, date: p.date }))
  const t0 = pts[0]!.t
  const t1 = Math.max(pts[pts.length - 1]!.t, t0 + 1)
  const lo = Math.min(0, ...pts.map((p) => p.v))
  const hi = Math.max(1, ...pts.map((p) => p.v))
  const X = (t: number) => PAD + ((t - t0) / (t1 - t0)) * (W - PAD * 2)
  const Y = (v: number) => PAD + (1 - (v - lo) / (hi - lo)) * (H - PAD * 2)
  const line = pts.map((p, i) => `${i ? 'L' : 'M'} ${X(p.t).toFixed(2)} ${Y(p.v).toFixed(2)}`).join(' ')
  return {
    pts,
    X,
    Y,
    line,
    area: `M ${X(t0).toFixed(2)} ${Y(0).toFixed(2)} ${line.slice(1)} L ${X(t1).toFixed(2)} ${Y(0).toFixed(2)} Z`,
    ticks: [hi, (hi + lo) / 2, lo],
    zeroY: Y(0),
    first: pts[0]!.date,
    last: pts[pts.length - 1]!.date,
  }
}

/** The index of the point nearest to `x` (in viewBox units) along the time
 *  axis; on a tie, the earlier point. */
export function nearestIndex(model: CurveModel, x: number): number {
  const { X } = model
  let best = 0
  for (let i = 1; i < model.pts.length; i++) {
    if (Math.abs(X(model.pts[i]!.t) - x) < Math.abs(X(model.pts[best]!.t) - x)) best = i
  }
  return best
}

/** The expiries of the rolls that paid off net, which the curve marks. */
export function settledDates(cycles: PutBacktestCycle[]): Set<string> {
  return new Set(cycles.filter((c) => c.net > 0).map((c) => c.expiry_date))
}
