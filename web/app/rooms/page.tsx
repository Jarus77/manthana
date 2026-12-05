'use client'

import Link from 'next/link'
import { useCallback, useEffect, useRef, useState } from 'react'
import { ArrowUpRight, Hash } from 'lucide-react'
import { ProjectCover, RoomFrame } from '@/components/threads/RoomFrame'
import { threadApi, type ProjectChoice, type RoomSummary } from '@/lib/threads'
import { ApiError } from '@/lib/api'
import { roomLoginHref } from '@/lib/room-navigation'
import { ProjectSwitch, RoomAccess, RoomStatus, useRoomResource } from './RoomAccess'

function RoomRow({ org, room }: { org: string; room: RoomSummary }) {
  const row = useRef<HTMLLIElement>(null)
  const [preview, setPreview] = useState<{ count: number; title?: string }>()
  const [denied, setDenied] = useState(false)
  useEffect(() => {
    if (!row.current) return
    let current = true
    const observer = new IntersectionObserver((entries) => {
      if (!entries.some((entry) => entry.isIntersecting)) return
      observer.disconnect()
      threadApi
        .room(org, room.id)
        .then((detail) => {
          if (current) setPreview({ count: detail.threads.length, title: detail.threads[0]?.title })
        })
        .catch((error) => {
          if (!current || !(error instanceof ApiError)) return
          if (error.status === 401) window.location.replace(roomLoginHref('/rooms'))
          if (error.status === 403 || error.status === 404) setDenied(true)
        })
    })
    observer.observe(row.current)
    return () => {
      current = false
      observer.disconnect()
    }
  }, [org, room.id])
  if (denied) return null
  return (
    <li ref={row}>
      <Link className="rd-row" href={'/rooms/' + [org, room.id].map(encodeURIComponent).join('/')}>
        <span className="rd-glyph">
          <Hash size={20} aria-hidden />
        </span>
        <span className="rd-row-content">
          <span className="rd-row-title">{room.name}</span>
          {preview && (
            <span className="rd-preview">
              {preview.count} {preview.count === 1 ? 'thread' : 'threads'}
              {preview.title && ' · ' + preview.title}
            </span>
          )}
        </span>
        <ArrowUpRight className="rd-arrow" size={17} aria-hidden />
      </Link>
    </li>
  )
}

function Directory({ project, projects }: { project: ProjectChoice; projects: ProjectChoice[] }) {
  const load = useCallback(() => threadApi.rooms(project.org_id), [project.org_id])
  const { data, error, retry } = useRoomResource(load)
  return (
    <RoomFrame org={project.org_id}>
      {!data || error ? (
        <RoomStatus error={error} retry={retry} />
      ) : (
        <div className="rd-spread">
          <section>
            <h1 className="rd-title">Rooms</h1>
            <div className="rd-section-title rd-project-count">
              <span>
                {data.length} {data.length === 1 ? 'room' : 'rooms'} in {project.name}
              </span>
            </div>
            {data.length ? (
              <ul className="rd-ledger">
                {data.map((room) => (
                  <RoomRow key={room.id} org={project.org_id} room={room} />
                ))}
              </ul>
            ) : (
              <p className="rd-empty">No rooms are available in this project.</p>
            )}
          </section>
          <aside className="rd-margin">
            <ProjectCover org={project.org_id} />
            <div className="rd-section-title">
              <h2>Project details</h2>
            </div>
            <dl className="rd-info">
              <div>
                <dt>Project</dt>
                <dd>{project.name}</dd>
              </div>
              <div>
                <dt>Your role</dt>
                <dd>{project.role}</dd>
              </div>
            </dl>
            {projects.length > 1 && (
              <details className="rd-switch">
                <summary>Switch project</summary>
                {projects
                  .filter((item) => item.org_id !== project.org_id)
                  .map((item) => (
                    <ProjectSwitch key={item.org_id} project={item} />
                  ))}
              </details>
            )}
          </aside>
        </div>
      )}
    </RoomFrame>
  )
}

export default function Page() {
  return (
    <RoomAccess>{(project, projects) => <Directory project={project} projects={projects} />}</RoomAccess>
  )
}
