import { afterEach, describe, expect, test, vi } from 'vitest'
import type { SurfaceResponse, VolSurfaceResponse } from '../api/surface'
import type { Clock, ReadState } from '../shared/resource'
import { sessionShown, shownSmile, shownSurface, smiles, surfaceSession, type SurfaceParams } from './resources'

/* The Surface tab's two reads, driven through the real fetchers with a fake
 * `fetch` (docs/adr/0038 batch 5), and what the dateline may print of one. */

const SPY: SurfaceParams = { asset: 'spy', moneyness_pct: 5, tenor_weeks: 4 }

/** Only the fields the shell reads; the rest of the reading is the view's. */
const session = (asset: string, moneyness_pct: number): SurfaceResponse =>
  ({
    asset,
    as_of: '2026-10-02',
    chain_snapshot: 'v7',
    ohlcv_snapshot: 'v12',
    code_sha: 'abc1234',
    surface: { moneyness_pct },
  }) as SurfaceResponse

const SMILE = { symbol: 'spy', slices: [], refusal: null } as unknown as VolSurfaceResponse

/** Runs a scheduled start when the test flushes it. */
class ManualClock implements Clock {
  #due: (() => void)[] = []
  schedule(fn: () => void): () => void {
    this.#due.push(fn)
    return () => {
      this.#due = this.#due.filter((f) => f !== fn)
    }
  }
  flush(): void {
    const due = this.#due
    this.#due = []
    for (const fn of due) fn()
  }
}

interface Pending {
  url: string
  answer: (status: number, body: unknown) => void
}

/** A fake fetch that holds every request until the test answers it, and
 *  answers even an aborted one: a server that is slow to notice. */
function server() {
  const sent: Pending[] = []
  vi.stubGlobal('fetch', (url: string) => {
    return new Promise<Response>((resolve) => {
      sent.push({
        url,
        answer: (status, body) =>
          resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })),
      })
    })
  })
  return sent
}

const settled = () => new Promise((r) => setTimeout(r, 0))

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('surfaceSession', () => {
  test('keys on the name, the anchor and the tenor, as the shell cache did, and sends the tenor in days', async () => {
    expect(surfaceSession.key(SPY)).toBe(JSON.stringify(['spy', 5, 4]))
    // Every control it reads moves the key; nothing else is in it.
    expect(surfaceSession.key({ ...SPY, asset: 'qqq' })).not.toBe(surfaceSession.key(SPY))
    expect(surfaceSession.key({ ...SPY, moneyness_pct: 10 })).not.toBe(surfaceSession.key(SPY))
    expect(surfaceSession.key({ ...SPY, tenor_weeks: 8 })).not.toBe(surfaceSession.key(SPY))

    const sent = server()
    const clock = new ManualClock()
    const h = surfaceSession.handle({ clock })
    const leave = h.subscribe({ key: surfaceSession.key(SPY), params: SPY }, () => {})
    clock.flush()
    expect(sent.map((s) => s.url)).toEqual(['/api/putlab/surface?asset=spy&moneyness_pct=5&tenor_days=28'])
    sent[0]!.answer(200, session('spy', 5))
    await settled()
    expect(sessionShown(h.snapshot(surfaceSession.key(SPY)), SPY)).toMatchObject({ asset: 'spy' })
    leave()
  })

  test("a slow answer for the previous anchor never shows under the new one", async () => {
    const sent = server()
    const clock = new ManualClock()
    const h = surfaceSession.handle({ clock, debounceMs: 250 })
    const at5 = { ...SPY, asset: 'iwm' }
    const at10 = { ...at5, moneyness_pct: 10 }
    const leave5 = h.subscribe({ key: surfaceSession.key(at5), params: at5 }, () => {})
    clock.flush()
    // The rail moves to 10% before the 5% answer lands.
    leave5()
    const leave10 = h.subscribe({ key: surfaceSession.key(at10), params: at10 }, () => {})
    sent[0]!.answer(200, session('iwm', 5))
    await settled()
    expect(sessionShown(h.snapshot(surfaceSession.key(at10)), at10)).toBeNull()
    clock.flush()
    expect(sent).toHaveLength(2)
    sent[1]!.answer(200, session('iwm', 10))
    await settled()
    expect(sessionShown(h.snapshot(surfaceSession.key(at10)), at10)?.surface.moneyness_pct).toBe(10)
    leave10()
  })

  test("a failure carries the server's detail, is not kept, and is read again when its key returns", async () => {
    const sent = server()
    const clock = new ManualClock()
    const h = surfaceSession.handle({ clock })
    const dia = { ...SPY, asset: 'dia' }
    const req = { key: surfaceSession.key(dia), params: dia }
    let leave = h.subscribe(req, () => {})
    clock.flush()
    sent[0]!.answer(503, { detail: 'the chain lake could not be read' })
    await settled()
    expect(h.snapshot(req.key)).toMatchObject({
      status: 'error',
      httpStatus: 503,
      message: 'the chain lake could not be read',
    })
    // The tab is left and opened again: the shell's key goes null and back.
    leave()
    leave = h.subscribe(req, () => {})
    clock.flush()
    expect(sent).toHaveLength(2)
    sent[1]!.answer(200, session('dia', 5))
    await settled()
    expect(h.snapshot(req.key)).toMatchObject({ status: 'ready', stale: false })
    leave()
  })

  test('a 404 is absent: no chain is known for the name', async () => {
    const sent = server()
    const clock = new ManualClock()
    const h = surfaceSession.handle({ clock })
    const xyz = { ...SPY, asset: 'xyz' }
    const leave = h.subscribe({ key: surfaceSession.key(xyz), params: xyz }, () => {})
    clock.flush()
    sent[0]!.answer(404, { detail: "no chain for 'xyz'" })
    await settled()
    expect(h.snapshot(surfaceSession.key(xyz))).toMatchObject({ status: 'absent', httpStatus: 404 })
    leave()
  })
})

describe('smiles', () => {
  test('keys on the name alone and sends it as the symbol', async () => {
    expect(smiles.key({ asset: 'spy' })).toBe('spy')
    const sent = server()
    const clock = new ManualClock()
    const h = smiles.handle({ clock })
    const leave = h.subscribe({ key: 'eem', params: { asset: 'eem' } }, () => {})
    clock.flush()
    expect(sent.map((s) => s.url)).toEqual(['/api/putlab/vol-surface?symbol=eem'])
    sent[0]!.answer(200, SMILE)
    await settled()
    expect(h.snapshot('eem')).toMatchObject({ status: 'ready', key: 'eem' })
    leave()
  })
})

describe('sessionShown', () => {
  const key = surfaceSession.key(SPY)
  const data = session('spy', 5)

  test('a ready read made for exactly these controls is printed', () => {
    const read: ReadState<SurfaceResponse> = { status: 'ready', key, data, stale: false }
    expect(sessionShown(read, SPY)).toBe(data)
  })

  test("a read held through the debounce is never printed beside the rail's new name, anchor or tenor", () => {
    const held: ReadState<SurfaceResponse> = { status: 'ready', key, data, stale: true }
    expect(sessionShown(held, { ...SPY, asset: 'qqq' })).toBeNull()
    expect(sessionShown(held, { ...SPY, moneyness_pct: 10 })).toBeNull()
    expect(sessionShown(held, { ...SPY, tenor_weeks: 8 })).toBeNull()
  })

  test('nothing is printed while loading or after a failure', () => {
    expect(sessionShown({ status: 'loading', key }, SPY)).toBeNull()
    expect(sessionShown({ status: 'absent', key, httpStatus: 404, message: 'x' }, SPY)).toBeNull()
    expect(sessionShown({ status: 'error', key, httpStatus: 503, message: 'x' }, SPY)).toBeNull()
  })
})

describe('shownSurface', () => {
  const qqq = surfaceSession.key({ ...SPY, asset: 'qqq' })
  const tsla = surfaceSession.key({ ...SPY, asset: 'tsla' })

  test("the previous name's 404 or error is never worded under the new name: it shows as loading", () => {
    const absent: ReadState<SurfaceResponse> = { status: 'absent', key: qqq, httpStatus: 404, message: 'x' }
    expect(shownSurface(absent, tsla)).toEqual({ status: 'loading', key: tsla })
    const failed: ReadState<SurfaceResponse> = { status: 'error', key: qqq, httpStatus: 503, message: 'no chain for qqq' }
    expect(shownSurface(failed, tsla)).toEqual({ status: 'loading', key: tsla })
  })

  test("this key's own failure is shown as it is", () => {
    const absent: ReadState<SurfaceResponse> = { status: 'absent', key: tsla, httpStatus: 404, message: 'x' }
    expect(shownSurface(absent, tsla)).toBe(absent)
    const failed: ReadState<SurfaceResponse> = { status: 'error', key: tsla, httpStatus: 503, message: 'y' }
    expect(shownSurface(failed, tsla)).toBe(failed)
  })

  test('a payload held through the debounce labels itself, so it passes through, as does a loading state', () => {
    const held: ReadState<SurfaceResponse> = { status: 'ready', key: qqq, data: session('qqq', 5), stale: true }
    expect(shownSurface(held, tsla)).toBe(held)
    const loading: ReadState<SurfaceResponse> = { status: 'loading', key: qqq }
    expect(shownSurface(loading, tsla)).toBe(loading)
  })
})

describe('shownSmile', () => {
  test("another name's smiles, refusal or failure never show under the rail's name: the section prints no name", () => {
    const held: ReadState<VolSurfaceResponse> = { status: 'ready', key: 'tsla', data: SMILE, stale: true }
    expect(shownSmile(held, 'spy')).toEqual({ status: 'loading', key: 'spy' })
    expect(shownSmile({ status: 'absent', key: 'qqq', httpStatus: 404, message: 'x' }, 'spy')).toEqual({
      status: 'loading',
      key: 'spy',
    })
    expect(shownSmile({ status: 'error', key: 'qqq', httpStatus: 503, message: 'x' }, 'spy')).toEqual({
      status: 'loading',
      key: 'spy',
    })
  })

  test("this name's own states are shown as they are", () => {
    const ready: ReadState<VolSurfaceResponse> = { status: 'ready', key: 'spy', data: SMILE, stale: false }
    expect(shownSmile(ready, 'spy')).toBe(ready)
    const absent: ReadState<VolSurfaceResponse> = { status: 'absent', key: 'spy', httpStatus: 404, message: 'x' }
    expect(shownSmile(absent, 'spy')).toBe(absent)
    const loading: ReadState<VolSurfaceResponse> = { status: 'loading', key: 'qqq' }
    expect(shownSmile(loading, 'spy')).toBe(loading)
  })
})
