'use client'

import Link from 'next/link'
import { useCallback, useState, type FormEvent } from 'react'
import { ArrowUpRight, LockKeyhole, MessageSquare, Plus } from 'lucide-react'
import { RoomFrame } from '@/components/threads/RoomFrame'
import { ThreadView } from '@/components/threads/ThreadView'
import { ApiError } from '@/lib/api'
import { roomLoginHref } from '@/lib/room-navigation'
import { THREAD_SESSION_CHANGED, threadApi, threadHref, type RoomDetail } from '@/lib/threads'
import { RoomAccess, RoomStatus, useRoomResource } from './RoomAccess'

type Location = { org: string; room: string; thread?: string }

function ThreadForm({
  org,
  room,
  directory,
  close,
}: Location & { directory: RoomDetail; close: () => void }) {
  const [title, setTitle] = useState('')
  const [visibility, setVisibility] = useState<'private' | 'shared'>('private')
  const [post, setPost] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [denied, setDenied] = useState<unknown>()
  const [attempt, setAttempt] = useState<{ payload: string; id: string }>()
  async function create(e: FormEvent) {
    e.preventDefault()
    if (!title.trim() || busy) return
    const input = {
      title: title.trim(),
      visibility,
      post_to_slack: !!directory.binding && visibility === 'shared' && post,
    }
    const payload = JSON.stringify(input)
    const id = attempt?.payload === payload ? attempt.id : crypto.randomUUID()
    setAttempt({ payload, id })
    setBusy(true)
    setError('')
    try {
      const created = await threadApi.create(org, room, { ...input, request_id: id })
      window.location.assign(threadHref({ org, room, thread: created.id }))
    } catch (err) {
      if (err instanceof ApiError && err.status === 401)
        window.location.replace(roomLoginHref(location.pathname))
      else if (err instanceof ApiError && [403, 404].includes(err.status)) {
        setDenied(err)
        window.dispatchEvent(new Event(THREAD_SESSION_CHANGED))
      } else setError('Could not create the thread. Try again.')
      setBusy(false)
    }
  }
  if (denied) return <RoomStatus error={denied} />
  return (
    <form className="rd-form" onSubmit={create}>
      <h2>New thread</h2>
      <fieldset disabled={busy}>
        <label htmlFor="room-thread-title">Thread title</label>
        <input
          id="room-thread-title"
          autoFocus
          required
          value={title}
          onChange={(e) => setTitle(e.target.value)}
        />
        <fieldset>
          <legend>Visibility</legend>
          {(['private', 'shared'] as const).map((item) => (
            <label className="rd-choice" key={item}>
              <input
                type="radio"
                name="visibility"
                value={item}
                checked={visibility === item}
                onChange={() => {
                  setVisibility(item)
                  setPost(false)
                }}
              />
              {item === 'private' ? 'Private' : 'Shared'}
            </label>
          ))}
        </fieldset>
        <p className="rd-hint">
          {visibility === 'private'
            ? 'Only you can open this thread.'
            : 'Room members can read and reply.'}
        </p>
        {directory.binding && (
          <label className="rd-choice">
            <input
              type="checkbox"
              checked={post}
              disabled={visibility !== 'shared'}
              onChange={(e) => setPost(e.target.checked)}
            />
            Post to Slack · {directory.binding.channel_id}
          </label>
        )}
        {error && (
          <p className="rd-error" role="alert">
            {error}
          </p>
        )}
        <div className="rd-actions">
          <button className="rd-button" disabled={!title.trim()}>
            {busy ? 'Creating…' : 'Create thread'}
          </button>
          <button className="rd-text-button" type="button" onClick={close}>
            Cancel
          </button>
        </div>
      </fieldset>
    </form>
  )
}

function RoomDirectory({ org, room, directory }: Location & { directory: RoomDetail }) {
  const [creating, setCreating] = useState(false)
  return (
    <div className="rd-spread">
      <section>
        <h1 className="rd-title">{directory.name}</h1>
        <div className="rd-section-title">
          <h2>Threads</h2>
          <span>{directory.threads.length}</span>
        </div>
        {directory.threads.length ? (
          <ul className="rd-ledger">
            {directory.threads.map((item) => (
              <li key={item.id}>
                <Link className="rd-row" href={threadHref({ org, room, thread: item.id })}>
                  <span className="rd-glyph">
                    {item.visibility === 'private' ? (
                      <LockKeyhole size={18} aria-hidden />
                    ) : (
                      <MessageSquare size={18} aria-hidden />
                    )}
                  </span>
                  <span>
                    <span className="rd-row-title">{item.title}</span>
                    <span className="rd-visibility">{item.visibility}</span>
                  </span>
                  <ArrowUpRight className="rd-arrow" size={17} aria-hidden />
                </Link>
              </li>
            ))}
          </ul>
        ) : (
          <p className="rd-empty">No threads yet.</p>
        )}
      </section>
      <aside className="rd-margin rd-room-margin">
        {creating ? (
          <ThreadForm org={org} room={room} directory={directory} close={() => setCreating(false)} />
        ) : (
          <button type="button" className="rd-button" onClick={() => setCreating(true)}>
            <Plus size={15} aria-hidden />
            New thread
          </button>
        )}
        <div className="rd-section-title">
          <h2>Room members</h2>
        </div>
        <ul className="rd-members">
          {directory.members.map((person) => (
            <li key={person.id}>{person.name}</li>
          ))}
        </ul>
        {!directory.members.length && <p className="rd-hint">No members listed.</p>}
      </aside>
    </div>
  )
}

function AuthorizedRoom({ org, room, thread }: Location) {
  const [denial, setDenial] = useState<ApiError>()
  const handleDenied = useCallback((status: number | null) => {
    setDenial(new ApiError(status ?? 403, 'Page unavailable'))
    if (status === 401) window.location.replace(roomLoginHref(location.pathname + location.search))
  }, [])
  const load = useCallback(() => threadApi.room(org, room), [org, room])
  const { data, error, retry } = useRoomResource(load)
  if (denial || !data || error)
    return (
      <RoomFrame org="">
        <RoomStatus error={denial ?? error} retry={retry} />
      </RoomFrame>
    )
  if (thread)
    return (
      <ThreadView
        org={org}
        room={room}
        thread={thread}
        directory={data}
        onDenied={handleDenied}
        onReauthorize={retry}
      />
    )
  return (
    <RoomFrame org={org} room={data.name}>
      <RoomDirectory org={org} room={room} directory={data} />
    </RoomFrame>
  )
}

export function RoomPage(props: Location) {
  return (
    <RoomAccess org={props.org}>
      {() => <AuthorizedRoom key={JSON.stringify(props)} {...props} />}
    </RoomAccess>
  )
}
