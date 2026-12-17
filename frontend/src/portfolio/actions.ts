import { fetchPortfolio, type PortfolioLeg, type PortfolioRequest, type PortfolioResponse } from '../api/book'
import { fetchPutLabLeaderboard } from '../api/client'
import { defineAction } from '../shared/resource'
import { fragileBasket, NO_BASKET, SCREEN_AXES } from './basket'

/* The Portfolio's two button-driven runs (docs/adr/0038 batch 8): a new run
 * aborts the previous one, and nothing else does, so a run started before a
 * tab switch lands while the tab is hidden. A failure is the server's
 * message (ApiError.message). */

/** "Backtest the basket": the legs, capital and window as typed. */
export const backtestBasket = defineAction<PortfolioRequest, PortfolioResponse>({
  perform: (body, signal) => fetchPortfolio(body, signal),
})

export interface ScreenParams {
  k: number
  years: number
}

/** "Load the fragile basket": screen the universe on SCREEN_AXES over the
 *  panel's window and pick the K most fragile names. No name with a score is
 *  a failure, with its own message. The leaderboard fetcher is the screen
 *  router's and stays in client.ts until batch 3, so its failure still reads
 *  "GET /api/putlab/leaderboard failed: <status>": e2e/ranking.spec.ts, #212's
 *  file, pins that text for the Workspace. */
export const screenFragileBasket = defineAction<ScreenParams, PortfolioLeg[]>({
  perform: async ({ k, years }, signal) => {
    const resp = await fetchPutLabLeaderboard({ ...SCREEN_AXES, years }, signal)
    const legs = fragileBasket(resp.ranked, k)
    if (legs.length === 0) throw new Error(NO_BASKET)
    return legs
  },
})
