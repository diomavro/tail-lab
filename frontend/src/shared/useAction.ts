import { useState, useSyncExternalStore } from 'react'
import type { Action, ActionState } from './resource'

/** A button-driven run: `[state, run]`. A new run aborts the previous one;
 *  unmounting or hiding the tab does not (docs/adr/0038 Decisions 2 and 4).
 *  A thin adapter over one action handle per component. */
export function useAction<P, T>(action: Action<P, T>): [ActionState<P, T>, (params: P) => void] {
  const [handle] = useState(() => action.handle())
  const state = useSyncExternalStore(handle.subscribe, handle.snapshot)
  return [state, handle.run]
}
