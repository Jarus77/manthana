'use client'

import { useEffect, useMemo, useSyncExternalStore } from 'react'
import { ApiError } from '@/lib/api'
import {
  threadApi, THREAD_SESSION_CHANGED, THREAD_SESSION_STORAGE,
  type Person, type ThreadKey, type ThreadSnapshot, type Turn, type TurnInput,
} from '@/lib/threads'

type Status = 'loading' | 'connecting' | 'live' | 'reconnecting' | 'denied' | 'error'
type State = {
  status: Status
  title: string
  participants: Person[]
  events: Turn[]
  hasOlder: boolean
  loadingOlder: boolean
  olderError: boolean
  httpStatus: number | null
  revision: number
}

function empty(revision: number): State {
  return {
    title: '', participants: [], events: [], status: 'loading', httpStatus: null,
    hasOlder: false, loadingOlder: false, olderError: false, revision,
  }
}

const isDenied = (error: unknown) =>
  error instanceof ApiError && [401, 403, 404].includes(error.status)

// A session belongs to precisely one URL. The generation also changes on access
// checks so late reads, writes and queued EventSource callbacks cannot restore it.
class ThreadSession {
  private state = empty(0)
  private listeners = new Set<() => void>()
  private generation = 0
  private active = false
  private confirmed = new Map<number, Turn>()
  private optimistic = new Map<string, Turn>()
  private before = 0
  private cursor = 0
  private closeStream?: () => void
  private reconnectDeadline?: ReturnType<typeof setTimeout>

  constructor(private readonly key: ThreadKey) {}

  getState = () => this.state
  listen = (listener: () => void) => {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }
  private update(fields: Partial<State>) {
    this.state = { ...this.state, ...fields }
    for (const listener of this.listeners) listener()
  }
  private visibleEvents() {
    return [
      ...Array.from(this.confirmed.values()).sort((a, b) => a.seq - b.seq),
      ...this.optimistic.values(),
    ]
  }
  private remember(turn: Turn) {
    this.confirmed.set(turn.seq, turn)
    if (turn.request_id) this.optimistic.delete(turn.request_id)
    for (const [request, pending] of this.optimistic) {
      if (pending.seq === turn.seq || pending.id === turn.id) this.optimistic.delete(request)
    }
  }
  private readPage(page: ThreadSnapshot) {
    this.before = page.events[0]?.seq ?? 0
    for (const event of page.events) {
      if ('id' in event) this.remember(event)
    }
  }
  private stopStream() {
    clearTimeout(this.reconnectDeadline)
    this.reconnectDeadline = undefined
    this.closeStream?.()
    this.closeStream = undefined
  }
  private clear() {
    ++this.generation
    this.stopStream()
    this.confirmed.clear()
    this.optimistic.clear()
    this.before = 0
    this.cursor = 0
    this.update(empty(this.state.revision + 1))
  }

  reload = async () => {
    if (!this.active) return
    this.clear()
    const generation = this.generation
    const current = () => this.generation === generation
    try {
      const page = await threadApi.snapshot(this.key)
      if (!current()) return
      this.readPage(page)
      this.cursor = page.cursor
      this.update({
        title: page.title, participants: page.participants, events: this.visibleEvents(),
        hasOlder: page.has_older, status: 'connecting',
      })
      this.closeStream = threadApi.subscribe(this.key, page.cursor, {
        turn: (turn) => {
          if (!current() || turn.seq <= this.cursor) return
          this.cursor = turn.seq
          this.remember(turn)
          let participants = this.state.participants
          if (turn.kind === 'human' && turn.actor && !participants.some(person => person.id === turn.actor)) {
            participants = [...participants, { id: turn.actor, name: turn.display_name }]
          }
          this.update({ events: this.visibleEvents(), participants })
        },
        cursor: (seq) => { if (current()) this.cursor = Math.max(this.cursor, seq) },
        invalidate: () => { if (current()) void this.reload() },
        revoke: () => { if (current()) void this.reload() },
        open: () => {
          if (!current()) return
          this.update({ status: 'live' })
        },
        error: () => {
          if (!current()) return
          this.update({ status: 'reconnecting' })
          // Native reconnect carries Last-Event-ID. If it cannot reconnect,
          // discard all projections and check access over HTTP.
          this.reconnectDeadline ??= setTimeout(() => {
            this.reconnectDeadline = undefined
            if (current() && this.state.status === 'reconnecting') void this.reload()
          }, 8000)
        },
      })
    } catch (error) {
      if (!current()) return
      this.clear()
      this.update({ status: isDenied(error) ? 'denied' : 'error', httpStatus: error instanceof ApiError ? error.status : null })
    }
  }

  loadOlder = async () => {
    if (!this.active || !this.before || !this.state.hasOlder || this.state.loadingOlder) return
    const generation = this.generation
    this.update({ loadingOlder: true, olderError: false })
    try {
      const page = await threadApi.snapshot(this.key, this.before)
      if (generation !== this.generation) return
      this.readPage(page)
      this.update({ loadingOlder: false, events: this.visibleEvents(), hasOlder: page.has_older })
    } catch (error) {
      if (generation !== this.generation) return
      if (isDenied(error)) void this.reload()
      else this.update({ loadingOlder: false, olderError: true })
    }
  }

  send = async (draft: TurnInput) => {
    if (!this.active || !['live', 'reconnecting', 'connecting'].includes(this.state.status)) {
      throw new Error('Wait for the thread to load.')
    }
    const generation = this.generation
    const request = draft.request_id
    const pending: Turn = {
      id: 'pending-' + request, seq: 0, request_id: request, kind: 'human', parent_id: null,
      actor: '', display_name: 'You', created_at: new Date().toISOString(), text: draft.text,
      citations: [], attachments: [], mentions: [], link: null, delivery_status: 'sending',
    }
    this.optimistic.set(request, pending)
    this.update({ events: this.visibleEvents() })
    try {
      const receipt = await threadApi.send(this.key, draft)
      if (generation !== this.generation || !this.optimistic.has(request)) return
      if (this.confirmed.has(receipt.seq)) this.optimistic.delete(request)
      else this.optimistic.set(request, { ...pending, ...receipt, delivery_status: 'sent' })
      this.update({ events: this.visibleEvents() })
    } catch (error) {
      if (generation !== this.generation) throw error
      if (isDenied(error)) {
        void this.reload()
      } else {
        // A lost response can arrive after the stream has already confirmed
        // this request. That send succeeded and its composer can be cleared.
        if (!this.optimistic.has(request)) return
        this.optimistic.set(request, { ...pending, delivery_status: 'failed' })
        this.update({ events: this.visibleEvents() })
      }
      throw error
    }
  }

  start = () => {
    this.active = true
    const reauthorize = () => { void this.reload() }
    const storage = (event: StorageEvent) => {
      if (event.key === THREAD_SESSION_STORAGE || event.key === null) reauthorize()
    }
    const suspend = (event: PageTransitionEvent) => { if (event.persisted) this.clear() }
    const restore = (event: PageTransitionEvent) => { if (event.persisted) reauthorize() }
    window.addEventListener(THREAD_SESSION_CHANGED, reauthorize)
    window.addEventListener('storage', storage)
    window.addEventListener('pagehide', suspend)
    window.addEventListener('pageshow', restore)
    reauthorize()
    return () => {
      this.active = false
      window.removeEventListener(THREAD_SESSION_CHANGED, reauthorize)
      window.removeEventListener('storage', storage)
      window.removeEventListener('pagehide', suspend)
      window.removeEventListener('pageshow', restore)
      this.clear()
    }
  }
}

export function useThread(org: string, room: string, thread: string) {
  const session = useMemo(() => new ThreadSession({ org, room, thread }), [org, room, thread])
  const state = useSyncExternalStore(session.listen, session.getState, session.getState)
  useEffect(session.start, [session])
  return { ...state, send: session.send, loadOlder: session.loadOlder, reload: session.reload }
}
