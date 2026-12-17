import { describe, expect, test } from 'vitest'
import type { MarksCoverage } from '../api/marks'
import { buildGrid, fmtYears, monthsBetween, stepOf } from './grid'

/* The Marks grid must never draw "nothing collected" and "collected, nobody
 * quoted" the same way: the first is a data gap to buy or wait out, the second
 * a fact about the market. These cases pin where each comes from. */

/** Two sources with a gap month between them (2023-03): the archive, stored to
 *  40% out, then the sweep, stored to 50%. Band 1 is the 2-6w tenor. */
const DATA: MarksCoverage = {
  symbol: 'spy',
  as_of: '2023-06-30',
  oom_step: 2,
  bands: ['<=2w', '2-6w', '6-17w'],
  max_relative_spread: 0.5,
  sources: [
    {
      source: 'optionsdx',
      first: '2023-01-03',
      last: '2023-02-28',
      sessions: 39,
      stored_depth_pct: 40,
      months: ['2023-01', '2023-02'],
      month_sessions: [20, 19],
      // (month index, oom, band, usable, traded)
      cells: [
        [0, 16, 1, 20, 18],
        [0, 16, 0, 2, 1],
        [1, 16, 1, 5, 19],
      ],
    },
    {
      source: 'chain',
      first: '2023-04-03',
      last: '2023-04-28',
      sessions: 19,
      stored_depth_pct: 50,
      months: ['2023-04'],
      month_sessions: [19],
      cells: [[0, 44, 1, 3, 0]],
    },
  ],
  depth: [],
  regime_sessions: { calm: 0, elevated: 0, crisis: 0 },
  price_span: null,
  symbols: ['spy'],
}

describe('monthsBetween', () => {
  test('lists every calendar month, both ends included, across a year end', () => {
    expect(monthsBetween('2022-11', '2023-02')).toEqual(['2022-11', '2022-12', '2023-01', '2023-02'])
    expect(monthsBetween('2023-04', '2023-04')).toEqual(['2023-04'])
  })
})

describe('buildGrid', () => {
  const grid = buildGrid(DATA, 1, 'usable')

  test('spans every month any source covers, the gap month included', () => {
    expect(grid.months).toEqual(['2023-01', '2023-02', '2023-03', '2023-04'])
  })

  test('has a row per bucket down to the deepest any source stored, and no further', () => {
    expect(grid.depths[0]).toBe(0)
    expect(grid.depths.at(-1)).toBe(48)
    expect(grid.depths).toHaveLength(25)
  })

  test('a month no source covers is never collected', () => {
    expect(grid.cell('2023-03', 16)).toEqual({ kind: 'uncollected', why: 'No quote source covers this month.', share: 0 })
  })

  test("past a source's stored depth is never collected, from the stored depth itself", () => {
    expect(grid.cell('2023-01', 38).kind).toBe('held')
    expect(grid.cell('2023-01', 40)).toEqual({
      kind: 'uncollected',
      why: 'This source never stored strikes past 40% out.',
      share: 0,
    })
    // The sweep, stored deeper, holds the same depth that month.
    expect(grid.cell('2023-04', 44)).toEqual({ kind: 'held', sessions: 19, held: 3, share: 3 / 19 })
  })

  test('collected and unquoted is held, with nothing held: a blank, not a hatch', () => {
    expect(grid.cell('2023-01', 2)).toEqual({ kind: 'held', sessions: 20, held: 0, share: 0 })
  })

  test("a cell counts only its own tenor band's sessions, out of the month's", () => {
    expect(grid.cell('2023-01', 16)).toEqual({ kind: 'held', sessions: 20, held: 20, share: 1 })
    expect(buildGrid(DATA, 0, 'usable').cell('2023-01', 16)).toEqual({ kind: 'held', sessions: 20, held: 2, share: 0.1 })
  })

  test('the measure picks usable or traded sessions', () => {
    expect(grid.cell('2023-02', 16)).toMatchObject({ held: 5 })
    expect(buildGrid(DATA, 1, 'traded').cell('2023-02', 16)).toMatchObject({ held: 19, share: 1 })
  })
})

describe('stepOf', () => {
  test('each step includes its upper bound, with 1e-9 of float slack', () => {
    expect(stepOf(0.05)).toBe(0)
    expect(stepOf(0.25)).toBe(0)
    expect(stepOf(0.25 + 1e-10)).toBe(0) // a rounding error above the bound
    expect(stepOf(0.2500001)).toBe(1)
    expect(stepOf(0.75)).toBe(2)
    expect(stepOf(1)).toBe(3)
  })
})

describe('fmtYears', () => {
  test('reads years at about a year (252 sessions), days below it', () => {
    expect(fmtYears(504)).toBe('2.0 y')
    expect(fmtYears(240)).toBe('1.0 y') // 0.952 years
    expect(fmtYears(239)).toBe('239 d') // 0.948 years
    expect(fmtYears(0)).toBe('0 d')
  })
})
