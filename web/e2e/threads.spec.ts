import { expect, test, type Page } from '@playwright/test'
import type { Citation, ThreadResult, Turn, TurnInput } from '../lib/threads'

const path = '/rooms/o1/core/threads/cutoff'
const api = '/ui/api' + path
const people = [{ id: 'U1', name: 'Alice' }, { id: 'U2', name: 'Bob' }]
const note = { id: 'kn-public', title: 'Release calendar' }

function turn(seq: number, text: string, fields: Partial<Turn> = {}): Turn {
  return {
    seq, text, id: 'e' + seq, kind: 'human', parent_id: null, request_id: null,
    actor: 'U1', display_name: 'Alice', created_at: '2026-11-30T10:00:00Z',
    citations: [], attachments: [], mentions: [], link: null, delivery_status: null, ...fields,
  }
}
const bot = { actor: 'Ubot', display_name: 'Manthana' }
const citation: Citation = { ...note, url: path + '?result=r5&source=note%3Akn-public' }
const result: ThreadResult = { id: 'r5', text: 'Friday at noon.', citations: [citation], warning: null, nonce: null }

function frame(event: string, data: unknown, seq?: number) {
  return (seq === undefined ? '' : 'id: ' + seq + '\n') + 'event: ' + event + '\ndata: ' + JSON.stringify(data) + '\n\n'
}

async function mount(page: Page, initial: Turn[], older: Turn[] = []) {
  const server = {
    current: initial, older, denied: false, failNextSend: false,
    sends: [] as TurnInput[], pages: [] as number[], resumes: [] as string[],
    batches: [] as string[],
  }
  await page.route('**/ui/api/wiki/me', route => route.fulfill({ json: { org_id: 'o1', actor: 'U1' } }))
  await page.route('**/ui/api/projects', route => route.fulfill({ json: { items: [{ org_id: 'o1', name: 'Example project', role: 'engineer' }] } }))
  await page.route('**/ui/api/rooms/o1/core', route => route.fulfill({ json: {
    name: 'Core', members: people, notes: [note], threads: [{ id: 'cutoff', title: 'Release cutoff', visibility: 'shared' }],
    can_manage: false, binding: null,
  } }))
  await page.route(url => url.pathname === api, route => {
    if (server.denied) return route.fulfill({ status: 404, json: {} })
    const before = new URL(route.request().url()).searchParams.get('before')
    const events = before ? server.older.filter(event => event.seq < Number(before)) : server.current
    if (before) server.pages.push(Number(before))
    return route.fulfill({ json: {
      title: 'Release cutoff', participants: people, events, cursor: events.at(-1)?.seq ?? 0,
      has_older: !before && server.older.length > 0,
    } })
  })
  await page.route(url => url.pathname === api + '/events', async route => {
    server.resumes.push(route.request().headers()['last-event-id'] ?? '')
    // Each response ends at a complete SSE frame. Chromium reconnects to
    // the same URL and sends Last-Event-ID, as it would after a proxy drop.
    await route.fulfill({
      contentType: 'text/event-stream', headers: { 'cache-control': 'no-store' },
      body: 'retry: 150\n\n' + (server.batches.shift() ?? ': heartbeat\n\n'),
    })
  })
  await page.route('**' + api + '/turns', route => {
    const draft = route.request().postDataJSON() as TurnInput
    server.sends.push(draft)
    if (server.failNextSend) {
      server.failNextSend = false
      return route.fulfill({ status: 503, json: {} })
    }
    const confirmed = turn((server.current.at(-1)?.seq ?? 0) + 1, draft.text, {
      request_id: draft.request_id, mentions: people.filter(p => draft.mention_uids.includes(p.id)), attachments: [citation],
    })
    server.current.push(confirmed)
    server.batches.push(frame('turn', confirmed, confirmed.seq))
    return route.fulfill({ json: { id: confirmed.id, seq: confirmed.seq } })
  })
  return server
}

test('interleaved questions retain their replies and citations precede the answer after stream replay', async ({ page }) => {
  const question = turn(2, 'When do we cut the release?')
  const other = turn(3, 'Who checks the build?', { actor: 'U2', display_name: 'Bob' })
  const answer = turn(5, 'Friday at noon.', { ...bot, kind: 'answer', citations: [citation], parent_id: 'e2', link: path + '?result=r5' })
  const server = await mount(page, [question])
  const check = turn(6, 'Bob checks the build.', { ...bot, kind: 'answer', parent_id: 'e3' })
  server.batches.push(frame('turn', other, 3) + frame('cursor', {}, 4), frame('turn', answer, 5) + frame('turn', check, 6))
  await page.goto(path)
  await expect(page.getByText(other.text, { exact: true }).first()).toBeVisible()
  const narrative = page.getByText(answer.text, { exact: true })
  await expect(narrative).toBeVisible()
  const replies = page.getByRole('article')
  await expect(replies.filter({ hasText: answer.text }).getByRole('link', { name: 'Reply to Alice' })).toHaveAttribute('href', '#turn-e2')
  await expect(replies.filter({ hasText: check.text }).getByRole('link', { name: 'Reply to Bob' })).toHaveAttribute('href', '#turn-e3')
  await expect.poll(() => server.resumes).toContain('4')
  const source = page.getByRole('link', { name: new RegExp(note.title) }).first()
  await expect(source).toHaveAttribute('href', citation.url!)
  const body = await narrative.elementHandle()
  expect(await source.evaluate((el, text) => Boolean(el.compareDocumentPosition(text!) & Node.DOCUMENT_POSITION_FOLLOWING), body)).toBe(true)
})

test('a failed send keeps the mention, attachment, Ask choice and request ID', async ({ page }) => {
  const server = await mount(page, [turn(1, 'Start here.')])
  server.failNextSend = true
  await page.goto(path)
  await page.getByRole('button', { name: 'Mention a teammate' }).click()
  await page.getByRole('button', { name: 'Bob', exact: true }).click()
  await page.getByRole('button', { name: 'Attach a wiki note' }).click()
  await page.getByRole('button', { name: note.title, exact: true }).click()
  await expect(page.getByRole('button', { name: 'Ask Manthana' })).toHaveAttribute('aria-pressed', 'false')
  const composer = page.getByRole('textbox', { name: 'Reply to thread' })
  await composer.fill('Bob, can you check the calendar?')
  const submit = page.getByRole('button', { name: 'Send reply' })
  await submit.click()
  await expect(page.getByRole('alert')).toContainText('Send it again')
  await submit.click()
  await expect(composer).toHaveValue('')
  await expect.poll(() => server.sends.length).toBe(2)
  expect(server.sends[0]).toEqual(server.sends[1])
  expect(server.sends[1]).toMatchObject({ request_id: expect.any(String), ask_bot: false, mention_uids: ['U2'], note_ids: ['kn-public'] })
  await expect(page.getByText(server.sends[0].text, { exact: true })).toHaveCount(1)
})

test('source loss clears earlier pages and refetches the projection, then revocation clears the entire thread', async ({ page }) => {
  const server = await mount(page, [turn(7, 'Restricted answer.')], [turn(6, 'Earlier sensitive text.')])
  await page.goto(path)
  await page.getByRole('button', { name: 'Load earlier turns' }).click()
  await expect(page.getByText('Earlier sensitive text.')).toBeVisible()
  expect(server.pages).toEqual([7])
  server.current = [turn(9, 'Citation unavailable.')]
  server.older = []
  server.batches.push(frame('invalidate', {}, 8))
  await expect(page.getByText('Citation unavailable.')).toBeVisible()
  await expect(page.getByText('Earlier sensitive text.')).toHaveCount(0)
  await expect(page.getByText('Restricted answer.')).toHaveCount(0)
  server.denied = true
  server.batches.push(frame('access-revoked', {}))
  await expect(page.getByText('Citation unavailable.')).toHaveCount(0)
  await expect(page.getByRole('textbox', { name: 'Reply to thread' })).toHaveCount(0)
})

test('only the asker sees the private warning and can confirm its neutral link', async ({ page, browser }) => {
  const warning = turn(2, 'Review the restricted source privately.', {
    ...bot, kind: 'warning', parent_id: 'e1', link: path + '?result=r5',
  })
  const question = turn(1, 'When is the release?')
  await mount(page, [question, warning])
  const shares: unknown[] = []
  await page.route('**' + api + '/results/r5', route => route.fulfill({ json: {
    ...result, warning: 'One source has a smaller audience.', nonce: 'once-for-alice',
  } }))
  await page.route('**' + api + '/results/r5/share-link', route => {
    shares.push(route.request().postDataJSON())
    return route.fulfill({ json: { id: 'e3', seq: 3 } })
  })
  await page.goto(path)
  await page.getByRole('link', { name: 'Review privately' }).click()
  await expect(page.getByRole('heading', { name: 'Private warning' })).toBeVisible()
  expect(shares).toEqual([])
  await page.getByRole('button', { name: 'Share link with room' }).click()
  await expect.poll(() => shares).toEqual([{ nonce: 'once-for-alice' }])

  const reader = await browser.newPage({ baseURL: new URL(page.url()).origin })
  try {
    const other = await mount(reader, [question])
    await reader.route('**/ui/api/wiki/me', route => route.fulfill({ json: { org_id: 'o1', actor: 'U2' } }))
    other.batches.push(frame('cursor', {}, 2), frame('turn', turn(3, '', {
      ...bot, kind: 'link', parent_id: question.id, link: path + '?result=r5',
    }), 3))
    await reader.goto(path)
    await expect(reader.getByRole('link', { name: 'View in Manthana' })).toBeVisible()
    await expect(reader.getByRole('link', { name: 'Review privately' })).toHaveCount(0)
    await expect(reader.getByText(warning.text)).toHaveCount(0)
    await expect(reader.getByText(result.text)).toHaveCount(0)
  } finally {
    await reader.close()
  }
})
