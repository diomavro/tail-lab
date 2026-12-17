import { describe, expect, test } from 'vitest'
import type { EquityPoint, PutBacktestCycle } from '../api/client'
import { curveModel, curveShown, H, nearestIndex, PAD, settledDates, W } from './equityCurve'

/* EquityCurve's geometry (docs/adr/0038 batch 8). */

const pt = (date: string, cum_pnl: number): EquityPoint => ({ date, cum_pnl })
const CURVE = [pt('2022-01-03', -200), pt('2022-02-03', -400), pt('2022-03-03', 600)]

describe('curveModel', () => {
  test('nothing to draw for an empty curve', () => {
    expect(curveModel([])).toBeNull()
  })

  test('the first and last dates sit PAD in from each edge, and are the axis labels', () => {
    const m = curveModel(CURVE)!
    expect(m.X(m.pts[0]!.t)).toBe(PAD)
    expect(m.X(m.pts[2]!.t)).toBe(W - PAD)
    expect([m.first, m.last]).toEqual(['2022-01-03', '2022-03-03'])
  })

  test('the high is at the top, the low at the bottom, and the ticks are high, middle, low', () => {
    const m = curveModel(CURVE)!
    expect(m.Y(600)).toBe(PAD)
    expect(m.Y(-400)).toBe(H - PAD)
    expect(m.ticks).toEqual([600, 100, -400])
  })

  test('the zero line is always on the chart: an all-gain curve still reaches down to 0', () => {
    const m = curveModel([pt('2022-01-03', 300), pt('2022-02-03', 500)])!
    expect(m.ticks[2]).toBe(0)
    expect(m.zeroY).toBe(H - PAD)
  })

  test('a flat zero curve and a one-date curve still draw finite coordinates', () => {
    const flat = curveModel([pt('2022-01-03', 0), pt('2022-02-03', 0)])!
    expect(flat.ticks).toEqual([1, 0.5, 0]) // the range reaches at least 1
    const one = curveModel([pt('2022-01-03', -50)])!
    expect(one.line).toMatch(/^M [\d.]+ [\d.]+$/)
    expect(one.area).not.toMatch(/NaN|Infinity/)
  })

  test('the line visits every point in order; the area closes it along the zero line', () => {
    const m = curveModel(CURVE)!
    expect(m.line.split(' L ')).toHaveLength(3)
    expect(m.line.startsWith('M ')).toBe(true)
    const zero = m.zeroY.toFixed(2)
    expect(m.area.startsWith(`M ${PAD.toFixed(2)} ${zero} `)).toBe(true)
    expect(m.area.endsWith(`L ${(W - PAD).toFixed(2)} ${zero} Z`)).toBe(true)
    expect(m.area).toContain(m.line.slice(1))
  })
})

describe('nearestIndex', () => {
  test('the hover lands on the point nearest the pointer along time, the earlier one on a tie', () => {
    const m = curveModel([pt('2022-01-01', 0), pt('2022-01-03', 0)])!
    expect(nearestIndex(m, 0)).toBe(0)
    expect(nearestIndex(m, W)).toBe(1)
    expect(nearestIndex(m, W / 2)).toBe(0)
    expect(nearestIndex(m, W / 2 + 1)).toBe(1)
  })
})

test('only the rolls that paid off net are marked', () => {
  const cycle = (expiry_date: string, net: number) => ({ expiry_date, net }) as PutBacktestCycle
  expect(settledDates([cycle('2022-02-03', 120), cycle('2022-03-03', 0), cycle('2022-04-03', -40)])).toEqual(
    new Set(['2022-02-03']),
  )
})

describe('curveShown', () => {
  test('the daily mark-to-model curve when there is one, else the realized curve', () => {
    const mtm = [pt('2022-01-04', 1)]
    expect(curveShown(CURVE, mtm)).toEqual({ isDaily: true, curve: mtm })
    expect(curveShown(CURVE, [])).toEqual({ isDaily: false, curve: CURVE })
    expect(curveShown(CURVE, undefined)).toEqual({ isDaily: false, curve: CURVE })
  })
})
