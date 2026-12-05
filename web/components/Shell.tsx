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
import useSWR, { SWRConfig } from 'swr'
import { useEffect, useState } from 'react'
import { notifySessionChange, SESSION_CHANGED, SESSION_STORAGE } from '@/lib/session-change'
import { consumeProviderSignIn, rememberRoomReturn, takeRoomReturn } from '@/lib/room-navigation'
import { fetcher, post } from '@/lib/api'
import type { Me } from '@/lib/types'

const NAV = [
  { href: '/home', label: 'Main page' },
  { href: '/rooms', label: 'Rooms' },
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
  const [generation, setGeneration] = useState(0)
  useEffect(() => {
    const reset = () => {
      // A login tab may be waiting for its provider window to complete.
      if (window.location.pathname !== '/login') setGeneration(value => value + 1)
    }
    const storage = (event: StorageEvent) => {
      if (event.key === SESSION_STORAGE || event.key === null) reset()
    }
    const restore = (event: PageTransitionEvent) => { if (event.persisted) reset() }
    window.addEventListener(SESSION_CHANGED, reset)
    window.addEventListener('storage', storage)
    window.addEventListener('pageshow', restore)
    return () => {
      window.removeEventListener(SESSION_CHANGED, reset)
      window.removeEventListener('storage', storage)
      window.removeEventListener('pageshow', restore)
    }
  }, [])
  return <SWRConfig key={generation} value={{ provider: () => new Map() }}>
    <ShellContent>{children}</ShellContent>
  </SWRConfig>
}

function ShellContent({ children }: { children: React.ReactNode }) {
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
    pathname === '/rooms' || pathname.startsWith('/rooms/') ||
    pathname === '/welcome' ||
    pathname === '/join' ||
    pathname.startsWith('/signup') ||
    pathname.startsWith('/console')
  const { data: me } = useSWR<Me>(bare ? null : '/me', fetcher, {
    revalidateOnFocus: false,
    shouldRetryOnError: false,
  })

  useEffect(() => {
    const inRooms = pathname === '/rooms' || pathname.startsWith('/rooms/')
    if ((inRooms || ['/home', '/console', '/welcome'].includes(pathname)) && consumeProviderSignIn()) {
      notifySessionChange()
    }
    if (inRooms) rememberRoomReturn(null)
    if (pathname === '/home' || pathname === '/console' || pathname === '/welcome') {
      const target = takeRoomReturn()
      if (target) window.location.replace(target)
    }
  }, [pathname])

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
            <a
              className="nav-link"
              href="#"
              onClick={async (e) => {
                e.preventDefault()
                await post('/logout')
                notifySessionChange()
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
