/* The transcript, the same everywhere (Celine's chat, a mission), in the one design: every message is the kit's Message with its action row under
   it, the last one too, shown on hover, focus or tap with its height reserved
   (MessageActions); times on hover only (the action row). Settled tool
   calls are not in the stream: a call at work is one shimmering line, its pictures and
   music are their blocks, and the reply's "..." has Activity. Wait words are the typing
   dots with the words as their tooltip; where an answer did not come, "Paused." with
   Continue, "The reply failed." with Retry, or under your message that has none (the
   server's `unanswered`) its reason with Regenerate (Status TurnEnd). The agent's thinking follows
   Appearance: hidden with Hide thinking (moved to Thoughts in "..."), or shown above
   its reply as a fold ("The agent's thoughts") whose starting state follows Collapse thinking by
   default. While it thinks and has no words yet, one shimmering "Thinking" line. The agent's
   settled tool calls sit under its words as their rows (hidden with Hide tool calls,
   leaving Activity in "..."). Bastet's banners sit after the reply whose call she
   decided on (GuardBanner), and so does a request of the agent's that waits for you
   (ApprovalCard). Never hidden: Retry, Continue, Regenerate, Stop, reminders, intercom lines,
   Bastet's banners and the agent's requests. */
import { useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import {
  conversationApi, type Attachment, type Compaction, type ImageNotice, type Live, type Message, type Queued, type Switched,
  type ToolCall, type ToolRun, type Turn, type Unanswered,
} from '../lib/api'
import { bytes, errorText, fullDate, stamp } from '../lib/format'
import { TILE, fileUrl, tileUrl } from '../lib/media'
import { format } from '../lib/nav'
import { getPref, setPref } from '../lib/prefs'
import { Bell, Brain, Download, FileText, ImageIcon, Mail, Megaphone, Repeat, Shrink, type LucideIcon } from 'lucide-react'
import { Button, EventLine, Fold, ICON, InlineError, LoadingRow, Message as Said, Picture, TextArea, Thoughts, cx, curve, ms, reduced, isSendKey, useMove } from '../ui'
import { Markdown, StreamText } from './Markdown'
import { useMessageActions } from './MessageActions'
import { Portrait } from './Portrait'
import { Status, TurnEnd, endWords } from './Status'
import { useOwner } from '../lib/name'
import { useAppearance } from '../lib/appearance'
import { titleOf } from '../lib/pictures'
import type { Forming } from '../lib/useConversation'
import { ArtifactCards, FileLine, FormingRow, ShareCards, ToolLines, ToolRuns, ToolSheets, artifactsOf, sharesOf, useToolRuns } from './ToolRow'
import { busy } from '../lib/toolPlaces'
import { GuardBanner } from './GuardBanner'
import { ApprovalCard } from './ApprovalCard'
import type { GuardBanner as Banner } from '../lib/guard'
import { useServerEvents } from '../lib/bus'
import { snapshotAgain } from '../lib/socket'
import type { Approval } from '../lib/settingsApi'
import { KeepPlace } from '../lib/useStickToBottom'
import { Appear } from './Appear'
import './Transcript.css'

/** when it was written: the local time, the full date on hover */
function Stamp({ at }: { at: string }) {
  const t = Date.parse(at)
  if (Number.isNaN(t)) return null
  return <span title={fullDate(t)}>{stamp(t)}</span>
}

/* A message that reached the conversation other than as you typed it: one quiet line,
   its text behind the line. `Reminder` (one it set or you set), `Instructions from
   Sam` (in a sub-agent's conversation `Instructions from Celine`), `Instructions changed`, `Time
   limit`, a mission's note `Mission RSS feed waiting for you` (a link to the mission's
   conversation), `From scout`, `Result from scout` (`Result from scout, stopped` when
   its turn did not end done), `Announcement to everyone`. Null for your own message, a trigger's prompt and a job's result (the
   result shows in its tool row). */
const REPORT_STATE: Record<string, string> = {
  aborted: 'stopped', failed: 'failed', interrupted: 'interrupted', capped: 'stopped at the tool round limit',
}

function eventOf(m: Message, user: string, assistant: string): { heading: ReactNode; body: string; icon?: LucideIcon } | null {
  const ic = m.intercom
  if (!ic || ic.kind === 'job' || ic.kind === 'trigger') return null
  const you = user || 'you'
  const sender = ic.from === 'user' ? you : ic.from.startsWith('agent:') ? (ic.from_name ?? assistant) : (ic.from_name ?? 'App')
  if (ic.to === 'all') return { heading: ic.from === 'user' ? 'Announcement to everyone' : `Announcement from ${sender}`, body: m.content, icon: Megaphone }
  if (ic.kind === 'message' && ic.from === 'user' && !ic.due_at) return null
  if (ic.due_at) return { heading: 'Reminder', body: m.content, icon: Bell }
  if (ic.kind === 'brief') {
    return { heading: ic.data.changed ? 'Instructions changed' : `Instructions from ${sender}`, body: m.content }
  }
  if (ic.kind === 'notice') return { heading: ic.data.time_limit ? 'Time limit' : `Notice from ${sender}`, body: m.content }
  if (ic.kind === 'report' && ic.data.mission) {
    const [first = '', ...rest] = m.content.trimEnd().split('\n')
    // the server's words (missions/skill.py WORDS): its note after the colon goes under the line
    const said = /^(Mission .+? (?:waiting for you|done|stopped)): ?(.*)$/.exec(first)
    const title = said ? said[1]! : first
    const body = [said ? said[2]! : '', ...rest].join('\n').trim()
    return { heading: <a href={format({ section: 'missions', conversation: ic.data.mission })}>{title}</a>, body }
  }
  if (ic.kind === 'report') {
    // a sub-agent's report says how its last turn ended when that was not done
    const state = typeof ic.data.state === 'string' && ic.data.state !== 'done' ? REPORT_STATE[ic.data.state] ?? ic.data.state : null
    return { heading: `Result from ${sender}${state ? `, ${state}` : ''}`, body: m.content }
  }
  return { heading: `From ${sender}`, body: m.content }
}

/* a message of yours or an event line; a reply: its messages in a row (each step of a turn
   is one), shown as one block with its face; the replies of a quiet turn, shown as what of
   their calls is at work */
type Segment =
  | { kind: 'msg'; m: Message; index: number }
  | { kind: 'reply'; msgs: Message[]; index: number }
  | { kind: 'quiet'; msgs: Message[]; index: number }

/** your message, shown the moment you send it, until the server's copy arrives: its files
    as the server's copy draws them, so the swap changes nothing */
export type Pending = { text: string; files: Attachment[]; intercomId?: number }

type Props = {
  conversationId: string | null
  messages: Message[]
  toolCalls: Record<string, ToolCall[]>
  /** each turn's runs of calls alike, by turn id (the server's) */
  runs: Record<string, ToolRun[]>
  turn: Turn | null
  /** your message that has no answer, and why (the server's) */
  unanswered: Unanswered | null
  running: boolean
  error: { message: string; retryable: boolean } | null
  pending: Pending | null
  /** where older messages were summarised for Celine */
  compactions: Compaction[]
  /** its answer waits for the model: what for, in words (Status waitWords); the dots'
      tooltip where the reply lands */
  waiting: string | null
  /** the reply being written and its phase */
  live: Live | null
  /** the live turns in the order they run: the ones after the first show "Queued" */
  queue?: Queued[]
  /** the snapshots that brought another version (useConversation): such a change moves nothing */
  swaps?: number
  /** replies another model wrote because the chosen one failed */
  switched: Record<string, Switched>
  /** the lines after a switch to a model that can't see images */
  imageNotices: ImageNotice[]
  /** Bastet's banners, after the messages that made their calls */
  banners?: Banner[]
  /** the agent's requests that wait for you, after the messages that made their calls */
  approvals?: Approval[]
  /** tool calls it is still writing, shown under their message */
  forming?: Forming[]
  /** what a slash command said, last in the transcript */
  note?: ReactNode
  /** the assistant's name, for the brief it gave a sub-agent */
  assistant: string
  /** your name, for the brief you gave it ('' until the status is in) */
  user: string
  /** answer the last message again (Retry, Regenerate) */
  onRetry: () => Promise<void>
  /** read-only (a mission in the Trash): nothing here writes to it */
  closed?: boolean
  /** the hold that keeps its queued turn aside (the snapshot's `held`): it is not writing */
  held?: 'frozen' | 'paused' | null
}

/** the row where a reply lands (the dots, "Queued"), as useMove knows it: never gone */
const LANDS = 'lands'
const STAYS: ReadonlySet<string> = new Set([LANDS])

/** what every line of one transcript shares */
type T = {
  cid: string; running: boolean; turn: Turn | null; closed: boolean; lastId?: string
  editing: string | null; setEditing: (id: string | null) => void
}

export function Transcript(
  { conversationId, messages, toolCalls, runs, turn, unanswered, running, error, pending, compactions, waiting, live, queue = [], swaps = 0, switched, imageNotices, banners = [],
    approvals = [], forming = [], note, assistant, user, onRetry, closed = false, held: hold = null }: Props,
) {
  const streaming = running && turn?.state === 'streaming'
  const toolRuns = useToolRuns(toolCalls, runs)
  // a background job's result shows in the call that started the job, not again here
  const visible = messages.filter(m => m.role !== 'tool' && m.intercom?.kind !== 'job')
  const last = visible.at(-1)
  const [editing, setEditing] = useState<string | null>(null)
  const t: T = { cid: conversationId ?? '', running, turn, closed, lastId: last?.id, editing, setEditing: id => { if (id) keep(id); setEditing(id) } }

  // The agent's replies that arrive while you watch rise in once (Web Animations, so a return to
  // this conversation or this section never replays them). A conversation that loads
  // shows at once: every id on screen when it first appears counts as seen.
  const seen = useRef<{ cid: string | null; ids: Set<string> }>({ cid: conversationId, ids: new Set(visible.map(m => m.id)) })
  if (seen.current.cid !== conversationId || (seen.current.ids.size === 0 && visible.length > 1)) {
    seen.current = { cid: conversationId, ids: new Set(visible.map(m => m.id)) }
  }
  // a version, an edit or Regenerate keeps its message where it is (KeepPlace) and what
  // the server's snapshot brings stands in place, risen in by nobody; until your next message
  const outerKeep = useContext(KeepPlace)
  const kept = useRef(false)
  if (pending) kept.current = false
  const keep = (id: string) => {
    kept.current = true
    // a step of a reply is kept by its reply's row (data-id: its first message)
    const seg = segments.find(g => (g.kind === 'msg' ? g.m.id === id : g.msgs.some(m => m.id === id)))
    outerKeep(!seg ? id : seg.kind === 'msg' ? seg.m.id : seg.msgs[0]!.id)
  }
  // `live`: the reply being written takes the dots' place, which rose already
  const arrive = (m: Message, live = false) => (el: HTMLDivElement | null) => {
    if (!el || seen.current.ids.has(m.id)) return
    seen.current.ids.add(m.id)
    // your own message rose already, as the one shown at once (pending)
    if (!live && !kept.current && (m.role !== 'user' || m.author !== 'user')) riseIn(el)
  }
  // from the first drawn frame of a conversation on, what comes and goes is watched (Appear)
  const [watching, setWatching] = useState<string | null>(null)
  const cidKey = conversationId ?? ''
  const hasContent = visible.length > 0 || !!pending
  useEffect(() => { if (hasContent) setWatching(cidKey) }, [cidKey, hasContent])
  const watched = watching === cidKey

  const segments: Segment[] = []
  visible.forEach((m, index) => {
    const prev = segments.at(-1)
    if (m.role !== 'assistant') { segments.push({ kind: 'msg', m, index }); return }
    const kind = m.meta.quiet ? 'quiet' : 'reply'
    if (prev?.kind === kind) { prev.msgs.push(m); prev.index = index }
    else segments.push({ kind, msgs: [m], index })
  })

  const { hide_thinking, hide_tools, collapse_thinking } = useAppearance()
  const sawTitle = 'Model requests'
  // whose conversation this is: a sub-agent's thoughts carry its own name
  const owner = useOwner()
  const thoughtsTitle = `${assistant ? `${assistant}'s` : owner} thoughts`
  // the message being written now: its row keeps its place, empty
  const liveId = running ? live?.message_id ?? (streaming ? last?.id : undefined) : undefined
  const thoughtsOf = (msgs: Message[]) => {
    const text = msgs.map(m => m.reasoning).filter(r => r?.trim()).join('\n\n')
    return text ? { title: thoughtsTitle, text } : null
  }
  const replyEdit = (m: Message) => editing === m.id && !!conversationId

  // the calls it is still writing under a message
  const formingOf = (id: string) => forming.filter(f => f.message_id === id)
    .map(f => <FormingRow key={f.index} name={f.name} chars={f.chars} lines={f.lines} preview={f.preview} words={f.words} />)

  // its face on a reply: a picture only
  const faceOf = (speaking: boolean) => (
    <span className="msg__face" aria-hidden><Portrait size="sm" speaking={speaking} /></span>
  )
  function renderSegment(seg: Segment): ReactNode {
    if (seg.kind === 'quiet') {
      // a quiet turn: its text stays on the server; what of its calls is at work, and its
      // pictures, show where its reply would be
      const calls = seg.msgs.flatMap(m => toolCalls[m.id] ?? [])
      const writing = seg.msgs.flatMap(m => formingOf(m.id))
      if (!calls.length && !writing.length) return null
      return <div key={seg.msgs[0]!.id} data-id={seg.msgs[0]!.id} ref={arrive(seg.msgs[0]!)} className="msg-quiet">{writing}<ToolLines calls={calls} /></div>
    }
    if (seg.kind === 'reply') return renderReply(seg)
    const m = seg.m

    // a message from someone other than you as you typed: a reminder, a brief, a note
    const ev = m.role === 'user' ? eventOf(m, user, assistant) : null
    if (ev) {
      return (
        <div key={m.id} data-id={m.id} ref={arrive(m)} className="msg-event">
          <EventLine quiet icon={ev.icon ?? Mail} meta={<Stamp at={m.created_at} />}
                     detail={ev.body && <div className="prose"><Markdown text={ev.body} breaks /></div>}>{ev.heading}</EventLine>
        </div>
      )
    }
    const edit = editing === m.id && !!conversationId
    const before = (m.attachments ?? []).length > 0 && <Attached list={m.attachments!} />
    return (
      <div key={m.id} data-id={m.id} ref={arrive(m)} className="msg-yours">
        <Line t={t} m={m} mine sawTitle="" before={before || undefined} time={<Stamp at={m.created_at} />}>
          {edit ? <Editor conversationId={conversationId!} message={m} onClose={() => setEditing(null)} />
            : <div className="msg__text"><Markdown text={m.content} breaks /></div>}
        </Line>
        <Described attachments={m.attachments ?? []} />
      </div>
    )
  }

  function renderReply(seg: Extract<Segment, { kind: 'reply' }>) {
    const lastM = seg.msgs.at(-1)!
    const editM = [...seg.msgs].reverse().find(m => m.content.trim()) ?? lastM
    // the next step of this reply is on its way (Regenerate on a step, Continue): its dots here
    const waitsHere = joins && seg === segments.at(-1)
    const writingHere = waitsHere || seg.msgs.some(m => m.id === liveId)
    const calls = seg.msgs.flatMap(m => toolCalls[m.id] ?? [])
    // a step with words, calls or a call on its way draws; a step with none draws nothing
    const steps = seg.msgs.filter(m => m.content.trim() || switched[m.id] || m.id === liveId || forming.some(f => f.message_id === m.id)
                                       || (toolCalls[m.id] ?? []).length)
    // a reply stopped before it said anything: nothing to draw
    if (!steps.length) return null
    const reasoning = seg.msgs.map(m => m.reasoning).filter(r => r?.trim()).join('\n\n')
    // its thinking: the fold above its reply, open by the Appearance setting. While it
    // thinks with no words yet: one shimmering "Thinking".
    const thinkingNow = writingHere && live?.phase === 'thinking' && !lastM.content
    const at = seg.msgs[0]!.created_at
    const edit = replyEdit(editM)
    return (
      <div key={seg.msgs[0]!.id} data-id={seg.msgs[0]!.id} ref={arrive(seg.msgs[0]!, writingHere)} className="msg-agent">
        <Line t={t} m={lastM} editTarget={editM} steps={seg.msgs} calls={calls} sawTitle={sawTitle}
              writing={writingHere} thoughts={hide_thinking ? thoughtsOf(seg.msgs) : null}
              face={faceOf(writingHere)} time={<Stamp at={at} />}>
          {edit ? <Editor conversationId={conversationId!} message={editM} onClose={() => setEditing(null)} /> : (
            <ToolSheets calls={calls}><div className="reply">
              {!hide_thinking && reasoning && (
                <Fold key={String(collapse_thinking)} title={thoughtsTitle} icon={Brain} defaultOpen={!collapse_thinking}
                      remember={`thoughts:${seg.msgs[0]!.id}`}><Thoughts>{reasoning}</Thoughts></Fold>
              )}
              {steps.map(renderStep)}
              {/* where the work is now: after the steps and calls already done */}
              {thinkingNow && <EventLine quiet running className="thinking">Thinking</EventLine>}
              {waitsHere && <div className="step">{thinkingFirst ? <EventLine quiet running className="thinking">Thinking</EventLine> : <Status words={waiting} />}</div>}
              <ArtifactCards cards={artifactsOf(calls)} />
              <ShareCards cards={sharesOf(calls)} />
              <FileCards list={seg.msgs.flatMap(m => (m.attachments ?? []).filter(a => !a.batch_id && a.kind !== 'image' && a.kind !== 'audio'))} />
            </div></ToolSheets>
          )}
        </Line>
      </div>
    )

    // one step of its reply: what it says (at a steady pace), or the dots where it will
    // land; then the calls on their way and at work, its pictures
    function renderStep(m: Message) {
      const swap = switched[m.id]
      const isLive = m.id === liveId
      return (
        <div key={m.id} className="step">
          {swap && <EventLine quiet icon={Repeat} detail={swap.why || undefined}>Answered by {swap.model} instead of {swap.instead_of}</EventLine>}
          {/* one mark of work at a time: a call at work (its line, a picture on its way) says
              it, the dots or what holds the reply only when nothing else does */}
          {m.content ? <div className="msg__prose"><StreamText text={m.content} live={isLive && live?.phase !== 'done'} /></div>
            : isLive && !thinkingNow && !(toolCalls[m.id] ?? []).some(busy) && <Status words={waiting} />}
          {formingOf(m.id)}
          <ToolLines calls={toolCalls[m.id] ?? []} inline={!hide_tools} />
          {/* the pictures and sounds it sent you, where it sent them; files are cards under the
              reply (FileCards); what a batch made is in its gallery */}
          <Attached list={(m.attachments ?? []).filter(a => !a.batch_id && (a.kind === 'image' || a.kind === 'audio'))} />
        </div>
      )
    }
  }

  // a divider after the last message each summary covers
  // (a summary that ends on a tool result sits after the step that called the tool)
  const shownAt = new Map<string, string>()
  let lastShown: string | null = null
  for (const m of messages) {
    if (m.role !== 'tool') lastShown = m.id
    if (lastShown) shownAt.set(m.id, lastShown)
  }
  const summaryAfter = new Map<string, Compaction[]>()
  for (const c of compactions) {
    const at = shownAt.get(c.through_message_id)
    if (at) summaryAfter.set(at, [...(summaryAfter.get(at) ?? []), c])
  }
  const divider = (ids: string[]) => ids.flatMap(id => summaryAfter.get(id) ?? []).map(c => (
    <div key={c.id} className="msg-event">
      <EventLine quiet icon={Shrink} detail={c.text ? <p className="compaction__text">{c.text}</p> : undefined} detailTitle="Compacted">Compacted</EventLine>
    </div>
  ))
  const noticesAfter = (ids: string[]) => imageNotices.filter(n => ids.includes(n.after_message_id))
    .map((n, k) => <div key={`images-${n.after_message_id}-${k}`} className="msg-event"><EventLine quiet icon={ImageIcon}>{imageNoticeText(n)}</EventLine></div>)

  const bannersAfter = (ids: string[]) => banners.filter(b => b.message_id && ids.includes(b.message_id))
    .map(b => <Appear key={`guard-${b.id}`}><GuardBanner banner={b} user={user} /></Appear>)
  const asksAfter = (ids: string[]) => approvals.filter(a => a.message_id && ids.includes(a.message_id))
    .map(a => <Appear key={`ask-${a.id}`}><ApprovalCard ask={a} /></Appear>)

  // Where the next reply lands before it exists (your message sent, a turn queued or
  // getting ready): its face and the dots.
  const shownLive = live && visible.some(m => m.id === live.message_id && !m.meta.quiet)
  const ghost = (!!pending || running) && !shownLive
  // the server copy of your message is in: it stands in its place in the same frame. Its
  // id comes with the send's answer, which the socket often beats: until then, a message of
  // yours that was not here when you sent is it
  const before = useRef<{ of: Pending | null; ids: Set<string> }>({ of: null, ids: new Set() })
  if (pending && before.current.of !== pending && pending.intercomId === undefined) before.current = { of: pending, ids: new Set(messages.map(m => m.id)) }
  const landed = !!pending && (pending.intercomId !== undefined
    ? messages.some(m => m.intercom?.id === pending.intercomId)
    : messages.some(m => !before.current.ids.has(m.id) && m.role === 'user' && m.intercom?.from === 'user' && m.intercom.kind === 'message'))
  const thinkingFirst = running && live?.phase === 'thinking'
  // frozen or paused (the server's): its queued turn waits, it is not writing
  const held = !!hold && turn?.state === 'queued'
  // the hold came or went: the server's snapshot says again whether it keeps this one aside
  useServerEvents(ev => { if (conversationId && (ev.type === 'agent.hold' || ev.type === 'frozen.changed')) snapshotAgain(conversationId) })
  // the reply it writes joins the reply above (its last step answered again): it waits there
  const joins = ghost && !pending && !held && segments.at(-1)?.kind === 'reply'
  const ghostRow = (queued: boolean, key: string) => (
    <div key={key} className="msg-agent" data-key={LANDS} ref={watched ? riseIn : undefined}>
      <Said face={<span className="msg__face" aria-hidden><Portrait size="sm" speaking={!queued} away={queued} /></span>}>
        {queued ? <Status words={null} queued /> : thinkingFirst ? <EventLine quiet running className="thinking">Thinking</EventLine> : <Status words={waiting} />}
      </Said>
    </div>
  )
  // the turns waiting after the one running: "Queued", one line each
  const later = queue.filter(q => q.turn_id !== turn?.id)
  // what the live region says: what the screen shows
  const liveWords = held ? 'Queued' : pending || running ? (waiting ?? `${assistant} is writing.`) : endWords(turn, error, closed ? null : unanswered) ?? ''

  // Its rows glide to their new places and a row that goes fades where it was (useMove), as
  // a list's rows do: an edit opens or closes, a message goes, a row comes or goes. A reply
  // growing as it is written moves nothing; another conversation or another version (a
  // version, an edit saved, Regenerate) is another list. Where a reply lands never fades:
  // the reply takes its place.
  const box = useRef<HTMLDivElement>(null)
  const shape = [editing, running, ghost, later.length, pending && !landed, banners.length, approvals.length, ...visible.map(m => m.id)].join('|')
  useMove(box, shape, { leave: true, quiet: `${cidKey}|${swaps}`, keys: STAYS })

  return (
    <ToolRuns.Provider value={toolRuns}>
    <KeepPlace.Provider value={keep}>
    <div ref={box} className="transcript__inner is-transcript" data-cid={cidKey} data-watching={watched || undefined}>
      {segments.map(seg => {
        const ids = seg.kind === 'msg' ? [seg.m.id] : seg.msgs.map(m => m.id)
        return [renderSegment(seg), ...divider(ids), ...noticesAfter(ids), ...bannersAfter(ids), ...asksAfter(ids)]
      })}

      {pending && !landed && (
        <div className="msg-yours" ref={riseIn}>
          <Said mine before={pending.files.length > 0 ? <Attached list={pending.files} /> : undefined}>
            <div className="msg__text"><Markdown text={pending.text} breaks /></div>
          </Said>
        </div>
      )}

      {ghost && !joins && ghostRow(held, 'next')}
      {running && later.map(q => ghostRow(true, `q-${q.turn_id}`))}

      <div className="sr-only" aria-live="polite">{liveWords}</div>

      {!pending && conversationId && !closed && (
        <TurnEnd conversationId={conversationId} turn={turn} running={running} error={error}
                 unanswered={unanswered} onRetry={onRetry} />
      )}
      {note}
    </div>
    </KeepPlace.Provider>
    </ToolRuns.Provider>
  )
}

/** one message, the kit's Message with its actions (MessageActions): the versions, the
    row's buttons, the menu and what they open */
function Line({ t, m, editTarget = m, steps, calls, writing = false, thoughts = null, sawTitle, children, ...kit }: {
  t: T; m: Message; editTarget?: Message; steps?: Message[]; calls?: ToolCall[]; writing?: boolean
  thoughts?: { title: string; text: string } | null
  sawTitle: string
  children?: ReactNode
} & Omit<React.ComponentProps<typeof Said>, 'versions' | 'actions' | 'menu' | 'children'>) {
  const editing = t.editing === editTarget.id
  const a = useMessageActions({
    conversationId: t.cid, message: m, steps, calls, running: t.running, last: m.id === t.lastId, writing, turn: t.turn,
    onEdit: () => t.setEditing(editTarget.id), sawTitle, closed: t.closed, thoughts,
  })
  return (
    <>
      <Said {...kit} versions={editing ? undefined : a.versions} actions={editing ? undefined : a.actions}
            menu={editing ? undefined : a.menu} time={editing || writing ? undefined : kit.time}
            className={cx(editing && 'is-editing', kit.className)}>
        {children}
      </Said>
      {a.overlays}
    </>
  )
}

/* The files on a message: pictures, tracks, and other files to download */
export function Attached({ list }: { list: Attachment[] }) {
  if (!list.length) return null
  return <>
    {list.filter(a => a.kind === 'image').map(a => <YourPicture key={a.id} a={a} />)}
    {list.filter(a => a.kind === 'audio').map(a => (
      <div key={a.id} className="msg__audio">
        <span className="msg__audio-title">{a.filename}</span>
        <audio controls src={fileUrl(a)} preload="metadata" />
      </div>
    ))}
    {list.filter(a => a.kind !== 'image' && a.kind !== 'audio').map(a => <FileLine key={a.id} name={a.filename} a={a} />)}
  </>
}

/* A picture on a message: its shape before it loads; a click shows it big, titled by what it
   shows (its description) */
function YourPicture({ a }: { a: Attachment }) {
  return <Picture className="msg__picture" src={tileUrl(a, TILE)} full={fileUrl(a)} name={titleOf(a.description)}
                  ratio={a.width && a.height ? `${a.width} / ${a.height}` : '4 / 3'} />
}

/* Under your message, when the model could not see its images: one muted line, the
   description it got instead behind it. */
function Described({ attachments }: { attachments: Attachment[] }) {
  const described = attachments.filter(a => a.kind === 'image' && a.description)
  if (!described.length) return null
  return (
    <EventLine quiet icon={ImageIcon} className="image-note"
               detail={described.map(a => <p key={a.id}>{described.length > 1 && <b>{a.filename}: </b>}{a.description}</p>)}>
      {described.length === 1 ? 'Image described in words' : `${described.length} images described in words`}
    </EventLine>
  )
}

/* the files it sent you in this reply, each a card to download, under the reply */
function FileCards({ list }: { list: Attachment[] }) {
  if (!list.length) return null
  return (
    <div className="artcards">
      {list.map(a => (
        <a key={a.id} className="artcard" href={fileUrl(a, true)} download title={`Download ${a.filename}`}>
          <FileText size={ICON.lg} className="artcard__icon" aria-hidden />
          <span className="artcard__main">
            <span className="artcard__title">{a.filename}</span>
            <span className="artcard__sub">{bytes(a.bytes)}</span>
          </span>
          <Download size={ICON.md} aria-hidden />
        </a>
      ))}
    </div>
  )
}

function imageNoticeText(n: ImageNotice): string {
  return n.describer ? `${n.model} does not support image input, so it gets a text description of the earlier images.` : `${n.model} does not support image input and gets no earlier images.`
}


/* Rise in once (--dur, --ease, --rise); nothing travels with reduced motion. */
function riseIn(el: HTMLElement | null) {
  if (!el || reduced()) return
  const rise = getComputedStyle(document.documentElement).getPropertyValue('--rise').trim()
  el.animate([{ opacity: 0, transform: `translateY(${rise})` }, { opacity: 1, transform: 'none' }],
             { duration: ms('--dur'), easing: curve('--ease') })
}

/* Your message or its reply, edited in place; saved, it is a new version (yours is
   answered again; its own is not). */
function Editor(
  { conversationId, message, onClose }:
  { conversationId: string; message: Message; onClose: () => void },
) {
  const key = `edit:${message.id}`
  const [text, setText] = useState(() => getPref(key) ?? message.content)
  const [error, setError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    const t = setTimeout(() => setPref(key, text !== message.content ? text : null), 200)
    return () => clearTimeout(t)
  }, [text, key, message.content])

  const keep = useContext(KeepPlace)
  // focus without moving the transcript: its place is kept (KeepPlace)
  const box = useRef<HTMLTextAreaElement>(null)
  useEffect(() => { box.current?.focus({ preventScroll: true }) }, [])
  const save = async () => {
    if (!text.trim() || text === message.content) { onClose(); return }
    keep(message.id)
    setSaving(true); setError(null)
    try {
      await conversationApi.edit(conversationId, message.id, text)
    } catch (e) { setError(errorText(e)); setSaving(false); return }
    setPref(key, null)
    onClose()
  }

  return (
    <div className="msg__edit">
      <TextArea ref={box} rows={2} max={13} value={text} aria-label="Edit the message"
                onFocus={e => e.currentTarget.setSelectionRange(text.length, text.length)}
                onChange={e => setText(e.target.value)}
                onKeyDown={e => {
                  if (isSendKey(e)) { e.preventDefault(); void save() }
                  if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); onClose() }
                }} />
      <div className="msg__edit-row">
        {error && <InlineError message={error} compact />}
        <Button size="sm" variant="ghost" onClick={onClose}>Cancel</Button>
        <Button size="sm" variant="primary" loading={saving} onClick={() => void save()}>{message.role === 'user' ? 'Send' : 'Save'}</Button>
      </div>
    </div>
  )
}

/* While a conversation loads: its shape, a reply, yours, a reply; shown only after
   --dur-wait, so a quick load never flickers */
export function TranscriptLoading() {
  const face = <span className="msg__face" aria-hidden><Portrait size="sm" /></span>
  return (
    <div className="transcript__inner is-transcript transcript-loading" aria-busy>
      <div className="msg-agent"><Said face={face}><LoadingRow /></Said></div>
      <div className="msg-yours"><Said mine><LoadingRow inline /></Said></div>
      <div className="msg-agent"><Said face={face}><LoadingRow /></Said></div>
    </div>
  )
}
