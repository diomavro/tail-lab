import { describe, expect, test } from 'vitest'
import type { ResourceState } from '../shared/resourceState'
import { shownFor, type Keyed } from './keyedState'

/* A read is shown only for the key it was made for (docs/adr/0038). The
 * Regime tab's residuals are keyed on the name, strike, tenor and years, and
 * the copy names the program "nearest the strike and tenor on the rail": the
 * previous key's answer under the new controls would be a false sentence, and
 * its failure a false alarm. */

const A = '["spy",5,4,4]'
const B = '["spy",10,4,4]'

const held = (key: string | null, state: ResourceState<string>): Keyed<string> => ({ key, state })

const EVERY_STATE: ResourceState<string>[] = [
  { status: 'ready', data: 'A’s residuals' },
  { status: 'error', message: 'boom' },
  { status: 'no-data' },
  { status: 'loading' },
]

describe('shownFor', () => {
  test('a state made for the key is shown as it is, whatever it is', () => {
    for (const state of EVERY_STATE) expect(shownFor(held(A, state), A, undefined)).toBe(state)
  })

  test('the held state wins over the cache for its own key: it is the newer word on that key', () => {
    const state: ResourceState<string> = { status: 'ready', data: 'fresh' }
    expect(shownFor(held(A, state), A, 'cached')).toBe(state)
  })

  test('another key’s answer, failure or absence is never shown: the new key is loading', () => {
    for (const state of EVERY_STATE) {
      expect(shownFor(held(A, state), B, undefined), state.status).toEqual({ status: 'loading' })
    }
  })

  test('another key’s state gives way to the new key’s cached answer, with no loading in between', () => {
    for (const state of EVERY_STATE) {
      expect(shownFor(held(A, state), B, 'B’s residuals'), state.status).toEqual({
        status: 'ready',
        data: 'B’s residuals',
      })
    }
  })

  test('a read that never had a key shows no key’s state', () => {
    expect(shownFor(held(null, { status: 'error', message: 'boom' }), A, undefined)).toEqual({ status: 'loading' })
  })
})
