import { ApiError, getFrom, postTo } from './api'
import { notifySessionChange, SESSION_CHANGED, SESSION_STORAGE } from './session-change'
import { fixtureClient } from './thread-fixture'
import type { NotePage, SessionPage } from './types'

export interface ThreadKey {
  org: string
  room: string
  thread: string
}
export interface Person {
  id: string
  name: string
}
export interface NoteSummary {
  id: string
  title: string
}
export interface Citation extends NoteSummary {
  url: string | null
}
export interface RoomSummary {
  id: string
  name: string
}
export type Visibility = 'private' | 'shared'
export interface ThreadSummary {
  id: string
  title: string
  visibility: Visibility
}

export interface RoomDetail {
  name: string
  threads: ThreadSummary[]
  members: Person[]
  notes: NoteSummary[]
  binding: { team_id: string; channel_id: string } | null
  can_manage: boolean
}

export interface ThreadViewer {
  org_id: string
  actor: string | null
  author?: string | null
}
export interface ProjectChoice {
  org_id: string
  name: string
  role: string
}
export interface CreateThreadInput {
  request_id: string
  title: string
  visibility: Visibility
  post_to_slack: boolean
}

export interface TurnInput {
  request_id: string
  text: string
  mention_uids: string[]
  note_ids: string[]
  ask_bot: boolean
}

export interface Receipt {
  id: string
  seq: number
}
export interface Turn extends Receipt {
  request_id: string | null
  kind: string
  parent_id: string | null
  actor: string
  display_name: string
  created_at: string
  text: string
  citations: Citation[]
  mentions: Person[]
  attachments: Citation[]
  link: string | null
  delivery_status: string | null
}

export interface CursorTurn {
  kind: 'cursor' | 'invalidate'
  seq: number
}
export interface ThreadSnapshot {
  title: string
  participants: Person[]
  events: (Turn | CursorTurn)[]
  cursor: number
  has_older: boolean
}

export interface ThreadResult {
  id: string
  text: string
  citations: Citation[]
  warning: string | null
  nonce: string | null
}

export interface ThreadSource {
  id: string
  title: string
  text: string
  kind: 'note' | 'session'
}
export interface ThreadStreamHandlers {
  turn: (turn: Turn) => void
  cursor: (seq: number) => void
  invalidate: (seq: number) => void
  revoke: () => void
  error: () => void
  open?: () => void
}

export interface ThreadClient {
  viewer(): Promise<ThreadViewer>
  projects(): Promise<ProjectChoice[]>
  select(org: string): Promise<{ org_id: string; role: string }>
  rooms(org: string): Promise<RoomSummary[]>
  room(org: string, room: string): Promise<RoomDetail>
  create(org: string, room: string, input: CreateThreadInput): Promise<{ id: string }>
  snapshot(key: ThreadKey, before?: number): Promise<ThreadSnapshot>
  send(key: ThreadKey, input: TurnInput): Promise<Receipt>
  result(key: ThreadKey, id: string): Promise<ThreadResult>
  share(key: ThreadKey, id: string, nonce: string): Promise<Receipt>
  source(key: ThreadKey, resultId: string, selector: string): Promise<ThreadSource>
  subscribe(key: ThreadKey, after: number, handlers: ThreadStreamHandlers): () => void
}

export const THREAD_SESSION_CHANGED = SESSION_CHANGED
export const THREAD_SESSION_STORAGE = SESSION_STORAGE

function part(value: string) {
  if (!value || value === '.' || value === '..') throw new ApiError(404, 'Thread unavailable')
  return encodeURIComponent(value)
}

function roomPath(org: string, room?: string) {
  return '/rooms/' + part(org) + (room === undefined ? '' : '/' + part(room))
}

export function threadHref(key: ThreadKey) {
  return roomPath(key.org, key.room) + '/threads/' + part(key.thread)
}

const base = '/ui/api'
const get = <T>(path: string) => getFrom<T>(base, path, 'no-store')
const post = <T>(path: string, body: unknown = {}) => postTo<T>(base, path, body)

function unavailable(): never {
  throw new ApiError(404, 'Source unavailable')
}

/** A typed selector must be present in a citation freshly returned for this exact result. */
export function citedSource(key: ThreadKey, result: ThreadResult, selector: string) {
  const match = /^(note|session):(.+)$/.exec(selector)
  if (!match) return unavailable()
  const [, kind, id] = match
  const citation = result.citations.find((item) => {
    if (item.id !== id || !item.url) return false
    const origin = window.location.origin
    try {
      const link = new URL(item.url, origin)
      return (
        link.origin === origin &&
        link.pathname === threadHref(key) &&
        link.searchParams.get('result') === result.id &&
        link.searchParams.get('source') === selector
      )
    } catch {
      return false
    }
  })
  if (!citation) return unavailable()
  return { id, kind, title: citation.title }
}

function subscribe(key: ThreadKey, after: number, handlers: ThreadStreamHandlers) {
  if (!Number.isSafeInteger(after) || after < 0) throw new ApiError(400, 'Invalid event cursor')
  const stream = new EventSource(base + threadHref(key) + '/events?after=' + after)
  let closed = false
  const close = () => {
    if (closed) return
    closed = true
    stream.close()
  }
  for (const type of ['turn', 'cursor', 'invalidate'] as const) {
    stream.addEventListener(type, (frame: MessageEvent<string>) => {
      if (closed) return
      const seq = Number(frame.lastEventId)
      if (!/^\d+$/.test(frame.lastEventId) || !Number.isSafeInteger(seq) || seq < 1)
        return handlers.error()
      if (type !== 'turn') return handlers[type](seq)
      try {
        const event = JSON.parse(frame.data) as Turn
        if (event?.seq !== seq || typeof event.id !== 'string' || typeof event.kind !== 'string')
          return handlers.error()
        handlers.turn(event)
      } catch {
        handlers.error()
      }
    })
  }
  stream.addEventListener('access-revoked', () => {
    if (closed) return
    close()
    handlers.revoke()
  })
  stream.onopen = () => {
    if (!closed) handlers.open?.()
  }
  stream.onerror = () => {
    if (!closed) handlers.error()
  }
  return close
}

const http: ThreadClient = {
  viewer: () => get('/wiki/me'),
  projects: async () => (await get<{ items: ProjectChoice[] }>('/projects')).items,
  select: (org) => post('/projects/' + part(org) + '/select'),
  rooms: async (org) => (await get<{ rooms: RoomSummary[] }>(roomPath(org))).rooms,
  room: (org, room) => get(roomPath(org, room)),
  create: (org, room, input) => post(roomPath(org, room) + '/threads', input),
  snapshot: (key, before) =>
    get(threadHref(key) + (before === undefined ? '' : '?before=' + before)),
  send: (key, input) => post(threadHref(key) + '/turns', input),
  result: (key, id) => get(threadHref(key) + '/results/' + part(id)),
  share: (key, id, nonce) =>
    post(threadHref(key) + '/results/' + part(id) + '/share-link', { nonce }),
  async source(key, resultId, selector) {
    const viewer = await http.viewer()
    if (viewer.org_id !== key.org) return unavailable()
    const result = await http.result(key, resultId)
    if (result.id !== resultId) return unavailable()
    const { id, kind, title } = citedSource(key, result, selector)
    const suffix = '/' + part(id) + '?org_id=' + part(key.org)
    if (kind === 'note') {
      const page = await get<NotePage>('/wiki/notes' + suffix)
      if (page.org_id !== key.org || page.note?.id !== id) return unavailable()
      return { id, kind, title: page.note.title, text: page.note.body }
    }
    const page = await get<SessionPage>('/wiki/sessions' + suffix)
    if (page.org_id !== key.org || page.session?.id !== id) return unavailable()
    return {
      id,
      kind: 'session',
      title,
      text: page.native_summary || page.session.approach || page.session.task_intent,
    }
  },
  subscribe,
}

const client = process.env.NEXT_PUBLIC_MANTHANA_MOCK === '1' ? fixtureClient : http

export const threadApi: ThreadClient = {
  ...client,
  async select(org) {
    const selected = await client.select(org)
    if (typeof window !== 'undefined') notifySessionChange()
    return selected
  },
}
