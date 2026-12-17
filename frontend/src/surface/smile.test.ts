import { describe, expect, test } from 'vitest'
import type { SmileSlice } from '../api/surface'
import { days, forwardWords, num, pct, pickSlices, rrPts, sviVol } from './smile'

/* The Smile's pure pieces (docs/adr/0038 batch 5): the drawn curve is the
 * served SVI, the chart draws the fitted expiry nearest each of its three
 * tenors, and a figure the server did not measure reads as a dash. */

const SVI = { a: 0.004, b: 0.05, rho: -0.7, m: 0.02, sigma: 0.1 }

function slice(expiration: string, d: number, over: Partial<SmileSlice> = {}): SmileSlice {
  return {
    expiration,
    t_years: d / 365.25,
    forward: 502.3,
    forward_source: 'parity',
    parity_refusal: null,
    points: [{ k: 0, iv: 0.18, right: 'P' }],
    fit: 'svi',
    svi: SVI,
    rmse_vol_points: 0.2,
    atm_vol: 0.18,
    atm_skew: -0.52,
    atm_curvature: 1.9,
    risk_reversal_25: -0.0412,
    butterfly_ok: true,
    butterfly_min_g: 0.61,
    butterfly_n_invalid: 0,
    lee_ok: true,
    refusal: null,
    ...over,
  }
}

describe('sviVol', () => {
  test("is the raw SVI total variance over time, as a vol: the e2e's hand-worked 30-day case", () => {
    // w(0) = 0.004 + 0.05 * (0.014 + sqrt(0.0004 + 0.01)) = 0.0097990;
    // sigma = sqrt(w / (30 / 365.25)) = 0.3454 (e2e/smile.spec.ts).
    expect(sviVol(SVI, 0, 30 / 365.25).toFixed(4)).toBe('0.3454')
  })

  test('a negative total variance draws as zero vol, never NaN', () => {
    const below = { a: -1, b: 0.01, rho: 0, m: 0, sigma: 0.1 }
    expect(sviVol(below, 0, 0.5)).toBe(0)
  })
})

describe('days', () => {
  test('is the slice tenor in whole calendar days', () => {
    expect(days(slice('x', 30))).toBe(30)
    expect(days(slice('x', 181))).toBe(181)
  })
})

describe('pickSlices', () => {
  test('draws the fitted expiry nearest each of 30, 90 and 180 days, in that order', () => {
    const s = [slice('a', 2), slice('b', 33), slice('c', 85), slice('d', 120), slice('e', 200)]
    expect(pickSlices(s).map((x) => x.expiration)).toEqual(['b', 'c', 'e'])
  })

  test('never draws a slice that was not fitted or has no quotes', () => {
    const s = [
      slice('unfitted', 30, { fit: null }),
      slice('empty', 90, { points: [] }),
      slice('ok', 180),
    ]
    expect(pickSlices(s).map((x) => x.expiration)).toEqual(['ok'])
  })

  test('draws one slice once, even when it is the nearest to two tenors', () => {
    const s = [slice('only', 60)]
    expect(pickSlices(s)).toHaveLength(1)
  })

  test('on a tie the earlier slice is kept', () => {
    expect(pickSlices([slice('first', 20), slice('second', 40)])[0]!.expiration).toBe('first')
  })
})

describe('forwardWords', () => {
  test('says where the forward came from, and that q was unknown when it was', () => {
    expect(forwardWords(slice('x', 30))).toBe('parity')
    expect(forwardWords(slice('x', 30, { forward_source: 'carry' }))).toBe('carry')
    expect(forwardWords(slice('x', 30, { forward_source: 'carry_q0' }))).toBe('carry, q unknown')
  })
})

describe('the table figures', () => {
  test('a figure the server did not measure is a dash, never a zero', () => {
    expect(pct(null)).toBe('—')
    expect(num(null)).toBe('—')
    expect(rrPts(null)).toBe('—')
  })

  test('a vol is a percent; a skew is a plain number; a risk reversal is in vol points', () => {
    expect(pct(0.1834)).toBe('18.3%')
    expect(pct(0.1834, 0)).toBe('18%')
    expect(num(0.61)).toBe('0.61')
    expect(num(0.0329, 4)).toBe('0.0329')
    expect(rrPts(0.0412)).toBe('4.1 pts')
  })

  test('a negative skew, butterfly margin or risk reversal prints a true minus (U+2212), never a hyphen (B4)', () => {
    expect(num(-0.52)).toBe('\u22120.52')
    expect(num(-0.0329, 4)).toBe('\u22120.0329')
    expect(rrPts(-0.0412)).toBe('\u22124.1 pts')
    for (const s of [num(-0.52), num(-0.0329, 4), rrPts(-0.0412)]) expect(s).not.toContain('-')
  })
})
