import { useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { RegimeTimelineView } from '../api/client'
import type { MarksSource } from '../api/marks'
import { Th } from '../components/putlab/Th'
import { REGIME_FILL, REGIME_ORDER } from '../shared/regimeColors'
import { useResource } from '../shared/useResource'
import { buildGrid, fmtYears, STEPS, stepOf, years } from './grid'
import { BAND_LABEL, type Measure } from './marksShared'
import { marksCoverage, shownCoverage } from './resources'
import { placeTip, placeTipTop, TIP_GAP, type Hover } from './tip'

/* "Do we even hold a quote there?"
 *
 * Read BEFORE any result: a rule tested at 16% OOM on a handful of sessions is a
 * model result wearing a market label. The grid is time across, depth out of
 * the money down; a cell's ink is the share of that month's sessions with at
 * least one usable put in the bucket (positive bid, spread within the marking
 * bar). Hatching means NOTHING WAS COLLECTED -- either no source covers the
 * month, or the source never stored a strike that deep -- which is a different
 * absence from "collected, and nobody quoted it" (a blank cell).
 *
 * The bar beside each row is the same question summed: years of usable quotes
 * at that depth, split by the regime each session was in, so "how much crisis
 * data do we have at 30% out" is one glance across.
 *
 * MarksChart is the read and the chart for ONE symbol; it has no name picker
 * and no controls of its own. The Marks tab (MarksView) wraps it with its
 * picker and the tenor / measure / depth controls; the Workspace's data-coverage
 * section mounts it, lazily, for the name on screen. One component, two homes.
 */

const SOURCE_LABEL: Record<MarksSource, string> = { optionsdx: 'optionsDX archive', chain: 'Forward sweep' }
const stepFill = (i: number) => `color-mix(in srgb, var(--cyan) ${[22, 45, 70, 100][i]}%, var(--paper-2))`

const ROW_H = 10
const GRID_W = 760
const LABEL_W = 46
const BAR_W = 200
const RIBBON_H = 8
const TOP = RIBBON_H + 6

interface Props {
  symbol: string
  regimes: RegimeTimelineView | null
  band: number
  measure: Measure
  focus: number
  onFocus: (oom: number) => void
}

export function MarksChart({ symbol, regimes, band, measure, focus, onFocus }: Props) {
  const [hover, setHover] = useState<Hover | null>(null)
  const read = useResource(marksCoverage, { symbol })
  const load = shownCoverage(read, symbol)
  const tipRef = useRef<HTMLDivElement>(null)
  const [tipAt, setTipAt] = useState<{ left: number; top: number } | null>(null)
  // Measure the rendered tip, then place it: its size depends on its text.
  useLayoutEffect(() => {
    const tip = tipRef.current
    setTipAt(
      hover && tip ? { left: placeTip(hover, tip.offsetWidth), top: placeTipTop(hover, tip.offsetHeight) } : null,
    )
  }, [hover])

  const data = load.status === 'ready' ? load.data : null
  const grid = useMemo(() => (data ? buildGrid(data, band, measure) : null), [data, band, measure])

  if (!data || !grid) {
    return load.status === 'error' ? (
      <p className="pl-caveat" role="alert">
        The coverage could not be read: {load.message}.
      </p>
    ) : (
      <p className="pl-status" role="status" aria-live="polite">
        Counting the quotes the lake holds for {symbol.toUpperCase()}…
      </p>
    )
  }

  const bandName = data.bands[band]!
  const rowsByOom = new Map(data.depth.filter((r) => r.band === bandName).map((r) => [r.oom, r]))
  const focusRow = rowsByOom.get(focus)
  const focusHeld = focusRow ? (measure === 'usable' ? focusRow.usable_sessions : focusRow.traded_sessions) : 0
  const maxBar = Math.max(1, ...grid.depths.map((o) => rowsByOom.get(o)?.usable_sessions ?? 0))
  const height = TOP + grid.depths.length * ROW_H
  const colW = GRID_W / grid.months.length
  const x = (i: number) => LABEL_W + i * colW
  const monthIdx = new Map(grid.months.map((m, i) => [m, i]))
  const hovered = hover ? grid.cell(hover.month, hover.oom) : null

  return (
    <div>
      <div className="pl-hero">
        <div>
          <div className="pl-kicker" style={{ marginBottom: 6 }}>
            {data.symbol.toUpperCase()} · {focus}–{focus + data.oom_step}% out · {BAND_LABEL[bandName]}
          </div>
          <div className="pl-hero-fig" data-testid="marks-hero">
            <span className="pl-hero-num">{years(focusHeld).toFixed(1)}</span>
            <span className="pl-hero-unit">years of {measure === 'usable' ? 'usable quotes' : 'traded strikes'}</span>
          </div>
          <p className="pl-hero-sentence">
            {focusRow && measure === 'usable' ? (
              <>
                {REGIME_ORDER.map((r, i) => (
                  <span key={r}>
                    {i > 0 && (i === REGIME_ORDER.length - 1 ? ' and ' : ', ')}
                    <strong>{years(focusRow.usable_by_regime[r] ?? 0).toFixed(1)}</strong> in {r}
                  </span>
                ))}
                . Click a row to read another depth.
              </>
            ) : focusRow ? (
              <>Sessions where some strike in the bucket printed volume. Click a row to read another depth.</>
            ) : (
              <>Nothing held at this depth and tenor. Click a row to read another depth.</>
            )}
          </p>
        </div>
        <dl className="pl-brokenout" aria-label="Quote sources">
          <div className="pl-kicker">Sources</div>
          {data.sources.map((s) => (
            <div className="pl-brokenout-row" key={s.source}>
              <dt>{SOURCE_LABEL[s.source]}</dt>
              <dd>
                {s.first} → {s.last} · {s.sessions.toLocaleString()} sessions · to {s.stored_depth_pct}% out
              </dd>
            </div>
          ))}
          <div className="pl-brokenout-row">
            <dt>Price series</dt>
            <dd>{data.price_span ? `${data.price_span[0]} → ${data.price_span[1]}` : 'none in the lake'}</dd>
          </div>
        </dl>
      </div>

      <section className="pl-section">
        <div className="pl-section-head">
          <h3>Where a quote is held</h3>
        </div>
        <div className="pl-marks-legend">
          <span>Share of the month&rsquo;s sessions:</span>
          {STEPS.map((s, i) => (
            <span key={s}>
              <i style={{ background: stepFill(i) }} />
              {i === 0 ? 'up to 25%' : `to ${s * 100}%`}
            </span>
          ))}
          <span>
            <i className="pl-marks-blank" />
            held, unquoted
          </span>
          <span>
            <i className="pl-marks-hatch" />
            never collected
          </span>
          {REGIME_ORDER.map((r) => (
            <span key={r}>
              <i style={{ background: REGIME_FILL[r] }} />
              {r}
            </span>
          ))}
        </div>
        <div className="pl-scroll pl-marks-wrap">
          <svg
            className="pl-marks-grid"
            viewBox={`0 0 ${LABEL_W + GRID_W + 12 + BAR_W + 52} ${height + 30}`}
            role="img"
            aria-label={`${data.symbol.toUpperCase()} put quotes held by month and depth out of the money, ${BAND_LABEL[bandName]}`}
            onMouseLeave={() => setHover(null)}
          >
            <defs>
              <pattern id="marks-hatch" width="4" height="4" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
                <rect width="4" height="4" fill="var(--paper)" />
                <line x1="0" y1="0" x2="0" y2="4" stroke="var(--ink-25)" strokeWidth="1.5" />
              </pattern>
            </defs>

            {/* Regime ribbon: the backdrop each column of quotes was taken in. */}
            {regimes?.segments.map((seg) => {
              const last = grid.months.length - 1
              const sm = seg.start.slice(0, 7)
              const em = seg.end.slice(0, 7)
              if (em < grid.months[0]! || sm > grid.months[last]!) return null
              const from = monthIdx.get(sm) ?? 0
              const to = monthIdx.get(em) ?? last
              return (
                <rect
                  className="pl-marks-ribbon"
                  key={`${seg.regime}-${seg.start}`}
                  x={x(from)}
                  y={0}
                  width={Math.max(colW * 0.5, (to - from + 1) * colW)}
                  height={RIBBON_H}
                  fill={REGIME_FILL[seg.regime]}
                >
                  <title>{`${seg.regime}: ${seg.start} → ${seg.end}`}</title>
                </rect>
              )
            })}

            {grid.depths.map((oom, r) => {
              const y = TOP + r * ROW_H
              const row = rowsByOom.get(oom)
              const isFocus = oom === focus
              return (
                <g
                  key={oom}
                  className={isFocus ? 'pl-marks-row is-focus' : 'pl-marks-row'}
                  onClick={() => onFocus(oom)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault()
                      onFocus(oom)
                    }
                  }}
                  tabIndex={0}
                  role="button"
                  aria-label={`Read ${oom}–${oom + data.oom_step}% out`}
                  aria-pressed={isFocus}
                  data-oom={oom}
                >
                  <text x={LABEL_W - 6} y={y + ROW_H - 2} textAnchor="end" className="pl-marks-axis">
                    {oom % 10 === 0 || isFocus ? `${oom}%` : ''}
                  </text>
                  {grid.months.map((m, i) => {
                    const c = grid.cell(m, oom)
                    const fill =
                      c.kind === 'uncollected'
                        ? 'url(#marks-hatch)'
                        : c.share <= 0
                          ? 'var(--paper-2)'
                          : stepFill(stepOf(c.share))
                    return (
                      <rect
                        key={m}
                        className="pl-marks-cell"
                        x={x(i)}
                        y={y}
                        width={colW + 0.02}
                        height={ROW_H - 1}
                        fill={fill}
                        onMouseEnter={(e) => {
                          const wrap = e.currentTarget.closest('.pl-marks-wrap')
                          if (!wrap) return
                          const box = e.currentTarget.getBoundingClientRect()
                          const frame = wrap.getBoundingClientRect()
                          const svg = e.currentTarget.ownerSVGElement
                          if (!svg) return
                          const dx = wrap.scrollLeft - frame.left
                          const dy = wrap.scrollTop - frame.top
                          setHover({
                            month: m,
                            oom,
                            cellLeft: box.left + dx,
                            cellRight: box.right + dx,
                            cellTop: box.top + dy,
                            cellBottom: box.bottom + dy,
                            viewLeft: wrap.scrollLeft,
                            viewRight: wrap.scrollLeft + wrap.clientWidth,
                            contentBottom: svg.getBoundingClientRect().bottom + dy,
                          })
                        }}
                      />
                    )
                  })}
                  {/* Years held at this depth, stacked by regime. */}
                  {(() => {
                    let at = LABEL_W + GRID_W + 12
                    return REGIME_ORDER.map((reg) => {
                      const n = row?.usable_by_regime[reg] ?? 0
                      const w = (n / maxBar) * BAR_W
                      const rect = (
                        <rect key={reg} className="pl-marks-bar" data-regime={reg} x={at} y={y + 1} width={w} height={ROW_H - 3} fill={REGIME_FILL[reg]}>
                          <title>{`${oom}% out, ${reg}: ${fmtYears(n)}`}</title>
                        </rect>
                      )
                      at += w
                      return rect
                    })
                  })()}
                  <text x={LABEL_W + GRID_W + 12 + BAR_W + 4} y={y + ROW_H - 2} className="pl-marks-axis">
                    {row && (oom % 10 === 0 || isFocus) ? fmtYears(row.usable_sessions) : ''}
                  </text>
                  {/* The keyboard ring: the whole row, drawn only on focus-visible,
                      after the cells so none of them paints over it. */}
                  <rect
                    className="pl-marks-rowring"
                    x={LABEL_W - 1}
                    y={y - 1}
                    width={GRID_W + 2}
                    height={ROW_H + 1}
                    fill="none"
                  />
                  {isFocus && (
                    <rect
                      x={LABEL_W - 1}
                      y={y - 1}
                      width={GRID_W + 2}
                      height={ROW_H + 1}
                      fill="none"
                      className="pl-marks-focus"
                    />
                  )}
                </g>
              )
            })}

            {/* Year ticks, and the span a roll backtest can use (needs a price). */}
            {grid.months.map((m, i) =>
              m.endsWith('-01') && Number(m.slice(0, 4)) % 2 === 0 ? (
                <text key={m} x={x(i)} y={height + 11} className="pl-marks-axis">
                  {m.slice(0, 4)}
                </text>
              ) : null,
            )}
            {data.price_span &&
              data.price_span[1].slice(0, 7) >= grid.months[0]! &&
              data.price_span[0].slice(0, 7) <= grid.months[grid.months.length - 1]! &&
              (() => {
                const a = monthIdx.get(data.price_span[0].slice(0, 7)) ?? 0
                const b = monthIdx.get(data.price_span[1].slice(0, 7)) ?? grid.months.length - 1
                return (
                  <g className="pl-marks-price">
                    <line x1={x(a)} x2={x(b + 1)} y1={height + 20} y2={height + 20} />
                    <text x={x(a)} y={height + 29}>
                      price series — a roll backtest needs both
                    </text>
                  </g>
                )
              })()}
            <text x={LABEL_W + GRID_W + 12} y={height + 11} className="pl-marks-axis">
              years of usable quotes, by regime
            </text>
          </svg>
          {hover && hovered && (
            <div
              className="pl-marks-tip"
              role="tooltip"
              ref={tipRef}
              style={{
                left: tipAt?.left ?? hover.cellRight + TIP_GAP,
                top: tipAt?.top ?? hover.cellBottom + 4,
                visibility: tipAt === null ? 'hidden' : 'visible',
              }}
            >
              <strong>
                {hover.month} · {hover.oom}–{hover.oom + data.oom_step}% out
              </strong>
              <br />
              {hovered.kind === 'uncollected'
                ? hovered.why
                : `${hovered.held} of ${hovered.sessions} sessions ${measure === 'usable' ? 'with a usable quote' : 'traded'}`}
            </div>
          )}
        </div>
        <p className="pl-note">
          Usable means a positive bid and a spread within {Math.round(data.max_relative_spread * 100)}% of mid
          &mdash; the bar a quote must clear to mark a position. One quote anywhere in the 2-point bucket counts the
          session, so a held cell says a strike there <em>could</em> be priced, not that every strike could.
        </p>
      </section>

      <section className="pl-section">
        <details>
          <summary>The same counts as a table</summary>
          <div className="pl-scroll">
            <table className="pl-table" aria-label="Sessions of quotes held by depth">
              <thead>
                <tr>
                  <th data-noexplain="row-label">Out of the money</th>
                  <Th concept="usable_quote" className="num">
                    Usable
                  </Th>
                  <Th concept="traded_quote" className="num">
                    Traded
                  </Th>
                  {REGIME_ORDER.map((r) => (
                    <Th concept="regime" className="num" key={r}>
                      {r}
                    </Th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {grid.depths.map((oom) => {
                  const row = rowsByOom.get(oom)
                  return (
                    <tr key={oom}>
                      <td>
                        {oom}–{oom + data.oom_step}%
                      </td>
                      <td className="num bold">{fmtYears(row?.usable_sessions ?? 0)}</td>
                      <td className="num">{fmtYears(row?.traded_sessions ?? 0)}</td>
                      {REGIME_ORDER.map((r) => (
                        <td className="num" key={r}>
                          {fmtYears(row?.usable_by_regime[r] ?? 0)}
                        </td>
                      ))}
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </details>
      </section>
    </div>
  )
}
