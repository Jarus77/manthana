'use client'

import Link from 'next/link'
import { useSearchParams } from 'next/navigation'
import { useEffect, useRef, useState } from 'react'
import {
  ArrowUpRight,
  Check,
  Hash,
  Link2,
  LockKeyhole,
  MessagesSquare,
  UsersRound,
} from 'lucide-react'
import { threadHref, type RoomDetail } from '@/lib/threads'
import { RoomFrame } from './RoomFrame'
import { ThreadComposer } from './ThreadComposer'
import { Initial, ThreadTranscript } from './ThreadTranscript'
import { ResultDetail } from './ResultDetail'
import { useThread } from './useThread'

interface Props {
  org: string
  room: string
  thread: string
  directory: RoomDetail
  onDenied(status: number | null): void
  onReauthorize(): void
}

function CopyLink() {
  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle')
  useEffect(() => {
    if (state === 'idle') return
    const id = setTimeout(() => setState('idle'), 3000)
    return () => clearTimeout(id)
  }, [state])
  return (
    <button
      type="button"
      className="copy-thread"
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(window.location.origin + window.location.pathname)
          setState('copied')
        } catch {
          setState('failed')
        }
      }}
    >
      {state === 'copied' ? <Check size={14} /> : <Link2 size={14} />}
      <span aria-live="polite">
        {state === 'copied'
          ? 'Link copied'
          : state === 'failed'
            ? 'Copy the address bar'
            : 'Copy link'}
      </span>
    </button>
  )
}

export function ThreadView({ org, room, thread, directory, onDenied, onReauthorize }: Props) {
  const state = useThread(org, room, thread)
  const authorizedRevision = useRef<number | null>(null)
  const authorized = ['connecting', 'live', 'reconnecting'].includes(state.status)
  const scopeChanged =
    authorizedRevision.current !== null && authorizedRevision.current !== state.revision
  useEffect(() => {
    if (scopeChanged) onReauthorize()
    else if (authorized) authorizedRevision.current = state.revision
  }, [scopeChanged, authorized, state.revision, onReauthorize])
  const query = useSearchParams()
  const result = query.get('result')
  const scope = { org, room, thread }
  const roomHref = '/rooms/' + encodeURIComponent(org) + '/' + encodeURIComponent(room)
  const visibility = directory.threads.find((t) => t.id === thread)?.visibility
  useEffect(() => {
    if (state.status === 'denied') onDenied(state.httpStatus)
  }, [state.status, state.httpStatus, onDenied])

  if (scopeChanged || state.status === 'loading')
    return (
      <RoomFrame>
        <p className="thread-state" role="status">
          Opening thread…
        </p>
      </RoomFrame>
    )
  if (state.status === 'error' || state.status === 'denied')
    return (
      <RoomFrame>
        <div className="thread-state">
          <h1>Thread unavailable</h1>
          {state.status === 'error' && (
            <button type="button" onClick={state.reload}>
              Try again
            </button>
          )}
        </div>
      </RoomFrame>
    )
  if (result)
    return (
      <RoomFrame org={org} room={directory.name} thread={state.title}>
        <ResultDetail
          key={JSON.stringify([result, query.get('source'), state.revision])}
          org={org}
          room={room}
          thread={thread}
          result={result}
          source={query.get('source')}
        />
      </RoomFrame>
    )

  const others = directory.threads.filter((t) => t.id !== thread)
  const statusLabel =
    state.status === 'live'
      ? 'Live'
      : state.status === 'reconnecting'
        ? 'Reconnecting'
        : 'Connecting'
  return (
    <RoomFrame org={org} room={directory.name} thread={state.title}>
      <header className="thread-heading">
        <div className="thread-kicker">
          {visibility === 'private' ? <LockKeyhole size={14} /> : <MessagesSquare size={15} />}
          {visibility === 'private'
            ? 'Private thread'
            : visibility === 'shared'
              ? 'Shared thread'
              : 'Room thread'}
        </div>
        <div className="title-row">
          <h1>{state.title}</h1>
          <CopyLink />
        </div>
      </header>
      <div className="thread-spread">
        <section className="conversation-column" aria-label="Thread conversation">
          <header className="conversation-head">
            <h2>Conversation</h2>
            <span className={'stream-indicator state-' + state.status} role="status">
              <i />
              {statusLabel}
            </span>
          </header>
          {state.hasOlder && (
            <button
              className="older-turns"
              disabled={state.loadingOlder}
              type="button"
              onClick={state.loadOlder}
            >
              {state.loadingOlder ? 'Loading earlier turns…' : 'Load earlier turns'}
            </button>
          )}
          {state.olderError && <p role="alert">Earlier turns couldn’t load. Try again.</p>}
          <ThreadTranscript events={state.events} scope={scope} />
          <ThreadComposer
            key={state.revision}
            members={directory.members}
            notes={directory.notes}
            send={state.send}
          />
        </section>
        <aside className="thread-margin" aria-label="Thread details">
          <Link href={roomHref} className="room-bookmark">
            <span className="book-spine" aria-hidden="true">
              <Hash size={20} />
            </span>
            <span>
              <small>Room notebook</small>
              <strong>{directory.name}</strong>
            </span>
            <ArrowUpRight size={15} />
          </Link>
          <section className="margin-section">
            <h2>
              <UsersRound size={15} />
              In this thread
            </h2>
            <ul className="participant-list">
              {state.participants.map((p) => (
                <li key={p.id}>
                  <Initial name={p.name} />
                  {p.name}
                </li>
              ))}
            </ul>
            {!state.participants.length && <p>Participants appear with their first turn.</p>}
          </section>
          {others.length > 0 && (
            <section className="margin-section">
              <h2>
                <MessagesSquare size={15} />
                In this room
              </h2>
              <ul className="related-threads">
                {others.slice(0, 4).map((t) => (
                  <li key={t.id}>
                    <Link href={threadHref({ org, room, thread: t.id })}>
                      {t.title}
                      <ArrowUpRight size={13} />
                    </Link>
                  </li>
                ))}
              </ul>
            </section>
          )}
        </aside>
      </div>
    </RoomFrame>
  )
}
