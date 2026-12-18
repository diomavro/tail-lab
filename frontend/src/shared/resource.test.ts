import { describe, expect, test } from 'vitest'
import { ApiError } from '../api/http'
import { defineAction, defineResource, type Clock, type ReadHandle, type ReadState } from './resource'

/* The read and action state machines (docs/adr/0038 Decision 2), driven by a
 * fake clock and a fake fetch whose requests settle only when a test says so.
 * The React adapters are covered by e2e (book-plan.spec.ts's debounce tests). */

class FakeClock implements Clock {
  now = 0
  /** Every delay asked for, in order. */
  delays: number[] = []
  #timers: { at: number; fn: () => void; live: boolean }[] = []

  schedule(fn: () => void, ms: number): () => void {
    this.delays.push(ms)
    const t = { at: this.now + ms, fn, live: true }
    this.#timers.push(t)
    return () => {
      t.live = false
    }
  }

  advance(ms: number): void {
    this.now += ms
    for (const t of this.#timers.filter((x) => x.live && x.at <= this.now).sort((a, b) => a.at - b.at)) {
      t.live = false
      t.fn()
    }
    this.#timers = this.#timers.filter((t) => t.live)
  }
}

interface Call {
  params: string
  signal: AbortSignal
  resolve: (data: string) => void
  reject: (err: unknown) => void
}

/** A resource over string params whose data is `data:<params>` unless a test
 *  resolves it otherwise. */
function setup(opts: { cap?: number; absentOn?: number[] } = {}) {
  const calls: Call[] = []
  const resource = defineResource<string, string>({
    key: (p) => p,
    fetch: (params, signal) =>
      new Promise<string>((resolve, reject) => {
        calls.push({ params, signal, resolve, reject })
      }),
    cap: opts.cap ?? 10,
    absentOn: opts.absentOn,
  })
  const clock = new FakeClock()
  const reader = (debounceMs = 0) => {
    const handle = resource.handle({ debounceMs, clock })
    let notified = 0
    let unsub: (() => void) | null = null
    let key: string | null = null
    return {
      handle,
      get notified() {
        return notified
      },
      /** What a component does on a key change: leave the old key, join the new. */
      read(next: string | null) {
        unsub?.()
        unsub = null
        key = next
        if (next !== null) unsub = handle.subscribe({ key: next, params: next }, () => (notified += 1))
      },
      leave() {
        unsub?.()
        unsub = null
      },
      get state(): ReadState<string> {
        return handle.snapshot(key)
      },
    }
  }
  return { calls, clock, reader, resource }
}

/** Let every settled promise's callbacks run. */
const flush = () => new Promise<void>((r) => setTimeout(r, 0))

const ready = (key: string, data = `data:${key}`, stale = false) => ({ status: 'ready', key, data, stale })

describe('a fetch starts only from subscribe, through the clock', () => {
  test('a new handle sends nothing, and its first key is read at once but not synchronously', () => {
    const { calls, clock, reader } = setup()
    const r = reader(400)
    expect(calls).toHaveLength(0)
    expect(r.state).toEqual({ status: 'loading', key: null })
    r.read('a')
    expect(calls).toHaveLength(0) // through the clock, even with no delay
    clock.advance(0)
    expect(calls.map((c) => c.params)).toEqual(['a']) // the first key is not debounced
    expect(r.state).toEqual({ status: 'loading', key: 'a' })
  })

  test("StrictMode's subscribe, unsubscribe, subscribe sends one request", () => {
    const { calls, clock, reader } = setup()
    const r = reader(400)
    r.read('a')
    r.leave()
    r.read('a')
    clock.advance(0)
    expect(calls).toHaveLength(1)
    expect(calls[0]!.signal.aborted).toBe(false)
  })

  test('a second subscribe on one handle fails loud', () => {
    const { reader } = setup()
    const r = reader()
    r.read('a')
    expect(() => r.handle.subscribe({ key: 'b', params: 'b' }, () => {})).toThrow(/one subscriber/)
  })
})

describe('debounce and latest-wins', () => {
  test('a handle whose first key was a cache hit debounces its next key change', async () => {
    const { calls, clock, reader } = setup()
    const warm = reader()
    warm.read('a')
    clock.advance(0)
    calls[0]!.resolve('data:a')
    await flush()
    const r = reader(400) // a remount on a cached key
    r.read('a')
    expect(r.state).toEqual(ready('a'))
    clock.delays.length = 0
    r.read('b')
    expect(clock.delays).toEqual([400])
    clock.advance(399)
    expect(calls).toHaveLength(1)
    clock.advance(1)
    expect(calls.map((c) => c.params)).toEqual(['a', 'b'])
  })

  test('a key another reader caches during the debounce is served without a request', async () => {
    const { calls, clock, reader } = setup()
    const r = reader(400)
    r.read('x')
    clock.advance(0)
    calls[0]!.resolve('data:x')
    await flush()
    r.read('k') // debouncing
    const other = reader()
    other.read('k')
    clock.advance(0)
    calls[1]!.resolve('data:k')
    await flush()
    other.leave()
    clock.advance(400)
    expect(calls).toHaveLength(2)
    expect(r.state).toEqual(ready('k'))
    expect(r.notified).toBeGreaterThan(0)
  })

  test('keys typed inside the debounce send one request, for the last key', async () => {
    const { calls, clock, reader } = setup()
    const r = reader(400)
    r.read('a')
    clock.advance(0)
    calls[0]!.resolve('data:a')
    await flush()
    for (const k of ['ab', 'abc']) {
      r.read(k)
      clock.advance(399) // each key restarts the wait
    }
    r.read('abcd')
    expect(calls).toHaveLength(1)
    clock.advance(399)
    expect(calls).toHaveLength(1)
    clock.advance(1)
    expect(calls.map((c) => c.params)).toEqual(['a', 'abcd'])
  })

  test("a slower, older request never overwrites the newer key's state", async () => {
    const { calls, clock, reader } = setup()
    const other = reader()
    other.read('a') // keeps 'a' in flight after r moves on
    const r = reader()
    r.read('a')
    clock.advance(0)
    expect(calls).toHaveLength(1) // r joined other's request
    r.read('b')
    clock.advance(0)
    calls[0]!.resolve('data:a') // the old key lands while the new one is pending
    await flush()
    expect(r.state).toEqual({ status: 'loading', key: 'b' })
    expect(other.state).toEqual(ready('a'))
    calls[1]!.resolve('data:b')
    await flush()
    expect(r.state).toEqual(ready('b'))
  })
})

describe('the state through a key change (stale, then loading, then the new key)', () => {
  test('a ready state is kept, marked stale and under its own key, for the debounce', async () => {
    const { calls, clock, reader } = setup()
    const r = reader(400)
    r.read('a')
    clock.advance(0)
    calls[0]!.resolve('data:a')
    await flush()
    expect(r.state).toEqual(ready('a'))
    r.read('b')
    expect(r.state).toEqual(ready('a', 'data:a', true))
    clock.advance(400)
    expect(r.state).toEqual({ status: 'loading', key: 'b' })
    calls[1]!.resolve('data:b')
    await flush()
    expect(r.state).toEqual(ready('b'))
  })

  test('an error is kept, under its own key, through the debounce', async () => {
    const { calls, clock, reader } = setup()
    const r = reader(400)
    r.read('a')
    clock.advance(0)
    calls[0]!.reject(new ApiError('boom', 500, 'boom'))
    await flush()
    r.read('b')
    expect(r.state).toEqual({ status: 'error', key: 'a', httpStatus: 500, message: 'boom' })
  })

  test("a cached key is shown at once, as ready and not stale, without waiting for the debounce", async () => {
    const { calls, clock, reader } = setup()
    const r = reader(400)
    r.read('a')
    clock.advance(0)
    calls[0]!.resolve('data:a')
    await flush()
    r.read('b')
    clock.advance(400)
    calls[1]!.resolve('data:b')
    await flush()
    r.read('a')
    expect(r.state).toEqual(ready('a'))
    clock.advance(1000)
    expect(calls).toHaveLength(2)
  })

  test('a null key sends nothing and keeps the state the handle holds', async () => {
    const { calls, clock, reader } = setup()
    const r = reader()
    r.read('a')
    clock.advance(0)
    calls[0]!.resolve('data:a')
    await flush()
    r.read(null)
    clock.advance(1000)
    expect(calls).toHaveLength(1)
    expect(r.state).toEqual(ready('a'))
  })
})

describe('no settled request leaves a reader loading (B1)', () => {
  const failures: [string, unknown, unknown][] = [
    ['a 404', new ApiError('no data', 404, 'no data'), { status: 'absent', httpStatus: 404, message: 'no data' }],
    ['a 422', new ApiError('bad', 422, 'bad'), { status: 'error', httpStatus: 422, message: 'bad' }],
    ['a 500', new ApiError('GET /x failed: 500', 500), { status: 'error', httpStatus: 500, message: 'GET /x failed: 500' }],
    ['a network failure', new TypeError('Failed to fetch'), { status: 'error', httpStatus: null, message: 'Failed to fetch' }],
    ['a thrown non-Error', 'odd', { status: 'error', httpStatus: null, message: 'odd' }],
  ]
  for (const [name, err, want] of failures) {
    test(`${name} settles the reader, under its key`, async () => {
      const { calls, clock, reader } = setup()
      const r = reader()
      r.read('a')
      clock.advance(0)
      calls[0]!.reject(err)
      await flush()
      expect(r.state).toEqual({ ...(want as object), key: 'a' })
      expect(r.notified).toBe(2) // loading, then the settled state
    })
  }

  test('a fetch that throws before returning a promise still settles the reader', async () => {
    const resource = defineResource<string, string>({
      key: (p) => p,
      fetch: () => {
        throw new TypeError('bad params')
      },
      cap: 1,
    })
    const clock = new FakeClock()
    const handle = resource.handle({ clock })
    handle.subscribe({ key: 'a', params: 'a' }, () => {})
    clock.advance(0)
    await flush()
    expect(handle.snapshot('a')).toEqual({ status: 'error', key: 'a', httpStatus: null, message: 'bad params' })
  })

  test('a reader that joined another reader’s request settles with it', async () => {
    const { calls, clock, reader } = setup()
    const first = reader()
    const second = reader()
    first.read('a')
    clock.advance(0)
    second.read('a')
    clock.advance(0)
    expect(calls).toHaveLength(1)
    calls[0]!.reject(new ApiError('boom', 503))
    await flush()
    expect(first.state.status).toBe('error')
    expect(second.state.status).toBe('error')
  })

  test('a resource may declare 422 absent', async () => {
    const { calls, clock, reader } = setup({ absentOn: [404, 422] })
    const r = reader()
    r.read('a')
    clock.advance(0)
    calls[0]!.reject(new ApiError('not a name', 422))
    await flush()
    expect(r.state).toEqual({ status: 'absent', key: 'a', httpStatus: 422, message: 'not a name' })
  })
})

describe('aborts are reference-counted', () => {
  test('a shared key is aborted only when its last reader leaves', () => {
    const { calls, clock, reader } = setup()
    const a = reader()
    const b = reader()
    a.read('k')
    b.read('k')
    clock.advance(0)
    expect(calls).toHaveLength(1)
    a.read('other')
    expect(calls[0]!.signal.aborted).toBe(false)
    b.leave()
    expect(calls[0]!.signal.aborted).toBe(true)
  })

  test("a sole reader moving on aborts its request, and a new reader after that sends a new one", () => {
    const { calls, clock, reader } = setup()
    const a = reader()
    a.read('k')
    clock.advance(0)
    a.read('j')
    expect(calls[0]!.signal.aborted).toBe(true)
    const b = reader()
    b.read('k')
    clock.advance(0)
    expect(calls.filter((c) => c.params === 'k')).toHaveLength(2)
  })

  test('leaving during the debounce sends nothing', () => {
    const { calls, clock, reader } = setup()
    const r = reader(400)
    r.read('a')
    r.leave()
    clock.advance(1000)
    expect(calls).toHaveLength(0)
  })
})

describe('the cache', () => {
  test('keeps successes: a reader arriving later is served without a request', async () => {
    const { calls, clock, reader } = setup()
    const a = reader()
    a.read('k')
    clock.advance(0)
    calls[0]!.resolve('data:k')
    await flush()
    a.leave()
    const b = reader()
    expect(b.handle.snapshot('k')).toEqual(ready('k'))
    b.read('k')
    clock.advance(1000)
    expect(calls).toHaveLength(1)
    expect(b.state).toEqual(ready('k'))
  })

  test('never keeps a failure: the key is retried when it comes back', async () => {
    const { calls, clock, reader } = setup()
    const r = reader()
    r.read('k')
    clock.advance(0)
    calls[0]!.reject(new ApiError('boom', 500))
    await flush()
    r.read(null)
    r.read('k')
    clock.advance(0)
    expect(calls).toHaveLength(2)
    calls[1]!.resolve('data:k')
    await flush()
    expect(r.state).toEqual(ready('k'))
  })

  test('is an LRU of `cap` entries: a subscription hit refreshes, a snapshot does not', async () => {
    const { calls, clock, reader } = setup({ cap: 2 })
    const load = async (k: string) => {
      const r = reader()
      r.read(k)
      clock.advance(0)
      calls.at(-1)!.resolve(`data:${k}`)
      await flush()
      r.leave()
      return r
    }
    await load('a')
    await load('b')
    const peek = reader()
    expect(peek.handle.snapshot('a')).toEqual(ready('a')) // a snapshot: 'a' stays oldest
    await load('c') // so 'c' evicts 'a', not 'b'
    expect(peek.handle.snapshot('a')).toEqual({ status: 'loading', key: 'a' })
    expect(peek.handle.snapshot('b')).toEqual(ready('b'))

    // Now refresh 'b' by a subscription hit, so 'c' is the one evicted next.
    const again = reader()
    again.read('b')
    again.leave()
    await load('d')
    expect(peek.handle.snapshot('c')).toEqual({ status: 'loading', key: 'c' })
    expect(peek.handle.snapshot('b')).toEqual(ready('b'))
  })
})

describe('snapshots are stable', () => {
  test('the same object until the key, the state or the cache entry changes', async () => {
    const { calls, clock, reader } = setup()
    const r = reader(400)
    const h: ReadHandle<string, string> = r.handle
    const idle = h.snapshot(null)
    expect(h.snapshot(null)).toBe(idle)
    r.read('a')
    clock.advance(0)
    const loading = r.state
    expect(r.state).toBe(loading)
    expect(loading).not.toBe(idle)
    calls[0]!.resolve('data:a')
    await flush()
    const done = r.state
    expect(done).not.toBe(loading)
    expect(r.state).toBe(done)
    r.read('b')
    const stale = r.state
    expect(stale).toEqual(ready('a', 'data:a', true))
    expect(r.state).toBe(stale)
    expect(h.snapshot('a')).toEqual(ready('a'))
  })
})

describe('actions', () => {
  function actionSetup() {
    const calls: Call[] = []
    const action = defineAction<string, string>({
      perform: (params, signal) =>
        new Promise<string>((resolve, reject) => {
          calls.push({ params, signal, resolve, reject })
        }),
    })
    return { calls, handle: action.handle() }
  }

  test('a new run aborts the previous one, whose late answer is ignored', async () => {
    const { calls, handle } = actionSetup()
    handle.run('a')
    handle.run('b')
    expect(calls[0]!.signal.aborted).toBe(true)
    expect(calls[1]!.signal.aborted).toBe(false)
    calls[1]!.resolve('B')
    calls[0]!.resolve('A')
    await flush()
    expect(handle.snapshot()).toEqual({ status: 'ready', params: 'b', data: 'B' })
  })

  test('leaving (a hidden tab) does not abort a run, and its result is there on return', async () => {
    const { calls, handle } = actionSetup()
    let n = 0
    const unsub = handle.subscribe(() => (n += 1))
    handle.run('a')
    expect(handle.snapshot()).toEqual({ status: 'loading', params: 'a' })
    unsub()
    expect(calls[0]!.signal.aborted).toBe(false)
    calls[0]!.resolve('A')
    await flush()
    expect(n).toBe(1) // told about loading, not after leaving
    handle.subscribe(() => {})
    expect(handle.snapshot()).toEqual({ status: 'ready', params: 'a', data: 'A' })
  })

  test("a failure keeps the server's message and status", async () => {
    const { calls, handle } = actionSetup()
    handle.run('a')
    calls[0]!.reject(new ApiError('window too short', 422, 'window too short'))
    await flush()
    expect(handle.snapshot()).toEqual({ status: 'error', params: 'a', httpStatus: 422, message: 'window too short' })
  })

  test('a run that throws before returning a promise still settles', async () => {
    const handle = defineAction<string, string>({
      perform: () => {
        throw new TypeError('bad params')
      },
    }).handle()
    handle.run('a')
    await flush()
    expect(handle.snapshot()).toEqual({ status: 'error', params: 'a', httpStatus: null, message: 'bad params' })
  })

  test('run resolves to the state it settled into, so a next step can chain on it', async () => {
    const { calls, handle } = actionSetup()
    const ok = handle.run('a')
    calls[0]!.resolve('A')
    expect(await ok).toEqual({ status: 'ready', params: 'a', data: 'A' })
    expect(await ok).toBe(handle.snapshot())
    const bad = handle.run('b')
    calls[1]!.reject(new ApiError('no such name', 404, 'no such name'))
    expect(await bad).toEqual({ status: 'absent', params: 'b', httpStatus: 404, message: 'no such name' })
    expect(await bad).toBe(handle.snapshot())
  })

  test('a superseded run resolves to null, whether its answer lands or fails, so nothing chains on it', async () => {
    // The Portfolio backtests the basket its screen picked only when the
    // screen is still the current run: a stale pick must not start a backtest.
    const { calls, handle } = actionSetup()
    const first = handle.run('a')
    const second = handle.run('b')
    const third = handle.run('c')
    calls[0]!.resolve('A')
    calls[1]!.reject(new Error('aborted'))
    expect(await first).toBeNull()
    expect(await second).toBeNull()
    calls[2]!.resolve('C')
    expect(await third).toEqual({ status: 'ready', params: 'c', data: 'C' })
  })

  test('a run that throws before returning a promise resolves to its error, never rejects', async () => {
    const handle = defineAction<string, string>({
      perform: () => {
        throw new TypeError('bad params')
      },
    }).handle()
    await expect(handle.run('a')).resolves.toEqual({ status: 'error', params: 'a', httpStatus: null, message: 'bad params' })
  })

  test('starts idle, and the snapshot is stable', () => {
    const { handle } = actionSetup()
    expect(handle.snapshot()).toEqual({ status: 'idle' })
    expect(handle.snapshot()).toBe(handle.snapshot())
  })
})
