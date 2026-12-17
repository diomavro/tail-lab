import { fmtPrice } from '../components/putlab/format'
import { deltaLabel, type StrikeRuleKind } from '../components/putlab/types'
import { RAIL } from './rail'
import type { TabId } from './tabs'

/* The dateline under the masthead: what the open tab is reading, and the
 * market it is read in. Pure, so its rules are tested in node
 * (dateline.test.ts). Each input is only the fields the dateline prints, so a
 * full response is accepted and a test builds only what it reads. */

export interface DatelineRow {
  k: string
  v: string
}

export interface DatelineInput {
  tab: TabId
  /** The rail's name, as typed (any case). */
  asset: string
  universe: readonly { symbol: string; name: string }[]
  /** The backtest the open tab shows: null off the Workspace, and for one
   *  debounce after a name change (it is the previous name's then). */
  backtest: {
    spot: number
    strike_rule: StrikeRuleKind
    target_delta: number | null
    moneyness_pct: number | null
    rate: number
    cycles: readonly { strike: number }[]
  } | null
  /** The Surface's chain session, on the same terms as `backtest`. */
  surface: {
    spot: number
    moneyness_pct: number
    expiration: string
    t_days: number
    anchors: { readings: readonly { strike: number }[] }
  } | null
  regimes: { current: string } | null
  vix: { close: number } | null
}

/** Whether the tab reads one name, so that name (and its data-quality tag)
 *  heads the dateline. Elsewhere it would describe a position the tab is not
 *  showing. */
export function namesAsset(tab: TabId): boolean {
  return RAIL[tab].includes('universe')
}

export function datelineRows({ tab, asset, universe, backtest, surface, regimes, vix }: DatelineInput): DatelineRow[] {
  const rows: DatelineRow[] = []
  const member = universe.find((m) => m.symbol.toLowerCase() === asset.toLowerCase())
  if (tab === 'book') {
    rows.push({ k: 'Underlying', v: 'S&P 500 total return' })
  } else if (namesAsset(tab)) {
    rows.push({ k: 'Name', v: `${asset.toUpperCase()} ${member?.name ?? ''}`.trim() })
  }
  if (tab === 'surface') {
    // The Surface's own session, not the backtest's: its spot is the chain's.
    if (surface) {
      const anchor = surface.anchors.readings[0]
      rows.push({ k: 'Spot', v: fmtPrice(surface.spot) })
      if (anchor) rows.push({ k: 'Anchor', v: `K ${anchor.strike.toFixed(0)} · ${surface.moneyness_pct}% OOM` })
      rows.push({ k: 'Expiry', v: `${surface.expiration} · ${surface.t_days} days` })
    }
  } else if (backtest) {
    // The backtest's spot, strike and r only where its read is shown: off the
    // Workspace it is the last Workspace run's, possibly for another name.
    rows.push({ k: 'Spot', v: fmtPrice(backtest.spot) })
    const last = backtest.cycles[backtest.cycles.length - 1]
    rows.push({
      k: 'Strike',
      // The run's own rule, never the rail's: for one debounce they differ.
      v:
        backtest.strike_rule === 'delta' && backtest.target_delta != null
          ? `${deltaLabel(backtest.target_delta)} · latest roll K ${last ? fmtPrice(last.strike) : '—'}`
          : `${fmtPrice(backtest.spot * (1 - (backtest.moneyness_pct ?? 0) / 100))} (${backtest.moneyness_pct}% OOM)`,
    })
    rows.push({ k: 'r', v: `${(backtest.rate * 100).toFixed(2)}%` })
  }
  if (regimes) rows.push({ k: 'Regime', v: regimes.current })
  if (vix) rows.push({ k: 'VIX', v: vix.close.toFixed(1) })
  return rows
}
