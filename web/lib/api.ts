import type { PublicConfig } from './types'
/**
 * Same-origin fetch wrapper for the wiki API.
 *
 * Auth is the httponly `manthana_admin` cookie the server sets at
 * /ui/api/wiki/login — there is no token in JS to leak, and nothing here has to
 * manage it. A 401 means the cookie is missing or expired, which the layout
 * turns into a redirect to /login rather than an error toast: not being signed
 * in is a state, not a failure.
 */

export const API = '/ui/api/wiki'
/** The signup/onboarding endpoints. Same cookie, same origin, different prefix. */
export const SIGNUP_API = '/ui/api/signup'
/** The founder console's endpoints. */
export const CONSOLE_API = '/ui/api/console'

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    /**
     * The raw `detail` from the response, when it is not a plain string.
     *
     * Some failures are STATES rather than messages — an exhausted AI budget sends
     * back its cap and spend as numbers so the page can render them, instead of
     * making the client dig figures back out of a sentence that may be reworded.
     */
    readonly detail?: unknown,
  ) {
    super(message)
  }

  get unauthenticated(): boolean {
    return this.status === 401
  }
}

async function parse(resp: Response): Promise<never | unknown> {
  if (resp.ok) return resp.json()
  let message = resp.statusText
  let structured: unknown
  try {
    const body = await resp.json()
    if (typeof body?.detail === 'string') message = body.detail
    else if (body?.detail !== undefined) {
      structured = body.detail
      if (typeof body.detail?.message === 'string') message = body.detail.message
    }
  } catch {
    // A non-JSON error body (a proxy's HTML 502, say) — the status is the signal.
  }
  throw new ApiError(resp.status, message, structured)
}

/** GET `base + path`. */
async function getFrom<T>(base: string, path: string): Promise<T> {
  const resp = await fetch(`${base}${path}`, {
    credentials: 'same-origin',
    headers: { accept: 'application/json' },
  })
  return parse(resp) as Promise<T>
}

/**
 * POST JSON to `base + path`. The content type is not optional: the server
 * rejects non-JSON writes under /ui/api/ as CSRF-shaped, since only a
 * same-origin script can set it — an HTML form cannot.
 */
async function postTo<T>(base: string, path: string, body: unknown = {}): Promise<T> {
  const resp = await fetch(`${base}${path}`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'content-type': 'application/json', accept: 'application/json' },
    body: JSON.stringify(body),
  })
  return parse(resp) as Promise<T>
}

/** GET a wiki endpoint. `path` is relative to the API root, e.g. "/home". */
export const get = <T,>(path: string): Promise<T> => getFrom<T>(API, path)
export const post = <T,>(path: string, body: unknown = {}): Promise<T> =>
  postTo<T>(API, path, body)

/** The same pair against the signup API. */
export const signupGet = <T,>(path: string): Promise<T> => getFrom<T>(SIGNUP_API, path)
export const signupPost = <T,>(path: string, body: unknown = {}): Promise<T> =>
  postTo<T>(SIGNUP_API, path, body)

/** The same pair against the console API. */
export const consoleGet = <T,>(path: string): Promise<T> => getFrom<T>(CONSOLE_API, path)
export const consolePost = <T,>(path: string, body: unknown = {}): Promise<T> =>
  postTo<T>(CONSOLE_API, path, body)

export type InviteIdentifier = { revoke_id: string; code?: string } | { revoke_id?: never; code: string }

export async function revokeConsoleInvite(org: string, invite: InviteIdentifier): Promise<void> {
  const identifier = invite.revoke_id ? { revoke_id: invite.revoke_id } : { code: invite.code }
  const expected = identifier.revoke_id ?? identifier.code
  if (!expected) throw new ApiError(502, 'Missing invite identifier. Refresh the invite list.')
  const result = await consolePost<{ revoked: string }>('/invites/revoke', { org_id: org, ...identifier })
  // Older replicas accept a handle-only request but acknowledge it with an empty code.
  if (result.revoked !== expected) {
    throw new ApiError(502, 'The server did not confirm invite revocation. Refresh the list and retry.')
  }
}

/** SWR fetchers — the same GETs, keyed by API-relative path. */
export const fetcher = <T,>(path: string): Promise<T> => get<T>(path)
export const signupFetcher = <T,>(path: string): Promise<T> => signupGet<T>(path)
export const consoleFetcher = <T,>(path: string): Promise<T> => consoleGet<T>(path)

/** Build a query string, dropping empty values so URLs stay readable. */
export function qs(params: Record<string, string | number | undefined | null>): string {
  const pairs = Object.entries(params).filter(
    ([, v]) => v !== undefined && v !== null && v !== '',
  )
  return pairs.length ? `?${new URLSearchParams(pairs.map(([k, v]) => [k, String(v)]))}` : ''
}

/**
 * The unauthenticated deployment config. A failure only hides sign-in buttons —
 * the token box still works — so it is never surfaced as an error.
 */
export const publicConfigFetcher = async (path: string): Promise<PublicConfig> => {
  const resp = await fetch(path, { headers: { accept: 'application/json' } })
  if (!resp.ok) throw new ApiError(resp.status, resp.statusText)
  return resp.json()
}
