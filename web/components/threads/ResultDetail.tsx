'use client'

import Link from 'next/link'
import { useCallback, useRef, useState } from 'react'
import { ArrowLeft, LockKeyhole } from 'lucide-react'
import { ApiError } from '@/lib/api'
import { RoomStatus, useRoomResource } from '@/app/rooms/RoomAccess'
import { roomLoginHref } from '@/lib/room-navigation'
import { threadApi, threadHref, type ThreadKey } from '@/lib/threads'
import { SourcePills } from './ThreadTranscript'

type DetailProps = ThreadKey & { result: string; source: string | null }

export function ResultDetail({ org, room, thread, result, source }: DetailProps) {
  const load = useCallback(async () => {
    const key = { org, room, thread }
    if (source !== null) return { source: await threadApi.source(key, result, source) }
    const answer = await threadApi.result(key, result)
    if (answer.id !== result) throw new ApiError(404, 'Page unavailable')
    return { answer }
  }, [org, room, thread, result, source])
  const { data, error, retry } = useRoomResource(load)
  const [action, setAction] = useState<'share' | 'create' | null>(null)
  const [confirmed, setConfirmed] = useState(false)
  const [failure, setFailure] = useState('')
  const [denial, setDenial] = useState<ApiError>()
  const request = useRef('')
  const key = { org, room, thread }
  async function confirm(which: 'share' | 'create') {
    if (action || !data?.answer?.nonce || confirmed) return
    setAction(which)
    setFailure('')
    try {
      if (which === 'share') {
        await threadApi.share(key, result, data.answer.nonce)
        setConfirmed(true)
      } else {
        request.current ||= crypto.randomUUID()
        const { id } = await threadApi.create(org, room, {
          request_id: request.current,
          title: 'Private follow-up',
          visibility: 'private',
          post_to_slack: false,
        })
        window.location.assign(threadHref({ ...key, thread: id }))
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setDenial(err)
        window.location.replace(roomLoginHref(location.pathname + location.search))
      } else if (err instanceof ApiError && [403, 404].includes(err.status)) setDenial(err)
      else setFailure('Could not complete this request. Try again.')
    } finally {
      setAction(null)
    }
  }
  return (
    <article className="rd-result">
      <Link className="rd-back" href={threadHref(key)}>
        <ArrowLeft size={14} aria-hidden />
        Back to thread
      </Link>
      {denial || error || !data ? (
        <RoomStatus error={denial || error} retry={retry} />
      ) : data.source ? (
        <>
          <p className="rd-source-kind">
            {data.source.kind === 'note' ? 'Wiki note' : 'Session summary'}
          </p>
          <h1 className="rd-detail-title">{data.source.title}</h1>
          <p className="rd-result-text">{data.source.text}</p>
        </>
      ) : (
        <>
          <h1 className="rd-detail-title">Answer</h1>
          {data.answer.warning && data.answer.nonce && (
            <div className="rd-warning">
              <h2>
                <LockKeyhole size={17} aria-hidden />
                Private warning
              </h2>
              <p>{data.answer.warning}</p>
              {confirmed ? (
                <p role="status">Link shared with the room.</p>
              ) : (
                <div className="rd-actions">
                  <button className="rd-button" disabled={!!action} onClick={() => confirm('share')}>
                    Share link with room
                  </button>
                  <button
                    className="rd-text-button"
                    disabled={!!action}
                    onClick={() => confirm('create')}
                  >
                    Start private thread
                  </button>
                </div>
              )}
              {failure && (
                <p className="rd-error" role="alert">
                  {failure}
                </p>
              )}
            </div>
          )}
          <SourcePills items={data.answer.citations} scope={key} />
          <p className="rd-result-text">{data.answer.text}</p>
        </>
      )}
    </article>
  )
}
