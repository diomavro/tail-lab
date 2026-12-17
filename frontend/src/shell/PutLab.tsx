import { Component, Suspense, lazy, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import type { UniverseMember } from '../api/client'
import { deltaLabel, PUTLAB_DEFAULT_CONTROLS, type PutLabControls, type RankSort } from '../components/putlab/types'
import { WorkspaceView } from '../components/putlab/views/WorkspaceView'
import { fmtPrice } from '../components/putlab/format'
import { FeedbackPanel } from './FeedbackPanel'
import { ParamRail } from './ParamRail'
import './putlab.css'
import { RAIL } from './rail'
import { useMarketReads, useShellReads } from './reads'
import { TAB_LABEL, type TabId } from './tabs'
import { TabNav } from './TabNav'

/* The workspace shell.
 *
 * Two structural changes from the file this replaces:
 *
 *  1. Screen and Backtest are one tab. The old split meant picking a name on one
 *     tab and reading its result on another, with the ranking pinned above both
 *     to bridge the gap. Now the ranking is a one-line strip at the top of the
 *     Workspace that expands to the full table, and a click lands the result in
 *     the same view.
 *  2. One control surface. The old QuestionBar (Screen/Portfolio) and
 *     ChartCockpit (Backtest) were two competing ways to set the same four
 *     params, so a user had to learn where the controls lived per tab.
 *     ParamRail is the only one. It shows only the controls the open tab
 *     reads, and a tab that reads none gives its full width to the result.
 *
 * The page scrolls normally. The old fixed 100dvh shell with an inner scroller
 * pinned four bands above the result, which left the hero chart a few hundred
 * pixels on a laptop.
 */

/** The Pitch carries its whole study (content/pitch_evidence.json) in its
 *  chunk, so only a visitor who opens the tab downloads it. */
const PitchView = lazy(() => import('../components/putlab/views/PitchView').then((m) => ({ default: m.PitchView })))
// Every tab but the opening Workspace is its own chunk, so the first plot
// waits only on the code that draws it.
const BakeOffView = lazy(() => import('../components/putlab/views/BakeOffView').then((m) => ({ default: m.BakeOffView })))
const GlossaryView = lazy(() => import('../components/putlab/views/GlossaryView').then((m) => ({ default: m.GlossaryView })))
const PortfolioView = lazy(() => import('../components/putlab/views/PortfolioView').then((m) => ({ default: m.PortfolioView })))
const MarksView = lazy(() => import('../components/putlab/views/MarksView').then((m) => ({ default: m.MarksView })))
const RegimeView = lazy(() => import('../components/putlab/views/RegimeView').then((m) => ({ default: m.RegimeView })))
const OverlayView = lazy(() => import('../book/OverlayView').then((m) => ({ default: m.OverlayView })))
const SurfaceView = lazy(() => import('../components/putlab/views/SurfaceView').then((m) => ({ default: m.SurfaceView })))

/** A chunk that fails to load (a deploy replaced its hashed file while the
 *  page was open, or the network dropped) throws out of Suspense; without a
 *  boundary React unmounts the whole app. This keeps every other tab. */
class ChunkBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false }
  static getDerivedStateFromError() {
    return { failed: true }
  }
  render() {
    return this.state.failed ? (
      <p className="pl-note" role="alert">
        This tab could not load. Reload the page.
      </p>
    ) : (
      this.props.children
    )
  }
}

/** Tabs whose results come from the trailing-RV Black-Scholes backtester --
 *  the only ones the global "model-priced on trailing RV" notes describe. */
const RV_PRICED_TABS: readonly TabId[] = ['workspace', 'portfolio', 'bakeoff']

/** Paper is the light sheet, plate the negative. Persisted, never inferred from
 *  the OS: which sheet a trading page prints on is the reader's call. */
export type Sheet = 'paper' | 'plate'

// The rail and main sit side by side only while the page's content box holds
// both: the rail's 260px basis, the 40px gap and main's 520px basis (the
// .pl-shell flex rules in putlab.css). Below that the row would wrap, and a
// wrapped rail above the result is the narrow layout -- collapsed behind a
// toggle, not sticky (a sticky wrapped rail scrolls the result under itself).
// Measured on the page's own box, not the window, so an embedded or
// split-screen sheet lays out by the room it actually has.
const SIDE_BY_SIDE_PX = 260 + 40 + 520
// Back to side by side only with this much room to spare. A classic scrollbar
// (~15px) appears on the taller wide page and goes on the shorter narrow one;
// with a single threshold that toggled the layout every frame between ~891
// and ~908px of window.
const HYSTERESIS_PX = 24

/** The universe before it is read, or when it cannot be. */
const NO_MEMBERS: UniverseMember[] = []

const SHEET_KEY = 'putlab.sheet'

function readSheet(): Sheet {
  try {
    return localStorage.getItem(SHEET_KEY) === 'plate' ? 'plate' : 'paper'
  } catch {
    return 'paper' // private windows and blocked site data both throw here
  }
}

export function PutLab() {
  const [controls, setControls] = useState<PutLabControls>(PUTLAB_DEFAULT_CONTROLS)
  const [tab, setTab] = useState<TabId>('workspace')
  // Lives here, not in the strip, so a tab round trip (which unmounts the
  // Workspace) keeps the order. Not persisted: a fresh visit opens on
  // fragility, not on the in-sample-best view.
  const [rankSort, setRankSort] = useState<RankSort>('fragility')
  const [sheet, setSheet] = useState<Sheet>(readSheet)
  const [narrow, setNarrow] = useState(false)
  const wrapRef = useRef<HTMLDivElement>(null)

  const update = (patch: Partial<PutLabControls>) => setControls((c) => ({ ...c, ...patch }))
  const openTab = setTab

  useEffect(() => {
    try {
      localStorage.setItem(SHEET_KEY, sheet)
    } catch {
      // A sheet that cannot be remembered still has to render.
    }
  }, [sheet])

  // A layout effect, so a phone never paints the wide layout first and then
  // collapses it.
  useLayoutEffect(() => {
    const el = wrapRef.current
    if (!el) return
    // The exact content width: clientWidth rounds to a whole pixel, and the
    // flex row wraps on the fraction, so 819.5px of content read as 820.
    const decide = (content: number) =>
      setNarrow((was) => (was ? content < SIDE_BY_SIDE_PX + HYSTERESIS_PX : content < SIDE_BY_SIDE_PX))
    const cs = getComputedStyle(el)
    decide(el.getBoundingClientRect().width - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight))
    const ro = new ResizeObserver((entries) => {
      const entry = entries[0]
      if (entry) decide(entry.contentRect.width)
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [])

  const market = useMarketReads()
  // The rail and the Portfolio fall back to their built-in names until the
  // universe is in, or if it never comes.
  const universe = market.universe.status === 'ready' ? market.universe.data : NO_MEMBERS
  const regimes = market.regimes.status === 'ready' ? market.regimes.data : null
  const vix = market.vix.status === 'ready' ? market.vix.data : null

  const {
    backtest,
    regimeVerdict,
    accuracy,
    sweep,
    cadence,
    dataQuality,
    ranking,
    signalStrip,
    signalHeadline,
    surface,
    smile,
  } = useShellReads(controls, tab)

  /** Picking a row lands on the cell that row advertised -- the ranking's
   *  headline is each name's best cell over its whole strike x tenor grid, so
   *  opening at the previously selected strike would show a different (usually
   *  worse) number than the row the reader just clicked. */
  const selectAsset = (asset: string, best?: { moneyness_pct: number; tenor_weeks: number }) => {
    // A row's best cell is a moneyness cell, so landing on it switches the
    // rule back -- otherwise the page would open on a different strike.
    update(best ? { asset, ...best, strike_rule: 'moneyness' } : { asset })
    openTab('workspace')
  }

  const bt = backtest.status === 'ready' ? backtest.data : null
  const dq = dataQuality.status === 'ready' ? dataQuality.data : null
  const cad = cadence.status === 'ready' ? cadence.data : null

  const same = (a: string) => a.toLowerCase() === controls.asset.toLowerCase()
  // A read is shown only for the name it was made for: for one debounce after
  // a name change the previous name's payload is still 'ready'.
  const sv =
    tab === 'surface' && surface.status === 'ready' && same(surface.data.asset) ? surface.data.surface : null
  const btHere = tab === 'workspace' && bt && same(bt.asset) ? bt : null
  // Only a read this tab shows: the backtest's on the Workspace, the chain
  // session's on the Surface. Elsewhere the backtest read is gated off and
  // would be the last Workspace run's.
  const asOf = btHere
    ? btHere.as_of
    : sv && surface.status === 'ready'
      ? surface.data.as_of
      : null
  // One name's identity (and its data-quality tag) heads the dateline only on
  // the tabs that read that name: elsewhere it would describe a position the
  // tab is not showing. The backtest's spot, strike and r likewise only on the
  // Workspace -- its read is gated off every other tab, so off-tab it is the
  // last Workspace run's, possibly for another name.
  const namesAsset = RAIL[tab].includes('universe')

  const dateline = useMemo(() => {
    const rows: { k: string; v: string }[] = []
    const member = universe.find((m) => m.symbol.toLowerCase() === controls.asset.toLowerCase())
    if (tab === 'book') {
      rows.push({ k: 'Underlying', v: 'S&P 500 total return' })
    } else if (namesAsset) {
      rows.push({ k: 'Name', v: `${controls.asset.toUpperCase()} ${member?.name ?? ''}`.trim() })
    }
    if (tab === 'surface') {
      // The Surface's own session, not the backtest's: its spot is the chain's.
      if (sv) {
        const anchor = sv.anchors.readings[0]
        rows.push({ k: 'Spot', v: fmtPrice(sv.spot) })
        if (anchor) rows.push({ k: 'Anchor', v: `K ${anchor.strike.toFixed(0)} · ${sv.moneyness_pct}% OOM` })
        rows.push({ k: 'Expiry', v: `${sv.expiration} · ${sv.t_days} days` })
      }
    } else if (btHere) {
      rows.push({ k: 'Spot', v: fmtPrice(btHere.spot) })
      const last = btHere.cycles[btHere.cycles.length - 1]
      rows.push({
        k: 'Strike',
        // The run's own rule, never the rail's: for one debounce they differ.
        v:
          btHere.strike_rule === 'delta' && btHere.target_delta != null
            ? `${deltaLabel(btHere.target_delta)} · latest roll K ${last ? fmtPrice(last.strike) : '—'}`
            : `${fmtPrice(btHere.spot * (1 - (btHere.moneyness_pct ?? 0) / 100))} (${btHere.moneyness_pct}% OOM)`,
      })
      rows.push({ k: 'r', v: `${(btHere.rate * 100).toFixed(2)}%` })
    }
    if (regimes) rows.push({ k: 'Regime', v: regimes.current })
    if (vix) rows.push({ k: 'VIX', v: vix.close.toFixed(1) })
    return rows
  }, [tab, namesAsset, universe, controls.asset, btHere, sv, regimes, vix])

  const railSections = RAIL[tab]

  const view = (id: TabId): ReactNode => {
    switch (id) {
      case 'workspace':
        return (
          <WorkspaceView
            controls={controls}
            onChange={update}
            backtest={backtest}
            sweep={sweep}
            accuracy={accuracy}
            ranking={ranking}
            signalLine={signalStrip}
            rankSort={rankSort}
            onRankSort={setRankSort}
            onOpenBakeOff={() => openTab('bakeoff')}
            regimeVerdict={regimeVerdict}
            regimes={regimes}
            onSelectAsset={selectAsset}
          />
        )
      case 'portfolio':
        return <PortfolioView universe={universe} controls={controls} />
      case 'book':
        return <OverlayView narrow={narrow} />
      case 'bakeoff':
        return <BakeOffView controls={controls} headline={signalHeadline} />
      case 'regime':
        return <RegimeView regimes={market.regimes} vix={vix} accuracy={accuracy} />
      case 'marks':
        return <MarksView asset={controls.asset} regimes={regimes} />
      case 'surface':
        return <SurfaceView surface={surface} smile={smile} controls={controls} narrow={narrow} />
      case 'glossary':
        return <GlossaryView />
      case 'pitch':
        return <PitchView />
    }
  }

  return (
    <div className="putlab-root" data-theme={sheet}>
      <div className={`pl-wrap${narrow ? ' is-narrow' : ''}`} ref={wrapRef}>
        <div className="pl-rule-thick" />
        <header className="pl-masthead">
          <div className="pl-brand">
            <h1>Put Lab</h1>
            <span className="pl-brand-sub">Tail&nbsp;Risk Desk</span>
          </div>
          <div className="pl-masthead-right">
            {asOf && <span className="pl-micro">{asOf}</span>}
            <div className="pl-seg" role="radiogroup" aria-label="Sheet">
              {(['paper', 'plate'] as Sheet[]).map((s) => (
                <label className="pl-seg-opt" key={s}>
                  <input type="radio" name="pl-sheet" checked={sheet === s} onChange={() => setSheet(s)} />
                  {s === 'paper' ? 'Paper' : 'Plate'}
                </label>
              ))}
            </div>
          </div>
        </header>
        <div className="pl-rule-thin" />

        <dl className="pl-dateline">
          {dateline.map((r) => (
            <span key={r.k}>
              <dt>{r.k}</dt>
              <dd>{r.v}</dd>
            </span>
          ))}
          {namesAsset && dq && (
            <span className={`pl-tag ${dq.n_suspicious === 0 ? 'pl-tag-ok' : 'pl-tag-bad'}`}>
              {dq.n_suspicious === 0
                ? `Data clean · ${dq.n_bars} bars`
                : `${dq.n_suspicious} flagged of ${dq.n_bars}`}
            </span>
          )}
          {/* Only the tabs that show trailing-RV backtest results carry this badge;
              the others state their own pricing beside each result, or show none. */}
          {RV_PRICED_TABS.includes(tab) && (
            <span className="pl-caveat pl-micro">Model-priced · Black&ndash;Scholes on trailing RV</span>
          )}
        </dl>
        <div className="pl-rule-hair" />

        <TabNav activeTab={tab} onChange={openTab} narrow={narrow} />

        <div className="pl-shell">
          {railSections.length > 0 && (
            <ParamRail
              // Remount per tab: a narrow rail opened on one tab starts
              // collapsed on the next, and the filter query does not leak.
              key={tab}
              tab={tab}
              tabLabel={TAB_LABEL[tab]}
              controls={controls}
              onChange={update}
              universe={universe}
              dataQuality={dq}
              cadence={cad}
              asOf={asOf}
              narrow={narrow}
            />
          )}

          <main className="pl-main" role="tabpanel" id={`panel-${tab}`} aria-labelledby={`tab-${tab}`} tabIndex={0}>
            {tab === 'workspace' ? (
              view(tab)
            ) : (
              // Keyed on the tab: one chunk that failed to load must not blank the others.
              <ChunkBoundary key={tab}>
                <Suspense fallback={<p className="pl-note">Loading…</p>}>{view(tab)}</Suspense>
              </ChunkBoundary>
            )}
          </main>
        </div>

        <footer className="pl-footer">
          <p>
            {RV_PRICED_TABS.includes(tab) ? (
              <>
                <strong>Model-priced, not historical quotes.</strong> The underlying path is real daily OHLCV
                from the lake; every option premium is a Black&ndash;Scholes model price with trailing realized
                volatility standing in for implied (see adr/0004).
              </>
            ) : tab === 'glossary' ? null : (
              <>Each result on this tab states how it was priced, beside the result.</>
            )}{' '}
            tail-lab never trades &mdash; it hands you the read, you place the trade by hand.
          </p>
          <FeedbackPanel />
        </footer>
      </div>
    </div>
  )
}
