import { fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, it, vi } from 'vitest'
import { ThreadComposer } from './ThreadComposer'

const members = [{ id: 'u2', name: 'Theo Park' }]
const notes = [{ id: 'n7', title: 'Freeze exceptions' }]
it('sends a teammate and wiki attachment without asking the bot', async () => {
  const send = vi.fn().mockResolvedValue(undefined)
  const user = userEvent.setup()
  render(<ThreadComposer members={members} notes={notes} send={send} />)
  await user.click(screen.getByRole('button', { name: 'Mention a teammate' }))
  await user.click(screen.getByRole('button', { name: 'Theo Park' }))
  await user.click(screen.getByRole('button', { name: 'Attach a wiki note' }))
  await user.click(screen.getByRole('button', { name: 'Freeze exceptions' }))
  await user.type(screen.getByRole('textbox', { name: 'Reply to thread' }), 'Can we ship today?')
  await user.click(screen.getByRole('button', { name: 'Send reply' }))
  expect(send).toHaveBeenCalledWith({
    request_id: expect.any(String),
    text: 'Can we ship today?',
    mention_uids: ['u2'],
    note_ids: ['n7'],
    ask_bot: false,
  })
  expect(screen.getByRole('textbox')).toHaveValue('')
})

it('keeps the draft and request ID for a retry, then clears the bot chip', async () => {
  const send = vi.fn().mockRejectedValueOnce(new Error('Offline')).mockResolvedValue(undefined)
  const user = userEvent.setup()
  render(<ThreadComposer members={members} notes={notes} send={send} />)
  await user.click(screen.getByRole('button', { name: 'Ask Manthana' }))
  await user.type(screen.getByRole('textbox'), 'Check the cutoff')
  await user.click(screen.getByRole('button', { name: 'Send reply' }))
  expect(screen.getByRole('alert')).toBeVisible()
  expect(screen.getByRole('textbox')).toHaveValue('Check the cutoff')
  await user.click(screen.getByRole('button', { name: 'Send reply' }))
  expect(send.mock.calls[0][0]).toEqual(send.mock.calls[1][0])
  expect(send.mock.calls[0][0].ask_bot).toBe(true)
  expect(screen.getByRole('button', { name: 'Ask Manthana' })).toHaveAttribute(
    'aria-pressed',
    'false',
  )
})

it('selects the filtered teammate with Enter without publishing the draft', async () => {
  const send = vi.fn()
  const user = userEvent.setup()
  render(<ThreadComposer members={members} notes={notes} send={send} />)
  await user.type(screen.getByRole('textbox'), 'Still drafting')
  await user.click(screen.getByRole('button', { name: 'Mention a teammate' }))
  await user.type(screen.getByRole('textbox', { name: 'Mention a teammate' }), 'Theo{Enter}')
  expect(send).not.toHaveBeenCalled()
  expect(screen.getByRole('button', { name: 'Remove mention Theo Park' })).toBeInTheDocument()
})

it('counts Unicode code points at the 4,000-character wire limit', () => {
  render(<ThreadComposer members={members} notes={notes} send={vi.fn()} />)
  const reply = screen.getByRole('textbox')
  fireEvent.change(reply, { target: { value: '😀'.repeat(4000) } })
  expect(screen.getByRole('button', { name: 'Send reply' })).toBeEnabled()
  fireEvent.change(reply, { target: { value: '😀'.repeat(4001) } })
  expect(screen.getByRole('button', { name: 'Send reply' })).toBeDisabled()
})
