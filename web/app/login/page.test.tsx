import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { SWRConfig } from 'swr'
import { SESSION_CHANGED } from '@/lib/session-change'
import LoginPage from './page'

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams({ return_to: '/rooms' }),
}))

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  window.history.replaceState({}, '', '/')
})

it.each([true, false])(
  'restores the named session when scripted popups are available: %s',
  async (scripted) => {
    // Keep the jsdom location at the final destination so full-page navigation is a no-op.
    window.history.replaceState({}, '', '/rooms')
    const popup = {
      opener: window as Window | null,
      closed: false,
      close: vi.fn(),
      location: {
        origin: location.origin,
        pathname: '/ui',
        replace: vi.fn(),
      },
    }
    vi.spyOn(window, 'open').mockReturnValue(scripted ? (popup as unknown as Window) : null)
    const urls: string[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (path: string) => {
        urls.push(path)
        if (path === '/ui/api/config') return Response.json({ providers: ['google'] })
        if (path === '/ui/api/wiki/me') return Response.json({ org_id: 'folio', role: 'founder' })
        if (path === '/ui/api/projects') return Response.json({ items: [{ org_id: 'folio' }] })
        return new Response(null, { status: 404 })
      }),
    )
    const changed = vi.fn()
    window.addEventListener(SESSION_CHANGED, changed, { once: true })
    render(
      <SWRConfig value={{ provider: () => new Map() }}>
        <LoginPage />
      </SWRConfig>,
    )

    const login = await screen.findByRole('link', { name: 'Sign in with Google' })
    await userEvent.click(login)
    await waitFor(() => expect(changed).toHaveBeenCalledTimes(1))
    if (scripted) {
      expect(popup.opener).toBeNull()
      expect(popup.location.replace).toHaveBeenCalledWith(
        expect.stringContaining('/ui/auth/google?return_to=%2Frooms'),
      )
      expect(popup.close).toHaveBeenCalledOnce()
    } else {
      expect(login).toHaveAttribute('target', '_blank')
      expect(login).toHaveAttribute('rel', 'noopener')
    }
    expect(urls).toContain('/ui/api/projects')
  },
)
