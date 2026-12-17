import { Component, Suspense, lazy, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import {
  ApiError,
  fetchAccuracy,
  fetchCadence,
  fetchDataQuality,
  fetchSignalTest,
  fetchPutBacktest,
  fetchPutLabLeaderboard,
  fetchRegimes,
  fetchRegimeVerdict,
  fetchSurface,
  fetchVolSurface,
  fetchSweep,
  fetchUniverse,
  fetchVixStretch,
  type AccuracyResponse,
  type CadenceResponse,
  type DataQualityResponse,
  type SignalTestResult,
  type PutBacktestResponse,
  type PutLabLeaderboardResponse,
  type RegimeTimelineView,
  type RegimeVerdictResponse,
  type SurfaceResponse,
  type VolSurfaceResponse,
  type SweepResponse,
  type UniverseMember,
  type VixStretchResponse,
} from '../../api/client'
import { FeedbackPanel } from '../FeedbackPanel'
import { fmtPrice } from './format'
import { ParamRail } from './ParamRail'
import './putlab.css'
import { RAIL } from './rail'
import { TAB_LABEL } from './tabs'
import { TabNav } from './TabNav'
import {
  deltaLabel,
  PUTLAB_DEFAULT_CONTROLS,
  PUTLAB_OOM_PRESETS,
  PUTLAB_TENORS,
  type PutLabControls,
  type RankSort,
  STRIP_SIGNAL_TEST,
} from './types'
import { WorkspaceView } from './views/WorkspaceView'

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
const PitchView = lazy(() => import('./views/PitchView').then((m) => ({ default: m.PitchView })))
// Every tab but the opening Workspace is its own chunk, so the first plot
// waits only on the code that draws it.
const BakeOffView = lazy(() => import('./views/BakeOffView').then((m) => ({ default: m.BakeOffView })))
const GlossaryView = lazy(() => import('./views/GlossaryView').then((m) => ({ default: m.GlossaryView })))
const PortfolioView = lazy(() => import('./views/PortfolioView').then((m) => ({ default: m.PortfolioView })))
const MarksView = lazy(() => import('./views/MarksView').then((m) => ({ default: m.MarksView })))
const RegimeView = lazy(() => import('./views/RegimeView').then((m) => ({ default: m.RegimeView })))
const OverlayView = lazy(() => import('../../book/OverlayView').then((m) => ({ default: m.OverlayView })))
const SurfaceView = lazy(() => import('./views/SurfaceView').then((m) => ({ default: m.SurfaceView })))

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

export type TabId =
  | 'workspace'
  | 'portfolio'
  | 'book'
  | 'bakeoff'
  | 'regime'
  | 'marks'
  | 'surface'
  | 'glossary'
  | 'pitch'

/** Tabs whose results come from the trailing-RV Black-Scholes backtester --
 *  the only ones the global "model-priced on trailing RV" notes describe. */
const RV_PRICED_TABS: readonly TabId[] = ['workspace', 'portfolio', 'bakeoff']

/** Paper is the light sheet, plate the negative. Persisted, never inferred from
 *  the OS: which sheet a trading page prints on is the reader's call. */
export type Sheet = 'paper' | 'plate'

// One resource read (backtest / sweep / accuracy / ...). Split per-resource so
// the tape+stats render the moment the backtest resolves even while the
// (slower) sweep is still loading.
export type ResourceState<T> =
  | { status: 'loading' }
  | { status: 'no-data' }
  | { status: 'error'; message: string }
  | { status: 'ready'; data: T }

// A slider/number drag fires many onChange events per second -- wait for the
// controls to settle before hitting the network.
const DEBOUNCE_MS = 250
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
// After the primary read, warm the preset rails in the background so a rail
// click is instant. Deferred so it never competes with the primary fetch.
const PREFETCH_DELAY_MS = 350

// Per-resource, in-session client caches (key = JSON of the resource's real
// deps). Bronze is immutable for a given as_of=today, so a seen combo never
// needs re-fetching within a session -- revisiting it is instant, no network,
// no loading flicker. Module-level so they survive tab switches / remounts.
const CACHE_CAP = 50
const BACKTEST_CACHE = new Map<string, PutBacktestResponse>()
const SWEEP_CACHE = new Map<string, SweepResponse>()
const CADENCE_CACHE = new Map<string, CadenceResponse>()
const DATA_QUALITY_CACHE = new Map<string, DataQualityResponse>()
const REGIME_VERDICT_CACHE = new Map<string, RegimeVerdictResponse>()
const ACCURACY_CACHE = new Map<string, AccuracyResponse>()
const RANKING_CACHE = new Map<string, PutLabLeaderboardResponse>()
const SIGNAL_STRIP_CACHE = new Map<string, SignalTestResult>()
const SURFACE_CACHE = new Map<string, SurfaceResponse>()
const SMILE_CACHE = new Map<string, VolSurfaceResponse>()

function cachePut<T>(cache: Map<string, T>, key: string, value: T): void {
  // Bounded LRU-ish: evict the oldest inserted key past the cap.
  if (!cache.has(key) && cache.size >= CACHE_CAP) {
    const oldest = cache.keys().next().value
    if (oldest !== undefined) cache.delete(oldest)
  }
  cache.set(key, value)
}

// A cached fetch: keyed on ONLY its real deps (encoded in `key`), served
// synchronously from `cache` on a hit (no loading flash, no network), else
// fetched (debounced), cached, and stored. `key === null` disables the fetch
// entirely (used to gate off-tab). Re-runs only when `key` changes.
function useCachedResource<T>(
  cache: Map<string, T>,
  key: string | null,
  fetcher: (signal: AbortSignal) => Promise<T>,
  debounceMs: number,
): ResourceState<T> {
  const [state, setState] = useState<ResourceState<T>>(() => {
    if (key !== null) {
      const cached = cache.get(key)
      if (cached !== undefined) return { status: 'ready', data: cached }
    }
    return { status: 'loading' }
  })

  useEffect(() => {
    if (key === null) return
    const cached = cache.get(key)
    if (cached !== undefined) {
      setState({ status: 'ready', data: cached }) // instant: no loading state, no network
      return
    }
    const controller = new AbortController()
    const handle = window.setTimeout(() => {
      setState({ status: 'loading' })
      fetcher(controller.signal)
        .then((data) => {
          cachePut(cache, key, data)
          setState({ status: 'ready', data })
        })
        .catch((err: unknown) => {
          if (err instanceof DOMException && err.name === 'AbortError') return
          if (err instanceof ApiError && err.status === 404) {
            setState({ status: 'no-data' })
            return
          }
          setState({ status: 'error', message: err instanceof Error ? err.message : String(err) })
        })
    }, debounceMs)
    return () => {
      window.clearTimeout(handle)
      controller.abort()
    }
    // fetcher is re-created every render but closes over exactly the params
    // encoded in `key`, so keying on `key` alone is correct.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key])

  return state
}

// Warm the backtest+verdict caches for one OOM%/tenor combo (nothing else varies
// with those axes). Swallows errors -- prefetch is best-effort.
function prefetchCombo(
  asset: string,
  notional: number,
  years: number,
  moneyness_pct: number,
  tenor_weeks: number,
  signal: AbortSignal,
): void {
  // Moneyness only: the primary key's strike slot holds the bare percentage in
  // moneyness mode (strikeSlot), and the prefetch never runs in delta mode.
  const key = JSON.stringify([asset, notional, moneyness_pct, tenor_weeks, years])
  const params = {
    asset,
    notional,
    strike_rule: 'moneyness' as const,
    moneyness_pct,
    target_delta: PUTLAB_DEFAULT_CONTROLS.target_delta,
    tenor_weeks,
    years,
  }
  if (!BACKTEST_CACHE.has(key)) {
    fetchPutBacktest(params, signal)
      .then((d) => cachePut(BACKTEST_CACHE, key, d))
      .catch(() => {})
  }
  if (!REGIME_VERDICT_CACHE.has(key)) {
    fetchRegimeVerdict(params, signal)
      .then((d) => cachePut(REGIME_VERDICT_CACHE, key, d))
      .catch(() => {})
  }
}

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
  const [universe, setUniverse] = useState<UniverseMember[]>([])
  const [regimes, setRegimes] = useState<RegimeTimelineView | null>(null)
  const [vix, setVix] = useState<VixStretchResponse | null>(null)
  const [sheet, setSheet] = useState<Sheet>(readSheet)
  const [narrow, setNarrow] = useState(false)
  const wrapRef = useRef<HTMLDivElement>(null)

  const update = (patch: Partial<PutLabControls>) => setControls((c) => ({ ...c, ...patch }))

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

  // Market-wide reads, fetched once: they key off nothing in `controls`.
  useEffect(() => {
    const c = new AbortController()
    fetchUniverse(c.signal).then(setUniverse).catch(() => {})
    fetchRegimes(c.signal).then(setRegimes).catch(() => {})
    fetchVixStretch(c.signal).then(setVix).catch(() => {})
    return () => c.abort()
  }, [])

  // The single-name reads are only shown on Workspace, so gate every key to
  // null off-tab (no fetch). Each key lists ONLY the params that resource truly
  // depends on -- so changing OOM%/tenor refetches backtest+verdict but leaves
  // the sweep (grid is identical, only the highlighted cell moves client-side),
  // cadence, and data-quality untouched.
  const onWorkspace = tab === 'workspace'
  // The strike as the backtest reads it: the bare percentage in moneyness mode
  // (so a prefetched combo is a hit), a tagged delta otherwise -- 0.1 and 10
  // must never share a cache slot.
  const strikeSlot: number | string =
    controls.strike_rule === 'delta' ? `delta:${controls.target_delta}` : controls.moneyness_pct
  const btKey = onWorkspace
    ? JSON.stringify([controls.asset, controls.notional, strikeSlot, controls.tenor_weeks, controls.years])
    : null
  const sweepKey = onWorkspace ? JSON.stringify([controls.asset, controls.notional, controls.years]) : null
  // The accuracy companion. Keyed on the same axes as the backtest minus
  // notional -- the model's error is a rate, so it does not depend on how much
  // was spent. Fetched independently so a slow residual never delays the tape,
  // and NOT gated to Workspace: the Regime view prints the same per-regime
  // residuals, and gating them off-tab is what made that panel read
  // "unmeasured" for a measured window.
  const accuracyKey = JSON.stringify([
    controls.asset,
    controls.moneyness_pct,
    controls.tenor_weeks,
    controls.years,
  ])
  // Cadence and data quality feed the rail's provenance and the dateline's
  // data tag, on the tabs that carry the name (RAIL). Two cheap per-name reads,
  // left ungated so a tab switch never waits on them.
  const assetKey = JSON.stringify([controls.asset])
  // The ranking feeds the Workspace's screen strip in both of its orders --
  // Portfolio's fragile-basket button screens on its own fixed axes. It is by
  // far the most expensive read in the app (a strike x tenor sweep per name
  // across the universe), so it is gated to the Workspace. ONE key for both
  // orders: the fragility table prints the screened cell's figures, so it keys
  // on the rail's strike, and every best-return column is independent of the
  // screening strike (docs/adr/0028 amendment), so the same read serves it and
  // switching the order never refetches. Keyed on the screening axes only:
  // which names are most fragile does not depend on how much premium you would
  // spend.
  const rankKey = onWorkspace ? JSON.stringify([controls.moneyness_pct, controls.tenor_weeks, controls.years]) : null
  // The fixed signal test (STRIP_SIGNAL_TEST, the server's pre-warmed
  // walk-forward): the strip's verdict line and the Bake-off's headline. It
  // never follows the rail. Two hooks, one cache: the second to ask is served
  // the first's result, and each tab retries a failed read on its own. Null off
  // its own tab, so coming back after a failure tries again.
  const signalKey = onWorkspace ? 'strip' : null
  const headlineKey = tab === 'bakeoff' ? 'strip' : null

  // The Surface reads one chain session, so it keys on the name and the anchor
  // only (the OOM control IS the anchor); the tenor is the rail's weeks in days.
  const surfaceKey =
    tab === 'surface' ? JSON.stringify([controls.asset, controls.moneyness_pct, controls.tenor_weeks]) : null
  // The Smile is the whole session's smiles, so it keys on the name alone.
  const smileKey = tab === 'surface' ? controls.asset : null

  const btParams = {
    asset: controls.asset,
    notional: controls.notional,
    strike_rule: controls.strike_rule,
    moneyness_pct: controls.moneyness_pct,
    target_delta: controls.target_delta,
    tenor_weeks: controls.tenor_weeks,
    years: controls.years,
  }

  const backtest = useCachedResource(BACKTEST_CACHE, btKey, (s) => fetchPutBacktest(btParams, s), DEBOUNCE_MS)
  const regimeVerdict = useCachedResource(
    REGIME_VERDICT_CACHE,
    btKey,
    (s) => fetchRegimeVerdict(btParams, s),
    DEBOUNCE_MS,
  )
  const accuracy = useCachedResource(
    ACCURACY_CACHE,
    accuracyKey,
    (s) =>
      fetchAccuracy(
        {
          asset: controls.asset,
          moneyness_pct: controls.moneyness_pct,
          tenor_weeks: controls.tenor_weeks,
          years: controls.years,
        },
        s,
      ),
    DEBOUNCE_MS,
  )
  const sweep = useCachedResource(
    SWEEP_CACHE,
    sweepKey,
    (s) => fetchSweep({ asset: controls.asset, notional: controls.notional, years: controls.years }, s),
    DEBOUNCE_MS,
  )
  const cadence = useCachedResource(CADENCE_CACHE, assetKey, (s) => fetchCadence(controls.asset, s), DEBOUNCE_MS)
  const dataQuality = useCachedResource(
    DATA_QUALITY_CACHE,
    assetKey,
    (s) => fetchDataQuality(controls.asset, s),
    DEBOUNCE_MS,
  )
  const ranking = useCachedResource(
    RANKING_CACHE,
    rankKey,
    (s) =>
      fetchPutLabLeaderboard(
        { moneyness_pct: controls.moneyness_pct, tenor_weeks: controls.tenor_weeks, years: controls.years },
        s,
      ),
    DEBOUNCE_MS,
  )

  const fetchStripSignal = (s: AbortSignal) =>
    fetchSignalTest(
      {
        strike_rule: STRIP_SIGNAL_TEST.strike_rule,
        target_delta: STRIP_SIGNAL_TEST.target_delta,
        tenor_weeks: STRIP_SIGNAL_TEST.tenor_weeks,
        signal_years: STRIP_SIGNAL_TEST.years,
        top_k: STRIP_SIGNAL_TEST.top_k,
      },
      s,
    )
  const signalStrip = useCachedResource(SIGNAL_STRIP_CACHE, signalKey, fetchStripSignal, DEBOUNCE_MS)
  const signalHeadline = useCachedResource(SIGNAL_STRIP_CACHE, headlineKey, fetchStripSignal, DEBOUNCE_MS)

  const surface = useCachedResource(
    SURFACE_CACHE,
    surfaceKey,
    (s) =>
      fetchSurface(
        { asset: controls.asset, moneyness_pct: controls.moneyness_pct, tenor_days: controls.tenor_weeks * 7 },
        s,
      ),
    DEBOUNCE_MS,
  )

  const smile = useCachedResource(SMILE_CACHE, smileKey, (s) => fetchVolSurface(controls.asset, s), DEBOUNCE_MS)

  // Prefetch the preset rails after the primary read so a rail click is instant.
  // Bounded: the OOM presets at the current tenor + the tenor presets at the
  // current OOM (~8 combos, cache-skipping repeats), not a full grid. Sweep is
  // deliberately not prefetched -- it doesn't vary with OOM%/tenor.
  useEffect(() => {
    // The presets are moneyness presets: in delta mode they would warm reads
    // the page is not going to show.
    if (!onWorkspace || controls.strike_rule === 'delta') return
    const controller = new AbortController()
    const handle = window.setTimeout(() => {
      const combos: [number, number][] = [
        ...PUTLAB_OOM_PRESETS.map((m): [number, number] => [m, controls.tenor_weeks]),
        ...PUTLAB_TENORS.map((t): [number, number] => [controls.moneyness_pct, t.weeks]),
      ]
      for (const [m, t] of combos) {
        if (m === controls.moneyness_pct && t === controls.tenor_weeks) continue // the primary
        prefetchCombo(controls.asset, controls.notional, controls.years, m, t, controller.signal)
      }
    }, PREFETCH_DELAY_MS)
    return () => {
      window.clearTimeout(handle)
      controller.abort()
    }
  }, [
    onWorkspace,
    controls.strike_rule,
    controls.asset,
    controls.notional,
    controls.years,
    controls.moneyness_pct,
    controls.tenor_weeks,
  ])

  /** Picking a row lands on the cell that row advertised -- the ranking's
   *  headline is each name's best cell over its whole strike x tenor grid, so
   *  opening at the previously selected strike would show a different (usually
   *  worse) number than the row the reader just clicked. */
  const selectAsset = (asset: string, best?: { moneyness_pct: number; tenor_weeks: number }) => {
    // A row's best cell is a moneyness cell, so landing on it switches the
    // rule back -- otherwise the page would open on a different strike.
    update(best ? { asset, ...best, strike_rule: 'moneyness' } : { asset })
    setTab('workspace')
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

        <TabNav activeTab={tab} onChange={setTab} narrow={narrow} />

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
            {tab === 'workspace' && (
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
                onOpenBakeOff={() => setTab('bakeoff')}
                regimeVerdict={regimeVerdict}
                regimes={regimes}
                onSelectAsset={selectAsset}
              />
            )}
            {tab !== 'workspace' && (
              // Keyed on the tab: one chunk that failed to load must not blank the others.
              <ChunkBoundary key={tab}>
                <Suspense fallback={<p className="pl-note">Loading…</p>}>
                  {tab === 'portfolio' && <PortfolioView universe={universe} controls={controls} />}
                  {tab === 'book' && <OverlayView narrow={narrow} />}
                  {tab === 'bakeoff' && <BakeOffView controls={controls} headline={signalHeadline} />}
                  {tab === 'regime' && <RegimeView regimes={regimes} vix={vix} accuracy={accuracy} />}
                  {tab === 'marks' && <MarksView asset={controls.asset} regimes={regimes} />}
                  {tab === 'surface' && <SurfaceView surface={surface} smile={smile} controls={controls} narrow={narrow} />}
                  {tab === 'glossary' && <GlossaryView />}
                  {tab === 'pitch' && <PitchView />}
                </Suspense>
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
