import { fetchMarks, type MarksCoverage } from '../api/marks'
import { defineResource, type ReadState } from '../shared/resource'

/* The Marks read (docs/adr/0038 batch 4). Its key is the one thing the
 * fetcher sends, the symbol, verbatim. Responses are kept for the page
 * session, so a return to a name already read, on the Marks tab or in the
 * Workspace's data-coverage section (both mount MarksChart), sends no request.
 * A 404 is `absent`; a 422 stays an `error` (the default), and MarksChart
 * words each in its own sentence either way. */

export interface MarksParams {
  symbol: string
}

export const marksCoverage = defineResource<MarksParams, MarksCoverage>({
  key: (p) => p.symbol,
  fetch: (params, signal) => fetchMarks(params.symbol, signal),
  // One per name the rail offers, with room: a response is a few hundred cells.
  cap: 20,
})

export type ShownCoverage =
  | { status: 'loading' }
  | { status: 'error'; message: string }
  | { status: 'ready'; data: MarksCoverage }

/** What MarksChart shows for `symbol`, given its read's state. A state made
 *  for another name (the previous one, held through a key change) shows as
 *  loading, never under this name. A 404 and a 422 each get their own
 *  sentence; any other failure shows the server's message. */
export function shownCoverage(read: ReadState<MarksCoverage>, symbol: string): ShownCoverage {
  if (read.key !== marksCoverage.key({ symbol })) return { status: 'loading' }
  switch (read.status) {
    case 'loading':
      return { status: 'loading' }
    case 'ready':
      return { status: 'ready', data: read.data }
    case 'absent':
    case 'error':
      return {
        status: 'error',
        message:
          read.httpStatus === 404
            ? `the lake holds no put quotes for ${symbol.toUpperCase()}`
            : read.httpStatus === 422
              ? `put quotes are not collected for ${symbol.toUpperCase()}`
              : read.message,
      }
  }
}
