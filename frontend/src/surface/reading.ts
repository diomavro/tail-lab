import type { SurfaceAnchorReading, SurfaceRealised, SurfaceRung } from '../api/surface'

/* The Surface's pure pieces (docs/adr/0038 batch 5), moved verbatim out of
 * SurfaceView.tsx: the words an anchor's reading is said in, the ladder and
 * survival charts' frame and strike axis, and the tests a rung or an onset
 * must pass before it is drawn as a measurement. */

/** Rungs drawn: the Surface is one screen, so the ladder is capped. */
export const MAX_RUNGS = 8

export const finitePositive = (x: number | null | undefined): x is number =>
  x != null && Number.isFinite(x) && x > 0

/** The anchor's distance below spot, as the rail states it. */
export const oomOf = (strike: number, spot: number) => Math.round((1 - strike / spot) * 100)

/** The reason an anchor has no implied alpha, from the deepest place it says. */
export const anchorWhy = (a: SurfaceAnchorReading | undefined, fallback: string) =>
  a?.fit?.refusal ?? a?.refusal ?? fallback

export function gapNote(gap: number): string {
  if (gap > 0) return 'Implied minus realised: the market prices a thinner tail than history shows'
  if (gap < 0) return 'Implied minus realised: the market prices a fatter tail than history shows'
  return 'Implied minus realised: the market prices the tail history shows'
}

/** One anchor's reading in words: the chart's accessible name and, for a
 *  refusal, the visible reason the chart has no room to print. */
export function anchorWords(r: SurfaceAnchorReading, spot: number) {
  const a = r.fit?.alpha ?? null
  const c = r.ceiling?.alpha ?? null
  return {
    name: `K ${r.strike.toFixed(0)} · ${oomOf(r.strike, spot)}% OOM`,
    alpha: a == null ? `α REFUSED — ${anchorWhy(r, 'no fit')}` : `α ${a.toFixed(2)}`,
    ceiling:
      c == null ? `ceiling REFUSED — ${r.ceiling?.refusal ?? r.ceiling_reason ?? 'no ceiling'}` : `ceiling ${c.toFixed(2)}`,
    short: `${a == null ? 'α refused' : `α ${a.toFixed(2)}`} · ${c == null ? 'ceiling refused' : `ceiling ${c.toFixed(2)}`}`,
    refused: a == null || c == null,
  }
}

export const LW = 560
export const LH = 280
// Room on the left for a tick label such as "0.005" at a phone's scale.
export const PX0 = 66
export const PX1 = 544
export const PY0 = 14
export const PY1 = 240

/** x for each rung by strike, descending left to right (deeper is right), with
 *  half a step of air at each end; and the column each rung owns for hover. */
export function strikeAxis(rungs: SurfaceRung[]) {
  const ks = rungs.map((r) => r.strike)
  const kmax = Math.max(...ks)
  const kmin = Math.min(...ks)
  const pad = rungs.length > 1 ? (kmax - kmin) / (2 * (rungs.length - 1)) : 1
  const X = (k: number) => PX0 + ((kmax + pad - k) / (kmax - kmin + 2 * pad)) * (PX1 - PX0)
  const xs = ks.map(X)
  const cols = xs.map((x, i) => {
    const left = i === 0 ? PX0 : (xs[i - 1]! + x) / 2
    const right = i === xs.length - 1 ? PX1 : (x + xs[i + 1]!) / 2
    return { x: left, w: right - left }
  })
  return { X, xs, cols }
}

/** A rung whose Paretan price sits inside the market's own bid-ask cannot be
 *  told apart from the market: its IV ratio is not distinguishable from 1. */
export const insideSpread = (r: SurfaceRung) =>
  r.bid != null && r.ask != null && r.paretan_price >= r.bid && r.paretan_price <= r.ask

export const money = (x: number | null) => (x == null ? 'none' : x.toFixed(2))

/** Survival of the loss curve at ``x``, read off the stepped empirical curve. */
export function survivalAt(points: [number, number][], x: number): number | null {
  const sorted = [...points].sort((a, b) => a[0] - b[0])
  let y: number | null = null
  for (const [px, py] of sorted) {
    if (px > x) break
    y = py
  }
  return y
}

/** Whether the onset is a measurement: a flat plateau and an accepted alpha. */
export const onsetMeasured = (r: SurfaceRealised) => r.onset != null && r.is_flat === true && r.alpha != null
