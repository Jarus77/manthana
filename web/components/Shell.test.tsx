import { act, render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import useSWR from 'swr'
import { SESSION_CHANGED, SESSION_STORAGE } from '@/lib/session-change'
import { Shell } from './Shell'

vi.mock('next/navigation', () => ({
  usePathname: () => '/home',
  useRouter: () => ({ replace: vi.fn() }),
}))
vi.mock('@/lib/api', () => ({ fetcher: async () => ({ org_id: 'folio', role: 'engineer' }) }))

it.each(['same tab', 'other tab'])(
  'discards old wiki data when the %s changes session',
  async (source) => {
    let title = 'Previous project content'
    function Article() {
      const { data } = useSWR('/wiki-example', async () => title)
      return <p>{data}</p>
    }
    render(
      <Shell>
        <Article />
      </Shell>,
    )
    expect(await screen.findByText(title)).toBeVisible()
    title = 'Selected project content'
    act(() => {
      window.dispatchEvent(
        source === 'same tab'
          ? new Event(SESSION_CHANGED)
          : new StorageEvent('storage', { key: SESSION_STORAGE, newValue: 'different-session' }),
      )
    })
    expect(screen.queryByText('Previous project content')).toBeNull()
    expect(await screen.findByText(title)).toBeVisible()
  },
)
