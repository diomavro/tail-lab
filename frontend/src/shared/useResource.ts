import { useCallback, useState, useSyncExternalStore } from 'react'
import type { ReadState, Resource } from './resource'

/** Read `resource` for `params` (null: the read is off), debounced by
 *  `debounceMs` after the first key. A thin adapter over one read handle per
 *  component (shared/resource.ts holds every rule, and its tests).
 *
 *  Both functions are bound to the key: React re-subscribes
 *  useSyncExternalStore only when `subscribe` changes, so a key change leaves
 *  the old key (aborting it if this was its last reader) and starts the new
 *  one's debounce. The handle interns the request per key, so `req` changes
 *  exactly when the key does. */
export function useResource<P, T>(
  resource: Resource<P, T>,
  params: P | null,
  opts: { debounceMs?: number } = {},
): ReadState<T> {
  const [handle] = useState(() => resource.handle({ debounceMs: opts.debounceMs }))
  const req = params === null ? null : handle.request(params)
  const subscribe = useCallback(
    (notify: () => void) => (req === null ? () => {} : handle.subscribe(req, notify)),
    [handle, req],
  )
  const getSnapshot = useCallback(() => handle.snapshot(req === null ? null : req.key), [handle, req])
  return useSyncExternalStore(subscribe, getSnapshot)
}
