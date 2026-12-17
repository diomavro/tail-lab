import type { PortfolioLeg, PortfolioResponse } from '../api/book'
import type { RankedAsset, UniverseMember, Verdict } from '../api/client'
import { PUTLAB_ASSETS } from '../components/putlab/types'
import type { ActionState } from '../shared/resource'

/* The Portfolio's pure logic, lifted out of Portfolio.tsx (docs/adr/0038
 * batch 8): the leg edits, each leg's share, the fragile-basket pick, the
 * diversification figure, and which outcome the panel shows. */

export const VERDICT_TAG: Record<Verdict, string> = {
  confirmed: 'pl-tag pl-tag-ok',
  regime_only: 'pl-tag pl-tag-mute',
  failed: 'pl-tag pl-tag-bad',
  untested: 'pl-tag pl-tag-outline',
}
export const VERDICT_LABEL: Record<Verdict, string> = {
  confirmed: 'confirmed',
  regime_only: 'regime only',
  failed: 'failed',
  untested: 'untested',
}

export const DEFAULT_LEGS: PortfolioLeg[] = [
  { asset: 'spy', moneyness_pct: 5, tenor_weeks: 4, weight: 1 },
  { asset: 'tsla', moneyness_pct: 10, tenor_weeks: 4, weight: 1 },
]

/** What "Add leg" appends. */
export const ADDED_LEG: PortfolioLeg = { asset: 'qqq', moneyness_pct: 5, tenor_weeks: 4, weight: 1 }

export const BASKET_SIZES = [3, 5, 8]

/** The fragile-basket screen's fixed axes, and every picked leg's: it screens
 *  at 10% OOM over 4 weeks whatever the rail says (rail.ts gives this tab no
 *  controls). */
export const SCREEN_AXES = { moneyness_pct: 10, tenor_weeks: 4 } as const

export const NO_BASKET = 'No names with an estimable fragility score were found to build a basket.'

/** The name picker's options: the served universe, else the built-in names
 *  until it is in. */
export function assetOptions(universe: UniverseMember[]): { value: string; label: string }[] {
  return universe.length > 0
    ? universe.map((m) => ({ value: m.symbol.toLowerCase(), label: m.name }))
    : PUTLAB_ASSETS
}

export const withLeg = (legs: PortfolioLeg[], i: number, patch: Partial<PortfolioLeg>): PortfolioLeg[] =>
  legs.map((l, k) => (k === i ? { ...l, ...patch } : l))

export const withoutLeg = (legs: PortfolioLeg[], i: number): PortfolioLeg[] => legs.filter((_, k) => k !== i)

/** A leg's weight as a whole-percent share of the basket's. A basket whose
 *  weights sum to 0 divides by 1, so every share reads 0% rather than NaN. */
export function sharePct(weight: number, legs: PortfolioLeg[]): number {
  const totalWeight = legs.reduce((s, l) => s + l.weight, 0) || 1
  return Math.round((weight / totalWeight) * 100)
}

/** The K most fragile names, in the screen's order, as equal-weight legs on
 *  the screen's axes. A name the screen could not score is skipped, not
 *  counted against K. */
export function fragileBasket(ranked: RankedAsset[], k: number): PortfolioLeg[] {
  const picks = ranked.filter((r) => r.fragility_score !== null).slice(0, k)
  return picks.map((r) => ({
    asset: r.asset,
    moneyness_pct: SCREEN_AXES.moneyness_pct,
    tenor_weeks: SCREEN_AXES.tenor_weeks,
    weight: 1,
  }))
}

/** >= 0: the drawdown the mix never took. Combined and summed are both
 *  negative, so the gap between them is what diversification saved. */
export function diversificationSaved(r: PortfolioResponse): number {
  return r.combined_max_drawdown - r.sum_individual_max_drawdown
}

/** What the panel shows below the controls. A failed screen hides the last
 *  backtest's result and shows its own message until the next backtest
 *  starts (the next screen's start does not clear it); otherwise the
 *  backtest's own outcome shows, its failure as the server's message. */
export function basketOutcome(
  backtest: ActionState<unknown, PortfolioResponse>,
  screenFailure: string | null,
): { result: PortfolioResponse | null; error: string | null } {
  if (screenFailure !== null) return { result: null, error: screenFailure }
  switch (backtest.status) {
    case 'ready':
      return { result: backtest.data, error: null }
    case 'error':
    case 'absent':
      return { result: null, error: backtest.message }
    default:
      return { result: null, error: null }
  }
}
