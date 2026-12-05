import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ThreadClient } from './threads'

let threadApi: ThreadClient
let threadHref: typeof import('./threads').threadHref

const key = { org: 'folio', room: 'release-engineering', thread: 'release-cutoff' }
const draft = {
  request_id: 'first',
  text: 'Can we land the fix?',
  mention_uids: ['mira'],
  note_ids: ['release-checklist'],
  ask_bot: false,
}

async function useClient(mock: boolean) {
  vi.stubEnv('NEXT_PUBLIC_MANTHANA_MOCK', mock ? '1' : '0')
  vi.resetModules()
  const client = await import('./threads')
  threadApi = client.threadApi
  threadHref = client.threadHref
}

beforeEach(() => {
  localStorage.clear()
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
})

describe('room fixtures', () => {
  beforeEach(() => useClient(true))
  it('resumes a running answer from the snapshot and opens only its cited sources', async () => {
    vi.useFakeTimers()
    const first = await threadApi.snapshot(key)
    expect(first.events.map((event) => event.kind)).toEqual(['human', 'human', 'progress'])
    const turn = vi.fn()
    const stop = threadApi.subscribe(key, first.cursor, {
      turn,
      open: vi.fn(),
      cursor: vi.fn(),
      error: vi.fn(),
      revoke: vi.fn(),
      invalidate: vi.fn(),
    })
    await vi.advanceTimersByTimeAsync(10000)
    expect(turn).toHaveBeenCalledTimes(1)
    const answer = turn.mock.calls[0][0]
    expect(answer.kind).toBe('answer')
    expect(answer.parent_id).toBe(first.events[1] && 'id' in first.events[1] && first.events[1].id)
    const link = new URL(answer.citations[0].url, 'https://local.test')
    const resultId = link.searchParams.get('result')!
    const source = await threadApi.source(key, resultId, link.searchParams.get('source')!)
    expect(source.title).toBe('Release checklist')
    expect(source.text).toContain('Thursday')
    await expect(threadApi.source(key, resultId, 'note:customer-handoff')).rejects.toMatchObject({
      status: 404,
    })
    stop()
  })

  it('keeps private creation and mention-only writes idempotent across reads', async () => {
    const create = {
      request_id: 'new',
      title: 'Friday handoff',
      visibility: 'private' as const,
      post_to_slack: false,
    }
    const { id } = await threadApi.create(key.org, key.room, create)
    expect(await threadApi.create(key.org, key.room, create)).toEqual({ id })
    await expect(
      threadApi.create(key.org, key.room, { ...create, title: 'Other' }),
    ).rejects.toMatchObject({ status: 409 })
    await expect(
      threadApi.create(key.org, key.room, { ...create, request_id: 'other', post_to_slack: true }),
    ).rejects.toMatchObject({ status: 422 })
    const scope = { ...key, thread: id }
    const posted = await threadApi.send(scope, draft)
    expect(await threadApi.send(scope, draft)).toEqual(posted)
    await expect(threadApi.send(scope, { ...draft, text: 'Different' })).rejects.toMatchObject({
      status: 409,
    })
    const snapshot = await threadApi.snapshot(scope)
    expect(snapshot.events).toHaveLength(1)
    expect(snapshot.events[0]).toMatchObject({
      kind: 'human',
      mentions: [{ id: 'mira' }],
      attachments: [{ id: 'release-checklist' }],
    })
    await expect(threadApi.snapshot({ ...scope, org: 'other' })).rejects.toMatchObject({
      status: 404,
    })
  })

  it('replays overlapping asks for their own parent after the last tab disconnects', async () => {
    vi.useFakeTimers()
    const scope = { ...key, thread: 'rollback-owner' }
    const first = await threadApi.send(scope, { ...draft, ask_bot: true })
    const second = await threadApi.send(scope, { ...draft, request_id: 'second', ask_bot: true })
    await vi.advanceTimersByTimeAsync(3000)
    // Simulate a page reload with a new client that only has the persisted log.
    await useClient(true)
    const page = await threadApi.snapshot(scope)
    const answers = page.events.flatMap((event) =>
      'id' in event && event.kind === 'answer' ? [event.parent_id] : [],
    )
    expect(answers).toEqual([first.id, second.id])
    const preceding = await threadApi.snapshot(scope, second.seq)
    expect(preceding.cursor).toBe(second.seq - 1)
    expect(preceding.events.every((event) => event.seq < second.seq)).toBe(true)
  })

  it('shares a neutral link after confirmation and scopes the restricted answer to its thread', async () => {
    const scope = { ...key, thread: 'rollout-handoff' }
    const snapshot = await threadApi.snapshot(scope)
    const last = snapshot.events.at(-1)!
    if (!('link' in last) || !last.link) throw new Error('Warning needs a result')
    expect(last.kind).toBe('warning')
    const id = new URL(last.link, 'https://local.test').searchParams.get('result')!
    const result = await threadApi.result(scope, id)
    await expect(threadApi.result(key, id)).rejects.toMatchObject({ status: 404 })
    await expect(threadApi.share(scope, id, 'bad')).rejects.toMatchObject({ status: 403 })
    await threadApi.share(scope, id, result.nonce!)
    expect((await threadApi.snapshot(scope)).events.at(-1)).toMatchObject({
      kind: 'link',
      citations: [],
    })
    await expect(threadApi.share(scope, id, result.nonce!)).rejects.toMatchObject({ status: 409 })
  })
})

describe('HTTP client', () => {
  beforeEach(() => useClient(false))
  it('uses the foundation project shapes and scopes JSON writes to encoded path segments', async () => {
    const project = { org_id: 'a', name: 'A', role: 'engineer' }
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(Response.json({ items: [project] }))
      .mockResolvedValueOnce(Response.json({ id: 't', seq: 1 }))
    vi.stubGlobal('fetch', fetcher)
    expect(await threadApi.projects()).toEqual([project])
    const scope = { org: 'a b', room: 'r?', thread: 't#' }
    await threadApi.send(scope, draft)
    expect(fetcher).toHaveBeenLastCalledWith(
      '/ui/api/rooms/a%20b/r%3F/threads/t%23/turns',
      expect.objectContaining({
        method: 'POST',
        credentials: 'same-origin',
        body: JSON.stringify(draft),
      }),
    )
    expect(threadHref(scope)).toBe('/rooms/a%20b/r%3F/threads/t%23')
  })

  it('uses native stream IDs, keeps invalidation content-free and closes on revoke', () => {
    let stream!: FakeStream
    class FakeStream extends EventTarget {
      constructor(readonly url: string) {
        super()
        stream = this
      }
      close = vi.fn()
    }
    vi.stubGlobal('EventSource', FakeStream)
    const handlers = {
      turn: vi.fn(),
      open: vi.fn(),
      cursor: vi.fn(),
      error: vi.fn(),
      revoke: vi.fn(),
      invalidate: vi.fn(),
    }
    threadApi.subscribe(key, 52, handlers)
    expect(stream.url).toBe('/ui/api' + threadHref(key) + '/events?after=52')
    const frame = (type: string, seq: number, data: unknown) =>
      stream.dispatchEvent(
        new MessageEvent(type, { lastEventId: String(seq), data: JSON.stringify(data) }),
      )
    const event = { id: 'e53', kind: 'human', seq: 53 }
    frame('turn', 53, event)
    frame('cursor', 54, {})
    frame('invalidate', 55, { random: 'never forwarded' })
    stream.dispatchEvent(new Event('access-revoked'))
    frame('turn', 56, { ...event, seq: 56 })
    expect(handlers.turn.mock.calls).toEqual([[event]])
    expect(handlers.cursor.mock.calls).toEqual([[54]])
    expect(handlers.invalidate.mock.calls).toEqual([[55]])
    expect(handlers.revoke).toHaveBeenCalledOnce()
    expect(stream.close).toHaveBeenCalledOnce()
  })

  it('reads the wiki session summary in the project on the authorized citation', async () => {
    const selector = 'session:s-1'
    const id = 'result'
    const href = threadHref(key) + '?' + new URLSearchParams({ result: id, source: selector })
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(Response.json({ org_id: key.org }))
      .mockResolvedValueOnce(
        Response.json({ id, citations: [{ id: 's-1', title: 'Rollover', url: href }] }),
      )
      .mockResolvedValueOnce(
        Response.json({
          org_id: key.org,
          session: { id: 's-1' },
          native_summary: 'The Friday rehearsal passed.',
        }),
      )
    vi.stubGlobal('fetch', fetcher)
    expect(await threadApi.source(key, id, selector)).toEqual({
      id: 's-1',
      kind: 'session',
      title: 'Rollover',
      text: 'The Friday rehearsal passed.',
    })
    expect(fetcher.mock.calls.map(([path]) => path)).toEqual([
      '/ui/api/wiki/me',
      '/ui/api' + threadHref(key) + '/results/result',
      '/ui/api/wiki/sessions/s-1?org_id=folio',
    ])
  })

  it('rejects a forged selector even when the user could read other wiki entries', async () => {
    const result = {
      id: 'answer',
      citations: [
        { id: 'n1', title: 'Note', url: threadHref(key) + '?result=answer&source=note%3An1' },
      ],
    }
    const fetcher = vi.fn(async (path: string) =>
      Response.json(path.endsWith('/me') ? { org_id: key.org } : result),
    )
    vi.stubGlobal('fetch', fetcher)
    await expect(threadApi.source(key, 'answer', 'session:n1')).rejects.toMatchObject({
      status: 404,
    })
    expect(fetcher.mock.calls.every(([path]) => !path.includes('/wiki/sessions/'))).toBe(true)
  })
})
