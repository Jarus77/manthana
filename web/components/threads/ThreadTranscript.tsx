import Link from 'next/link'
import {
  ArrowUpRight,
  BookOpen,
  Check,
  CornerDownRight,
  FileText,
  Link2,
  LockKeyhole,
} from 'lucide-react'
import type { Citation, ThreadKey, Turn } from '@/lib/threads'
import { threadHref } from '@/lib/threads'
import { BotMark } from './RoomFrame'

export function Initial({ name }: { name: string }) {
  const words = name.trim().split(/\s+/)
  const initials = (words[0]?.[0] ?? '') + (words.length > 1 ? (words.at(-1)?.[0] ?? '') : '')
  const shade = Array.from(name).reduce((sum, ch) => sum + ch.charCodeAt(0), 0) % 4
  return (
    <span aria-hidden="true" className={'thread-initial tint-' + shade}>
      {initials}
    </span>
  )
}

/** Wire links must stay in the scope whose projection supplied their labels. */
export function resultHref(key: ThreadKey, value: string | null) {
  if (!value || typeof window === 'undefined') return null
  try {
    const url = new URL(value, window.location.origin)
    return url.origin === window.location.origin &&
      url.pathname === threadHref(key) &&
      url.searchParams.get('result')
      ? url.pathname + url.search
      : null
  } catch {
    return null
  }
}

export function SourcePills({ items, scope }: { items: Citation[]; scope: ThreadKey }) {
  if (!items.length) return null
  return (
    <div className="source-pills" aria-label="Wiki sources">
      {items.map((item, i) => {
        const href = resultHref(scope, item.url)
        return href ? (
          <Link key={item.id + i} href={href} className="source-pill">
            <BookOpen size={13} />
            {item.title}
            <ArrowUpRight size={12} />
          </Link>
        ) : (
          <span className="source-pill unavailable" key={i}>
            <FileText size={13} />
            Source unavailable
          </span>
        )
      })}
    </div>
  )
}

const clock = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'UTC',
  hour: '2-digit',
  minute: '2-digit',
})
const calendar = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'UTC',
  weekday: 'long',
  day: 'numeric',
  month: 'long',
  year: 'numeric',
})
function at(value: string, format: Intl.DateTimeFormat) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '' : format.format(date)
}

export function presentedTurns(events: Turn[]) {
  // A worker can update its progress between unrelated questions. Only the
  // final update belonging to that parent replaces its earlier work lines.
  const resolved = new Set<string>()

  const kept: Turn[] = []
  for (let i = events.length - 1; i >= 0; i--) {
    const event = events[i]
    if (event.kind === 'cursor' || event.kind === 'invalidate') continue
    if (event.parent_id) {
      if (event.kind === 'progress' && resolved.has(event.parent_id)) continue
      if (['progress', 'answer', 'warning', 'status', 'link', 'shared_link'].includes(event.kind))
        resolved.add(event.parent_id)
    }
    kept.push(event)
  }
  return kept.reverse()
}

function humanText(text: string) {
  return text.split(/(@Manthana\b)/gi).map((part, i) =>
    /^@manthana$/i.test(part) ? (
      <strong key={i} className="inline-mention">
        {part}
      </strong>
    ) : (
      part
    ),
  )
}

export function ThreadTranscript({ events, scope }: { events: Turn[]; scope: ThreadKey }) {
  const byId = new Map(events.map((t) => [t.id, t]))
  const turns = presentedTurns(events)
  return (
    <div className="transcript" aria-label="Conversation">
      {turns.map((event, index) => {
        const { kind } = event
        const isBot = ['answer', 'progress', 'warning', 'link', 'shared_link', 'status'].includes(
          kind,
        )
        const name = event.display_name || (isBot ? 'Manthana' : 'Teammate')
        const parent = event.parent_id ? byId.get(event.parent_id) : null
        const href = resultHref(scope, event.link)
        const date = at(event.created_at, calendar)
        const isNewDay = index === 0 || at(turns[index - 1].created_at, calendar) !== date
        const botState =
          kind === 'progress'
            ? 'working'
            : kind === 'warning'
              ? 'approval'
              : kind === 'status'
                ? 'idle'
                : 'done'
        return (
          <div key={event.id} className="turn-wrap">
            {date && isNewDay && (
              <div className="thread-datestamp">
                <span>{date}</span>
                <i />
                <span>UTC</span>
              </div>
            )}
            <article
              className={'thread-turn ' + (isBot ? 'bot-turn ' : '') + 'kind-' + kind}
              id={'turn-' + event.id}
            >
              {isBot ? (
                <span className="bot-tile">
                  <BotMark size={24} state={botState} />
                </span>
              ) : (
                <Initial name={name} />
              )}
              <div className="turn-body">
                <div className="turn-meta">
                  <b>{name}</b>
                  {isBot && <span className="bot-role">Bot</span>}
                  <time dateTime={event.created_at}>{at(event.created_at, clock)}</time>
                </div>
                {parent && (
                  <a className="reply-parent" href={'#turn-' + encodeURIComponent(parent.id)}>
                    <CornerDownRight size={12} /> Reply to {parent.display_name || 'teammate'}
                  </a>
                )}
                {(kind === 'answer' || kind === 'status') && (
                  <SourcePills scope={scope} items={event.citations} />
                )}
                {kind === 'answer' && <p className="answer-prose">{event.text}</p>}
                {kind === 'progress' && (
                  <div className="progress-line" role="status">
                    <span className="work-bars" aria-hidden="true">
                      ▥
                    </span>
                    {event.text || 'Checking sources…'}
                  </div>
                )}
                {kind === 'warning' && (
                  <div className="private-warning">
                    <span>
                      <LockKeyhole size={13} />
                      Only visible to you
                    </span>
                    <p>{event.text || 'Some sources have a smaller audience than this thread.'}</p>
                    {href && (
                      <Link href={href}>
                        Review privately <ArrowUpRight size={13} />
                      </Link>
                    )}
                  </div>
                )}
                {['link', 'shared_link'].includes(kind) &&
                  (href ? (
                    <Link className="neutral-link" href={href}>
                      <Link2 size={14} />
                      View in Manthana
                    </Link>
                  ) : (
                    <p>Result unavailable.</p>
                  ))}
                {!['answer', 'progress', 'warning', 'link', 'shared_link'].includes(kind) && (
                  <p className="turn-prose">{humanText(event.text)}</p>
                )}
                {event.mentions.length > 0 && (
                  <div className="turn-mentions">
                    {event.mentions.map((m) => (
                      <span key={m.id}>@{m.name}</span>
                    ))}
                  </div>
                )}
                <SourcePills scope={scope} items={event.attachments} />
                {kind === 'answer' && (
                  <span className="answer-receipt">
                    <Check size={13} /> Answer ready
                  </span>
                )}
                {event.delivery_status &&
                  ['failed', 'uncertain', 'pending', 'sending'].includes(event.delivery_status) && (
                    <span className="delivery-status">
                      {event.delivery_status === 'failed'
                        ? 'Delivery failed'
                        : 'Delivery ' + event.delivery_status}
                    </span>
                  )}
              </div>
            </article>
          </div>
        )
      })}
      {!turns.length && <p className="thread-empty">Write the first reply in this thread.</p>}
    </div>
  )
}
