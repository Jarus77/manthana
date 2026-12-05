import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { ApiError } from '@/lib/api'
import { threadApi, THREAD_SESSION_STORAGE, type RoomDetail } from '@/lib/threads'
import { Shell } from '@/components/Shell'
import { RoomPage } from './RoomPage'

vi.mock('next/navigation', () => ({
  usePathname: () => '/rooms/folio/engineering',
  useRouter: () => ({ replace: vi.fn() }),
}))

const project = { org_id: 'folio', name: 'Folio', role: 'engineer' }
const room: RoomDetail = {
  name: 'Engineering',
  threads: [{ id: 'train', title: 'Release train', visibility: 'shared' }],
  members: [{ id: 'u1', name: 'Alice' }],
  notes: [],
  binding: { team_id: 'T1', channel_id: 'C1' },
  can_manage: false,
}

function setup() {
  vi.spyOn(threadApi, 'viewer').mockResolvedValue({ org_id: project.org_id, actor: 'u1' })
  const projects = vi.spyOn(threadApi, 'projects').mockResolvedValue([project])
  const detail = vi.spyOn(threadApi, 'room').mockResolvedValue(room)
  return { projects, detail }
}

afterEach(() => vi.restoreAllMocks())

it('clears the mounted room and rechecks membership after a different tab selects a project', async () => {
  const { projects, detail } = setup()
  render(
    <Shell>
      <RoomPage org="folio" room="engineering" />
    </Shell>,
  )
  expect(await screen.findByRole('link', { name: /Release train/ })).toBeVisible()
  projects.mockRejectedValue(new ApiError(403, 'Denied'))
  act(() =>
    window.dispatchEvent(
      new StorageEvent('storage', { key: THREAD_SESSION_STORAGE, newValue: 'changed' }),
    ),
  )
  expect(screen.queryByText('Release train')).toBeNull()
  expect(screen.queryByText('Alice')).toBeNull()
  expect(await screen.findByRole('heading', { name: 'Page unavailable' })).toBeVisible()
  expect(detail).toHaveBeenCalledTimes(1)
})

it('requires explicit project selection before resolving a deep link', async () => {
  const { detail } = setup()
  vi.mocked(threadApi.viewer).mockResolvedValue({ org_id: 'other', actor: 'u1' })
  const select = vi.spyOn(threadApi, 'select').mockResolvedValue({ org_id: 'folio', role: 'engineer' })
  render(<RoomPage org="folio" room="engineering" />)
  const button = await screen.findByRole('button', { name: 'Switch to Folio' })
  expect(detail).not.toHaveBeenCalled()
  expect(select).not.toHaveBeenCalled()
  await userEvent.click(button)
  expect(select).toHaveBeenCalledWith('folio')
})

it('retains the create UUID through a retry and resets Slack delivery when visibility changes', async () => {
  setup()
  const create = vi.spyOn(threadApi, 'create').mockRejectedValue(new Error('Offline'))
  const user = userEvent.setup()
  render(<RoomPage org="folio" room="engineering" />)
  await user.click(await screen.findByRole('button', { name: 'New thread' }))
  const post = screen.getByRole('checkbox', { name: /Post to Slack/ })
  expect(post).toBeDisabled()
  await user.type(screen.getByRole('textbox', { name: 'Thread title' }), 'Cutoff')
  await user.click(screen.getByRole('radio', { name: 'Shared' }))
  await user.click(post)
  await user.click(screen.getByRole('button', { name: 'Create thread' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('Try again')
  await user.click(screen.getByRole('button', { name: 'Create thread' }))
  expect(create.mock.calls[1]).toEqual(create.mock.calls[0])
  expect(create.mock.calls[1][2]).toMatchObject({ visibility: 'shared', post_to_slack: true })
  await user.click(screen.getByRole('radio', { name: 'Private' }))
  expect(post).toBeDisabled()
  expect(post).not.toBeChecked()
  await user.click(screen.getByRole('button', { name: 'Create thread' }))
  await waitFor(() => expect(create).toHaveBeenCalledTimes(3))
  expect(create.mock.calls[2][2].request_id).not.toBe(create.mock.calls[0][2].request_id)
  expect(create.mock.calls[2][2]).toMatchObject({ visibility: 'private', post_to_slack: false })
})
