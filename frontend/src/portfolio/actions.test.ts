import { afterEach, describe, expect, test, vi } from 'vitest'
import type { PortfolioRequest, PortfolioResponse } from '../api/book'
import type { PutLabLeaderboardResponse, RankedAsset } from '../api/client'
import { backtestBasket, screenFragileBasket } from './actions'
import { NO_BASKET } from './basket'

/* The Portfolio's two runs, through the real fetchers with a fake `fetch`
 * (docs/adr/0038 batch 8). */

interface Sent {
  url: string
  init: RequestInit | undefined
}

function serve(status: number, body: unknown) {
  const sent: Sent[] = []
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    sent.push({ url, init })
    return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
  })
  return sent
}

afterEach(() => {
  vi.unstubAllGlobals()
})

const BODY: PortfolioRequest = {
  legs: [{ asset: 'spy', moneyness_pct: 5, tenor_weeks: 4, weight: 1 }],
  notional: 25000,
  years: 2,
}

describe('backtestBasket', () => {
  test('POSTs the basket as typed, and sends no as_of', async () => {
    const sent = serve(200, { net_pnl: 1 } as PortfolioResponse)
    const settled = await backtestBasket.handle().run(BODY)
    expect(settled).toMatchObject({ status: 'ready', data: { net_pnl: 1 } })
    expect(sent).toHaveLength(1)
    expect(sent[0]!.url).toBe('/api/putlab/portfolio')
    expect(sent[0]!.init?.method).toBe('POST')
    expect(JSON.parse(String(sent[0]!.init?.body))).toEqual(BODY)
  })

  test("a failure is the server's own reason, not a status code", async () => {
    serve(422, { detail: 'weights must sum to a positive number' })
    expect(await backtestBasket.handle().run(BODY)).toEqual({
      status: 'error',
      params: BODY,
      httpStatus: 422,
      message: 'weights must sum to a positive number',
    })
  })
})

describe('screenFragileBasket', () => {
  const ranked = (asset: string, fragility_score: number | null) => ({ asset, fragility_score }) as RankedAsset
  const board = (rows: RankedAsset[]) => ({ ranked: rows }) as PutLabLeaderboardResponse

  test("screens on its fixed axes at the panel's window, and picks the K most fragile", async () => {
    const sent = serve(200, board([ranked('tsla', 0.9), ranked('spy', null), ranked('iwm', 0.8), ranked('xlf', 0.7)]))
    const settled = await screenFragileBasket.handle().run({ k: 2, years: 3 })
    const url = new URL(sent[0]!.url, 'http://x')
    expect(url.pathname).toBe('/api/putlab/leaderboard')
    expect(Object.fromEntries(url.searchParams)).toEqual({ moneyness_pct: '10', tenor_weeks: '4', years: '3' })
    expect(settled?.status === 'ready' && settled.data.map((l) => l.asset)).toEqual(['tsla', 'iwm'])
  })

  test('a screen with no scored name fails with its own sentence, so nothing is backtested', async () => {
    serve(200, board([ranked('spy', null)]))
    expect(await screenFragileBasket.handle().run({ k: 5, years: 4 })).toMatchObject({
      status: 'error',
      httpStatus: null,
      message: NO_BASKET,
    })
  })

  test("a failed screen keeps the fetcher's message", async () => {
    serve(500, { detail: 'boom' })
    // The leaderboard fetcher is still client.ts's (batch 3), which reads no detail.
    expect(await screenFragileBasket.handle().run({ k: 5, years: 4 })).toMatchObject({
      status: 'error',
      httpStatus: 500,
      message: 'GET /api/putlab/leaderboard failed: 500',
    })
  })
})
