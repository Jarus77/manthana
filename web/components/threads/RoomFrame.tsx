'use client'

import Link from 'next/link'
import { usePathname } from 'next/navigation'
import { BookOpen, ChevronRight, LibraryBig, LogOut, PanelsTopLeft } from 'lucide-react'
import { useState, type ReactNode } from 'react'
import { post } from '@/lib/api'
import { notifySessionChange } from '@/lib/session-change'
import './rooms.css'

export function BotMark({
  size = 24,
  state = 'idle',
}: {
  size?: number
  state?: 'idle' | 'listening' | 'working' | 'done' | 'approval' | 'error'
}) {
  return (
    <svg
      aria-hidden="true"
      className="bot-mark"
      data-state={state}
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={size <= 16 ? 2 : 2.5}
      strokeLinejoin="round"
    >
      <g>
        <path d="M5 13V6h8l3 3" />
        <path d="M19 11v7h-8l-3-3" />
      </g>
    </svg>
  )
}

export function ProjectCover({ org }: { org: string }) {
  return (
    <div className="project-cover">
      <div className="cover-label">
        <BookOpen size={16} aria-hidden="true" />
        Project notebook
      </div>
      <div className="cover-title">{org}</div>
    </div>
  )
}

export function RoomFrame({
  org,
  room,
  thread,
  children,
}: {
  org?: string
  room?: string
  thread?: boolean | string
  children: ReactNode
}) {
  const [signOutError, setSignOutError] = useState(false)
  const mock = process.env.NEXT_PUBLIC_MANTHANA_MOCK === '1'
  async function signOut() {
    try {
      await post('/logout')
      notifySessionChange()
      window.location.replace('/login')
    } catch {
      setSignOutError(true)
    }
  }
  const path = usePathname()
  const roomPath = path?.split('/').slice(0, 4).join('/')
  return (
    <div className="room-frame">
      <a className="room-skip" href="#room-content">
        Skip to content
      </a>
      <header className="room-mast">
        <div className="mast-inner">
          <Link className="room-lockup" href={mock ? '/rooms' : '/home'}>
            <img src="/marginalia/mark.svg" alt="" width="33" height="33" />
            Manthana
          </Link>
          <nav aria-label="Main navigation">
            {!mock && (
              <Link href="/home" className="mast-wiki">
                Wiki
              </Link>
            )}
            <Link href="/rooms" className="mast-tab" aria-current="true">
              <PanelsTopLeft size={16} aria-hidden="true" /> Rooms
            </Link>
          </nav>
          {org && (
            <span className="mast-project">
              <LibraryBig size={15} aria-hidden="true" />
              {org}
            </span>
          )}
          {!mock && org && (
            <button
              type="button"
              className="room-signout"
              onClick={signOut}
              title="Sign out"
              aria-label="Sign out"
            >
              <LogOut size={16} />
            </button>
          )}
        </div>
      </header>
      {signOutError && <p role="alert">Sign-out failed. Try again.</p>}
      <main className="room-sheet" id="room-content">
        <nav className="room-trail" aria-label="Breadcrumb">
          {org && (
            <>
              <Link href="/rooms">{org}</Link>
              <ChevronRight />
            </>
          )}
          <Link href="/rooms">Rooms</Link>
          {room && (
            <>
              <ChevronRight />
              {thread && roomPath ? <Link href={roomPath}># {room}</Link> : <span># {room}</span>}
            </>
          )}
          {thread && (
            <>
              <ChevronRight />
              <span>{typeof thread === 'string' ? thread : 'Thread'}</span>
            </>
          )}
        </nav>
        {children}
      </main>
    </div>
  )
}
