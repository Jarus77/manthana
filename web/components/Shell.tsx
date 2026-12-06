'use client'

/**
 * Wiki chrome: a plain-text left rail and a white article surface.
 *
 * MediaWiki's sidebar is a stack of "portals" — small labelled groups of plain
 * blue links, no icons, no pills, no counts styled as badges. That restraint is
 * doing work: the navigation stays out of the way so the article is the loudest
 * thing on screen, which is exactly backwards from a dashboard, where the
 * chrome competes with the content.
 *
 * The rail is two portals: a fixed NAV (main page, sessions, people, projects)
 * and an identity portal built from /me. It deliberately does NOT enumerate the
 * org's note kinds — that navigation was removed because a taxonomy-shaped
 * sidebar made the reader choose a category before they could read anything,
 * which is the opposite of what an article surface wants.
 */

import Link from 'next/link'
import { usePathname, useRouter } from 'next/navigation'
import { useState } from 'react'
import useSWR from 'swr'
import { fetcher, post, publicConfigFetcher } from '@/lib/api'
import type { Me, PublicConfig } from '@/lib/types'

const NAV = [
  { href: '/home', label: 'Main page' },
  { href: '/sessions', label: 'Recent sessions' },
  { href: '/people', label: 'People' },
  { href: '/projects', label: 'Projects' },
]

function NavLink({ href, label, count }: { href: string; label: string; count?: number }) {
  const pathname = usePathname()
  const active = href === '/' ? pathname === '/' : pathname.startsWith(href)
  return (
    <Link
      className={`nav-link${count === 0 ? ' nav-link-empty' : ''}`}
      href={href}
      aria-current={active ? 'page' : undefined}
    >
      {label}
      {count !== undefined && count > 0 && <span className="nav-count"> ({count})</span>}
    </Link>
  )
}

export function Shell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname()
  const router = useRouter()
  // Routes that draw their own full-page chrome, and so must not be framed by
  // this rail: /login has no session yet, / is the marketing page, /design is the
  // system scheduled to replace this one, and the onboarding routes give someone
  // mid-signup exactly one thing to do. Asking /me on any of them would produce a
  // 401 the page has no use for.
  const bare =
    pathname === '/login' ||
    pathname === '/design' ||
    pathname === '/' ||
    pathname === '/welcome' ||
    pathname === '/join' ||
    pathname.startsWith('/signup') ||
    pathname.startsWith('/console')
  const { data: me } = useSWR<Me>(bare ? null : '/me', fetcher, {
    revalidateOnFocus: false,
    shouldRetryOnError: false,
  })

  if (bare) return <>{children}</>

  return (
    <div className="shell">
      <nav className="sidebar">
        <Link className="brand" href="/home">
          Manthana
        </Link>
        <span className="brand-sub">{me?.org_id ?? 'team wiki'}</span>

        <div className="nav-portal">
          <div className="nav-label">Navigation</div>
          {NAV.map((item) => (
            <NavLink key={item.href} {...item} />
          ))}
        </div>

        {me && (
          <div className="nav-portal">
            <div className="nav-label">{me.actor ?? me.role}</div>
            {me.can_link && <LinkProviders />}
            <a
              className="nav-link"
              href="#"
              onClick={async (e) => {
                e.preventDefault()
                await post('/logout')
                router.replace('/login')
              }}
            >
              Log out
            </a>
          </div>
        )}
      </nav>

      <div className="main">
        <div className="content">{children}</div>
      </div>
    </div>
  )
}

/**
 * Add a second way to sign in (Slack next to Google, or the reverse). The server
 * starts the provider's consent flow and returns its URL; the browser goes there
 * and comes back already linked to the same person.
 */
function LinkProviders() {
  const { data: config } = useSWR<PublicConfig>('/ui/api/config', publicConfigFetcher, {
    revalidateOnFocus: false,
    shouldRetryOnError: false,
  })
  const [error, setError] = useState('')
  const providers = config?.providers ?? []
  if (providers.length < 2) return null

  async function link(provider: 'google' | 'slack') {
    setError('')
    try {
      const resp = await fetch(`/ui/api/identities/${provider}/link`, {
        method: 'POST',
        headers: { accept: 'application/json' },
      })
      if (!resp.ok) throw new Error(await resp.text())
      const { url } = (await resp.json()) as { url: string }
      window.location.href = url
    } catch {
      setError('Could not start linking. Please try again.')
    }
  }

  return (
    <>
      {providers.map((provider) => (
        <a
          key={provider}
          className="nav-link"
          href="#"
          onClick={(e) => {
            e.preventDefault()
            void link(provider)
          }}
        >
          Link {provider === 'google' ? 'Google' : 'Slack'} sign-in
        </a>
      ))}
      {error && <div className="nav-label">{error}</div>}
    </>
  )
}
