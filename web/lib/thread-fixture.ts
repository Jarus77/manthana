// Browser-only synthetic data. The live HTTP client selects this adapter only when explicitly enabled.
import { ApiError } from './api'
import { citedSource, threadHref } from './threads'
import type {
  CreateThreadInput,
  Person,
  Receipt,
  RoomDetail,
  ThreadClient,
  ThreadKey,
  ThreadResult,
  ThreadSource,
  ThreadStreamHandlers,
  ThreadSummary,
  Turn,
  TurnInput,
} from './threads'

const STORE = 'manthana:room-fixture:v1'
const ORG = 'folio'
const RELEASE = 'release-engineering'
const members: Person[] = [
  { id: 'mira', name: 'Mira Shah' },
  { id: 'theo', name: 'Theo Park' },
  { id: 'jules', name: 'Jules Reed' },
]
const [mira, theo, viewer] = members
const bot = { id: 'manthana', name: 'Manthana' }

const sources: ThreadSource[] = [
  {
    id: 'release-checklist',
    kind: 'note',
    title: 'Release checklist',
    text: 'Freeze the release branch on Thursday at 16:00 UTC. The release captain records the candidate commit, then starts the smoke suite and the migration rehearsal. Friday is reserved for verification and rollout.',
  },
  {
    id: 'freeze-exceptions',
    kind: 'note',
    title: 'Freeze exceptions',
    text: 'After the cutoff, only fixes for release blockers can enter the candidate. The release captain and the owner of the affected service approve the change. Record their approval in the release log and rerun the affected checks.',
  },
  {
    id: 'rollback-guide',
    kind: 'note',
    title: 'Rollback guide',
    text: 'Pause the rollout before changing the active candidate. Restore the last verified build, check the error rate, then ask the on-call engineer to confirm recovery.',
  },
  {
    id: 'customer-handoff',
    kind: 'note',
    title: 'Pilot handoff',
    text: 'The pilot handoff goes to Jules after the first canary passes. The account team keeps the pilot contact list in the restricted handoff note.',
  },
  {
    id: 'keyboard-review',
    kind: 'note',
    title: 'Keyboard review',
    text: 'Review the picker with keyboard navigation before handoff. Tab moves between controls, arrow keys move within the list, and Escape returns focus to the trigger.',
  },
  {
    id: 'request-budget',
    kind: 'note',
    title: 'Request budget',
    text: 'The request budget is 300 ms at the 95th percentile. Track slow requests by route and check database wait time before changing the cache.',
  },
]

const rooms = [
  {
    id: RELEASE,
    name: 'Release engineering',
    notes: ['release-checklist', 'freeze-exceptions', 'rollback-guide', 'customer-handoff'],
  },
  { id: 'product-design', name: 'Product design', notes: ['keyboard-review'] },
  { id: 'platform', name: 'Platform', notes: ['request-budget'] },
]
const project = { org_id: ORG, name: 'Folio', role: 'engineer' }
const freezeAnswer =
  'The release branch freezes Thursday at 16:00 UTC. After that, a release blocker needs approval from the release captain and the service owner before it can land. Friday is for verification and rollout.'

interface Run {
  parent: string
  due: number | null
  sourceIds: string[]
  text: string
  restricted: boolean
}
interface SavedThread extends ThreadSummary {
  room: string
  events: Turn[]
  participants: Person[]
  results: ThreadResult[]
  runs: Run[]
  createRequest?: CreateThreadInput
  sends: { input: TurnInput; receipt: Receipt }[]
}

function deny(status = 404, message = 'Thread unavailable'): never {
  throw new ApiError(status, message)
}

function roomIn(org: string, room: string) {
  const found = rooms.find((item) => item.id === room)
  if (org !== ORG || !found) return deny()
  return found
}

function threadIn(db: SavedThread[], key: ThreadKey) {
  roomIn(key.org, key.room)
  const saved = db.find((item) => item.room === key.room && item.id === key.thread)
  return saved ?? deny()
}

function keyOf(thread: SavedThread): ThreadKey {
  return { org: ORG, room: thread.room, thread: thread.id }
}

function newThread(
  id: string,
  room: string,
  title: string,
  visibility: ThreadSummary['visibility'] = 'shared',
): SavedThread {
  return {
    id,
    room,
    title,
    visibility,
    events: [],
    participants: [],
    results: [],
    runs: [],
    sends: [],
  }
}

function append(
  thread: SavedThread,
  person: Person,
  kind: string,
  text: string,
  extra: Partial<Turn> = {},
) {
  const seq = thread.events.length + 1
  const turn: Turn = {
    id: thread.id + '-' + seq,
    seq,
    kind,
    text,
    actor: person.id,
    display_name: person.name,
    request_id: null,
    parent_id: null,
    created_at: new Date().toISOString(),
    citations: [],
    mentions: [],
    attachments: [],
    link: null,
    delivery_status: null,
    ...extra,
  }
  thread.events.push(turn)
  if (kind === 'human' && !thread.participants.some((item) => item.id === person.id))
    thread.participants.push(person)
  return turn
}

function resultLink(thread: SavedThread, result: string, source?: ThreadSource) {
  const params = new URLSearchParams({ result })
  if (source) params.set('source', source.kind + ':' + source.id)
  return threadHref(keyOf(thread)) + '?' + params
}

function saveResult(
  thread: SavedThread,
  id: string,
  text: string,
  sourceIds: string[],
  restricted = false,
) {
  const citations = sourceIds.map((sid) => {
    const source = sources.find((item) => item.id === sid)!
    return { id: sid, title: source.title, url: resultLink(thread, id, source) }
  })
  const result: ThreadResult = {
    id,
    text,
    citations,
    warning: restricted
      ? 'Some people in this thread cannot read the sources. You can share a link they can open if they have access.'
      : null,
    nonce: restricted ? crypto.randomUUID() : null,
  }
  thread.results.push(result)
  return result
}

function finish(thread: SavedThread, run: Run) {
  const result = saveResult(thread, 'result-' + run.parent, run.text, run.sourceIds, run.restricted)
  append(thread, bot, run.restricted ? 'warning' : 'answer', result.warning || result.text, {
    parent_id: run.parent,
    link: resultLink(thread, result.id),
    citations: run.restricted ? [] : result.citations,
  })
}

function seed() {
  const main = newThread('release-cutoff', RELEASE, 'When do we freeze the release?')
  const minutesAgo = (minutes: number) => new Date(Date.now() - minutes * 60000).toISOString()
  append(
    main,
    mira,
    'human',
    'I’m lining up the last two fixes for the release. Do we freeze on Thursday afternoon, or can we still merge on Friday morning?',
    { created_at: minutesAgo(4) },
  )
  const question = append(
    main,
    theo,
    'human',
    '@Manthana, can you check the release checklist? I’d like the exact cutoff and the rule for exceptions.',
    { created_at: minutesAgo(2) },
  )
  append(main, bot, 'progress', 'Reading the release checklist and freeze exceptions', {
    parent_id: question.id,
  })
  main.participants.push(viewer)
  main.runs.push({
    parent: question.id,
    due: null,
    text: freezeAnswer,
    sourceIds: ['release-checklist', 'freeze-exceptions'],
    restricted: false,
  })

  const handoff = newThread('rollout-handoff', RELEASE, 'Who owns the pilot handoff?')
  const asker = append(handoff, viewer, 'human', 'Who picks up the pilot handoff after the canary?')
  finish(handoff, {
    parent: asker.id,
    due: null,
    text: 'Jules takes the pilot handoff once the first canary passes.',
    sourceIds: ['customer-handoff'],
    restricted: true,
  })

  const rollback = newThread('rollback-owner', RELEASE, 'Rollback checks for Friday')
  append(
    rollback,
    theo,
    'human',
    'I’ll take the first rollout window on Friday. Mira, can you verify the error rate after the rollback rehearsal?',
  )
  const correction = append(
    rollback,
    mira,
    'human',
    'Yes. I’ll compare the canary and stable builds before we resume traffic.',
  )

  // A read-only example of the brand's learn card, projected as an ordinary
  // cited status. Draft review and wiki writes are outside the thread API.
  const wording = 'Compare the canary and stable error rates before resuming traffic.'
  const proposal = saveResult(rollback, 'rollback-draft', wording, ['rollback-guide'])
  append(
    rollback,
    bot,
    'status',
    'Manthana wants to learn\nDraft for Rollback guide: “' +
      wording +
      '”\nAwaiting review by Mira Shah.',
    { parent_id: correction.id, citations: proposal.citations },
  )

  const design = newThread('picker-focus', 'product-design', 'Keyboard focus in the picker')
  append(
    design,
    mira,
    'human',
    'Escape now returns focus to the trigger. I’m checking the last tab stop before handoff.',
  )
  const platform = newThread('slow-reads', 'platform', 'Where are the slow reads?')
  append(
    platform,
    theo,
    'human',
    'The timing sample points to the list route. I’ve added the request budget to the review.',
  )
  return [main, handoff, rollback, design, platform]
}

/** One transaction covers the read, retry check and append across tabs. No await inside the edit. */
async function stored<T>(edit: (threads: SavedThread[]) => T): Promise<T> {
  function apply() {
    const old = window.localStorage.getItem(STORE)
    const db: SavedThread[] = old ? JSON.parse(old) : seed()
    const value = edit(db)
    const next = JSON.stringify(db)
    if (next !== old) {
      window.localStorage.setItem(STORE, next)
      // The browser sends storage events only to other windows.
      window.dispatchEvent(new Event(STORE))
    }
    return value
  }
  return navigator.locks ? navigator.locks.request(STORE, apply) : apply()
}

function advance(thread: SavedThread) {
  const now = Date.now()
  for (const run of thread.runs) {
    if (run.due === null) run.due = now + 9000
    if (run.due <= now) finish(thread, run)
  }
  thread.runs = thread.runs.filter((run) => run.due !== null && run.due > now)
}

function snapshot(thread: SavedThread, before?: number) {
  advance(thread)
  const all =
    before === undefined ? thread.events : thread.events.filter((event) => event.seq < before)
  const events = all.slice(-50)
  return {
    title: thread.title,
    participants: thread.participants,
    events,
    cursor: events.at(-1)?.seq ?? 0,
    has_older: all.length > events.length,
  }
}

function directory(db: SavedThread[], org: string, roomId: string): RoomDetail {
  const room = roomIn(org, roomId)
  return {
    name: room.name,
    members,
    threads: db
      .filter((item) => item.room === roomId)
      .map(({ id, title, visibility }) => ({ id, title, visibility })),
    notes: sources
      .filter((item) => room.notes.includes(item.id))
      .map(({ id, title }) => ({ id, title })),
    binding: roomId === RELEASE ? { team_id: 'T_FOLIO', channel_id: 'C_RELEASE' } : null,
    can_manage: false,
  }
}

function create(db: SavedThread[], org: string, room: string, input: CreateThreadInput) {
  roomIn(org, room)
  const prior = db.find(
    (item) => item.room === room && item.createRequest?.request_id === input.request_id,
  )
  if (prior) {
    const prev = prior.createRequest!
    if (
      prev.title !== input.title ||
      prev.visibility !== input.visibility ||
      prev.post_to_slack !== input.post_to_slack
    )
      return deny(409, 'This request has already been used')
    return { id: prior.id }
  }
  if (!input.title.trim() || !input.request_id || !['private', 'shared'].includes(input.visibility))
    return deny(422, 'Choose a title and visibility')
  if (input.post_to_slack && (room !== RELEASE || input.visibility === 'private'))
    return deny(422, 'Slack posting is unavailable')
  const added = newThread(crypto.randomUUID(), room, input.title.trim(), input.visibility)
  added.participants.push(viewer)
  added.createRequest = input
  db.unshift(added)
  return { id: added.id }
}

function send(thread: SavedThread, input: TurnInput) {
  const prior = thread.sends.find((sent) => sent.input.request_id === input.request_id)
  if (prior) {
    const prev = prior.input
    if (
      prev.text !== input.text ||
      prev.ask_bot !== input.ask_bot ||
      JSON.stringify(prev.mention_uids) !== JSON.stringify(input.mention_uids) ||
      JSON.stringify(prev.note_ids) !== JSON.stringify(input.note_ids)
    )
      return deny(409, 'This request has already been used')
    return prior.receipt
  }
  if (
    !input.request_id ||
    !input.text.trim() ||
    Array.from(input.text).length > 4000 ||
    input.mention_uids.length > 20 ||
    input.note_ids.length > 10
  )
    return deny(422, 'Check the message length, mentions and attachments')
  const room = roomIn(ORG, thread.room)
  const mentions = input.mention_uids.map(
    (id) => members.find((person) => id === person.id) ?? deny(422, 'Teammate unavailable'),
  )
  if (input.note_ids.some((id) => !room.notes.includes(id))) return deny(422, 'Note unavailable')
  const human = append(thread, viewer, 'human', input.text, {
    request_id: input.request_id,
    mentions,
  })
  if (input.note_ids.length)
    human.attachments = saveResult(
      thread,
      'attached-' + human.id,
      'Attached wiki notes',
      input.note_ids,
    ).citations
  const receipt = { id: human.id, seq: human.seq }
  thread.sends.push({ input, receipt })
  if (input.ask_bot) {
    const ids = input.note_ids.length
      ? input.note_ids
      : room.notes.slice(0, thread.room === RELEASE ? 2 : 1)
    const first = sources.find((item) => item.id === ids[0])!
    append(thread, bot, 'progress', 'Reading ' + first.title.toLowerCase(), { parent_id: human.id })
    thread.runs.push({
      parent: human.id,
      due: Date.now() + 2600,
      sourceIds: ids,
      text:
        ids.includes('release-checklist') && ids.includes('freeze-exceptions')
          ? freezeAnswer
          : first.text,
      restricted: thread.visibility === 'shared' && ids.includes('customer-handoff'),
    })
  }
  return receipt
}

function resultIn(thread: SavedThread, id: string) {
  advance(thread)
  return thread.results.find((result) => result.id === id) ?? deny(404, 'Result unavailable')
}

/** Wake on a local write, a write from another tab, or the next scheduled answer. */
function subscribe(key: ThreadKey, after: number, handlers: ThreadStreamHandlers) {
  let active = true
  let reading = false
  let changedWhileReading = false
  let cursor = after
  let timer: number | undefined

  async function read() {
    if (!active) return
    if (reading) {
      changedWhileReading = true
      return
    }
    reading = true
    window.clearTimeout(timer)
    try {
      const { events, due } = await stored((db) => {
        const thread = threadIn(db, key)
        advance(thread)
        const deadlines = thread.runs.flatMap((run) => (run.due === null ? [] : [run.due]))
        return {
          events: thread.events.filter((event) => event.seq > cursor),
          due: deadlines.length ? Math.min(...deadlines) : null,
        }
      })
      if (!active) return
      for (const event of events) {
        if (!active) break
        cursor = event.seq
        handlers.turn(event)
      }
      if (active && due !== null) timer = window.setTimeout(read, Math.max(0, due - Date.now()))
    } catch (error) {
      if (active && error instanceof ApiError && error.status === 404) {
        close()
        handlers.revoke()
      } else if (active) handlers.error()
    } finally {
      reading = false
      if (active && changedWhileReading) {
        changedWhileReading = false
        void read()
      }
    }
  }

  const storage = (event: StorageEvent) => {
    if (event.key === STORE) void read()
  }
  function close() {
    active = false
    window.clearTimeout(timer)
    window.removeEventListener('storage', storage)
    window.removeEventListener(STORE, read)
  }
  window.addEventListener('storage', storage)
  window.addEventListener(STORE, read)
  queueMicrotask(() => {
    if (active) {
      handlers.open?.()
      void read()
    }
  })
  return close
}

export const fixtureClient: ThreadClient = {
  viewer: async () => ({ org_id: ORG, actor: viewer.id, author: viewer.name }),
  projects: async () => [project],
  select: async (org) =>
    org === ORG ? { org_id: ORG, role: project.role } : deny(403, 'Project unavailable'),
  rooms: async (org) => (org === ORG ? rooms.map(({ id, name }) => ({ id, name })) : deny()),
  room: (org, room) => stored((db) => directory(db, org, room)),
  create: (org, room, input) => stored((db) => create(db, org, room, input)),
  snapshot: (key, before) => stored((db) => snapshot(threadIn(db, key), before)),
  send: (key, input) => stored((db) => send(threadIn(db, key), input)),
  result: (key, id) => stored((db) => resultIn(threadIn(db, key), id)),
  share: (key, id, nonce) =>
    stored((db) => {
      const thread = threadIn(db, key)
      const result = resultIn(thread, id)
      if (!result.warning) return deny(409, 'The link was already shared')
      if (!nonce || nonce !== result.nonce) return deny(403, 'Confirmation expired')
      result.nonce = null
      result.warning = null
      const parent = thread.events.find(
        (event) => event.kind === 'warning' && event.link === resultLink(thread, id),
      )
      const { id: eventId, seq } = append(
        thread,
        bot,
        'link',
        'A result is available to people with access.',
        { parent_id: parent?.parent_id ?? null, link: resultLink(thread, id) },
      )
      return { id: eventId, seq }
    }),
  source: (key, id, selector) =>
    stored((db) => {
      const { id: sid, kind } = citedSource(key, resultIn(threadIn(db, key), id), selector)
      return (
        sources.find((source) => source.id === sid && source.kind === kind) ??
        deny(404, 'Source unavailable')
      )
    }),
  subscribe,
}
