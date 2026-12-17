// The Marks read (docs/adr/0038 batch 4): where the lake holds a usable put
// quote, with its response type. It mirrors the backend's marks router
// (api/marks_routes.py), whose model is research/quote_coverage.QuoteCoverage,
// by hand.

import type { RegimeLabel } from './regime'
import { getJson } from './http'

// ---- Marks (GET /api/putlab/marks) -- mirrors research/quote_coverage.QuoteCoverage.
// Where the lake holds a usable put quote, by month x depth OOM x tenor band.

export type MarksSource = 'optionsdx' | 'chain'

/** (month index, oom bucket %, band index, usable sessions, traded sessions) */
export type MarksCell = [number, number, number, number, number]

export interface MarksSourceCoverage {
  source: MarksSource
  first: string
  last: string
  sessions: number
  stored_depth_pct: number
  months: string[]
  month_sessions: number[]
  cells: MarksCell[]
}

export interface MarksDepthRow {
  oom: number
  band: string
  usable_sessions: number
  traded_sessions: number
  usable_by_regime: Record<RegimeLabel, number>
}

export interface MarksCoverage {
  symbol: string
  as_of: string
  oom_step: number
  bands: string[]
  max_relative_spread: number
  sources: MarksSourceCoverage[]
  depth: MarksDepthRow[]
  regime_sessions: Record<RegimeLabel, number>
  price_span: [string, string] | null
  symbols: string[]
}

export function fetchMarks(symbol: string, signal?: AbortSignal): Promise<MarksCoverage> {
  return getJson<MarksCoverage>('/api/putlab/marks', { query: new URLSearchParams({ symbol }), signal })
}
