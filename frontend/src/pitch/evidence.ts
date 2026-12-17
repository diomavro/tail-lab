import { ruleLabel, type PitchEvidence } from '../content/pitch'

/* What the Pitch reads off its evidence: the counts, sets and verdict-bearing
 * booleans the page's sentences are built from (docs/adr/0038: pure logic
 * leaves the .tsx when its file moves). Lifted from PitchView.tsx; the
 * expressions are byte-identical, only now over the evidence and the live
 * readings passed in, so a planted evidence can test them. The view calls
 * deriveEvidence(EVIDENCE, LIVE) once, at module load, as before.
 */

/** The slice of content/pitch.ts's LIVE block the derivation reads. LIVE is
 *  `as const`, so its own type would admit no other readings. */
export interface LiveReadings {
  spy_verdicts: readonly { verdict: string; last_expiry: string }[]
  book: readonly { program: string; window: string; margin: number; outcome: string }[]
}

/** A put marked at more than this multiple of its cost on the drawdown's peak
 *  day makes the peak a paper gain, which the drawdown then gives back. */
export const PAPER_PEAK = 2

export function deriveEvidence(E: PitchEvidence, LIVE: LiveReadings) {
  const SPY = E.SPY
  const QQQ = E.QQQ
  const T = E.timing
  const spyRules = Object.entries(SPY.standalone)
  const spyNegative = spyRules.filter(([, s]) => s.mean_roi < 0).length
  const spyCiBelowZero = spyRules.filter(([, s]) => s.mean_roi_ci95[1]! < 0).length
  const qqqNegative = Object.values(QQQ.standalone).filter((s) => s.mean_roi < 0).length
  const spyPositive = spyRules.filter(([, s]) => s.mean_roi >= 0)
  const beaters = SPY.hedge.configs.filter((c) => c.drop_best)
  const cutDd = SPY.hedge.configs.filter((c) => c.max_dd > SPY.hedge.unhedged_max_dd)
  const cutDdAndLost = cutDd.filter((c) => c.edge <= 0).length
  const deeperDd = SPY.hedge.configs.filter((c) => c.max_dd < SPY.hedge.unhedged_max_dd)
  /** Deeper drawdowns by what their peak was made of, read from the roll open
   *  on that day: a put marked far above its cost (a paper gain later given
   *  back), or no such put (premium bled). Not by calendar year. */
  const ddPaper = deeperDd.filter((c) => (c.max_dd_peak_put?.mark_multiple ?? 0) > PAPER_PEAK)
  const ddBled = deeperDd.filter((c) => !ddPaper.includes(c))
  const budgetsPerRule = new Set(SPY.hedge.configs.map((c) => c.budget)).size
  const hedgeRules = [...new Set(SPY.hedge.configs.map((c) => c.rule))]
  const rulesAlwaysLose = hedgeRules.filter((r) => SPY.hedge.configs.filter((c) => c.rule === r).every((c) => c.edge <= 0))
  const rulesSometimesBeat = hedgeRules
    .filter((r) => !rulesAlwaysLose.includes(r))
    .map((r) => ({ rule: r, n: SPY.hedge.configs.filter((c) => c.rule === r && c.edge > 0).length }))
  const lastExits = spyRules.map(([, s]) => s.last_exit).sort()
  /** The dividend-inclusive yardstick for Cboe's total-return indices: SPX
   *  price growth plus the same flat yield the study accrues (log growth adds). */
  const spxWithDiv = E.cboe.SPX.growth + E.dividend_yield_assumed
  /** True when every config that beat unhedged did so on the same roll and
   *  falls behind without it -- the claim the verdict makes in words. */
  const oneRoll =
    beaters.length > 0 &&
    beaters.every((c) => c.drop_best!.best_entry === beaters[0]!.drop_best!.best_entry && c.drop_best!.edge_without_best < 0)
  const verdictChanges = LIVE.spy_verdicts.filter((v, i, a) => i > 0 && v.verdict !== a[i - 1]!.verdict).length
  const periodsWithWinners = (rule: string) =>
    Object.values(SPY.standalone[rule]!.by_period).filter((v) => v.hits > 0).length
  const vxth = LIVE.book.filter((b) => b.program === 'VXTH')
  const survivors = T.bh.survivors.length
  const sel = T.roi_diff
  const selDg = T.dg
  const C08 = E.crisis_2008
  const c08Rules = (['5pct', '10pct', '15pct', '20pct'] as const).map((k) => [k, C08[k]] as const)
  const c08Beaters = c08Rules.flatMap(([k, r]) =>
    r.books.filter((b) => b.terminal_without_best !== undefined).map((b) => ({ k, r, b })),
  )
  /** True when every 2008-09 book that ended ahead falls behind unhedged
   *  without its best month, and that month is the same for all of them. */
  const c08OneMonth =
    c08Beaters.length > 0 &&
    c08Beaters.every((x) => x.b.terminal_without_best! < x.r.unhedged.terminal && x.r.best_entry === c08Beaters[0]!.r.best_entry)
  const lastExpiry = LIVE.spy_verdicts.map((v) => v.last_expiry).reduce((a, b) => (b > a ? b : a))
  const bootReps = Math.round(1 / T.bh.p_floor - 1)
  const heldRules = Object.entries(T.bh.oracle).filter(([r]) => r.includes('_4w_hold'))
  const soldRules = Object.entries(T.bh.oracle).filter(([r]) => !r.includes('_4w_hold'))
  const notCrisisSmallest = T.bh.smallest_p.filter((x) => x.gate === 'regime=not_crisis')
  /** The skip-crisis test with the smallest percentile p. */
  const bestNotCrisis = notCrisisSmallest.reduce((a, b) => (b.oos_p < a.oos_p ? b : a))
  const notCrisisEverySold =
    notCrisisSmallest.length === T.bh.smallest_p.length &&
    new Set(notCrisisSmallest.map((x) => x.rule)).size === soldRules.length
  /** In sample, the not-crisis filter on the same rules: how many it helped,
   *  the range of the lift, and the distinct dates it skipped. */
  const notCrisisIs = {
    helped: notCrisisSmallest.filter((x) => (x.is.roi_diff ?? 0) > 0).length,
    lo: Math.min(...notCrisisSmallest.map((x) => x.is.roi_diff ?? 0)),
    hi: Math.max(...notCrisisSmallest.map((x) => x.is.roi_diff ?? 0)),
    perTest: Math.max(...notCrisisSmallest.map((x) => x.is_skipped.length)),
    skipped: [...new Set(notCrisisSmallest.flatMap((x) => x.is_skipped))].sort(),
  }
  const qqq20 = QQQ.standalone['20pct_4w_hold']!
  const qqq15 = QQQ.standalone['15pct_4w_hold']!
  const ovl = T.bh.smallest_p_overlap
  const spreadOff = C08.spread_guard_off
  const c08Gaps = C08.months_without_roll_date
  const ev20 = SPY.every_day['20pct_4w_hold']!
  const ev15 = SPY.every_day['15pct_4w_hold']!
  const qev20 = QQQ.every_day['20pct_4w_hold']!
  const qev15 = QQQ.every_day['15pct_4w_hold']!
  const ev20strike = ev20.refused_by_guard.strike ?? 0
  /** With the spread cap lifted, does every book that ends ahead still fall
   *  behind unhedged without its best roll? */
  const offOneMonth = Object.values(spreadOff.depths).every((d) =>
    d.books.every((b) => b.terminal_without_best === undefined || b.terminal_without_best < d.unhedged.terminal),
  )
  const yearsSpan = Number(E.panels.SPY.last.slice(0, 4)) - Number(E.panels.SPY.first.slice(0, 4)) + 1
  const maxRolls = Math.max(...spyRules.map(([, s]) => s.n_rolls))
  const soldSpy = spyRules.filter(([r]) => !r.includes('_4w_hold'))
  const soldStats = soldSpy.map(([, s]) => s)
  const intrinsicExits = soldStats.reduce((n, s) => n + s.exits_at_intrinsic_itm, 0)
  /** Of those, the exits with no quote at all: strike above the panel's band. */
  const beyondPanel = soldStats.reduce((n, s) => n + s.exits_beyond_panel, 0)
  const bestBeyond = soldSpy.filter(([, s]) => s.best_roll_beyond_panel).map(([r]) => ruleLabel(r))
  const soldRolls = soldStats.reduce((n, s) => n + s.n_rolls, 0)
  /** No-bid sales that were out of the money, so credited nothing. */
  const otmNoBid = soldStats.reduce((n, s) => n + s.exits_at_intrinsic - s.exits_at_intrinsic_itm, 0)
  /** Premium a year at each budget, as a range over the rules. */
  const premiumAtBudget = [...new Set(SPY.hedge.configs.map((c) => c.budget))].map((b) => {
    const xs = SPY.hedge.configs.filter((c) => c.budget === b).map((c) => c.premium_pct_per_year)
    return `${Math.min(...xs).toFixed(1)}–${Math.max(...xs).toFixed(1)}%`
  })
  const alphaRefused = [1 - T.alpha_coverage[1]!, 1 - T.alpha_coverage[0]!].map((x) => Math.round(x * 100))
  return {
    spyRules,
    spyNegative,
    spyCiBelowZero,
    qqqNegative,
    spyPositive,
    beaters,
    cutDd,
    cutDdAndLost,
    deeperDd,
    ddPaper,
    ddBled,
    budgetsPerRule,
    hedgeRules,
    rulesAlwaysLose,
    rulesSometimesBeat,
    lastExits,
    spxWithDiv,
    oneRoll,
    verdictChanges,
    periodsWithWinners,
    vxth,
    survivors,
    sel,
    selDg,
    C08,
    c08Rules,
    c08Beaters,
    c08OneMonth,
    lastExpiry,
    bootReps,
    heldRules,
    soldRules,
    notCrisisSmallest,
    bestNotCrisis,
    notCrisisEverySold,
    notCrisisIs,
    qqq20,
    qqq15,
    ovl,
    spreadOff,
    c08Gaps,
    ev20,
    ev15,
    qev20,
    qev15,
    ev20strike,
    offOneMonth,
    yearsSpan,
    maxRolls,
    intrinsicExits,
    beyondPanel,
    bestBeyond,
    soldRolls,
    otmNoBid,
    premiumAtBudget,
    alphaRefused,
  }
}
