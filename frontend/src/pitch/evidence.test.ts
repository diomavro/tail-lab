import { describe, expect, test } from 'vitest'
import { EVIDENCE, LIVE, type CrisisBook, type HedgeConfig, type PitchEvidence, type SmallestP } from '../content/pitch'
import { deriveEvidence, PAPER_PEAK, type LiveReadings } from './evidence'

/* What the Pitch reads off its evidence. Several of these values choose the
 * page's wording, not just a number in it: `oneRoll` adds ", on a single
 * roll" to the verdict, and `c08OneMonth`, `offOneMonth` and
 * `notCrisisEverySold` each choose a whole clause. So each is tested on a
 * small planted evidence that flips it, and the real evidence is pinned to
 * what the page prints today. A planted evidence is the real one, cloned,
 * with only the slice under test replaced. */

const planted = (edit: (e: PitchEvidence) => void, live: LiveReadings = LIVE) => {
  const e = structuredClone(EVIDENCE)
  edit(e)
  return deriveEvidence(e, live)
}

const hedge = (rule: string, edge: number, extra: Partial<HedgeConfig> = {}): HedgeConfig => ({
  rule,
  budget: 0.005,
  premium_pct_per_year: 6,
  growth: 0.1,
  edge,
  max_dd: -0.3,
  max_dd_span: ['2020-02-19', '2020-03-23'],
  max_dd_peak_put: null,
  ...extra,
})
const beat = (rule: string, best_entry: string, edge_without_best: number) =>
  hedge(rule, 0.01, { drop_best: { edge: 0.01, edge_without_best, best_entry } })

describe('oneRoll: the verdict says ", on a single roll"', () => {
  const withConfigs = (configs: HedgeConfig[]) =>
    planted((e) => {
      e.SPY.hedge.configs = configs
    }).oneRoll
  test('every config that beat unhedged did so on the same roll and falls behind without it', () => {
    expect(withConfigs([beat('20pct_4w_hold', '2020-02-21', -0.001), beat('20pct_4w_hold', '2020-02-21', -0.002), hedge('5pct_4w_hold', -0.01)])).toBe(true)
  })
  test('two beaters on different rolls: not one roll', () => {
    expect(withConfigs([beat('20pct_4w_hold', '2020-02-21', -0.001), beat('20pct_4w_hold', '2008-10-01', -0.001)])).toBe(false)
  })
  test('a beater still ahead without its best roll (or level with unhedged): not one roll', () => {
    expect(withConfigs([beat('20pct_4w_hold', '2020-02-21', -0.001), beat('20pct_4w_hold', '2020-02-21', 0)])).toBe(false)
  })
  test('nothing beat unhedged: there is no roll to name', () => {
    expect(withConfigs([hedge('20pct_4w_hold', -0.01)])).toBe(false)
  })
})

describe('the hedge rules that always lose and the ones that sometimes beat', () => {
  test('a rule loses only if it is at or below unhedged at every budget; the others count their wins', () => {
    const d = planted((e) => {
      e.SPY.hedge.configs = [
        hedge('5pct_4w_hold', -0.01),
        hedge('5pct_4w_hold', 0), // level with unhedged is not a win
        hedge('20pct_4w_hold', -0.01),
        hedge('20pct_4w_hold', 0.02),
        hedge('20pct_4w_hold', 0.03),
      ]
    })
    expect(d.rulesAlwaysLose).toEqual(['5pct_4w_hold'])
    expect(d.rulesSometimesBeat).toEqual([{ rule: '20pct_4w_hold', n: 2 }])
    expect(d.budgetsPerRule).toBe(1)
  })
})

describe('the deeper drawdowns, by what their peak was made of', () => {
  test(`a peak put marked above ${PAPER_PEAK}× its cost is a paper gain; at exactly ${PAPER_PEAK}×, or with no put, it is premium bled`, () => {
    const put = (mark_multiple: number) => ({ entry: '2020-01-24', exit: '2020-02-21', mark_multiple, exit_multiple: 0 })
    const paper = hedge('20pct_4w_hold', -0.01, { max_dd: -0.5, max_dd_peak_put: put(PAPER_PEAK + 0.1) })
    const atLine = hedge('15pct_4w_hold', -0.01, { max_dd: -0.5, max_dd_peak_put: put(PAPER_PEAK) })
    const none = hedge('10pct_4w_hold', -0.01, { max_dd: -0.5 })
    const shallower = hedge('5pct_4w_hold', -0.01, { max_dd: -0.1, max_dd_peak_put: put(9) })
    const d = planted((e) => {
      e.SPY.hedge.unhedged_max_dd = -0.34
      e.SPY.hedge.configs = [paper, atLine, none, shallower]
    })
    expect(d.deeperDd).toEqual([paper, atLine, none])
    expect(d.ddPaper).toEqual([paper])
    expect(d.ddBled).toEqual([atLine, none])
    expect(d.cutDd).toEqual([shallower])
    expect(d.cutDdAndLost).toBe(1)
  })
})

describe('periodsWithWinners', () => {
  test('counts the periods in which the named rule had at least one winning roll, and reads no other rule', () => {
    const d = planted((e) => {
      e.SPY.standalone['20pct_4w_hold']!.by_period = {
        a: { n: 10, mean_roi: -1, hits: 0 },
        b: { n: 10, mean_roi: 3, hits: 1 },
        c: { n: 10, mean_roi: 1, hits: 4 },
      }
      e.SPY.standalone['5pct_4w_hold']!.by_period = { a: { n: 10, mean_roi: 1, hits: 2 } }
    })
    expect(d.periodsWithWinners('20pct_4w_hold')).toBe(2)
    expect(d.periodsWithWinners('5pct_4w_hold')).toBe(1)
  })
})

describe('c08OneMonth: the 2008-09 clause "on the same month"', () => {
  const book = (terminal_without_best?: number): CrisisBook => ({ budget: 0.005, terminal: 1.1, max_dd: -0.3, terminal_without_best })
  const withBooks = (spec: Record<'5pct' | '10pct' | '15pct' | '20pct', { best: string; books: CrisisBook[] }>) =>
    planted((e) => {
      for (const k of ['5pct', '10pct', '15pct', '20pct'] as const) {
        e.crisis_2008[k].unhedged.terminal = 1
        e.crisis_2008[k].best_entry = spec[k].best
        e.crisis_2008[k].books = spec[k].books
      }
    }).c08OneMonth
  test('every book ahead falls behind unhedged without its best month, the same month for all', () => {
    expect(
      withBooks({
        '5pct': { best: '2008-10-01', books: [book(0.9)] },
        '10pct': { best: '2008-10-01', books: [book(0.95), book()] },
        // A rule with no book ahead does not count, whatever its best month.
        '15pct': { best: '2009-03-01', books: [book()] },
        '20pct': { best: '2008-10-01', books: [book(0.99)] },
      }),
    ).toBe(true)
  })
  test('one book still ahead (or level) without its best month breaks it', () => {
    expect(
      withBooks({
        '5pct': { best: '2008-10-01', books: [book(0.9)] },
        '10pct': { best: '2008-10-01', books: [book(1)] },
        '15pct': { best: '2008-10-01', books: [] },
        '20pct': { best: '2008-10-01', books: [] },
      }),
    ).toBe(false)
  })
  test('two rules ahead on different best months breaks it', () => {
    expect(
      withBooks({
        '5pct': { best: '2008-10-01', books: [book(0.9)] },
        '10pct': { best: '2008-11-01', books: [book(0.9)] },
        '15pct': { best: '2008-10-01', books: [] },
        '20pct': { best: '2008-10-01', books: [] },
      }),
    ).toBe(false)
  })
  test('no book ahead at all: no month to name', () => {
    const none = { best: '2008-10-01', books: [book()] }
    expect(withBooks({ '5pct': none, '10pct': none, '15pct': none, '20pct': none })).toBe(false)
  })
})

describe('offOneMonth: with the spread cap lifted, does every book ahead still fall behind without its best roll?', () => {
  const depth = (unhedged: number, books: CrisisBook[]) => ({
    filled: 20,
    rolls: 24,
    n_beat: 1,
    best_entry: '2008-10-01',
    unhedged: { terminal: unhedged, max_dd: -0.5 },
    books,
  })
  const book = (terminal_without_best?: number): CrisisBook => ({ budget: 0.005, terminal: 1.1, max_dd: -0.3, terminal_without_best })
  const withDepths = (depths: Record<string, ReturnType<typeof depth>>) =>
    planted((e) => {
      e.crisis_2008.spread_guard_off.depths = depths
    }).offOneMonth
  test('yes when each book ahead falls behind; a book never ahead is ignored', () => {
    expect(withDepths({ '5pct': depth(1, [book(0.9), book()]), '20pct': depth(1, [book(0.99)]) })).toBe(true)
  })
  test('no when one book is still ahead, or level, without its best roll', () => {
    expect(withDepths({ '5pct': depth(1, [book(0.9)]), '20pct': depth(1, [book(1)]) })).toBe(false)
  })
})

describe('notCrisisEverySold: "every one of the smallest p is the skip-crisis filter, on each sold rule"', () => {
  const smallest = (rule: string, gate: string, oos_p: number, roi_diff: number | null, is_skipped: string[]): SmallestP => {
    const base = EVIDENCE.timing.bh.smallest_p[0]!
    return { ...base, rule, gate, oos_p, is: { ...base.is, roi_diff }, is_skipped }
  }
  const withSmallest = (list: SmallestP[], oracleRules: string[]) =>
    planted((e) => {
      e.timing.bh.smallest_p = list
      e.timing.bh.oracle = Object.fromEntries(oracleRules.map((r) => [r, { oos_winners: 5, p: 0.3 }]))
    })
  const sold = ['5pct_8w_sell4w', '5pct_12w_sell4w']
  const oracle = ['20pct_4w_hold', ...sold]
  test('true when the smallest-p tests are all not-crisis and cover every sold rule', () => {
    const d = withSmallest(
      [smallest(sold[0]!, 'regime=not_crisis', 0.04, 0.02, ['2011-08-19', '2010-05-20']), smallest(sold[1]!, 'regime=not_crisis', 0.03, -0.01, ['2011-08-19'])],
      oracle,
    )
    expect(d.notCrisisEverySold).toBe(true)
    expect(d.bestNotCrisis.rule).toBe(sold[1])
    expect(d.notCrisisIs).toEqual({ helped: 1, lo: -0.01, hi: 0.02, perTest: 2, skipped: ['2010-05-20', '2011-08-19'] })
  })
  test('a test the filter left level in sample, or never measured there, did not help', () => {
    const d = withSmallest(
      [smallest(sold[0]!, 'regime=not_crisis', 0.04, 0, []), smallest(sold[1]!, 'regime=not_crisis', 0.03, null, []), smallest(sold[1]!, 'regime=not_crisis', 0.05, 0.01, [])],
      oracle,
    )
    expect(d.notCrisisIs.helped).toBe(1)
  })
  test('false when one smallest-p test is another filter', () => {
    const d = withSmallest(
      [smallest(sold[0]!, 'regime=not_crisis', 0.04, 0.02, []), smallest(sold[1]!, 'regime=not_crisis', 0.03, 0.01, []), smallest(sold[1]!, 'alpha>0', 0.05, 0.01, [])],
      oracle,
    )
    expect(d.notCrisisEverySold).toBe(false)
  })
  test('false when a sold rule has no not-crisis test among them', () => {
    const d = withSmallest([smallest(sold[0]!, 'regime=not_crisis', 0.04, 0.02, []), smallest(sold[0]!, 'regime=not_crisis', 0.05, 0.02, [])], oracle)
    expect(d.notCrisisEverySold).toBe(false)
  })
  test('a held rule is not a sold rule', () => {
    const d = withSmallest([smallest(sold[0]!, 'regime=not_crisis', 0.04, 0.02, [])], oracle)
    expect(d.heldRules.map(([r]) => r)).toEqual(['20pct_4w_hold'])
    expect(d.soldRules.map(([r]) => r)).toEqual(sold)
  })
})

describe('verdictChanges', () => {
  test('counts the days the live verdict changed, not the days it was any one verdict', () => {
    const v = (verdict: string, last_expiry: string) => ({ ...LIVE.spy_verdicts[0]!, verdict, last_expiry })
    const d = planted(() => {}, { ...LIVE, spy_verdicts: [v('failed', '2026-10-08'), v('failed', '2026-10-12'), v('regime_only', '2026-10-09'), v('failed', '2026-10-10')] })
    expect(d.verdictChanges).toBe(2)
    expect(d.lastExpiry).toBe('2026-10-12')
  })
})

describe('the real evidence', () => {
  test('derives what the page prints today', () => {
    const d = deriveEvidence(EVIDENCE, LIVE)
    expect({
      rules: d.spyRules.length,
      spyNegative: d.spyNegative,
      spyCiBelowZero: d.spyCiBelowZero,
      qqqNegative: d.qqqNegative,
      spyPositive: d.spyPositive.map(([r]) => r),
      beaters: d.beaters.length,
      cutDd: d.cutDd.length,
      cutDdAndLost: d.cutDdAndLost,
      ddPaper: d.ddPaper.length,
      ddBled: d.ddBled.length,
      budgetsPerRule: d.budgetsPerRule,
      rulesAlwaysLose: d.rulesAlwaysLose.length,
      rulesSometimesBeat: d.rulesSometimesBeat,
      oneRoll: d.oneRoll,
      c08Beaters: d.c08Beaters.length,
      c08OneMonth: d.c08OneMonth,
      offOneMonth: d.offOneMonth,
      notCrisisEverySold: d.notCrisisEverySold,
      bestNotCrisis: d.bestNotCrisis.rule,
      helped: d.notCrisisIs.helped,
      perTest: d.notCrisisIs.perTest,
      skippedDates: d.notCrisisIs.skipped.length,
      verdictChanges: d.verdictChanges,
      lastExpiry: d.lastExpiry,
      bootReps: d.bootReps,
      yearsSpan: d.yearsSpan,
      maxRolls: d.maxRolls,
      intrinsicExits: d.intrinsicExits,
      beyondPanel: d.beyondPanel,
      bestBeyond: d.bestBeyond.length,
      soldRolls: d.soldRolls,
      otmNoBid: d.otmNoBid,
      premiumAtBudget: d.premiumAtBudget,
      alphaRefused: d.alphaRefused,
      ev20strike: d.ev20strike,
      survivors: d.survivors,
      vxth: d.vxth.length,
      periodsWithWinners20: d.periodsWithWinners('20pct_4w_hold'),
      periodsWithWinners5: d.periodsWithWinners('5pct_4w_hold'),
    }).toEqual({
      rules: 12,
      spyNegative: 11,
      spyCiBelowZero: 10,
      qqqNegative: 12,
      spyPositive: ['20pct_4w_hold'],
      beaters: 2,
      cutDd: 31,
      cutDdAndLost: 29,
      ddPaper: 5,
      ddBled: 0,
      budgetsPerRule: 3,
      rulesAlwaysLose: 11,
      rulesSometimesBeat: [{ rule: '20pct_4w_hold', n: 2 }],
      oneRoll: true,
      c08Beaters: 7,
      c08OneMonth: true,
      offOneMonth: true,
      notCrisisEverySold: true,
      bestNotCrisis: '5pct_12w_sell4w',
      helped: 8,
      perTest: 6,
      skippedDates: 12,
      verdictChanges: 3,
      lastExpiry: '2026-10-15',
      bootReps: 10000,
      yearsSpan: 14,
      maxRolls: 181,
      intrinsicExits: 21,
      beyondPanel: 21,
      bestBeyond: 3,
      soldRolls: 1444,
      otmNoBid: 8,
      premiumAtBudget: ['2.9–3.3%', '5.7–6.5%', '11.5–13.0%'],
      alphaRefused: [11, 31],
      ev20strike: 945,
      survivors: 0,
      vxth: 2,
      periodsWithWinners20: 1,
      periodsWithWinners5: 4,
    })
  })
})
