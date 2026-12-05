import { expect, test, type Page } from '@playwright/test'

const roomPath = '/rooms/folio/release-engineering'
const threadPath = roomPath + '/threads/release-cutoff'
const roomApi = '/ui/api' + roomPath

async function directory(page: Page, active = 'folio', authorized = true) {
  await page.route('**/ui/api/wiki/me', (route) =>
    route.fulfill({ json: { org_id: active, actor: 'alice' } }),
  )
  await page.route('**/ui/api/projects', (route) =>
    route.fulfill({
      json: {
        items: [
          ...(active !== 'folio' ? [{ org_id: active, name: 'Other project', role: 'engineer' }] : []),
          ...(authorized ? [{ org_id: 'folio', name: 'Folio', role: 'engineer' }] : []),
        ],
      },
    }),
  )
  await page.route('**/ui/api/projects/folio/select', (route) => {
    active = 'folio'
    return route.fulfill({ json: { org_id: active, role: 'engineer' } })
  })
  await page.route('**/ui/api/rooms/folio', (route) => route.fulfill({ json: { rooms: [] } }))
  await page.route('**' + roomApi, (route) =>
    route.fulfill({
      json: {
        name: 'Release engineering',
        threads: [],
        members: [],
        notes: [],
        binding: { team_id: 'T1', channel_id: 'C1' },
        can_manage: false,
      },
    }),
  )
}

test('the wiki rail opens an empty room directory', async ({ page }) => {
  await directory(page)
  await page.route('**/ui/api/wiki/home', (route) => route.fulfill({ status: 503, json: {} }))
  await page.goto('/home')
  await page.getByRole('link', { name: 'Rooms', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Rooms', exact: true })).toBeVisible()
  await expect(page.getByText('No rooms are available in this project.')).toBeVisible()
})

test('selecting another authorized project is explicit and keeps the link', async ({ page }) => {
  await directory(page, 'other')
  let roomRequests = 0
  page.on('request', (request) => {
    if (request.url().endsWith(roomApi)) roomRequests++
  })
  await page.goto(roomPath)
  await expect(page.getByRole('button', { name: 'Switch to Folio' })).toBeVisible()
  expect(roomRequests).toBe(0)
  await page.getByRole('button', { name: 'Switch to Folio' }).click()
  await expect(page.getByRole('heading', { name: 'Release engineering', exact: true })).toBeVisible()
  await expect(page).toHaveURL(new RegExp(roomPath + '$'))
})

test('denied project does not request its directory', async ({ page }) => {
  await directory(page, 'other', false)
  const calls: string[] = []
  page.on('request', (request) => {
    if (request.url().includes(roomApi)) calls.push(request.url())
  })
  await page.goto(roomPath)
  await expect(page.getByRole('heading', { name: 'Page unavailable' })).toBeVisible()
  expect(calls).toEqual([])
})

test('a signed-out result opens named login with its full return address', async ({ page }) => {
  const path = threadPath + '?result=a&source=note%3Ax'
  await page.route('**/ui/api/wiki/me', (route) => route.fulfill({ status: 401, json: {} }))
  await page.route('**/ui/api/projects', (route) => route.fulfill({ status: 401, json: {} }))
  await page.route('**/ui/api/config', (route) =>
    route.fulfill({ json: { signup_enabled: true, providers: ['google', 'slack'] } }),
  )
  await page.goto(path)
  await expect(page.getByRole('link', { name: 'Sign in with Google' })).toBeVisible()
  expect(new URL(page.url()).searchParams.get('return_to')).toEqual(path)
  expect(
    new URL(
      (await page.getByRole('link', { name: 'Sign in with Slack' }).getAttribute('href')) ?? '',
      page.url(),
    ).searchParams.get('return_to'),
  ).toEqual(path)
})

test('a blocked provider popup can finish in a native tab and restore the result', async ({
  page,
  context,
}) => {
  await page.addInitScript(() => {
    window.open = () => null
  })
  const path = threadPath + '?result=answer'
  await directory(page)
  await page.route('**/ui/api/config', (route) =>
    route.fulfill({ json: { signup_enabled: true, providers: ['google'] } }),
  )
  let signedIn = false
  await page.route('**/ui/api/wiki/me', (route) =>
    route.fulfill(
      signedIn
        ? { json: { org_id: 'folio', actor: 'owner', role: 'founder' } }
        : { status: 401, json: {} },
    ),
  )
  await context.route('**/ui/auth/google?**', (route) => {
    signedIn = true
    return route.fulfill({ status: 302, headers: { location: '/ui' } })
  })
  await context.route('**/ui', (route) =>
    route.fulfill({ contentType: 'text/html', body: '<p>Server console</p>' }),
  )
  await page.route('**/ui/api' + threadPath, (route) =>
    route.fulfill({
      json: {
        title: 'Cutoff',
        participants: [],
        events: [],
        cursor: 0,
        has_older: false,
      },
    }),
  )
  await page.route('**/ui/api' + threadPath + '/results/answer', (route) =>
    route.fulfill({
      json: {
        id: 'answer',
        text: 'Freeze on Thursday.',
        citations: [],
        nonce: null,
        warning: null,
      },
    }),
  )
  await page.route('**/ui/api' + threadPath + '/events?**', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'text/event-stream',
      body: ': heartbeat\n\n',
    }),
  )
  await page.goto('/login?' + new URLSearchParams({ return_to: path }))
  await page.getByRole('link', { name: 'Sign in with Google' }).click()
  await expect(page.getByText('Freeze on Thursday.')).toBeVisible()
  expect(new URL(page.url()).pathname + new URL(page.url()).search).toEqual(path)
})

test('an external return URL is discarded', async ({ page }) => {
  await page.route('**/ui/api/config', (route) => route.fulfill({ json: { signup_enabled: true } }))
  await page.goto('/login?return_to=https://outside.example/path')
  await expect(page.getByRole('link', { name: 'Sign in with Google' })).toHaveAttribute(
    'href',
    '/ui/auth/google',
  )
})

for (const visibility of ['private', 'shared'] as const) {
  test('creates a ' + visibility + ' thread with the requested Slack destination', async ({ page }) => {
    await directory(page)
    const requests: Array<Record<string, unknown>> = []
    await page.route('**' + roomApi + '/threads', (route) => {
      requests.push(route.request().postDataJSON())
      return requests.length === 1
        ? route.fulfill({ status: 503, json: {} })
        : route.fulfill({ json: { id: 'new-id' } })
    })
    await page.goto(roomPath)
    await page.getByRole('button', { name: 'New thread' }).click()
    await page.getByLabel('Thread title').fill('Cutoff review')
    if (visibility === 'shared') {
      await page.getByRole('radio', { name: 'Shared' }).check()
      await page.getByRole('checkbox', { name: /Post to Slack/ }).check()
    } else await expect(page.getByRole('checkbox', { name: /Post to Slack/ })).toBeDisabled()
    await page.getByRole('button', { name: 'Create thread' }).click()
    await expect(page.getByRole('alert')).toContainText('Try again')
    await page.getByRole('button', { name: 'Create thread' }).click()
    await expect(page).toHaveURL(new RegExp(roomPath + '/threads/new-id$'))
    expect(requests[0]).toEqual(requests[1])
    expect(requests[0]).toMatchObject({
      title: 'Cutoff review',
      visibility,
      post_to_slack: visibility === 'shared',
      request_id: expect.any(String),
    })
  })
}

test('a provider finishing at the server console returns the original tab to its room', async ({
  page,
  context,
}) => {
  await directory(page)
  await page.route('**/ui/api/config', (route) =>
    route.fulfill({ json: { signup_enabled: true, providers: ['google'] } }),
  )
  let signedIn = false
  await page.route('**/ui/api/wiki/me', (route) =>
    route.fulfill(
      signedIn
        ? { json: { org_id: 'folio', actor: 'owner', role: 'founder' } }
        : { status: 401, json: {} },
    ),
  )
  await context.route('**/ui/auth/google?**', (route) => {
    signedIn = true
    return route.fulfill({ status: 302, headers: { location: '/ui' } })
  })
  await context.route('**/ui', (route) =>
    route.fulfill({ contentType: 'text/html', body: '<p>Server console</p>' }),
  )
  await page.goto('/login?' + new URLSearchParams({ return_to: roomPath }))
  await page.getByRole('link', { name: 'Sign in with Google' }).click()
  await expect(page.getByRole('heading', { name: 'Release engineering', exact: true })).toBeVisible()
  expect(new URL(page.url()).pathname).toEqual(roomPath)
})
