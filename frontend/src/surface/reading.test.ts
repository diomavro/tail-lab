import { describe, expect, test } from 'vitest'
import type { SurfaceAnchorReading, SurfaceRealised, SurfaceRung } from '../api/surface'
import {
  anchorWhy,
  anchorWords,
  finitePositive,
  gapNote,
  insideSpread,
  money,
  onsetMeasured,
  oomOf,
  PX0,
  PX1,
  strikeAxis,
  survivalAt,
} from './reading'

/* The Surface's pure pieces (docs/adr/0038 batch 5). Each case is a rule the
 * tab states: a refusal is said with its deepest reason, the gap's sign decides
 * which way the tail is mispriced, a deeper strike is drawn further right, and
 * nothing is drawn as a measurement unless it was one. */

const QUOTE = {
  underlying: 'SPY',
  quote_date: '2026-10-02',
  expiration: '2026-11-01',
  spot: 1000,
  strike: 930,
  price: 12.58,
  bid: 12.33,
  ask: 12.83,
}

function anchor(over: Partial<SurfaceAnchorReading> = {}): SurfaceAnchorReading {
  return {
    strike: 930,
    fit: { anchor: QUOTE, alpha: 3, rmse_log_price: 0, n_strikes: 30, strike_span: 0.15, refusal: null },
    refusal: null,
    smile: null,
    ceiling: { anchor: QUOTE, alpha: 2.24212, market_slope: 0.24, refusal: null },
    ceiling_reason: null,
    ...over,
  }
}

function rung(strike: number, over: Partial<SurfaceRung> = {}): SurfaceRung {
  return {
    strike,
    bid: 1,
    ask: 2,
    paretan_price: 1.5,
    market_price: 1.5,
    black_scholes_price: 1.4,
    paretan_iv: 0.3,
    market_iv: 0.3,
    iv_ratio: 1,
    ...over,
  }
}

function realised(over: Partial<SurfaceRealised> = {}): SurfaceRealised {
  return {
    horizon_days: 30,
    alpha: 2.4,
    standard_error: 0.3,
    plateau_k: 40,
    onset: 0.02,
    n_beyond: 40,
    is_flat: true,
    refusal: null,
    log_basis: { alpha: 2.5, k: 40, refusal: null, note: 'log basis' },
    survival_gross: null,
    survival_loss: null,
    ...over,
  }
}

describe('finitePositive', () => {
  test('only a positive, finite number can be drawn on a log axis', () => {
    expect(finitePositive(0.5)).toBe(true)
    for (const x of [0, -1, Number.NaN, Number.POSITIVE_INFINITY, null, undefined]) expect(finitePositive(x)).toBe(false)
  })
})

describe('oomOf', () => {
  test("is the strike's whole-percent distance below spot, as the rail states it", () => {
    expect(oomOf(930, 1000)).toBe(7)
    expect(oomOf(904, 1000)).toBe(10) // 9.6 rounds
    expect(oomOf(1000, 1000)).toBe(0)
  })
})

describe('anchorWhy', () => {
  test("names the fit's own refusal first, then the anchor's, then the caller's fallback", () => {
    const fitRefused = anchor({
      fit: { anchor: QUOTE, alpha: null, rmse_log_price: null, n_strikes: 4, strike_span: 0.05, refusal: 'fewer than 6 strikes' },
      refusal: 'anchor refused',
    })
    expect(anchorWhy(fitRefused, 'no fit')).toBe('fewer than 6 strikes')
    expect(anchorWhy(anchor({ fit: null, refusal: 'no quote at the anchor' }), 'no fit')).toBe('no quote at the anchor')
    expect(anchorWhy(anchor({ fit: null }), 'no fit')).toBe('no fit')
    expect(anchorWhy(undefined, 'no anchor strike below spot')).toBe('no anchor strike below spot')
  })
})

describe('gapNote', () => {
  test('the sign of implied minus realised decides which way the tail is mispriced', () => {
    expect(gapNote(0.6)).toContain('thinner tail than history shows')
    expect(gapNote(-0.4)).toContain('fatter tail than history shows')
    expect(gapNote(0)).toBe('Implied minus realised: the market prices the tail history shows')
  })
})

describe('anchorWords', () => {
  test('a fitted anchor reads both numbers and is not a refusal', () => {
    expect(anchorWords(anchor(), 1000)).toEqual({
      name: 'K 930 · 7% OOM',
      alpha: 'α 3.00',
      ceiling: 'ceiling 2.24',
      short: 'α 3.00 · ceiling 2.24',
      refused: false,
    })
  })

  test('a missing alpha or a missing ceiling is a refusal said with its reason, never a blank', () => {
    const noFit = anchorWords(anchor({ fit: null, refusal: 'no smile slope' }), 1000)
    expect(noFit.refused).toBe(true)
    expect(noFit.alpha).toBe('α REFUSED — no smile slope')
    expect(noFit.short).toBe('α refused · ceiling 2.24')
    const noCeiling = anchorWords(anchor({ ceiling: null, ceiling_reason: 'no market slope' }), 1000)
    expect(noCeiling.refused).toBe(true)
    expect(noCeiling.ceiling).toBe('ceiling REFUSED — no market slope')
    expect(anchorWords(anchor({ ceiling: null }), 1000).ceiling).toBe('ceiling REFUSED — no ceiling')
  })
})

describe('strikeAxis', () => {
  test('a deeper strike is drawn further right, inside the plot', () => {
    const { X, xs } = strikeAxis([rung(930), rung(920), rung(910)])
    expect(xs[0]!).toBeLessThan(xs[1]!)
    expect(xs[1]!).toBeLessThan(xs[2]!)
    expect(X(930)).toBeGreaterThan(PX0)
    expect(X(910)).toBeLessThan(PX1)
    // Half a step of air at each end: the outer rungs sit as far from the frame as from each other's midpoint.
    expect(X(930) - PX0).toBeCloseTo((xs[1]! - xs[0]!) / 2, 9)
  })

  test("the rungs' hover columns tile the plot edge to edge, each around its own rung", () => {
    const { xs, cols } = strikeAxis([rung(930), rung(925), rung(905)])
    expect(cols[0]!.x).toBe(PX0)
    const last = cols[cols.length - 1]!
    expect(last.x + last.w).toBeCloseTo(PX1, 9)
    cols.forEach((c, i) => {
      expect(xs[i]!).toBeGreaterThanOrEqual(c.x)
      expect(xs[i]!).toBeLessThanOrEqual(c.x + c.w)
      if (i > 0) expect(c.x).toBeCloseTo(cols[i - 1]!.x + cols[i - 1]!.w, 9)
    })
  })

  test('a single rung sits in the middle, not on the frame', () => {
    const { xs } = strikeAxis([rung(930)])
    expect(xs[0]!).toBeCloseTo((PX0 + PX1) / 2, 9)
  })
})

describe('insideSpread', () => {
  test("a Paretan price on or between the market's bid and ask cannot be told apart from it", () => {
    expect(insideSpread(rung(930, { paretan_price: 1 }))).toBe(true)
    expect(insideSpread(rung(930, { paretan_price: 2 }))).toBe(true)
    expect(insideSpread(rung(930, { paretan_price: 2.01 }))).toBe(false)
    expect(insideSpread(rung(930, { paretan_price: 0.99 }))).toBe(false)
  })

  test('a one-sided quote has no spread to be inside', () => {
    expect(insideSpread(rung(930, { bid: null }))).toBe(false)
    expect(insideSpread(rung(930, { ask: null }))).toBe(false)
  })
})

describe('money', () => {
  test('a missing price reads "none", never a zero', () => {
    expect(money(null)).toBe('none')
    expect(money(0)).toBe('0.00')
    expect(money(12.345)).toBe('12.35')
  })
})

describe('survivalAt', () => {
  test('reads the stepped curve: the last point at or left of x, whatever order the points come in', () => {
    const pts: [number, number][] = [
      [0.05, 0.1],
      [0.01, 0.5],
      [0.02, 0.3],
    ]
    expect(survivalAt(pts, 0.02)).toBe(0.3)
    expect(survivalAt(pts, 0.03)).toBe(0.3)
    expect(survivalAt(pts, 0.5)).toBe(0.1)
  })

  test('left of the first point there is no reading', () => {
    expect(survivalAt([[0.01, 0.5]], 0.005)).toBeNull()
  })
})

describe('onsetMeasured', () => {
  test('an onset is a measurement only on a flat plateau with an accepted alpha', () => {
    expect(onsetMeasured(realised())).toBe(true)
    expect(onsetMeasured(realised({ is_flat: false }))).toBe(false)
    expect(onsetMeasured(realised({ is_flat: null }))).toBe(false)
    expect(onsetMeasured(realised({ alpha: null }))).toBe(false)
    expect(onsetMeasured(realised({ onset: null }))).toBe(false)
  })
})
