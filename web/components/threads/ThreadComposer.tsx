'use client'

import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { ArrowUp, AtSign, BookOpen, Check, Paperclip, X } from 'lucide-react'
import type { NoteSummary, Person, TurnInput } from '@/lib/threads'
import { BotMark } from './RoomFrame'

type Props = { members: Person[]; notes: NoteSummary[]; send: (draft: TurnInput) => Promise<void> }
type Picker = 'people' | 'notes'

export function ThreadComposer({ members, notes, send }: Props) {
  const [text, setText] = useState('')
  const [ask, setAsk] = useState(false)
  const [people, setPeople] = useState<string[]>([])
  const [attachments, setAttachments] = useState<string[]>([])
  const [picker, setPicker] = useState<Picker | null>(null)
  const [search, setSearch] = useState('')
  const [busy, setBusy] = useState(false)
  const [failure, setFailure] = useState(false)
  const last = useRef<{ fingerprint: string; id: string } | null>(null)
  const inFlight = useRef(false)
  const input = useRef<HTMLTextAreaElement>(null)
  const panel = useRef<HTMLFormElement>(null)
  const pickerId = useId()
  const length = Array.from(text).length
  const tooLong = length > 4000

  useEffect(() => {
    if (!picker) return
    function outside(e: PointerEvent) {
      if (!panel.current?.contains(e.target as Node)) setPicker(null)
    }
    document.addEventListener('pointerdown', outside)
    return () => document.removeEventListener('pointerdown', outside)
  }, [picker])

  function openPicker(next: Picker) {
    setPicker(picker === next ? null : next)
    setSearch('')
  }
  function choose(id: string) {
    const selection = picker === 'people' ? people : attachments
    const update = picker === 'people' ? setPeople : setAttachments
    update(selection.includes(id) ? selection.filter((value) => value !== id) : [...selection, id])
    setPicker(null)
    input.current?.focus()
  }
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    if (!text.trim() || tooLong || inFlight.current) return
    const fields = { text: text.trim(), mention_uids: people, note_ids: attachments, ask_bot: ask }
    const fingerprint = JSON.stringify(fields)
    if (last.current?.fingerprint !== fingerprint)
      last.current = { fingerprint, id: crypto.randomUUID() }
    inFlight.current = true
    setBusy(true)
    setFailure(false)
    setPicker(null)
    try {
      await send({ ...fields, request_id: last.current.id })
      setText('')
      setPeople([])
      setAttachments([])
      setAsk(false)
      last.current = null
    } catch {
      setFailure(true)
    } finally {
      inFlight.current = false
      setBusy(false)
    }
  }
  const options =
    picker === 'people'
      ? members.map((p) => ({ id: p.id, name: p.name }))
      : notes.map((n) => ({ id: n.id, name: n.title }))
  const filtered = options.filter((item) =>
    item.name.toLowerCase().includes(search.trim().toLowerCase()),
  )
  const selected = picker === 'people' ? people : attachments
  const limit = picker === 'people' ? 20 : 10
  return (
    <form
      className="thread-composer"
      onSubmit={submit}
      ref={panel}
      onKeyDown={(e) => {
        if (e.key === 'Escape' && picker) {
          setPicker(null)
          input.current?.focus()
        }
      }}
    >
      <label htmlFor={pickerId + '-reply'} className="sr-only">
        Reply to thread
      </label>
      <textarea
        id={pickerId + '-reply'}
        ref={input}
        rows={2}
        aria-invalid={tooLong || undefined}
        aria-describedby={tooLong ? pickerId + '-limit' : undefined}
        placeholder="Write a reply…"
        disabled={busy}
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && !e.nativeEvent.isComposing) {
            e.preventDefault()
            e.currentTarget.form?.requestSubmit()
          }
        }}
      />
      {(people.length > 0 || attachments.length > 0) && (
        <div className="draft-parts">
          {members
            .filter((p) => people.includes(p.id))
            .map((p) => (
              <button
                key={p.id}
                type="button"
                disabled={busy}
                aria-label={'Remove mention ' + p.name}
                onClick={() => setPeople(people.filter((id) => id !== p.id))}
              >
                @{p.name} <X size={12} />
              </button>
            ))}
          {notes
            .filter((n) => attachments.includes(n.id))
            .map((n) => (
              <button
                key={n.id}
                type="button"
                disabled={busy}
                aria-label={'Remove attachment ' + n.title}
                onClick={() => setAttachments(attachments.filter((id) => id !== n.id))}
              >
                <BookOpen size={13} />
                {n.title} <X size={12} />
              </button>
            ))}
        </div>
      )}
      {tooLong && (
        <p id={pickerId + '-limit'} className="send-failure">
          Shorten your reply by {length - 4000} characters to send it.
        </p>
      )}
      {failure && (
        <p role="alert" className="send-failure">
          Your reply didn’t send. Send it again to retry.
        </p>
      )}
      <div className="composer-tools">
        <button
          type="button"
          className="ask-chip"
          disabled={busy}
          aria-label="Ask Manthana"
          aria-pressed={ask}
          onClick={() => setAsk(!ask)}
        >
          <BotMark size={18} state={ask ? 'listening' : 'idle'} />
          @Manthana{ask && <Check size={13} />}
        </button>
        <span className="composer-divider" />
        <button
          type="button"
          className="icon-control"
          disabled={busy}
          title="Mention a teammate"
          aria-label="Mention a teammate"
          aria-controls={pickerId}
          aria-expanded={picker === 'people'}
          onClick={() => openPicker('people')}
        >
          <AtSign size={18} />
        </button>
        <button
          type="button"
          className="icon-control"
          disabled={busy}
          title="Attach a wiki note"
          aria-label="Attach a wiki note"
          aria-controls={pickerId}
          aria-expanded={picker === 'notes'}
          onClick={() => openPicker('notes')}
        >
          <Paperclip size={18} />
        </button>
        <button
          className="send-reply"
          aria-label="Send reply"
          type="submit"
          disabled={!text.trim() || tooLong || busy}
        >
          {busy ? 'Sending' : 'Send'}
          <ArrowUp size={16} />
        </button>
      </div>
      {picker && (
        <div
          id={pickerId}
          className="composer-picker"
          role="dialog"
          aria-label={picker === 'people' ? 'Mention a teammate' : 'Attach a wiki note'}
        >
          <div className="picker-head">
            <label htmlFor={pickerId + '-filter'}>
              {picker === 'people' ? 'Mention a teammate' : 'Attach a wiki note'}
            </label>
            <button
              type="button"
              aria-label="Close picker"
              onClick={() => {
                setPicker(null)
                input.current?.focus()
              }}
            >
              <X size={16} />
            </button>
          </div>
          <input
            key={picker}
            id={pickerId + '-filter'}
            autoFocus
            value={search}
            placeholder={picker === 'people' ? 'Find a teammate…' : 'Find a note…'}
            onChange={(e) => setSearch(e.target.value)}
            onKeyDown={(e) => {
              if (e.key !== 'Enter' || e.nativeEvent.isComposing) return
              e.preventDefault()
              const option = filtered[0]
              if (option && (selected.includes(option.id) || selected.length < limit))
                choose(option.id)
            }}
          />
          <div className="picker-choices">
            {filtered.map((o) => (
              <button
                key={o.id}
                type="button"
                aria-pressed={selected.includes(o.id)}
                disabled={!selected.includes(o.id) && selected.length >= limit}
                onClick={() => choose(o.id)}
              >
                {picker === 'people' ? <AtSign size={14} /> : <BookOpen size={14} />} {o.name}{' '}
                {selected.includes(o.id) && <Check size={14} />}
              </button>
            ))}
            {!filtered.length && <p>No matches.</p>}
          </div>
        </div>
      )}
    </form>
  )
}
