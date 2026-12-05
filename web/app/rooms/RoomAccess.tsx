'use client'

import Link from 'next/link'
import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { ApiError } from '@/lib/api'
import { roomLoginHref } from '@/lib/room-navigation'
import { threadApi, type ProjectChoice } from '@/lib/threads'
import { RoomFrame } from '@/components/threads/RoomFrame'

export function useRoomResource<T>(read: () => Promise<T>) {
  const [refresh, setRefresh] = useState(0)
  const [state, setState] = useState<{ data?: T; error?: unknown }>({})
  useEffect(() => {
    let current = true
    setState({})
    read().then(
      (data) => {
        if (current) setState({ data })
      },
      (error) => {
        if (!current) return
        if (error instanceof ApiError && error.status === 401) {
          window.location.replace(roomLoginHref(location.pathname + location.search))
        } else setState({ error })
      },
    )
    return () => {
      current = false
    }
  }, [read, refresh])
  const retry = useCallback(() => {
    setState({})
    setRefresh((value) => value + 1)
  }, [])
  return { ...state, retry }
}

export function RoomStatus({ error, retry }: { error?: unknown; retry?: () => void }) {
  const denied = error instanceof ApiError && [403, 404].includes(error.status)
  return (
    <section className="rd-status">
      {error ? (
        <>
          <h1>{denied ? 'Page unavailable' : 'Could not open this page'}</h1>
          {denied ? (
            <Link href="/rooms">Back to Rooms</Link>
          ) : (
            <button type="button" className="rd-button" onClick={retry}>
              Try again
            </button>
          )}
        </>
      ) : (
        <p role="status">Opening page…</p>
      )}
    </section>
  )
}

type AccessProps = {
  org?: string
  children: (project: ProjectChoice, projects: ProjectChoice[]) => ReactNode
}

export function RoomAccess(props: AccessProps) {
  return <ProjectAccess key={props.org} {...props} />
}

function ProjectAccess({ org, children }: AccessProps) {
  const load = useCallback(async () => {
    const [viewer, projects] = await Promise.all([threadApi.viewer(), threadApi.projects()])
    const project = projects.find((item) => item.org_id === (org ?? viewer.org_id))
    if (!project) throw new ApiError(404, 'Page unavailable')
    return { active: viewer.org_id, project, projects }
  }, [org])
  const { data, error, retry } = useRoomResource(load)
  if (!data || error)
    return (
      <RoomFrame org="">
        <RoomStatus error={error} retry={retry} />
      </RoomFrame>
    )
  if (data.active === data.project.org_id) return children(data.project, data.projects)
  return (
    <RoomFrame org="">
      <section className="rd-status">
        <h1>Switch project</h1>
        <p>This page belongs to {data.project.name}.</p>
        <ProjectSwitch project={data.project} />
      </section>
    </RoomFrame>
  )
}

export function ProjectSwitch({ project }: { project: ProjectChoice }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  async function select() {
    setBusy(true)
    try {
      await threadApi.select(project.org_id)
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        window.location.replace(roomLoginHref(location.pathname + location.search))
      } else {
        setError(err)
        setBusy(false)
      }
    }
  }
  if (error) return <RoomStatus error={error} retry={() => setError(null)} />
  return (
    <button type="button" className="rd-button" disabled={busy} onClick={select}>
      {busy ? 'Switching…' : 'Switch to ' + project.name}
    </button>
  )
}
