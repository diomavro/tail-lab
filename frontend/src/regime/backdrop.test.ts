import { describe, expect, test } from 'vitest'
import type { AccuracyResponse } from '../api/client'
import type { RegimeSegment, RegimeTimelineView } from '../api/regime'
import { bandShare, residualNote, residualSign, residualsOf, signedPct, timelineSummary } from './backdrop'

/* The Regime tab's figures and the sentence it picks. The sign is the finding
 * (PPUT's residual flips from calm to crisis, PPUT3M's does not), so the tests
 * pin that the copy reads it off the numbers and prints it on every figure. */

const seg = (regime: RegimeSegment['regime'], start: string, end: string, n_days: number): RegimeSegment => ({
  regime,
  start,
  end,
  n_days,
})

const TIMELINE: RegimeTimelineView = {
  as_of: '2026-08-21',
  current: 'elevated',
  segments: [
    seg('calm', '2022-08-22', '2022-12-30', 90),
    seg('elevated', '2023-01-03', '2023-03-31', 60),
    seg('crisis', '2023-04-03', '2023-04-28', 20),
    seg('calm', '2023-05-01', '2024-06-28', 290),
    seg('elevated', '2024-07-01', '2024-08-30', 45),
    seg('crisis', '2024-09-03', '2024-09-13', 9),
    seg('calm', '2024-09-16', '2026-08-21', 489),
  ],
  day_counts: { calm: 869, elevated: 105, crisis: 29 },
}

describe('signedPct', () => {
  test('a positive residual prints its plus sign, so it never reads as unsigned next to a negative one', () => {
    expect(signedPct(0.0219)).toBe('+2.19%')
  })
  test('a negative residual prints a true minus (U+2212), not a hyphen', () => {
    expect(signedPct(-0.0146)).toBe('−1.46%')
    expect(signedPct(-0.0146)).not.toContain('-')
  })
  test('two decimals of a percentage', () => {
    expect(signedPct(0.12345)).toBe('+12.35%')
    expect(signedPct(0)).toBe('+0.00%')
  })
})

describe('timelineSummary', () => {
  test('an empty history has no summary: the view says it is empty instead of drawing a strip', () => {
    expect(timelineSummary({ ...TIMELINE, segments: [], day_counts: {} })).toBeNull()
  })

  test('the window runs from the first segment’s start to the last one’s end', () => {
    const s = timelineSummary(TIMELINE)!
    expect(s.first).toBe('2022-08-22')
    expect(s.last).toBe('2026-08-21')
  })

  test('the total is every band’s sessions, so the shares sum to the window', () => {
    expect(timelineSummary(TIMELINE)!.total).toBe(869 + 105 + 29)
  })

  test('counts that sum to zero give a total of 1, so a share is 0%, never NaN', () => {
    const s = timelineSummary({ ...TIMELINE, day_counts: { calm: 0, elevated: 0, crisis: 0 } })!
    expect(s.total).toBe(1)
    expect(bandShare(0, s.total)).toBe(0)
  })

  test('the five longest stretches, longest first, whatever order they came in', () => {
    const s = timelineSummary(TIMELINE)!
    expect(s.longest.map((x) => x.n_days)).toEqual([489, 290, 90, 60, 45])
  })

  test('ranking the stretches leaves the timeline’s own order alone: the strip draws it in date order', () => {
    const before = TIMELINE.segments.map((x) => x.start)
    timelineSummary(TIMELINE)
    expect(TIMELINE.segments.map((x) => x.start)).toEqual(before)
  })

  test('a one-stretch history has a summary: its window is that stretch', () => {
    const s = timelineSummary({ ...TIMELINE, segments: [seg('calm', '2026-08-03', '2026-08-21', 14)] })!
    expect(s).not.toBeNull()
    expect([s.first, s.last]).toEqual(['2026-08-03', '2026-08-21'])
    expect(s.longest).toHaveLength(1)
  })

  test('stretches of equal length keep their date order in the ranking', () => {
    const s = timelineSummary({
      ...TIMELINE,
      segments: [
        seg('calm', '2022-01-03', '2022-03-31', 60),
        seg('crisis', '2022-04-01', '2022-04-29', 20),
        seg('elevated', '2022-05-02', '2022-07-29', 60),
        seg('calm', '2022-08-01', '2022-10-28', 60),
      ],
    })!
    expect(s.longest.map((x) => x.start)).toEqual(['2022-01-03', '2022-05-02', '2022-08-01', '2022-04-01'])
  })

  test('a history shorter than five stretches lists them all', () => {
    const s = timelineSummary({ ...TIMELINE, segments: TIMELINE.segments.slice(0, 2) })!
    expect(s.longest).toHaveLength(2)
    expect(s.last).toBe('2023-03-31')
  })
})

describe('bandShare', () => {
  test('a band’s share of the window, rounded to a whole percent', () => {
    expect(bandShare(869, 1003)).toBe(87)
    expect(bandShare(105, 1003)).toBe(10)
    expect(bandShare(29, 1003)).toBe(3)
  })
})

const accuracy = (residual_by_regime: Record<string, number>, reference: string | null = 'PPUT') =>
  ({ status: 'ready', data: { model: { residual_by_regime, reference } } as AccuracyResponse }) as const

describe('residualsOf', () => {
  test('a read that is in gives its residuals and the program they replicate', () => {
    expect(residualsOf(accuracy({ calm: 0.02 }, 'PPUT3M'))).toEqual({ residuals: { calm: 0.02 }, reference: 'PPUT3M' })
  })
  test('one that is not in names no program, so the copy says "the nearest Cboe program"', () => {
    for (const state of [
      { status: 'loading' } as const,
      { status: 'no-data' } as const,
      { status: 'error', message: 'boom' } as const,
    ]) {
      expect(residualsOf(state)).toEqual({ residuals: {}, reference: null })
    }
  })
})

describe('residualSign: the sign is read off the numbers, never off which program', () => {
  test('PPUT: positive in calm, negative in crisis, is the flip', () => {
    expect(residualSign({ calm: 0.0219, elevated: 0.0087, crisis: -0.0146 })).toEqual({ kind: 'flips' })
  })

  test('PPUT3M: positive through crises is no flip, and says crisis is included', () => {
    expect(residualSign({ calm: 0.0256, elevated: 0.029, crisis: 0.0289 })).toEqual({
      kind: 'positive',
      crisisIncluded: true,
    })
  })

  test('positive in every band measured, crisis unmeasured, does not claim crisis', () => {
    expect(residualSign({ calm: 0.01, elevated: 0.02 })).toEqual({ kind: 'positive', crisisIncluded: false })
  })

  test('negative in every band', () => {
    expect(residualSign({ calm: -0.01, elevated: -0.02, crisis: -0.03 })).toEqual({ kind: 'negative' })
  })

  test('negative in calm and positive in crisis is not the flip: that is the reverse of the finding', () => {
    expect(residualSign({ calm: -0.01, elevated: 0.002, crisis: 0.02 })).toEqual({ kind: 'mixed' })
  })

  test('a zero is neither sign, so it cannot make "every band positive" true', () => {
    expect(residualSign({ calm: 0, crisis: 0.01 })).toEqual({ kind: 'mixed' })
    expect(residualSign({ calm: 0.01, crisis: 0 })).toEqual({ kind: 'mixed' })
  })

  test('a zero in calm is not "positive in calm", so a zero-to-negative run is no flip', () => {
    expect(residualSign({ calm: 0, crisis: -0.01 })).toEqual({ kind: 'mixed' })
  })

  test('a zero is not negative either, so it cannot make "every band negative" true', () => {
    expect(residualSign({ calm: -0.01, crisis: 0 })).toEqual({ kind: 'mixed' })
  })

  test('the flip needs both ends measured', () => {
    expect(residualSign({ calm: 0.01, elevated: -0.01 })).toEqual({ kind: 'mixed' })
  })

  test('nothing measured says nothing', () => {
    expect(residualSign({})).toBeNull()
  })
})

describe('residualNote: a card never calls a residual unmeasured while it is being measured', () => {
  test('in flight', () => {
    expect(residualNote('loading', undefined)).toBe('residual: measuring…')
    expect(residualNote('loading', 0.01)).toBe('residual: measuring…')
  })
  test('failed', () => {
    expect(residualNote('error', undefined)).toBe('residual not read (request failed)')
  })
  test('read, and the band has none (or the server had no answer)', () => {
    expect(residualNote('ready', undefined)).toBe('residual unmeasured')
    expect(residualNote('no-data', undefined)).toBe('residual unmeasured')
  })
  test('a residual of exactly zero was measured: it prints, it is not "unmeasured"', () => {
    expect(residualNote('ready', 0)).toBe('+0.00%/yr residual')
  })
  test('read, with its sign', () => {
    expect(residualNote('ready', 0.0219)).toBe('+2.19%/yr residual')
    expect(residualNote('ready', -0.0146)).toBe('−1.46%/yr residual')
  })
})
