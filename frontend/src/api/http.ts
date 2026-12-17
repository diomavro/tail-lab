// The one place the frontend calls `fetch` (docs/adr/0038 Decision 1): every
// fetcher in api/ goes through getJson or postJson, which hold the ok-check
// and the only cast from a response body to a type.

/** A non-2xx response. `detail` is the server's own reason (FastAPI's
 *  `detail`), or null when it sent none; `message` is that reason, else
 *  `<METHOD> <path> failed: <status>`. The constructor keeps its
 *  `(message, status)` shape so existing `new ApiError(...)` calls compile. */
export class ApiError extends Error {
  status: number
  detail: string | null

  constructor(message: string, status: number, detail: string | null = null) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
  }
}

/** FastAPI's error `detail`: a string from an HTTPException, or a list of
 *  `{loc, msg}` objects from request validation (a 422), joined as
 *  `field: msg` so the page shows the reason, not a bare status code. */
export function detailOf(body: unknown): string | null {
  if (body === null || typeof body !== 'object' || !('detail' in body)) return null
  const d = body.detail
  if (typeof d === 'string') return d
  if (Array.isArray(d)) {
    const msgs = d
      .map((e: unknown) => {
        if (e === null || typeof e !== 'object' || !('msg' in e) || typeof e.msg !== 'string') return null
        // FastAPI's loc is e.g. ["query", "monthly"]: name the field.
        const field = 'loc' in e && Array.isArray(e.loc) ? e.loc[e.loc.length - 1] : null
        return typeof field === 'string' ? `${field}: ${e.msg}` : e.msg
      })
      .filter((m): m is string => m !== null)
    return msgs.length ? msgs.join('; ') : null
  }
  return null
}

/** The body of a failed response, or null when it is not JSON. */
async function errorBody(resp: Response): Promise<unknown> {
  try {
    return await resp.json()
  } catch (err) {
    if (err instanceof SyntaxError) return null // a non-JSON error page
    throw err
  }
}

async function send<T>(method: 'GET' | 'POST', path: string, init: RequestInit, query?: URLSearchParams): Promise<T> {
  // Not `query.size`: it needs Chrome 113 / Safari 17, newer than Vite's
  // default build target, and where it is undefined the query is dropped.
  const qs = query?.toString() ?? ''
  const url = qs ? `${path}?${qs}` : path
  const resp = await fetch(url, { ...init, method })
  if (!resp.ok) {
    const detail = detailOf(await errorBody(resp))
    throw new ApiError(detail ?? `${method} ${path} failed: ${resp.status}`, resp.status, detail)
  }
  return (await resp.json()) as T
}

/** GET `path` (with `query`, if any) as JSON. The error message names the path
 *  without its query, as the fetchers always have. */
export function getJson<T>(path: string, opts: { query?: URLSearchParams; signal?: AbortSignal } = {}): Promise<T> {
  return send<T>('GET', path, { signal: opts.signal }, opts.query)
}

/** POST `body` as JSON to `path`. */
export function postJson<T>(path: string, body: unknown, opts: { signal?: AbortSignal } = {}): Promise<T> {
  return send<T>(
    'POST',
    path,
    { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: opts.signal },
  )
}
