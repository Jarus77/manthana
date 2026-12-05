import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { ApiError } from '@/lib/api'
import { threadApi } from '@/lib/threads'
import { ResultDetail } from './ResultDetail'

const key = { org: 'folio', room: 'engineering', thread: 'cutoff' }

afterEach(() => vi.restoreAllMocks())

it('sends the private nonce only after the asker confirms sharing', async () => {
  vi.spyOn(threadApi, 'result').mockResolvedValue({
    id: 'a',
    text: 'Answer text.',
    warning: 'Some sources are private.',
    nonce: 'one-use',
    citations: [],
  })
  const share = vi.spyOn(threadApi, 'share').mockResolvedValue({ id: 'posted', seq: 9 })
  render(<ResultDetail {...key} result="a" source={null} />)
  expect(await screen.findByRole('heading', { name: 'Private warning' })).toBeVisible()
  expect(screen.getByRole('button', { name: 'Start private thread' })).toBeEnabled()
  expect(share).not.toHaveBeenCalled()
  await userEvent.click(screen.getByRole('button', { name: 'Share link with room' }))
  expect(share).toHaveBeenCalledWith(key, 'a', 'one-use')
  expect(await screen.findByText('Link shared with the room.')).toBeVisible()
  expect(screen.queryByRole('button', { name: 'Share link with room' })).toBeNull()
})

it('drops a denied result without offering either warning action', async () => {
  vi.spyOn(threadApi, 'result').mockRejectedValue(new ApiError(404, 'Denied'))
  render(<ResultDetail {...key} result="a" source={null} />)
  expect(await screen.findByRole('heading', { name: 'Page unavailable' })).toBeVisible()
  expect(screen.queryByRole('button', { name: 'Share link with room' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Start private thread' })).toBeNull()
})

it('reads typed source details in the project and result that granted access', async () => {
  const source = vi
    .spyOn(threadApi, 'source')
    .mockResolvedValue({
      id: 'sid',
      kind: 'session',
      title: 'Release rehearsal',
      text: 'Reviewed the release.',
    })
  render(<ResultDetail {...key} result="a" source="session:sid" />)
  expect(await screen.findByRole('heading', { name: 'Release rehearsal' })).toBeVisible()
  expect(screen.getByText('Reviewed the release.')).toBeVisible()
  expect(source).toHaveBeenCalledWith(key, 'a', 'session:sid')
})
