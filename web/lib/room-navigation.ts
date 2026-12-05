const returnKey = 'manthana:room-sign-in-return'
const providerKey = 'manthana:provider-sign-in'

function validSegment(value: string): boolean {
  // Reject path separators and dot segments before the browser normalizes a URL.
  return !!value && value !== '.' && value !== '..' && !/[/\\\u0000-\u001f\u007f]/.test(value)
}

export function localRoomReturn(value: string | null): string | null {
  if (!value || !value.startsWith('/rooms') || value.includes('#')) return null
  const [pathname, ...query] = value.split('?')
  if (query.length > 1) return null
  const parts = pathname.split('/')
  const isIndex = pathname === '/rooms'
  const isRoom = parts.length === 4
  const isThread = parts.length === 6 && parts[4] === 'threads'
  if (parts[1] !== 'rooms' || !(isIndex || isRoom || isThread)) return null
  try {
    if (parts.slice(2).some((part) => !validSegment(decodeURIComponent(part)))) return null
  } catch {
    return null
  }
  const params = new URLSearchParams(query[0])
  if ([...params.keys()].length === 0) return pathname
  if (!isThread || [...params.keys()].some((k) => k !== 'result' && k !== 'source')) return null
  if (params.getAll('result').length !== 1 || !validSegment(params.get('result') ?? '')) return null
  if (params.has('source')) {
    const source = params.get('source') ?? ''
    const type = /^(note|session):(.+)$/.exec(source)
    if (params.getAll('source').length !== 1 || !type || !validSegment(type[2])) return null
  }
  return pathname + '?' + params.toString()
}

export function roomLoginHref(path: string): string {
  return '/login?' + new URLSearchParams({ return_to: localRoomReturn(path) ?? '/rooms' })
}

export function rememberRoomReturn(path: string | null) {
  try {
    const safe = localRoomReturn(path)
    if (safe) sessionStorage.setItem(returnKey, JSON.stringify({ path: safe, time: Date.now() }))
    else sessionStorage.removeItem(returnKey)
  } catch {
    // The OAuth entry point also receives the local return URL.
  }
}

// Older callbacks land at the wiki or console. Consume this tab's intent once there.
export function takeRoomReturn(): string | null {
  try {
    const stored = sessionStorage.getItem(returnKey)
    sessionStorage.removeItem(returnKey)
    if (!stored) return null
    const { path, time } = JSON.parse(stored)
    return typeof path === 'string' && typeof time === 'number' && Date.now() - time < 900_000
      ? localRoomReturn(path)
      : null
  } catch {
    return null
  }
}

// Full-page callbacks can land on the wiki, console, welcome screen, or a room.
export function markProviderSignIn() {
  try {
    sessionStorage.setItem(providerKey, String(Date.now()))
  } catch {
    /* storage disabled */
  }
}

export function consumeProviderSignIn(): boolean {
  try {
    const time = Number(sessionStorage.getItem(providerKey))
    sessionStorage.removeItem(providerKey)
    return time > 0 && Date.now() - time < 900_000
  } catch {
    return false
  }
}
