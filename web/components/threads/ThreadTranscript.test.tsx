import { render, screen } from '@testing-library/react'
import { expect, it } from 'vitest'
import type { Turn } from '@/lib/threads'
import { presentedTurns, ThreadTranscript } from './ThreadTranscript'

const scope = { org: 'studio', room: 'release', thread: 'cutoff' }
const href = '/rooms/studio/release/threads/cutoff?result=a1&source=note%3An1'
function turn(seq: number, kind: string, fields: Partial<Turn> = {}): Turn {
  return {
    id: 'turn' + seq,
    seq,
    kind,
    parent_id: null,
    request_id: null,
    actor: 'mira',
    display_name: 'Mira',
    created_at: '2026-12-05T10:00:00Z',
    text: '',
    citations: [],
    mentions: [],
    attachments: [],
    link: null,
    delivery_status: null,
    ...fields,
  }
}
it('places the scoped wiki link before the answer and preserves its human parent', () => {
  render(
    <ThreadTranscript
      scope={scope}
      events={[
        turn(1, 'human', { text: 'What time is the freeze?' }),
        turn(2, 'answer', {
          parent_id: 'turn1',
          display_name: 'Manthana',
          text: 'Thursday at four.',
          citations: [{ id: 'n1', title: 'Release checklist', url: href }],
        }),
      ]}
    />,
  )
  const source = screen.getByRole('link', { name: 'Release checklist' })
  expect(source).toHaveAttribute('href', href)
  expect(
    source.compareDocumentPosition(screen.getByText('Thursday at four.')) &
      Node.DOCUMENT_POSITION_FOLLOWING,
  ).toBeTruthy()
  expect(screen.getByRole('link', { name: 'Reply to Mira' })).toHaveAttribute('href', '#turn-turn1')
})

it('replaces progress only for the resolved question and omits content-free events', () => {
  const events = [
    turn(1, 'human'),
    turn(2, 'progress', { parent_id: 'turn1' }),
    turn(3, 'human'),
    turn(4, 'progress', { parent_id: 'turn3' }),
    turn(5, 'cursor'),
    turn(6, 'answer', { parent_id: 'turn1' }),
  ]
  expect(presentedTurns(events).map((t) => t.seq)).toEqual([1, 3, 4, 6])
})
it('renders an unavailable citation without exposing stale titles or foreign links', () => {
  render(
    <ThreadTranscript
      scope={scope}
      events={[
        turn(3, 'answer', {
          citations: [
            { id: 'n1', title: 'Hidden note', url: null },
            { id: 'n2', title: 'Wrong org', url: '/rooms/other/x/threads/t?result=a1' },
          ],
        }),
      ]}
    />,
  )
  expect(screen.queryAllByRole('link')).toHaveLength(0)
  expect(screen.getAllByText('Source unavailable')).toHaveLength(2)
  expect(screen.queryByText('Hidden note')).toBeNull()
})

it('keeps the cited draft attached to its correction without offering a wiki write', () => {
  render(
    <ThreadTranscript
      scope={scope}
      events={[
        turn(1, 'human', { text: 'Check both error rates.' }),
        turn(2, 'status', {
          parent_id: 'turn1',
          text: 'Manthana wants to learn\nAwaiting review by Mira.',
          citations: [{ id: 'n1', title: 'Rollback guide', url: href }],
        }),
      ]}
    />,
  )
  expect(screen.getByRole('link', { name: 'Rollback guide' })).toHaveAttribute('href', href)
  expect(screen.getByText(/Awaiting review by Mira/)).toBeVisible()
  expect(screen.queryByRole('button')).toBeNull()
})
