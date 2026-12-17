import { useMemo, useState } from 'react'
import type { EquityPoint, PutBacktestCycle } from '../api/client'
import { fmtDollar } from '../components/putlab/format'
import { curveModel, curveShown, H, nearestIndex, PAD, settledDates, W } from './equityCurve'

/* Cumulative P&L of a basket, on one date axis.
 *
 * Rendered declaratively rather than by imperative DOM building in an effect
 * (which is how the tape works too, for the same reason): the same data always
 * produces the same markup, so what is on screen can be asserted rather than
 * inferred. Axis labels are HTML in the gutter beside the SVG, not SVG <text>.
 * The geometry is equityCurve.ts's.
 */

interface Props {
  equityCurve: EquityPoint[]
  /** Daily mark-to-model curve for a single-name backtest. Optional: the
   *  Portfolio combined view has no per-day MTM (only a realized curve over the
   *  union of leg expiries) and falls back to equityCurve. */
  mtmCurve?: EquityPoint[]
  cycles: PutBacktestCycle[]
}

export function EquityCurve({ equityCurve, mtmCurve, cycles }: Props) {
  const [hover, setHover] = useState<number | null>(null)
  const { isDaily, curve } = curveShown(equityCurve, mtmCurve)

  const model = useMemo(() => curveModel(curve), [curve])

  if (!model) return null
  const { X, Y } = model
  const marked = settledDates(cycles)
  const hovered = hover == null ? null : model.pts[hover]

  return (
    <>
      <div className="pl-pane-label">
        {isDaily
          ? 'Marked to model daily — the open put fluctuates and settles at each expiry'
          : 'Running net P&L — premium paid out, payoffs collected at each expiry'}
      </div>
      <div className="pl-chart pl-chart-equity">
        <svg
          viewBox={`0 0 ${W} ${H}`}
          role="img"
          aria-label="Cumulative profit and loss over time"
          onPointerLeave={() => setHover(null)}
          onPointerMove={(e) => {
            const rect = e.currentTarget.getBoundingClientRect()
            const x = ((e.clientX - rect.left) / rect.width) * W
            setHover(nearestIndex(model, x))
          }}
        >
          {model.ticks.map((v) => (
            <line key={v} className="pl-tape-grid" x1={PAD} x2={W - PAD} y1={Y(v)} y2={Y(v)} />
          ))}
          <path className="pl-eq-area" d={model.area} />
          <line className="pl-tape-zero" x1={PAD} x2={W - PAD} y1={model.zeroY} y2={model.zeroY} />
          <path className="pl-tape-pnl" d={model.line} />
          {model.pts
            .filter((p) => marked.has(p.date))
            .map((p) => (
              <circle key={p.date} className="pl-eq-settle" cx={X(p.t)} cy={Y(p.v)} r={4} />
            ))}
          {hovered && (
            <line className="pl-eq-cursor" x1={X(hovered.t)} x2={X(hovered.t)} y1={PAD} y2={H - PAD} />
          )}
        </svg>
        {model.ticks.map((v) => (
          <span className="pl-ytick" key={`y${v}`} style={{ top: `${(Y(v) / H) * 100}%` }}>
            {fmtDollar(v)}
          </span>
        ))}
      </div>
      <div className="pl-xticks">
        <span>{model.first}</span>
        <span aria-live="polite">
          {hovered ? `${hovered.date} · ${fmtDollar(hovered.v)}` : ''}
        </span>
        <span>{model.last}</span>
      </div>
    </>
  )
}
