import type { MarksCoverage } from '../api/marks'
import type { Measure } from './marksShared'

/* The Marks grid's arithmetic, with no React (docs/adr/0038 Decision 3: pure
 * logic leaves .tsx when its file moves). MarksChart draws what this builds;
 * grid.test.ts pins it. */

const SESSIONS_PER_YEAR = 252

/** Ink steps for the share of sessions covered: 0 is blank paper. */
export const STEPS = [0.25, 0.5, 0.75, 1] as const

/** The ink step a share falls in (its index in STEPS). */
export const stepOf = (share: number) => STEPS.findIndex((s) => share <= s + 1e-9)

export const years = (sessions: number) => sessions / SESSIONS_PER_YEAR

/** Years to one decimal once there is about a year; days below that. */
export const fmtYears = (sessions: number) => {
  const y = years(sessions)
  return y >= 0.95 ? `${y.toFixed(1)} y` : `${sessions} d`
}

/** Every calendar month from `first` to `last` ('YYYY-MM'), both included. */
export function monthsBetween(first: string, last: string): string[] {
  const out: string[] = []
  let [y, m] = first.split('-').map(Number) as [number, number]
  const [ly, lm] = last.split('-').map(Number) as [number, number]
  while (y < ly || (y === ly && m <= lm)) {
    out.push(`${y}-${String(m).padStart(2, '0')}`)
    m += 1
    if (m > 12) {
      m = 1
      y += 1
    }
  }
  return out
}

export type GridCell =
  | { kind: 'uncollected'; why: string; share: 0 }
  | { kind: 'held'; sessions: number; held: number; share: number }

export interface Grid {
  months: string[]
  depths: number[]
  cell: (month: string, oom: number) => GridCell
}

/** The grid for one tenor band and measure: every month any source spans,
 *  every depth bucket down to the deepest any source stored. A cell is
 *  `uncollected` when no source covers its month or its source never stored
 *  a strike that deep, and `held` (possibly with nothing held) otherwise. */
export function buildGrid(data: MarksCoverage, band: number, measure: Measure): Grid {
  const firsts = data.sources.map((s) => s.months[0]!).sort()
  const lasts = data.sources.map((s) => s.months[s.months.length - 1]!).sort()
  const months = monthsBetween(firsts[0]!, lasts[lasts.length - 1]!)
  const deepest = Math.max(...data.sources.map((s) => s.stored_depth_pct))
  const depths: number[] = []
  for (let o = 0; o < deepest; o += data.oom_step) depths.push(o)

  // month -> (source depth, sessions, oom -> held)
  const byMonth = new Map<string, { depth: number; sessions: number; held: Map<number, number> }>()
  for (const s of data.sources) {
    s.months.forEach((m, i) => byMonth.set(m, { depth: s.stored_depth_pct, sessions: s.month_sessions[i]!, held: new Map() }))
    for (const [mi, oom, b, usable, traded] of s.cells) {
      if (b !== band) continue
      byMonth.get(s.months[mi]!)!.held.set(oom, measure === 'usable' ? usable : traded)
    }
  }

  const cell = (month: string, oom: number): GridCell => {
    const m = byMonth.get(month)
    if (!m) return { kind: 'uncollected', why: 'No quote source covers this month.', share: 0 }
    if (oom >= m.depth) return { kind: 'uncollected', why: `This source never stored strikes past ${m.depth}% out.`, share: 0 }
    const held = m.held.get(oom) ?? 0
    return { kind: 'held', sessions: m.sessions, held, share: held / m.sessions }
  }
  return { months, depths, cell }
}
