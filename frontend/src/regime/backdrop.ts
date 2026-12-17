import type { AccuracyResponse } from '../api/client'
import type { RegimeSegment, RegimeTimelineView } from '../api/regime'
import type { ResourceState } from '../shared/resourceState'

/* The Regime tab's arithmetic and wording choices, with no React (docs/adr/0038
 * batch 6), moved out of RegimeView.tsx. signedPct and the card's residual
 * line are verbatim; the rest keeps the view's expressions and conditions, in
 * the same order, as functions the view calls. */

/** A residual (a rate per year, 0.0219 = 2.19%) with its sign always printed,
 *  and a true minus (U+2212): the sign flip between calm and crisis is the
 *  finding, so a positive residual must never print unsigned. */
export const signedPct = (x: number) => `${x >= 0 ? '+' : '−'}${Math.abs(x * 100).toFixed(2)}%`

export interface TimelineSummary {
  /** Sessions across every band; 1 when the counts sum to 0, so a share never divides by zero. */
  total: number
  /** The first segment's start and the last segment's end. */
  first: string
  last: string
  /** The five longest segments, longest first. */
  longest: RegimeSegment[]
}

/** What the timeline shows, or null for a history with no segments (the view
 *  says the history is empty rather than drawing an empty strip). */
export function timelineSummary(regimes: RegimeTimelineView): TimelineSummary | null {
  if (regimes.segments.length === 0) return null
  return {
    total: Object.values(regimes.day_counts).reduce((a, b) => a + b, 0) || 1,
    first: regimes.segments[0]!.start,
    last: regimes.segments[regimes.segments.length - 1]!.end,
    longest: [...regimes.segments].sort((a, b) => b.n_days - a.n_days).slice(0, 5),
  }
}

/** A band's share of the window, as a whole percentage. */
export const bandShare = (days: number, total: number) => Math.round((days / total) * 100)

/** The residuals by regime and the program they replicate, once the accuracy
 *  read is in; none, and no program, until then. */
export function residualsOf(accuracy: ResourceState<AccuracyResponse>): {
  residuals: Record<string, number>
  reference: string | null
} {
  return accuracy.status === 'ready'
    ? { residuals: accuracy.data.model.residual_by_regime, reference: accuracy.data.model.reference }
    : { residuals: {}, reference: null }
}

/** How the residual's sign reads across the bands, off the numbers, never off
 *  which program they replicate (PPUT flips sign in a crisis, PPUT3M does not):
 *  - `flips`: positive in calm and negative in crisis;
 *  - `positive` / `negative`: one sign in every measured band (`crisisIncluded`
 *    says whether crisis is among them);
 *  - `mixed`: anything else that was measured;
 *  - null: nothing measured, so nothing is said. */
export type ResidualSign =
  | { kind: 'flips' }
  | { kind: 'positive'; crisisIncluded: boolean }
  | { kind: 'negative' }
  | { kind: 'mixed' }
  | null

export function residualSign(residuals: Record<string, number>): ResidualSign {
  const calm = residuals.calm
  const crisis = residuals.crisis
  const measured = Object.values(residuals)
  if (calm !== undefined && crisis !== undefined && calm > 0 && crisis < 0) return { kind: 'flips' }
  if (measured.length > 0 && measured.every((v) => v > 0)) return { kind: 'positive', crisisIncluded: crisis !== undefined }
  if (measured.length > 0 && measured.every((v) => v < 0)) return { kind: 'negative' }
  if (measured.length > 0) return { kind: 'mixed' }
  return null
}

/** A band card's residual line. A read in flight is "measuring", a failed one
 *  says so, and only a read that came back without the band is "unmeasured". */
export function residualNote(status: ResourceState<AccuracyResponse>['status'], residual: number | undefined): string {
  return status === 'loading'
    ? 'residual: measuring…'
    : status === 'error'
      ? 'residual not read (request failed)'
      : residual === undefined
        ? 'residual unmeasured'
        : `${signedPct(residual)}/yr residual`
}
