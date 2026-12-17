import { describe, expect, test } from 'vitest'
import type { EveryDay, HedgeConfig } from '../content/pitch'
import { atBudgets, backX, bp, ci, fate, level, num, plural, pct, pp, refusalWords, sameClose, sameRule, signed5, strikeRefused1319 } from './words'

/* What the Pitch writes. The page's verdict is "no demonstrable edge", argued
 * from signs and small differences, so the tests pin that every signed figure
 * shows its sign with a true minus (U+2212, the page's rule, format.ts), that a
 * level never reads as a change, and that the sentences built from the
 * evidence count, group and order what they claim to. */

const MINUS = '−'

const config = (rule: string, budget: number, peak: HedgeConfig['max_dd_peak_put'] = null): HedgeConfig => ({
  rule,
  budget,
  premium_pct_per_year: 1,
  growth: 0.05,
  edge: -0.01,
  max_dd: -0.3,
  max_dd_span: ['2020-02-19', '2020-03-23'],
  max_dd_peak_put: peak,
})

const everyDay = (refused_by_guard: Record<string, number>, strike_refused_by_year: Record<string, number> = {}): EveryDay => ({
  entry_days: 100,
  refused_days: 10,
  refused_by_guard,
  strike_refused_by_year,
  mean_roi: -0.5,
  hit_rate: 0.1,
  phases: 20,
  phases_positive: 3,
  phase_min: -1,
  phase_max: 2,
})

describe('the signed formatters print a sign, with a true minus', () => {
  test('pct: a gain reads +, a loss a true minus, zero no sign', () => {
    expect(pct(0.019)).toBe('+1.9%')
    expect(pct(-0.019)).toBe(`${MINUS}1.9%`)
    expect(pct(0)).toBe('0.0%')
    expect(pct(-0.01234, 2)).toBe(`${MINUS}1.23%`)
  })
  test('pp is per year, and a null (nothing measured) is a dash, not 0', () => {
    expect(pp(0.0123)).toBe('+1.23pp/yr')
    expect(pp(-0.0123)).toBe(`${MINUS}1.23pp/yr`)
    expect(pp(-0.0123, 1)).toBe(`${MINUS}1.2pp/yr`)
    expect(pp(null)).toBe('—')
  })
  test('bp is per year, at one decimal of a basis point', () => {
    expect(bp(0.00123)).toBe('+12.3bp/yr')
    expect(bp(-0.00123)).toBe(`${MINUS}12.3bp/yr`)
  })
  test('signed5 keeps five decimals, so a near-tie in terminal wealth reads as one', () => {
    expect(signed5(0.000012)).toBe('+0.00001')
    expect(signed5(-0.000012)).toBe(`${MINUS}0.00001`)
  })
  test('none of them ever prints an ASCII hyphen for a negative', () => {
    for (const s of [pct(-0.5), pp(-0.5), bp(-0.5), signed5(-0.5), num(-0.5), ci([-0.5, -0.1])]) {
      expect(s).not.toContain('-')
    }
  })
})

describe('level', () => {
  test('a level (a yield, a budget) is unsigned, so it never reads as a change', () => {
    expect(level(0.019)).toBe('1.9%')
    expect(level(0.0125, 2)).toBe('1.25%')
  })
})

describe('num and ci', () => {
  test('num is fmtFixed, and a null (no roll taken) is a dash', () => {
    expect(num(-1.234)).toBe(`${MINUS}1.23`)
    expect(num(1.234, 1)).toBe('1.2')
    expect(num(null)).toBe('—')
  })
  test('ci prints the 95% interval low then high, each with a true minus', () => {
    expect(ci([-0.4123, 0.0567])).toBe(`[${MINUS}0.41, 0.06]`)
  })
})

describe('sameClose', () => {
  test('the signals read from the close the put is bought at, and no other', () => {
    expect(sameClose('put_rich_q80')).toBe(true)
    expect(sameClose('put_cost_hi')).toBe(true)
    expect(sameClose('alpha_pos')).toBe(true)
    expect(sameClose('regime=not_crisis')).toBe(false)
    // Anchored: a name merely containing one of them is not one.
    expect(sameClose('not_alpha')).toBe(false)
  })
})

describe('plural', () => {
  test('one takes the singular, every other count the plural, zero included', () => {
    expect(plural(1, 'roll', 'rolls')).toBe('1 roll')
    expect(plural(0, 'roll', 'rolls')).toBe('0 rolls')
    expect(plural(3, 'roll', 'rolls')).toBe('3 rolls')
  })
})

describe('sameRule and atBudgets', () => {
  const put = { entry: '2020-01-24', exit: '2020-02-21', mark_multiple: 3.2, exit_multiple: 0 }
  test('configs of one rule sharing the key are written once, their budgets listed', () => {
    const a = config('20pct_4w_hold', 0.0025, put)
    const b = config('20pct_4w_hold', 0.005, put)
    const c = config('20pct_4w_hold', 0.01, { ...put, entry: '2020-01-31' })
    const d = config('15pct_4w_hold', 0.0025, put)
    const groups = sameRule([a, b, c, d], (x) => JSON.stringify(x.max_dd_peak_put))
    expect(groups).toEqual([[a, b], [c], [d]])
    expect(atBudgets(groups[0]!)).toBe('20% OOM, 4-week put, held to expiry, at 0.25/0.50%')
  })
  test('the same key under two rules is two groups, never merged across rules', () => {
    const a = config('20pct_4w_hold', 0.0025, put)
    const d = config('15pct_4w_hold', 0.0025, put)
    expect(sameRule([a, d], () => 'same')).toEqual([[a], [d]])
  })
})

describe('fate', () => {
  test('a put worth nothing at exit expired worthless; otherwise its multiple of cost', () => {
    expect(fate(0)).toBe('expired worthless')
    expect(fate(0.456)).toBe('ended at 0.46× its cost')
  })
})

describe('refusalWords', () => {
  test('largest count first, thousands separated, each guard in words', () => {
    expect(refusalWords(everyDay({ no_bid: 12, strike: 1234, spread: 40 }))).toBe(
      '1,234 had no listed strike within 1pp of the depth, 40 quoted a spread over the cap, 12 had no bid',
    )
  })
  test('every guard the generator writes has its own words', () => {
    expect(
      refusalWords(everyDay({ strike: 7, spread: 6, no_bid: 5, no_expiry: 4, no_quotes: 3, expiry_beyond_panel: 2, other: 1 })),
    ).toBe(
      '7 had no listed strike within 1pp of the depth, 6 quoted a spread over the cap, 5 had no bid, ' +
        '4 listed no expiry 28 days out, 3 had no quotes, 2 would have held a put expiring after the panel ends, ' +
        '1 were refused by another guard',
    )
  })
  test('a guard with no words is named by its key rather than dropped', () => {
    expect(refusalWords(everyDay({ new_guard: 3 }))).toBe('3 new_guard')
  })
})

describe('strikeRefused1319', () => {
  test('sums the strike refusals from 2013 through 2019, both ends included', () => {
    expect(strikeRefused1319(everyDay({}, { '2012': 100, '2013': 1, '2016': 10, '2019': 1000, '2020': 5 }))).toBe(1011)
  })
})

describe('backX', () => {
  test('return on premium is payback ÷ cost − 1, so the multiple back is one more', () => {
    expect(backX(227.5)).toBe('a return of +227.5 on its premium (228.5× the premium back)')
  })
})
