import { afterEach, describe, expect, test, vi } from 'vitest'
import { ApiError, detailOf, getJson, postJson } from './http'

/* What a failed read says is what the page shows (docs/adr/0038 B2): the
 * server's own reason when it gave one, the method, path and status when not. */

function respond(status: number, body: string) {
  const seen: { url: string; init: RequestInit | undefined }[] = []
  vi.stubGlobal('fetch', (url: string, init?: RequestInit) => {
    seen.push({ url, init })
    return Promise.resolve(new Response(body, { status, headers: { 'Content-Type': 'application/json' } }))
  })
  return seen
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('ApiError', () => {
  test('keeps its two-argument constructor, with no detail', () => {
    const e = new ApiError('GET /x failed: 500', 500)
    expect([e.message, e.status, e.detail, e.name]).toEqual(['GET /x failed: 500', 500, null, 'ApiError'])
    expect(e).toBeInstanceOf(Error)
  })
})

describe('detailOf', () => {
  test("reads FastAPI's string detail and a 422's list, naming each field", () => {
    expect(detailOf({ detail: 'no SPX rows' })).toBe('no SPX rows')
    expect(
      detailOf({
        detail: [
          { loc: ['query', 'monthly'], msg: 'Input should be greater than 0' },
          { msg: 'no location' },
          { loc: ['body', 0], msg: 'a numeric loc is not a field name' },
        ],
      }),
    ).toBe('monthly: Input should be greater than 0; no location; a numeric loc is not a field name')
  })
  test('is null when there is nothing to read', () => {
    for (const body of [null, 'text', {}, { detail: 3 }, { detail: [] }, { detail: [{ nomsg: 1 }] }]) {
      expect(detailOf(body)).toBeNull()
    }
  })
})

describe('getJson', () => {
  test('returns the parsed body and sends the query and signal', async () => {
    const seen = respond(200, '{"a":1}')
    const ctl = new AbortController()
    await expect(getJson<{ a: number }>('/api/x', { query: new URLSearchParams({ q: '1' }), signal: ctl.signal })).resolves.toEqual({ a: 1 })
    expect(seen[0]!.url).toBe('/api/x?q=1')
    expect(seen[0]!.init?.signal).toBe(ctl.signal)
    expect(seen[0]!.init?.method).toBe('GET')
  })

  test('an empty query adds no "?"', async () => {
    const seen = respond(200, '{}')
    await getJson('/api/x', { query: new URLSearchParams() })
    expect(seen[0]!.url).toBe('/api/x')
  })

  test("a failure carries the server's reason as its message and its detail", async () => {
    respond(404, '{"detail":"\'spy\' is not in this signal test"}')
    const err = await getJson('/api/x', { query: new URLSearchParams({ q: '1' }) }).catch((e: unknown) => e)
    expect(err).toBeInstanceOf(ApiError)
    expect(err).toMatchObject({ status: 404, detail: "'spy' is not in this signal test", message: "'spy' is not in this signal test" })
  })

  test('a failure with no reason names the method, the path without its query, and the status', async () => {
    respond(502, '<html>bad gateway</html>')
    const err = await getJson('/api/x', { query: new URLSearchParams({ q: '1' }) }).catch((e: unknown) => e)
    expect(err).toMatchObject({ status: 502, detail: null, message: 'GET /api/x failed: 502' })
  })
})

describe('postJson', () => {
  test('sends the body as JSON and names POST in a failure', async () => {
    const seen = respond(500, '{}')
    const err = await postJson('/api/feedback', { text: 'hi' }).catch((e: unknown) => e)
    expect(err).toMatchObject({ status: 500, detail: null, message: 'POST /api/feedback failed: 500' })
    expect(seen[0]!.init).toMatchObject({ method: 'POST', body: '{"text":"hi"}', headers: { 'Content-Type': 'application/json' } })
  })
})
