import { useState, useSyncExternalStore } from 'react'
import type { Action, ActionState, Settled } from './resource'

/** A button-driven run: `[state, run]`. A new run aborts the previous one;
 *  unmounting or hiding the tab does not (docs/adr/0038 Decisions 2 and 4).
 *  `run` resolves to the settled state, or null if superseded (ActionHandle.run).
 *  A thin adapter over one action handle per component. */
export function useAction<P, T>(action: Action<P, T>): [ActionState<P, T>, (params: P) => Promise<Settled<P, T> | null>] {
  const [handle] = useState(() => action.handle())
  const state = useSyncExternalStore(handle.subscribe, handle.snapshot)
  return [state, handle.run]
}
