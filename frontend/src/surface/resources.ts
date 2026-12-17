import { fetchSurface, fetchVolSurface, type SurfaceResponse, type VolSurfaceResponse } from '../api/surface'
import { defineResource, type ReadState } from '../shared/resource'

/* The Surface tab's two reads (docs/adr/0038 batch 5). The shell reads both,
 * gated to the open Surface tab, and passes their states to the view; it also
 * prints the Surface's session on the dateline. Each key is the one it had in
 * the shell's cache, verbatim. Responses are kept for the page session, so a
 * return to a name and anchor already read sends no request. A 404 (no chain
 * for the name) is `absent`; the view words it. */

export interface SurfaceParams {
  asset: string
  moneyness_pct: number
  tenor_weeks: number
}

/** One chain session read at one anchor: it keys on the name and the anchor
 *  only (the OOM control IS the anchor), and the tenor is the rail's weeks,
 *  sent in days. */
export const surfaceSession = defineResource<SurfaceParams, SurfaceResponse>({
  key: (p) => JSON.stringify([p.asset, p.moneyness_pct, p.tenor_weeks]),
  fetch: (p, signal) =>
    fetchSurface({ asset: p.asset, moneyness_pct: p.moneyness_pct, tenor_days: p.tenor_weeks * 7 }, signal),
  cap: 50,
})

export interface SmileParams {
  asset: string
}

/** The whole session's smiles: it keys on the name alone. */
export const smiles = defineResource<SmileParams, VolSurfaceResponse>({
  key: (p) => p.asset,
  fetch: (p, signal) => fetchVolSurface(p.asset, signal),
  cap: 50,
})

/* What the view may show of a read while the controls key `key`. Through the
 * debounce after a control change a read still holds the previous key's
 * state; a state the view would show under the wrong name shows as loading
 * instead. The two reads differ only in what their payload says about itself. */

/** The Surface. A failure made for another key (the previous name's 404 or
 *  error) shows as loading: the view words it with the rail's name. A payload
 *  made for another key is shown as it is, because it labels itself: the
 *  view's head note prints the payload's own name, expiry and anchor. */
export function shownSurface<T>(read: ReadState<T>, key: string): ReadState<T> {
  return (read.status === 'absent' || read.status === 'error') && read.key !== key ? { status: 'loading', key } : read
}

/** The Smile. Every settled state made for another key shows as loading, a
 *  payload included: the Smile section prints no name (not the payload's
 *  symbol, not in a refusal), so another name's smiles or refusal would read
 *  as the rail's name's. */
export function shownSmile<T>(read: ReadState<T>, key: string): ReadState<T> {
  return read.status !== 'loading' && read.key !== key ? { status: 'loading', key } : read
}

/** The Surface read the dateline and the masthead may print at `params`: a
 *  ready one made for exactly these params, else null. Through the debounce
 *  after a control change the read still holds the previous key's payload,
 *  and a dateline that names the rail's name must never print another name's,
 *  or another anchor's, spot and expiry beside it. */
export function sessionShown(read: ReadState<SurfaceResponse>, params: SurfaceParams): SurfaceResponse | null {
  return read.status === 'ready' && read.key === surfaceSession.key(params) ? read.data : null
}
