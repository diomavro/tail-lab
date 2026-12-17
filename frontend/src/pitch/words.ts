import { ruleLabel, type EveryDay, type HedgeConfig } from '../content/pitch'
import { fmtFixed } from '../components/putlab/format'

/* What the Pitch writes, as pure functions of the evidence (docs/adr/0038:
 * pure logic leaves the .tsx when its file moves). Lifted verbatim from
 * PitchView.tsx, the local formatters included: they fold into
 * shared/format.ts only in batch 12, where their output is identical.
 */

/** Signed percent with a true minus, at `digits` decimals. */
export function pct(x: number, digits = 1): string {
  return `${x < 0 ? '−' : x > 0 ? '+' : ''}${Math.abs(x * 100).toFixed(digits)}%`
}
/** A level (a yield, a budget), unsigned: "+1.9%" would read as a change. */
export function level(x: number, digits = 1): string {
  return `${(x * 100).toFixed(digits)}%`
}
/** Signed percentage points per year. */
export function pp(x: number | null, digits = 2): string {
  if (x === null) return '—'
  return `${x < 0 ? '−' : '+'}${Math.abs(x * 100).toFixed(digits)}pp/yr`
}
export function bp(x: number): string {
  return `${x < 0 ? '−' : '+'}${Math.abs(x * 10000).toFixed(1)}bp/yr`
}
export function ci(c: readonly number[]): string {
  return `[${fmtFixed(c[0]!)}, ${fmtFixed(c[1]!)}]`
}
/** fmtFixed, or a dash where the generator wrote null (no roll taken). */
export function num(x: number | null, digits = 2): string {
  return x === null ? '—' : fmtFixed(x, digits)
}
/** A signed difference in terminal wealth, at 5 dp so a near-tie shows as one. */
export function signed5(x: number): string {
  return `${x < 0 ? '−' : '+'}${Math.abs(x).toFixed(5)}`
}
/** Timing signals read from the close the put is bought at (pitch_evidence.py). */
export function sameClose(gate: string): boolean {
  return /^(put_rich|put_cost|alpha)/.test(gate)
}
export function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`
}

/** Configs of one rule that share `key` (a span, a put), so the shared part is
 *  written once with the budgets listed: the three budgets of one rule often
 *  share the very same peak put. */
export function sameRule(cs: HedgeConfig[], key: (c: HedgeConfig) => string): HedgeConfig[][] {
  const m = new Map<string, HedgeConfig[]>()
  for (const c of cs) {
    const k = `${c.rule}|${key(c)}`
    m.set(k, [...(m.get(k) ?? []), c])
  }
  return [...m.values()]
}

export const atBudgets = (g: HedgeConfig[]) =>
  `${ruleLabel(g[0]!.rule)}, at ${g.map((c) => (c.budget * 100).toFixed(2)).join('/')}%`
export const fate = (x: number) => (x === 0 ? 'expired worthless' : `ended at ${fmtFixed(x, 2)}× its cost`)

/** Every-session refusals in words, largest first. */
const GUARD_WORDS: Record<string, string> = {
  strike: 'had no listed strike within 1pp of the depth',
  spread: 'quoted a spread over the cap',
  no_bid: 'had no bid',
  no_expiry: 'listed no expiry 28 days out',
  no_quotes: 'had no quotes',
  expiry_beyond_panel: 'would have held a put expiring after the panel ends',
  other: 'were refused by another guard',
}
export function refusalWords(ev: EveryDay): string {
  return Object.entries(ev.refused_by_guard)
    .sort((a, b) => b[1] - a[1])
    .map(([g, n]) => `${n.toLocaleString('en-US')} ${GUARD_WORDS[g] ?? g}`)
    .join(', ')
}
/** Strike-guard refusals from 2013 through 2019. */
export function strikeRefused1319(ev: EveryDay): number {
  return Object.entries(ev.strike_refused_by_year)
    .filter(([y]) => y >= '2013' && y <= '2019')
    .reduce((a, [, n]) => a + n, 0)
}

/** "a return of +227.5 on its premium (228.5× the premium back)": the page
 *  defines return on premium as payback ÷ cost − 1, so the multiple is +1. */
export const backX = (roi: number) => `a return of +${fmtFixed(roi, 1)} on its premium (${fmtFixed(roi + 1, 1)}× the premium back)`
