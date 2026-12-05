// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '@/lib/api'
import { threadApi, THREAD_SESSION_STORAGE, type ThreadSnapshot, type Turn, type TurnInput } from '@/lib/threads'
import { useThread } from './useThread'

vi.mock('@/lib/threads', () => ({
  THREAD_SESSION_CHANGED: 'manthana:thread-session-changed',
  THREAD_SESSION_STORAGE: 'manthana-session-change',
  threadApi: { snapshot: vi.fn(), subscribe: vi.fn(), send: vi.fn() },
}))

const key = { org: 'o1', room: 'core', thread: 't1' }
const draft: TurnInput = { request_id: 'req', text: 'Question', mention_uids: [], note_ids: [], ask_bot: false }

function turn(seq: number, fields: Partial<Turn> = {}): Turn {
  return {
    id: 'e' + seq, seq, request_id: null, kind: 'human', parent_id: null,
    actor: 'alice', display_name: 'Alice', created_at: '2026-12-01T08:00:00Z',
    text: 'Message ' + seq, citations: [], mentions: [], attachments: [],
    link: null, delivery_status: null, ...fields,
  }
}
function snapshot(events: ThreadSnapshot['events'], has_older = false): ThreadSnapshot {
  return { title: 'Planning', participants: [{ id: 'alice', name: 'Alice' }], events, cursor: events.at(-1)?.seq ?? 0, has_older }
}
function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: Error) => void
  const promise = new Promise<T>((ok, fail) => { resolve = ok; reject = fail })
  return { promise, resolve, reject }
}
let stream: Parameters<typeof threadApi.subscribe>[2]
const close = vi.fn()

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(threadApi.subscribe).mockImplementation((_key, _after, handlers) => {
    stream = handlers
    return close
  })
  vi.mocked(threadApi.snapshot).mockResolvedValue(snapshot([turn(2)]))
})
afterEach(() => { cleanup(); vi.useRealTimers() })

async function openThread() {
  const hook = renderHook(() => useThread(key.org, key.room, key.thread))
  await waitFor(() => expect(hook.result.current.status).toBe('connecting'))
  act(() => stream.open?.())
  return hook
}

describe('useThread', () => {
  it('keeps an optimistic turn once when SSE wins the race with the receipt, including a replay', async () => {
    const receipt = deferred<{ id: string; seq: number }>()
    vi.mocked(threadApi.send).mockReturnValueOnce(receipt.promise)
    const { result } = await openThread()
    expect(threadApi.subscribe).toHaveBeenCalledWith(key, 2, expect.anything())
    let sent!: Promise<void>
    act(() => { sent = result.current.send(draft) })
    expect(result.current.events.at(-1)?.delivery_status).toBe('sending')
    const confirmed = turn(3, { request_id: draft.request_id, text: draft.text })
    act(() => { stream.turn(confirmed); stream.turn(confirmed) })
    await act(async () => { receipt.resolve({ id: 'e3', seq: 3 }); await sent })
    expect(result.current.events).toEqual([turn(2), confirmed])
  })

  it('adds a new participant when their first authorized turn arrives', async () => {
    const { result } = await openThread()
    act(() => stream.turn(turn(3, { actor: 'bob', display_name: 'Bob' })))
    expect(result.current.participants).toEqual([{ id: 'alice', name: 'Alice' }, { id: 'bob', name: 'Bob' }])
  })

  it('retries a failed send using its UUID, preserving one row until the confirmed turn arrives', async () => {
    vi.mocked(threadApi.send).mockRejectedValueOnce(new Error('Network error')).mockResolvedValueOnce({ id: 'e3', seq: 3 })
    const { result } = await openThread()
    await act(async () => { await expect(result.current.send(draft)).rejects.toThrow() })
    expect(result.current.events.at(-1)?.delivery_status).toBe('failed')
    await act(async () => { await result.current.send(draft) })
    const confirmed = turn(3, { text: draft.text, request_id: draft.request_id })
    act(() => stream.turn(confirmed))
    expect(result.current.events).toEqual([turn(2), confirmed])
    expect(vi.mocked(threadApi.send).mock.calls).toEqual([[key, draft], [key, draft]])
  })

  it('pages before hidden cursor slots and keeps the live tail while a page arrives', async () => {
    const page = deferred<ThreadSnapshot>()
    vi.mocked(threadApi.snapshot).mockResolvedValueOnce(snapshot([{ kind: 'cursor', seq: 4 }, turn(5)], true)).mockReturnValueOnce(page.promise)
    const { result } = await openThread()
    let older!: Promise<void>
    act(() => { older = result.current.loadOlder() })
    expect(threadApi.snapshot).toHaveBeenLastCalledWith(key, 4)
    act(() => { stream.cursor(6); stream.turn(turn(7)) })
    await act(async () => { page.resolve(snapshot([turn(3)])); await older })
    expect(result.current.events.map(event => event.seq)).toEqual([3, 5, 7])
    expect(result.current.hasOlder).toBe(false)
  })

  it.each(['invalidate', 'revoke', 'session change'] as const)('clears on %s, closes the stream, and ignores stale page and stream callbacks', async (reason) => {
    const page = deferred<ThreadSnapshot>()
    const refresh = deferred<ThreadSnapshot>()
    vi.mocked(threadApi.snapshot).mockResolvedValueOnce(snapshot([turn(2)], true))
      .mockReturnValueOnce(page.promise).mockReturnValueOnce(refresh.promise)
    const { result } = await openThread()
    act(() => { void result.current.loadOlder() })
    const previous = stream
    act(() => {
      if (reason === 'invalidate') previous.invalidate(3)
      else if (reason === 'revoke') previous.revoke()
      else window.dispatchEvent(new StorageEvent('storage', { key: THREAD_SESSION_STORAGE }))
    })
    expect(close).toHaveBeenCalledTimes(1)
    expect(result.current).toMatchObject({ title: '', participants: [], events: [], status: 'loading', hasOlder: false })
    await act(async () => {
      page.resolve(snapshot([turn(1)]))
      previous.turn(turn(4))
      refresh.reject(new ApiError(404, 'Denied'))
    })
    expect(result.current).toMatchObject({ title: '', participants: [], events: [], status: 'denied', httpStatus: 404 })
  })

  it('lets native SSE reconnect, then clears and reauthorizes if the connection stays down', async () => {
    const { result } = await openThread()
    vi.useFakeTimers()
    act(() => stream.error())
    expect(result.current.status).toBe('reconnecting')
    act(() => stream.open?.())
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000) })
    expect(threadApi.snapshot).toHaveBeenCalledTimes(1)
    vi.mocked(threadApi.snapshot).mockRejectedValueOnce(new ApiError(401, 'Signed out'))
    act(() => stream.error())
    // A proxy can accept the native reconnect and repeatedly drop the idle stream.
    for (let n = 0; n < 5; n++) {
      await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
      act(() => { stream.open?.(); stream.error() })
    }
    expect(result.current).toMatchObject({ title: '', events: [], status: 'denied', httpStatus: 401 })
  })

  it('clears before a cached page can be restored by browser history', async () => {
    const { result } = await openThread()
    act(() => window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true })))
    expect(result.current.events).toEqual([])
    expect(close).toHaveBeenCalledOnce()
    vi.mocked(threadApi.snapshot).mockRejectedValueOnce(new ApiError(403, 'Unavailable'))
    await act(async () => window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true })))
    expect(result.current.status).toBe('denied')
  })

  it('drops old content and closes the stream when the route changes or unmounts', async () => {
    const next = deferred<ThreadSnapshot>()
    vi.mocked(threadApi.snapshot).mockResolvedValueOnce(snapshot([turn(2)])).mockReturnValueOnce(next.promise)
    const hook = renderHook(({ thread }) => useThread('o1', 'core', thread), { initialProps: { thread: 't1' } })
    await waitFor(() => expect(hook.result.current.events).toHaveLength(1))
    const previous = stream
    hook.rerender({ thread: 't2' })
    act(() => previous.turn(turn(3)))
    expect(hook.result.current.events).toEqual([])
    expect(close).toHaveBeenCalledTimes(1)
    await act(async () => next.resolve(snapshot([])))
    hook.unmount()
    expect(close).toHaveBeenCalledTimes(2)
  })
})
