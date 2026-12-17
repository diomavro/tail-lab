import { useCallback, useState, useSyncExternalStore } from 'react'
import type { ReadState, Request, Resource } from './resource'

/** Read `resource` for `params` (null: the read is off), debounced by
 *  `debounceMs` after the first key. A thin adapter over one read handle per
 *  component (shared/resource.ts holds every rule, and its tests).
 *
 *  Both functions are bound to the key: React re-subscribes
 *  useSyncExternalStore only when `subscribe` changes, so a key change leaves
 *  the old key (aborting it if this was its last reader) and starts the new
 *  one's debounce. `req` is kept in state and replaced only when the key
 *  changes, so its identity follows the key and not the caller's `params`
 *  object. It is updated with React's "information from previous renders"
 *  pattern, not by writing outside React during render, so a render React
 *  discards leaves nothing behind. (Not `useMemo(..., [key])`: it would read
 *  `params` without listing it, and listing it would re-key on every new
 *  object.) */
export function useResource<P, T>(
  resource: Resource<P, T>,
  params: P | null,
  opts: { debounceMs?: number } = {},
): ReadState<T> {
  const [handle] = useState(() => resource.handle({ debounceMs: opts.debounceMs }))
  const key = params === null ? null : resource.key(params)
  const [held, setHeld] = useState<Request<P> | null>(() => (params === null || key === null ? null : { key, params }))
  let req = held
  if ((held === null ? null : held.key) !== key) {
    req = params === null || key === null ? null : { key, params }
    setHeld(req)
  }
  const subscribe = useCallback(
    (notify: () => void) => (req === null ? () => {} : handle.subscribe(req, notify)),
    [handle, req],
  )
  const getSnapshot = useCallback(() => handle.snapshot(req === null ? null : req.key), [handle, req])
  return useSyncExternalStore(subscribe, getSnapshot)
}
