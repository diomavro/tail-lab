import { describe, expect, test } from 'vitest'
import { datelineRows, namesAsset, type DatelineInput } from './dateline'

/* The dateline says what the open tab reads and nothing else: a row from a
 * read the tab is not showing would describe a position the reader cannot see.
 * These cases pin which rows each tab gets, and that each row prints the read's
 * own figures, never the rail's. */

const BACKTEST = {
  spot: 500,
  strike_rule: 'moneyness' as const,
  target_delta: null,
  moneyness_pct: 10,
  rate: 0.0425,
  cycles: [{ strike: 440 }, { strike: 450 }],
}

const SURFACE = {
  spot: 512.34,
  moneyness_pct: 15,
  expiration: '2026-01-16',
  t_days: 30,
  anchors: { readings: [{ strike: 435.4 }] },
}

const base: DatelineInput = {
  tab: 'workspace',
  asset: 'spy',
  universe: [
    { symbol: 'SPY', name: 'S&P 500 ETF' },
    { symbol: 'QQQ', name: 'Nasdaq 100 ETF' },
  ],
  backtest: null,
  surface: null,
  regimes: null,
  vix: null,
}

const rows = (patch: Partial<DatelineInput>) => datelineRows({ ...base, ...patch })
const keys = (patch: Partial<DatelineInput>) => rows(patch).map((r) => r.k)
const value = (patch: Partial<DatelineInput>, k: string) => rows(patch).find((r) => r.k === k)?.v

describe('the name heads the dateline only where the tab reads one name', () => {
  test('the Workspace and the Surface name it, upper-cased, with its universe name', () => {
    expect(value({ tab: 'workspace' }, 'Name')).toBe('SPY S&P 500 ETF')
    expect(value({ tab: 'surface', asset: 'QqQ' }, 'Name')).toBe('QQQ Nasdaq 100 ETF')
  })

  test('a name the universe does not list (or not yet) prints bare', () => {
    expect(value({ asset: 'tsla' }, 'Name')).toBe('TSLA')
    expect(value({ universe: [] }, 'Name')).toBe('SPY')
  })

  test('the Book names its underlying instead', () => {
    expect(rows({ tab: 'book' })).toEqual([{ k: 'Underlying', v: 'S&P 500 total return' }])
  })

  test('tabs that read no name carry none', () => {
    for (const tab of ['portfolio', 'bakeoff', 'regime', 'marks', 'glossary', 'pitch'] as const) {
      expect(namesAsset(tab)).toBe(false)
      expect(keys({ tab, backtest: BACKTEST })).not.toContain('Name')
    }
    expect(namesAsset('workspace')).toBe(true)
    expect(namesAsset('surface')).toBe(true)
  })
})

describe("the backtest's figures", () => {
  test('a moneyness run prints its spot, its strike at its own OOM, and r', () => {
    expect(rows({ backtest: BACKTEST })).toEqual([
      { k: 'Name', v: 'SPY S&P 500 ETF' },
      { k: 'Spot', v: '$500.00' },
      { k: 'Strike', v: '$450.00 (10% OOM)' },
      { k: 'r', v: '4.25%' },
    ])
  })

  test('a delta run prints its own delta and the latest roll, not the rail', () => {
    const delta = { ...BACKTEST, strike_rule: 'delta' as const, target_delta: 0.2, moneyness_pct: null }
    expect(value({ backtest: delta }, 'Strike')).toBe('0.20Δ at realised vol · latest roll K $450.00')
    expect(value({ backtest: { ...delta, cycles: [] } }, 'Strike')).toBe('0.20Δ at realised vol · latest roll K —')
  })

  test('a delta-rule run without a served delta reads as moneyness', () => {
    const odd = { ...BACKTEST, strike_rule: 'delta' as const, target_delta: null }
    expect(value({ backtest: odd }, 'Strike')).toBe('$450.00 (10% OOM)')
  })

  test('none on a tab without a backtest', () => {
    expect(keys({ backtest: null })).toEqual(['Name'])
  })
})

describe("the Surface prints its own session's figures, never the backtest's", () => {
  test('spot, anchor and expiry from the chain', () => {
    expect(rows({ tab: 'surface', surface: SURFACE, backtest: BACKTEST })).toEqual([
      { k: 'Name', v: 'SPY S&P 500 ETF' },
      { k: 'Spot', v: '$512.34' },
      { k: 'Anchor', v: 'K 435 · 15% OOM' },
      { k: 'Expiry', v: '2026-01-16 · 30 days' },
    ])
  })

  test('no anchor reading, no anchor row', () => {
    const bare = { ...SURFACE, anchors: { readings: [] } }
    expect(keys({ tab: 'surface', surface: bare })).toEqual(['Name', 'Spot', 'Expiry'])
  })

  test('before its session lands, only the name', () => {
    expect(keys({ tab: 'surface', surface: null, backtest: BACKTEST })).toEqual(['Name'])
  })
})

describe('the market rows close the line on every tab', () => {
  test('regime and VIX, in that order, once read', () => {
    const market = { regimes: { current: 'elevated' }, vix: { close: 21.42 } }
    expect(rows({ tab: 'glossary', ...market })).toEqual([
      { k: 'Regime', v: 'elevated' },
      { k: 'VIX', v: '21.4' },
    ])
    expect(keys({ tab: 'workspace', backtest: BACKTEST, ...market }).slice(-2)).toEqual(['Regime', 'VIX'])
  })

  test('a read not in (failed or loading) leaves its row out', () => {
    expect(keys({ tab: 'regime', regimes: null, vix: { close: 21.42 } })).toEqual(['VIX'])
    expect(keys({ tab: 'regime', regimes: { current: 'calm' }, vix: null })).toEqual(['Regime'])
  })
})
