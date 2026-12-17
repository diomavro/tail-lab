import type { ResourceState } from '../shared/resourceState'

/* A shell cached read's state, stamped with the key it was made for
 * (docs/adr/0038, "a read is shown only for the key it was made for").
 *
 * useCachedResource holds its state through a key change: for one debounce the
 * previous key's answer (or failure) is still its state. ResourceState carries
 * no key, so a view cannot tell. This module is what lets one consumer tell,
 * until batch 11 moves the shell's last cached reads onto useResource, whose
 * states carry their key, and deletes it. */

export interface Keyed<T> {
  /** The key `state` was made for: the key at mount, then the key of each
   *  state the read sets. */
  key: string | null
  state: ResourceState<T>
}

/** What a view shows for `key`. The held state if it was made for `key`;
 *  otherwise `key`'s cached answer if there is one (the read is about to set
 *  it, and showing it now spares a one-frame "loading"); otherwise loading.
 *  Never another key's answer, failure or absence. */
export function shownFor<T>(held: Keyed<T>, key: string, cached: T | undefined): ResourceState<T> {
  if (held.key === key) return held.state
  return cached !== undefined ? { status: 'ready', data: cached } : { status: 'loading' }
}
