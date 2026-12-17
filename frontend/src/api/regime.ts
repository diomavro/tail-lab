// The Regime tab's two reads (docs/adr/0038 batch 6), with their response
// types: the regime timeline and the VIX stretch. They belong to ADR 0037's
// `regime` router, which is `regimes`, `regime-verdict` and `/api/vix/stretch`;
// today the first is served by api/putlab_routes.py (its model
// research/regimes/timeline.RegimeTimelineView) and the last by api/main.py
// (api/schemas.VixStretchResponse), mirrored by hand. `regime-verdict` is the
// Workspace's read, and its fetcher stays in client.ts until batch 3.

import { getJson } from './http'

// ---- Regime timeline (GET /api/putlab/regimes) -- mirrors research/regimes/timeline.py.

export type RegimeLabel = 'calm' | 'elevated' | 'crisis'

export interface RegimeSegment {
  regime: RegimeLabel
  start: string
  end: string
  n_days: number
}

export interface RegimeTimelineView {
  as_of: string
  current: RegimeLabel
  segments: RegimeSegment[]
  day_counts: Record<string, number>
}

export function fetchRegimes(signal?: AbortSignal): Promise<RegimeTimelineView> {
  return getJson<RegimeTimelineView>('/api/putlab/regimes', { signal })
}

// ---- VIX stretch (GET /api/vix/stretch) -- mirrors api/schemas.VixStretchResponse.

export interface VixStretchResponse {
  date: string
  close: number
  rolling_mean_20d: number
  rolling_std_20d: number
  z_score: number
}

export function fetchVixStretch(signal?: AbortSignal): Promise<VixStretchResponse> {
  return getJson<VixStretchResponse>('/api/vix/stretch', { signal })
}
