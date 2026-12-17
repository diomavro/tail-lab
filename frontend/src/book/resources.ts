import {
  fetchBookPlan,
  fetchHedgeOverlay,
  fetchModelPlan,
  planQuery,
  type BookPlanParams,
  type BookPlanResponse,
  type HedgeOverlayResponse,
  type ModelPlanParams,
  type ModelPlanResponse,
} from '../api/book'
import { defineResource } from '../shared/resource'

/* The Book's three reads (docs/adr/0038 batch 1). Each key is exactly the
 * read's real dependencies: the overlay has none, and a plan's key is the query
 * string its fetcher sends (planQuery), so the two cannot drift apart.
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
  key: (p) => planQuery(p).toString(),
  fetch: (params, signal) => fetchBookPlan(params, signal),
  cap: 20,
})

export const modelPlan = defineResource<ModelPlanParams, ModelPlanResponse>({
  key: (p) => planQuery(p).toString(),
  fetch: (params, signal) => fetchModelPlan(params, signal),
  cap: 20,
})
