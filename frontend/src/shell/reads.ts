import { useEffect, useState } from 'react'
import { fetchRegimes, fetchVixStretch, type RegimeTimelineView, type VixStretchResponse } from '../api/regime'
import {
  fetchAccuracy,
  fetchCadence,
  fetchDataQuality,
  fetchSignalTest,
  fetchPutBacktest,
  fetchPutLabLeaderboard,
  fetchRegimeVerdict,
  fetchSweep,
  fetchUniverse,
  type AccuracyResponse,
  type CadenceResponse,
  type DataQualityResponse,
  type SignalTestResult,
  type PutBacktestResponse,
  type PutLabLeaderboardResponse,
  type RegimeVerdictResponse,
  type SweepResponse,
  type UniverseMember,
} from '../api/client'
import type { SurfaceResponse, VolSurfaceResponse } from '../api/surface'
import { ApiError } from '../api/http'
import {
  PUTLAB_DEFAULT_CONTROLS,
  PUTLAB_OOM_PRESETS,
  PUTLAB_TENORS,
  type PutLabControls,
  STRIP_SIGNAL_TEST,
} from '../components/putlab/types'
import { defineResource, type ReadState } from '../shared/resource'
import type { ResourceState } from '../shared/resourceState'
import { useResource } from '../shared/useResource'
import { smiles, surfaceSession } from '../surface/resources'
import type { TabId } from './tabs'
import { shownFor, type Keyed } from './keyedState'

/* The shell's reads (docs/adr/0038 batch 2). They moved here out of the
 * shell's .tsx, which may import only types from api/ (rule 5). The keys, the
 * read logic and the prefetch are as they were in PutLab.tsx: the cached reads
 * move onto useResource in batch 11, the prefetch onto `warm` in batch 11. The
 * three market-wide reads and the Surface tab's two (batch 5, defined in
 * surface/resources.ts) are on useResource already, so a failed one is a
 * state the page shows (B1). */

// ---- The market-wide reads: they key off nothing in the controls.

const NO_PARAMS = {} as const

const universeRead = defineResource<typeof NO_PARAMS, UniverseMember[]>({
  key: () => 'universe',
  fetch: (_params, signal) => fetchUniverse(signal),
  cap: 1,
})

const regimesRead = defineResource<typeof NO_PARAMS, RegimeTimelineView>({
  key: () => 'regimes',
  fetch: (_params, signal) => fetchRegimes(signal),
  cap: 1,
})

const vixRead = defineResource<typeof NO_PARAMS, VixStretchResponse>({
  key: () => 'vix-stretch',
  fetch: (_params, signal) => fetchVixStretch(signal),
  cap: 1,
})

export interface MarketReads {
  universe: ReadState<UniverseMember[]>
  regimes: ReadState<RegimeTimelineView>
  vix: ReadState<VixStretchResponse>
}

/** Read once per page session, on every tab: the shell is never hidden, so
 *  nothing re-reads them, and a failed one stays failed until a reload (as
 *  before). The Regime tab shows a failed timeline; the rail falls back to its
 *  built-in names when the universe is not in. */
export function useMarketReads(): MarketReads {
  return {
    universe: useResource(universeRead, NO_PARAMS),
    regimes: useResource(regimesRead, NO_PARAMS),
    vix: useResource(vixRead, NO_PARAMS),
  }
}

// ---- The cached reads behind the Workspace and Regime tabs and the
// Bake-off's headline, and the Surface tab's reads.

// A slider/number drag fires many onChange events per second -- wait for the
// controls to settle before hitting the network.
const DEBOUNCE_MS = 250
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
// entirely (used to gate off-tab). Re-runs only when `key` changes. Its state
// carries the key it was made for (keyedState.ts); useCachedResource drops it.
function useKeyedCachedResource<T>(
  cache: Map<string, T>,
  key: string | null,
  fetcher: (signal: AbortSignal) => Promise<T>,
  debounceMs: number,
): Keyed<T> {
  const [held, setHeld] = useState<Keyed<T>>(() => {
    if (key !== null) {
      const cached = cache.get(key)
      if (cached !== undefined) return { key, state: { status: 'ready', data: cached } }
    }
    return { key, state: { status: 'loading' } }
  })

  useEffect(() => {
    if (key === null) return
    const setState = (state: ResourceState<T>) => setHeld({ key, state })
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

  return held
}

function useCachedResource<T>(
  cache: Map<string, T>,
  key: string | null,
  fetcher: (signal: AbortSignal) => Promise<T>,
  debounceMs: number,
): ResourceState<T> {
  return useKeyedCachedResource(cache, key, fetcher, debounceMs).state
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

export interface ShellReads {
  backtest: ResourceState<PutBacktestResponse>
  regimeVerdict: ResourceState<RegimeVerdictResponse>
  accuracy: ResourceState<AccuracyResponse>
  /** The accuracy read as the Regime tab shows it: only for the controls
   *  its key holds now (name, strike, tenor and years; shownFor), never the
   *  previous key's answer or
   *  failure during the debounce. The Workspace still takes `accuracy`, as it
   *  did, until batch 11. */
  regimeAccuracy: ResourceState<AccuracyResponse>
  sweep: ResourceState<SweepResponse>
  cadence: ResourceState<CadenceResponse>
  dataQuality: ResourceState<DataQualityResponse>
  ranking: ResourceState<PutLabLeaderboardResponse>
  signalStrip: ResourceState<SignalTestResult>
  signalHeadline: ResourceState<SignalTestResult>
  surface: ReadState<SurfaceResponse>
  smile: ReadState<VolSurfaceResponse>
}

/** The shell's cached reads at these controls, on this tab, and the prefetch
 *  behind the Workspace. Every key is gated by the OPEN tab, not by which tabs
 *  are mounted: a visited tab kept hidden by <Activity> reads nothing. */
export function useShellReads(controls: PutLabControls, tab: TabId): ShellReads {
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

  // The Surface tab's two reads, keyed in surface/resources.ts: the chain
  // session on the name and the anchor, the Smile on the name alone.
  const onSurface = tab === 'surface'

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
  const accuracyHeld = useKeyedCachedResource(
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

  const surface = useResource(
    surfaceSession,
    onSurface
      ? { asset: controls.asset, moneyness_pct: controls.moneyness_pct, tenor_weeks: controls.tenor_weeks }
      : null,
    { debounceMs: DEBOUNCE_MS },
  )
  const smile = useResource(smiles, onSurface ? { asset: controls.asset } : null, { debounceMs: DEBOUNCE_MS })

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

  return {
    backtest,
    regimeVerdict,
    accuracy: accuracyHeld.state,
    regimeAccuracy: shownFor(accuracyHeld, accuracyKey, ACCURACY_CACHE.get(accuracyKey)),
    sweep,
    cadence,
    dataQuality,
    ranking,
    signalStrip,
    signalHeadline,
    surface,
    smile,
  }
}
