import {
  fetchBookPlan,
  fetchHedgeOverlay,
  fetchModelPlan,
  type BookPlanParams,
  type BookPlanResponse,
  type HedgeOverlayResponse,
  type ModelPlanParams,
  type ModelPlanResponse,
} from '../api/book'
import { defineResource } from '../shared/resource'

/* The Book's three reads (docs/adr/0038 batch 1). Each key is exactly the
 * read's real dependencies: the overlay has none, a plan every field it sends.
 * Responses are kept for the page session, so a return to a plan already
 * seen, or to the lump-sum view, sends no request. */

/** Each plan request costs ~2 s of server time, so a typed number must not
 *  fire per keystroke. */
export const PLAN_DEBOUNCE_MS = 400

/** The overlay's only params: it reads no input. */
export const OVERLAY_PARAMS = {} as const

export const hedgeOverlay = defineResource<typeof OVERLAY_PARAMS, HedgeOverlayResponse>({
  key: () => 'hedge-overlay',
  fetch: (_params, signal) => fetchHedgeOverlay(signal),
  cap: 1,
})

export const bookPlan = defineResource<BookPlanParams, BookPlanResponse>({
  key: (p) => JSON.stringify([p.program, p.hedge_ratio, p.e0, p.monthly, p.comparator, p.horizon_years]),
  fetch: (params, signal) => fetchBookPlan(params, signal),
  cap: 20,
})

export const modelPlan = defineResource<ModelPlanParams, ModelPlanResponse>({
  key: (p) => JSON.stringify([p.moneyness_pct, p.e0, p.monthly, p.put_share, p.horizon_years]),
  fetch: (params, signal) => fetchModelPlan(params, signal),
  cap: 20,
})
