import { afterEach, describe, expect, test, vi } from 'vitest'
import type { MarksCoverage } from '../api/marks'
import type { Clock, ReadState } from '../shared/resource'
import { marksCoverage, shownCoverage } from './resources'

/* What MarksChart shows, and the Marks read itself, driven through the real
 * fetcher with a fake `fetch` (docs/adr/0038 batch 4). */

const COVERAGE: MarksCoverage = {
  symbol: 'qqq',
  as_of: '2023-06-30',
  oom_step: 2,
  bands: ['2-6w'],
  max_relative_spread: 0.5,
  sources: [],
  depth: [],
  regime_sessions: { calm: 0, elevated: 0, crisis: 0 },
  price_span: null,
  symbols: ['qqq', 'spy'],
}

describe('shownCoverage', () => {
  test('a ready read for this name is shown', () => {
    const read: ReadState<MarksCoverage> = { status: 'ready', key: 'qqq', data: COVERAGE, stale: false }
    expect(shownCoverage(read, 'qqq')).toEqual({ status: 'ready', data: COVERAGE })
  })

  test("a state made for another name is never shown under this one: the previous name's data, or its failure", () => {
    const stale: ReadState<MarksCoverage> = { status: 'ready', key: 'spy', data: COVERAGE, stale: true }
    expect(shownCoverage(stale, 'qqq')).toEqual({ status: 'loading' })
    const failed: ReadState<MarksCoverage> = { status: 'absent', key: 'spy', httpStatus: 404, message: 'x' }
    expect(shownCoverage(failed, 'qqq')).toEqual({ status: 'loading' })
    expect(shownCoverage({ status: 'loading', key: null }, 'qqq')).toEqual({ status: 'loading' })
  })

  test('a 404 and a 422 each get their own sentence, naming the symbol', () => {
    const absent: ReadState<MarksCoverage> = { status: 'absent', key: 'qqq', httpStatus: 404, message: 'raw' }
    expect(shownCoverage(absent, 'qqq')).toEqual({ status: 'error', message: 'the lake holds no put quotes for QQQ' })
    const uncollected: ReadState<MarksCoverage> = { status: 'error', key: 'qqq', httpStatus: 422, message: 'raw' }
    expect(shownCoverage(uncollected, 'qqq')).toEqual({ status: 'error', message: 'put quotes are not collected for QQQ' })
  })

  test("any other failure shows the read's own message", () => {
    const down: ReadState<MarksCoverage> = { status: 'error', key: 'qqq', httpStatus: 503, message: 'the quote lake could not be read' }
    expect(shownCoverage(down, 'qqq')).toEqual({ status: 'error', message: 'the quote lake could not be read' })
    const offline: ReadState<MarksCoverage> = { status: 'error', key: 'qqq', httpStatus: null, message: 'Failed to fetch' }
    expect(shownCoverage(offline, 'qqq')).toEqual({ status: 'error', message: 'Failed to fetch' })
  })
})

// ---- The read itself, through api/marks.ts and api/http.ts.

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

interface Sent {
  url: string
  signal: AbortSignal | null | undefined
}

/** A fake fetch that answers every request with `status` and `body`, once
 *  `release` is called (so a test can leave while it is in flight). */
function serve(status: number, body: unknown) {
  const sent: Sent[] = []
  let release: () => void = () => {}
  const gate = new Promise<void>((r) => (release = r))
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    sent.push({ url, signal: init?.signal })
    await gate
    return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
  })
  return { sent, release: () => release() }
}

const settled = () => new Promise((r) => setTimeout(r, 0))

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('marksCoverage', () => {
  test('keys on the symbol alone, and sends it as the query', async () => {
    expect(marksCoverage.key({ symbol: 'nvda' })).toBe('nvda')
    const { sent, release } = serve(200, { ...COVERAGE, symbol: 'nvda' })
    const clock = new ManualClock()
    const h = marksCoverage.handle({ clock })
    const unsub = h.subscribe({ key: 'nvda', params: { symbol: 'nvda' } }, () => {})
    clock.flush()
    release()
    await settled()
    expect(sent.map((s) => s.url)).toEqual(['/api/putlab/marks?symbol=nvda'])
    expect(h.snapshot('nvda')).toMatchObject({ status: 'ready', key: 'nvda' })
    unsub()
  })

  test("a 503's detail is the message shown; a 404 is absent", async () => {
    const down = serve(503, { detail: 'the quote lake could not be read' })
    const clock = new ManualClock()
    const h = marksCoverage.handle({ clock })
    const unsub = h.subscribe({ key: 'iwm', params: { symbol: 'iwm' } }, () => {})
    clock.flush()
    down.release()
    await settled()
    expect(shownCoverage(h.snapshot('iwm'), 'iwm')).toEqual({ status: 'error', message: 'the quote lake could not be read' })
    unsub()

    vi.unstubAllGlobals()
    const none = serve(404, { detail: "no put quotes for 'xyz'" })
    const h2 = marksCoverage.handle({ clock })
    const unsub2 = h2.subscribe({ key: 'xyz', params: { symbol: 'xyz' } }, () => {})
    clock.flush()
    none.release()
    await settled()
    expect(h2.snapshot('xyz')).toMatchObject({ status: 'absent', httpStatus: 404 })
    unsub2()
  })

  test("the tab and its chart share one request, which is aborted only when both leave (a hidden tab's teardown)", async () => {
    const { sent, release } = serve(200, COVERAGE)
    const clock = new ManualClock()
    const req = { key: 'tsla', params: { symbol: 'tsla' } }
    const view = marksCoverage.handle({ clock })
    const chart = marksCoverage.handle({ clock })
    const leaveChart = chart.subscribe(req, () => {})
    const leaveView = view.subscribe(req, () => {})
    clock.flush()
    expect(sent).toHaveLength(1)
    const signal = sent[0]!.signal!
    leaveChart()
    expect(signal.aborted).toBe(false)
    leaveView()
    expect(signal.aborted).toBe(true)
    release()
    await settled()
  })
})
