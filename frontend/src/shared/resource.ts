import { ApiError } from '../api/http'

/* Reads and button-driven runs, with no React (docs/adr/0038 Decision 2).
 *
 * A RESOURCE is one keyed read: a fetch, a bounded LRU cache of successful
 * responses, and a table of in-flight requests shared by every reader of a
 * key. Each consumer reads through its own READ HANDLE, which owns what is
 * per-consumer: the debounce, latest-wins, settling, and the state it last
 * held, which is what lets it keep that state (a `ready` one marked `stale`)
 * while a new key is pending.
 *
 * An ACTION is a button-driven run (the Portfolio, the Bake-off): a new run
 * aborts the previous one, and nothing else does, so leaving the tab never
 * throws a run away.
 *
 * The clock and the fetch are injected, so resource.test.ts drives both in
 * node. shared/useResource.ts and shared/useAction.ts are thin React adapters.
 */

/** What a read shows. Every state carries the key it was made for, so a
 *  consumer never has to check that a payload is the current key's. `absent`
 *  is a 404 (or another status the resource declares absent); `error` is any
 *  other failure, with `httpStatus` null when there was no HTTP response.
 *  `key` is null only for a handle that has never had a key. */
export type ReadState<T> =
  | { status: 'loading'; key: string | null }
  | { status: 'ready'; key: string; data: T; stale: boolean }
  | { status: 'absent'; key: string; httpStatus: number; message: string }
  | { status: 'error'; key: string; httpStatus: number | null; message: string }

/** Schedules `fn` after `ms`; the returned function cancels it. */
export interface Clock {
  schedule(fn: () => void, ms: number): () => void
}

export const realClock: Clock = {
  schedule(fn, ms) {
    const id = setTimeout(fn, ms)
    return () => clearTimeout(id)
  },
}

type Failure =
  | { status: 'absent'; httpStatus: number; message: string }
  | { status: 'error'; httpStatus: number | null; message: string }

/** A failed request as a state: an ApiError keeps its status and the server's
 *  message; anything else (a network failure) is an error with no status. */
function failure(err: unknown, absentOn: readonly number[]): Failure {
  if (err instanceof ApiError) {
    return absentOn.includes(err.status)
      ? { status: 'absent', httpStatus: err.status, message: err.message }
      : { status: 'error', httpStatus: err.status, message: err.message }
  }
  return { status: 'error', httpStatus: null, message: err instanceof Error ? err.message : String(err) }
}

type Outcome<T> = { ok: true; data: T } | { ok: false; err: unknown }

/** `call()`'s promise, or a rejected one if `call` throws before returning a
 *  promise: a fetch that fails synchronously must still settle its readers
 *  (B1 holds for any resource, not only for ones built on getJson). */
function settle<T>(call: () => Promise<T>): Promise<T> {
  try {
    return call()
  } catch (err) {
    return Promise.reject(err)
  }
}

interface InFlight<T> {
  controller: AbortController
  refs: number
  done: Promise<Outcome<T>>
}

export interface ResourceSpec<P, T> {
  /** The read's identity: exactly its real dependencies, as a string (an
   *  object key would be a new value every render). */
  key: (params: P) => string
  fetch: (params: P, signal: AbortSignal) => Promise<T>
  /** How many successful responses the LRU keeps. */
  cap: number
  /** Statuses that mean "no answer for this key" rather than a failure. */
  absentOn?: readonly number[]
}

/** A read's key and the params it was made from. The adapter keeps one per
 *  key, so its identity changes exactly when the key does. */
export interface Request<P> {
  readonly key: string
  readonly params: P
}

export class Resource<P, T> {
  readonly #spec: ResourceSpec<P, T>
  readonly #cache = new Map<string, T>()
  readonly #inFlight = new Map<string, InFlight<T>>()

  constructor(spec: ResourceSpec<P, T>) {
    this.#spec = spec
  }

  key(params: P): string {
    return this.#spec.key(params)
  }

  get absentOn(): readonly number[] {
    return this.#spec.absentOn ?? [404]
  }

  /** A new read handle for one consumer. It has no side effects until
   *  subscribed. */
  handle(opts: { debounceMs?: number; clock?: Clock } = {}): ReadHandle<P, T> {
    return new ReadHandle(this, opts.debounceMs ?? 0, opts.clock ?? realClock)
  }

  /** The cached response, without reordering the LRU (a snapshot read). */
  peek(key: string): T | undefined {
    return this.#cache.get(key)
  }

  /** The cached response, moved to the back of the LRU (a subscription's hit). */
  touch(key: string): T | undefined {
    const data = this.#cache.get(key)
    if (data !== undefined) {
      this.#cache.delete(key)
      this.#cache.set(key, data)
    }
    return data
  }

  #put(key: string, data: T): void {
    this.#cache.delete(key)
    this.#cache.set(key, data)
    while (this.#cache.size > this.#spec.cap) {
      const oldest = this.#cache.keys().next().value
      if (oldest === undefined) break
      this.#cache.delete(oldest)
    }
  }

  /** Join the key's in-flight request, or start one. Pair with `release`. */
  acquire(req: Request<P>): InFlight<T> {
    let entry = this.#inFlight.get(req.key)
    if (entry === undefined) {
      const controller = new AbortController()
      const created: InFlight<T> = {
        controller,
        refs: 0,
        done: settle(() => this.#spec.fetch(req.params, controller.signal)).then(
          (data): Outcome<T> => ({ ok: true, data }),
          (err: unknown): Outcome<T> => ({ ok: false, err }),
        ),
      }
      // Registered before any reader's, so the cache is filled first.
      void created.done.then((outcome) => {
        if (this.#inFlight.get(req.key) === created) this.#inFlight.delete(req.key)
        if (outcome.ok) this.#put(req.key, outcome.data) // only success is ever cached
      })
      this.#inFlight.set(req.key, created)
      entry = created
    }
    entry.refs += 1
    return entry
  }

  /** Leave a request; the last reader to leave an unsettled one aborts it. */
  release(key: string, entry: InFlight<T>): void {
    entry.refs -= 1
    if (entry.refs === 0 && this.#inFlight.get(key) === entry) {
      this.#inFlight.delete(key)
      entry.controller.abort()
    }
  }
}

export function defineResource<P, T>(spec: ResourceSpec<P, T>): Resource<P, T> {
  return new Resource(spec)
}

export class ReadHandle<P, T> {
  readonly #resource: Resource<P, T>
  readonly #debounceMs: number
  readonly #clock: Clock
  /** The state this handle last held; null until it first has one. */
  #current: ReadState<T> | null = null
  #sub: { req: Request<P>; notify: () => void } | null = null
  #cancelTimer: (() => void) | null = null
  #pending: { key: string; entry: InFlight<T> } | null = null
  /** Whether a request has ever been started. The first one is not debounced:
   *  a debounce waits for input to settle, and nothing has changed yet. */
  #started = false
  #memo: { key: string | null; current: ReadState<T> | null; cached: T | undefined; value: ReadState<T> } | null =
    null

  constructor(resource: Resource<P, T>, debounceMs: number, clock: Clock) {
    this.#resource = resource
    this.#debounceMs = debounceMs
    this.#clock = clock
  }

  /** What to show for `key` (null: the read is off). Pure, and the same
   *  object until the key, the handle's state or the key's cache entry
   *  changes, as useSyncExternalStore requires. */
  snapshot(key: string | null): ReadState<T> {
    const cached = key === null ? undefined : this.#resource.peek(key)
    const current = this.#current
    const m = this.#memo
    if (m !== null && m.key === key && m.cached === cached && (cached !== undefined || m.current === current)) {
      return m.value
    }
    let value: ReadState<T>
    if (key !== null && cached !== undefined) value = { status: 'ready', key, data: cached, stale: false }
    else if (current === null) value = { status: 'loading', key }
    // A ready state for another key is stale while that key is pending; a
    // null key pends nothing, so it gets the state as the handle holds it.
    else if (current.status === 'ready' && key !== null && current.key !== key) value = { ...current, stale: true }
    else value = current
    this.#memo = { key, current, cached, value }
    return value
  }

  /** Start reading `req`'s key. A hit is served at once; otherwise a request
   *  starts through the clock (debounced, unless it is the handle's first).
   *  Returns the unsubscribe, which cancels the debounce and leaves the
   *  request (aborting it if this was its last reader). */
  subscribe(req: Request<P>, notify: () => void): () => void {
    if (this.#sub !== null) throw new Error('a read handle has one subscriber at a time')
    this.#sub = { req, notify }
    const hit = this.#resource.touch(req.key)
    if (hit !== undefined) {
      // A hit counts as the first key: the next key change is a change, and
      // is debounced like any other.
      this.#started = true
      this.#current = { status: 'ready', key: req.key, data: hit, stale: false }
    } else {
      this.#cancelTimer = this.#clock.schedule(() => this.#start(req), this.#started ? this.#debounceMs : 0)
    }
    return () => this.#unsubscribe(req)
  }

  #unsubscribe(req: Request<P>): void {
    if (this.#sub?.req !== req) return
    this.#sub = null
    this.#cancelTimer?.()
    this.#cancelTimer = null
    if (this.#pending !== null) {
      this.#resource.release(this.#pending.key, this.#pending.entry)
      this.#pending = null
    }
  }

  #set(state: ReadState<T>): void {
    this.#current = state
    this.#sub?.notify()
  }

  #start(req: Request<P>): void {
    this.#cancelTimer = null
    this.#started = true
    const hit = this.#resource.touch(req.key)
    if (hit !== undefined) {
      this.#set({ status: 'ready', key: req.key, data: hit, stale: false })
      return
    }
    const entry = this.#resource.acquire(req)
    const pending = { key: req.key, entry }
    this.#pending = pending
    this.#set({ status: 'loading', key: req.key })
    void entry.done.then((outcome) => {
      if (this.#pending !== pending) return // superseded, or the reader left: latest wins
      this.#pending = null
      this.#resource.release(req.key, entry)
      this.#set(
        outcome.ok
          ? { status: 'ready', key: req.key, data: outcome.data, stale: false }
          : { ...failure(outcome.err, this.#resource.absentOn), key: req.key },
      )
    })
  }
}

// ---- Actions

export type ActionState<P, T> =
  | { status: 'idle' }
  | { status: 'loading'; params: P }
  | { status: 'ready'; params: P; data: T }
  | { status: 'absent'; params: P; httpStatus: number; message: string }
  | { status: 'error'; params: P; httpStatus: number | null; message: string }

/** An action state a run settled into: anything but idle or loading. */
export type Settled<P, T> = Exclude<ActionState<P, T>, { status: 'idle' } | { status: 'loading' }>

export interface ActionSpec<P, T> {
  perform: (params: P, signal: AbortSignal) => Promise<T>
  absentOn?: readonly number[]
}

export class Action<P, T> {
  readonly #spec: ActionSpec<P, T>

  constructor(spec: ActionSpec<P, T>) {
    this.#spec = spec
  }

  handle(): ActionHandle<P, T> {
    return new ActionHandle(this.#spec)
  }
}

export function defineAction<P, T>(spec: ActionSpec<P, T>): Action<P, T> {
  return new Action(spec)
}

/** One consumer's runs. Subscribing only listens: an unsubscribe (a hidden
 *  tab) never aborts a run; only the next `run` does. */
export class ActionHandle<P, T> {
  readonly #spec: ActionSpec<P, T>
  #state: ActionState<P, T> = { status: 'idle' }
  #controller: AbortController | null = null
  #notify: (() => void) | null = null

  constructor(spec: ActionSpec<P, T>) {
    this.#spec = spec
  }

  // Arrow properties: React calls these unbound.
  readonly subscribe = (notify: () => void): (() => void) => {
    this.#notify = notify
    return () => {
      if (this.#notify === notify) this.#notify = null
    }
  }

  readonly snapshot = (): ActionState<P, T> => this.#state

  /** Starts a run. The promise resolves, never rejects, once it settles: to
   *  the state it settled into, or to null when a newer run superseded it, so
   *  a caller can chain a next step on a run that is still the current one
   *  (the Portfolio backtests the basket its screen picked). */
  readonly run = (params: P): Promise<Settled<P, T> | null> => {
    this.#controller?.abort()
    const controller = new AbortController()
    this.#controller = controller
    this.#set({ status: 'loading', params })
    return settle(() => this.#spec.perform(params, controller.signal)).then(
      (data) => {
        if (this.#controller !== controller) return null // superseded by a newer run
        const state = { status: 'ready', params, data } as const
        this.#set(state)
        return state
      },
      (err: unknown) => {
        if (this.#controller !== controller) return null
        const state = { ...failure(err, this.#spec.absentOn ?? [404]), params }
        this.#set(state)
        return state
      },
    )
  }

  #set(state: ActionState<P, T>): void {
    this.#state = state
    this.#notify?.()
  }
}
