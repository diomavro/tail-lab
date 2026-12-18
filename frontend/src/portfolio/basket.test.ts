import { describe, expect, test } from 'vitest'
import type { PortfolioLeg, PortfolioResponse } from '../api/book'
import type { RankedAsset, UniverseMember } from '../api/client'
import { PUTLAB_ASSETS } from '../components/putlab/types'
import type { ActionState } from '../shared/resource'
import {
  assetOptions,
  basketOutcome,
  diversificationSaved,
  fragileBasket,
  SCREEN_AXES,
  sharePct,
  withLeg,
  withoutLeg,
} from './basket'

/* The Portfolio's pure logic (docs/adr/0038 batch 8). */

const leg = (asset: string, weight = 1): PortfolioLeg => ({ asset, moneyness_pct: 5, tenor_weeks: 4, weight })

const RESULT = {
  combined_max_drawdown: -6240,
  sum_individual_max_drawdown: -9810,
} as PortfolioResponse

describe('sharePct', () => {
  test("a leg's share is its weight over the basket's, so equal weights split evenly", () => {
    const legs = [leg('spy'), leg('tsla')]
    expect(legs.map((l) => sharePct(l.weight, legs))).toEqual([50, 50])
    const three = [leg('spy', 2), leg('tsla', 1), leg('qqq', 1)]
    expect(three.map((l) => sharePct(l.weight, three))).toEqual([50, 25, 25])
  })

  test('a share is rounded to the nearest whole percent, not down', () => {
    // 2:1 is 66.7% and 33.3%: the larger leg reads 67%, as the label always has.
    const legs = [leg('spy', 2), leg('tsla', 1)]
    expect(legs.map((l) => sharePct(l.weight, legs))).toEqual([67, 33])
  })

  test('a basket weighted all zero reads 0%, not NaN', () => {
    const legs = [leg('spy', 0), leg('tsla', 0)]
    expect(sharePct(0, legs)).toBe(0)
  })
})

describe('the leg edits', () => {
  test('an edit patches only its own leg, and never mutates the basket it was given', () => {
    const legs = [leg('spy'), leg('tsla')]
    const edited = withLeg(legs, 1, { weight: 3 })
    expect(edited).toEqual([leg('spy'), leg('tsla', 3)])
    expect(legs).toEqual([leg('spy'), leg('tsla')])
    expect(edited[0]).toBe(legs[0])
  })

  test('a removal drops only that leg', () => {
    expect(withoutLeg([leg('spy'), leg('tsla'), leg('qqq')], 1)).toEqual([leg('spy'), leg('qqq')])
  })
})

describe('fragileBasket', () => {
  const ranked = (asset: string, fragility_score: number | null) => ({ asset, fragility_score }) as RankedAsset

  test('takes the K most fragile names in the screen order, as equal-weight legs on the screen axes', () => {
    const basket = fragileBasket([ranked('tsla', 0.9), ranked('iwm', 0.8), ranked('xlf', 0.7)], 2)
    expect(basket).toEqual([
      { asset: 'tsla', moneyness_pct: SCREEN_AXES.moneyness_pct, tenor_weeks: SCREEN_AXES.tenor_weeks, weight: 1 },
      { asset: 'iwm', moneyness_pct: SCREEN_AXES.moneyness_pct, tenor_weeks: SCREEN_AXES.tenor_weeks, weight: 1 },
    ])
    expect(SCREEN_AXES).toEqual({ moneyness_pct: 10, tenor_weeks: 4 })
  })

  test('a name the screen could not score is skipped, not counted against K', () => {
    const basket = fragileBasket([ranked('spy', null), ranked('tsla', 0.9), ranked('gld', null), ranked('iwm', 0.8)], 2)
    expect(basket.map((l) => l.asset)).toEqual(['tsla', 'iwm'])
  })

  test('no scored name is an empty basket, which the screen reports as a failure', () => {
    expect(fragileBasket([ranked('spy', null)], 5)).toEqual([])
  })
})

describe('assetOptions', () => {
  test('the served universe, by lower-case symbol and display name', () => {
    const universe = [{ symbol: 'TSLA', name: 'Tesla' }] as UniverseMember[]
    expect(assetOptions(universe)).toEqual([{ value: 'tsla', label: 'Tesla' }])
  })
  test('the built-in names until the universe is in', () => {
    expect(assetOptions([])).toBe(PUTLAB_ASSETS)
  })
})

test('diversification is the drawdown the mix never took: combined minus summed, never negative here', () => {
  // -6,240 combined against -9,810 summed: $3,570 saved (e2e/portfolio.spec.ts reads the same figure).
  expect(diversificationSaved(RESULT)).toBe(3570)
})

describe('basketOutcome', () => {
  type Backtest = ActionState<unknown, PortfolioResponse>
  const ready: Backtest = { status: 'ready', params: {}, data: RESULT }

  test("a backtest's result shows; its failure shows the server's message, a 404 included", () => {
    expect(basketOutcome(ready, null)).toEqual({ result: RESULT, error: null })
    const failed: Backtest = { status: 'error', params: {}, httpStatus: 422, message: 'legs: List should have at least 1 item' }
    expect(basketOutcome(failed, null)).toEqual({ result: null, error: 'legs: List should have at least 1 item' })
    const absent: Backtest = { status: 'absent', params: {}, httpStatus: 404, message: "no prices for 'xyz'" }
    expect(basketOutcome(absent, null)).toEqual({ result: null, error: "no prices for 'xyz'" })
  })

  test('nothing shows before a run or while one is in flight', () => {
    expect(basketOutcome({ status: 'idle' }, null)).toEqual({ result: null, error: null })
    expect(basketOutcome({ status: 'loading', params: {} }, null)).toEqual({ result: null, error: null })
  })

  test("a failed screen hides the last backtest's result and shows its own message instead", () => {
    // The result was for the basket before the screen; under the screen's
    // failure it would read as the answer to the screen.
    expect(basketOutcome(ready, 'GET /api/putlab/leaderboard failed: 500')).toEqual({
      result: null,
      error: 'GET /api/putlab/leaderboard failed: 500',
    })
  })
})
