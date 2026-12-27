/* Waiting for you: split inbox with a searchable, filterable list on the left and the
   open item's live conversation or thread beside it on the right.
   URL: /waiting, /waiting/{approval,mission,thread,login}/<id>. */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  ArrowUpRight, Check, CheckCheck, CircleCheck, CircleStop, Flag, Hand, Mail, Plug, SearchX, X,
  type LucideIcon,
} from 'lucide-react'
import { ApprovalCard } from '../components/ApprovalCard'
import { InlineMarkdown, Markdown } from '../components/Markdown'
import { StopMission } from '../components/MissionAsk'
import { Talk } from '../components/Talk'
import { conversationApi } from '../lib/api'
import { fullDate, listTime } from '../lib/format'
import { intercomApi } from '../lib/intercom'
import { missionsApi } from '../lib/missions'
import { useName } from '../lib/name'
import { format, useNav, type Route } from '../lib/nav'
import { settingsApi, type Approval } from '../lib/settingsApi'
import { useAction } from '../lib/useAction'
import { useConversation } from '../lib/useConversation'
import { useWaits, type ApprovalWait, type MissionWait, type Wait } from '../lib/waits'
import {
  Button, EmptyState, GroupHead, InlineError, ListRow, Loaded, Place, PlaceHead,
  Section, Segmented, StateWord, VirtualList, useContextMenu, useNarrow,
  type Crumb, type MenuItem,
} from '../ui'
import { ThreadPage } from './Intercom'
import './Waiting.css'

const KIND_ICON: Record<Wait['kind'], LucideIcon> = {
  approval: Hand, mission: Flag, login: Plug, thread: Mail,
}

type Row = { type: 'group'; key: string; w: Wait } | { type: 'item'; key: string; w: Wait }

function waitKey(w: Wait): string {
  return w.kind === 'approval' ? `approval:${w.approval.id}` : `${w.kind}:${w.id}`
}

function waitRoute(w: Wait): Extract<Route, { section: 'waiting' }> {
  if (w.kind === 'approval') return { section: 'waiting', approval: w.approval.id }
  if (w.kind === 'mission') return { section: 'waiting', mission: w.id }
  if (w.kind === 'thread') return { section: 'waiting', thread: Number(w.id) }
  return { section: 'waiting', login: w.id }
}

function routeKey(r: Extract<Route, { section: 'waiting' }>): string | null {
  if (r.approval) return `approval:${r.approval}`
  if (r.mission) return `mission:${r.mission}`
  if (r.thread) return `thread:${r.thread}`
  if (r.login) return `login:${r.login}`
  return null
}

function matchesQuery(w: Wait, q: string): boolean {
  if (!q) return true
  if (w.kind === 'approval') {
    const a = w.approval
    return [a.title, a.where ?? '', a.detail?.title ?? '', a.detail?.text ?? '',
            ...a.facts.flatMap(f => [f.label, f.value])].some(s => s.toLowerCase().includes(q))
  }
  if (w.kind === 'mission') {
    return [w.title, w.why, w.text, w.line, w.origin?.name ?? ''].some(s => s.toLowerCase().includes(q))
  }
  if (w.kind === 'thread') {
    return [w.title, w.from, w.line].some(s => s.toLowerCase().includes(q))
  }
  return [w.title, w.line].some(s => s.toLowerCase().includes(q))
}

function cidFromLink(link: string | null | undefined): string | null {
  if (!link) return null
  const m = /^\/(?:chat|mission|routines\/[^/]+\/task)\/([^/?#]+)/.exec(link)
  return m ? decodeURIComponent(m[1]!) : null
}

function openLabelFor(link: string | null | undefined): string {
  if (!link) return 'Open'
  if (link.startsWith('/mission/')) return 'Open mission'
  if (link.startsWith('/settings')) return 'Open Settings'
  if (link.startsWith('/chat/')) return 'Open chat'
  return 'Open'
}

export function Waiting({ active }: { active: boolean }) {
  const nav = useNav()
  const narrow = useNarrow()
  const ctx = useContextMenu()
  const waits = useWaits()
  const items = useMemo(() => waits.data?.items ?? [], [waits.data])

  const last = useRef<Extract<Route, { section: 'waiting' }>>({ section: 'waiting' })
  if (nav.route.section === 'waiting') last.current = nav.route
  const namedKey = routeKey(last.current)

  const [q, setQ] = useState('')
  const [group, setGroup] = useState('all')
  const [drawerOpen, setDrawerOpen] = useState(false)

  const presentGroups = useMemo(() => [...new Set(items.map(w => w.group))], [items])
  const effectiveGroup = group === 'all' || presentGroups.includes(group) ? group : 'all'

  const needle = q.trim().toLowerCase()
  const filtered = useMemo(
    () => items.filter(w => (effectiveGroup === 'all' || w.group === effectiveGroup) && matchesQuery(w, needle)),
    [items, effectiveGroup, needle],
  )

  const selected = useMemo(() => {
    if (namedKey) return items.find(w => waitKey(w) === namedKey)
    return narrow ? undefined : (filtered[0] ?? items[0])
  }, [namedKey, items, narrow, filtered])

  // Remember the next item in line so answering the open item advances smoothly in place
  const nextNeighbor = useRef<string | null>(null)
  useEffect(() => {
    if (!selected) return
    const key = waitKey(selected)
    const list = filtered.some(w => waitKey(w) === key) ? filtered : items
    const idx = list.findIndex(w => waitKey(w) === key)
    if (idx >= 0) {
      const neighbor = list[idx + 1] ?? list[idx - 1]
      nextNeighbor.current = neighbor ? waitKey(neighbor) : null
    }
  }, [selected, filtered, items])

  const missingNamed = active && !!waits.data && !!namedKey && !items.some(w => waitKey(w) === namedKey)
  useEffect(() => {
    if (!missingNamed) return
    if (narrow || items.length === 0) {
      nav.go({ section: 'waiting' }, { replace: true })
      return
    }
    const next = (nextNeighbor.current && items.find(w => waitKey(w) === nextNeighbor.current))
      ?? filtered[0] ?? items[0]
    nav.go(next ? waitRoute(next) : { section: 'waiting' }, { replace: true })
  }, [missingNamed, narrow, items, filtered, nav])

  const missionUnreadIds = useMemo(
    () => items.flatMap(w => (w.kind === 'mission' ? w.asked : [])),
    [items],
  )
  const hasThreads = items.some(w => w.kind === 'thread')
  const dismissAll = useAction(() => intercomApi.readAll())
  const dismissMissionUnread = useAction(() => intercomApi.read(missionUnreadIds))
  const actItem = useAction(async (fn: () => Promise<unknown>) => { await fn() })

  const selectItem = useCallback((w: Wait) => (e: React.MouseEvent) => {
    e.preventDefault()
    setDrawerOpen(false)
    nav.go(waitRoute(w))
  }, [nav])

  const menuFor = (w: Wait): MenuItem[] => {
    if (w.kind === 'approval') {
      return [
        { label: 'Approve', icon: Check, onSelect: () => void actItem.run(() => settingsApi.answerApproval(w.approval.id, true)) },
        { label: 'Deny', icon: X, onSelect: () => void actItem.run(() => settingsApi.answerApproval(w.approval.id, false)) },
        ...(w.approval.link ? [{ label: openLabelFor(w.approval.link), icon: ArrowUpRight, onSelect: () => nav.goPath(w.approval.link!) }] : []),
      ]
    }
    if (w.kind === 'mission') {
      return [
        ...(w.open ? [{ label: 'Mark as done', icon: CircleCheck, onSelect: () => void actItem.run(() => missionsApi.done(w.id)) }] : []),
        ...(w.asked.length > 0 ? [{ label: 'Dismiss', icon: CheckCheck, onSelect: () => void actItem.run(() => intercomApi.read(w.asked)) }] : []),
        ...(w.home ? [{ label: 'Open mission', icon: Flag, onSelect: () => nav.goPath(w.home!) }] : []),
      ]
    }
    if (w.kind === 'thread') {
      return [
        { label: 'Dismiss', icon: CheckCheck, onSelect: () => void actItem.run(() => intercomApi.dismiss(Number(w.id))) },
        { label: 'Open', icon: ArrowUpRight, onSelect: () => nav.go({ section: 'intercom', thread: Number(w.id) }) },
      ]
    }
    return [
      { label: 'Open Settings', icon: ArrowUpRight, onSelect: () => nav.goPath(w.link) },
    ]
  }

  const rows: Row[] = useMemo(() => filtered.flatMap((w, i) => {
    const item: Row = { type: 'item', key: waitKey(w), w }
    return w.group !== filtered[i - 1]?.group ? [{ type: 'group', key: `g:${w.group}`, w }, item] : [item]
  }), [filtered])

  const error = dismissAll.error ?? dismissMissionUnread.error ?? actItem.error
  const selectedKey = selected ? waitKey(selected) : null
  const toList = (e?: React.MouseEvent) => { e?.preventDefault(); nav.go({ section: 'waiting' }) }
  const crumbs: Crumb[] | undefined = narrow ? [{ label: 'Waiting for you', href: '/waiting', onClick: toList }] : undefined

  const sideHead = (
    <PlaceHead search={items.length > 0 ? { value: q, onChange: setQ, placeholder: 'Search' } : undefined}
               more={hasThreads || missionUnreadIds.length > 0
                 ? [{ label: 'Dismiss all', icon: CheckCheck, onSelect: () => void dismissAll.run() }] : []} />
  )

  const sideBody = (
    <>
      {presentGroups.length > 1 && (
        <div className="waiting-side__bar">
          <Segmented label="Show" value={effectiveGroup} onChange={setGroup}
                     options={[{ value: 'all', label: 'All' }, ...presentGroups.map(g => ({ value: g, label: g }))]} />
        </div>
      )}
      {error && <div className="waiting-side__note"><InlineError compact message={error} /></div>}
      <Loaded res={waits} icon={Hand} label="Loading what waits for you"
              empty={items.length === 0 ? { icon: Hand, title: 'Nothing is waiting for you' }
                : rows.length === 0 ? {
                  icon: SearchX, title: 'No items match',
                  action: q ? <Button onClick={() => setQ('')}>Clear search</Button> : undefined,
                } : false}>
        {() => (
          <VirtualList items={rows} getKey={r => r.key} label="Waiting for you"
                       resetOn={`${effectiveGroup}|${needle}`}
                       estimate={i => (rows[i]!.type === 'group' ? 48 : 88)}
                       renderRow={r => r.type === 'group' ? (
                         <GroupHead icon={KIND_ICON[r.w.kind]} title={r.w.group}
                                    menu={r.w.kind === 'thread'
                                      ? [{ label: 'Dismiss all', icon: CheckCheck, onSelect: () => void dismissAll.run() }]
                                      : r.w.kind === 'mission' && missionUnreadIds.length > 0
                                        ? [{ label: 'Dismiss all', icon: CheckCheck, onSelect: () => void dismissMissionUnread.run() }]
                                        : undefined} />
                       ) : (
                         <QueueRow w={r.w} selected={waitKey(r.w) === selectedKey}
                                   onSelect={selectItem(r.w)} menu={menuFor(r.w)} onMenu={ctx.open} />
                       )} />
        )}
      </Loaded>
      {ctx.menu}
    </>
  )

  return (
    <Place title="Waiting for you" fold="waiting" className="waiting-place"
           open={drawerOpen} onOpen={setDrawerOpen} head={sideHead} side={sideBody}>
      {narrow && !namedKey ? (
        <div className="waiting-mobile">
          {sideHead}
          <div className="place-side__body">{sideBody}</div>
        </div>
      ) : selected ? (
        <OpenedPane key={waitKey(selected)} w={selected} active={active} crumbs={crumbs} />
      ) : (
        <div className="waiting-empty">
          <PlaceHead level={1} />
          <div className="waiting-empty__body">
            <EmptyState icon={Hand} title="Nothing is waiting for you" />
          </div>
        </div>
      )}
    </Place>
  )
}

function QueueRow({ w, selected, onSelect, menu, onMenu }: {
  w: Wait
  selected: boolean
  onSelect: (e: React.MouseEvent) => void
  menu: MenuItem[]
  onMenu: (e: React.MouseEvent, items: MenuItem[], label?: string) => void
}) {
  const href = format(waitRoute(w))
  if (w.kind === 'approval') {
    const a = w.approval
    const summary = a.facts.map(f => `${f.label}: ${f.value}`).join(', ')
    return (
      <ListRow density="lg" icon={Hand} title={a.title} tooltip={a.title}
               subtitle={a.where ?? undefined}
               body={summary || undefined}
               href={href} onClick={onSelect} selected={selected}
               onContextMenu={e => onMenu(e, menu, a.title)} menu={menu} />
    )
  }
  const from = w.kind === 'thread' ? w.from : w.kind === 'mission' ? w.origin?.name : undefined
  const at = w.kind === 'login' ? undefined : w.at
  const line = w.kind === 'mission' ? (w.why || w.line) : w.line
  return (
    <ListRow density="lg" icon={KIND_ICON[w.kind]} title={w.title} tooltip={w.title}
             subtitle={from && from !== w.title ? from : undefined}
             cell={w.kind === 'mission' && !w.open ? <StateWord>Done</StateWord> : undefined}
             body={line ? <InlineMarkdown text={line} /> : undefined}
             meta={at && <span title={fullDate(at)}>{listTime(at)}</span>}
             href={href} onClick={onSelect} selected={selected}
             onContextMenu={e => onMenu(e, menu, w.title)} menu={menu} />
  )
}

function OpenedPane({ w, active, crumbs }: { w: Wait; active: boolean; crumbs?: Crumb[] }) {
  if (w.kind === 'thread') return <ThreadPage id={Number(w.id)} crumbs={crumbs ?? []} />
  if (w.kind === 'mission') return <MissionSplit w={w} active={active} crumbs={crumbs} />
  if (w.kind === 'approval') return <ApprovalSplit w={w} active={active} crumbs={crumbs} />
  return <LoginSplit w={w} crumbs={crumbs} />
}

function MissionSplit({ w, active, crumbs }: { w: MissionWait; active: boolean; crumbs?: Crumb[] }) {
  const nav = useNav()
  const [stopping, setStopping] = useState(false)
  const done = useAction(() => missionsApi.done(w.id))
  const dismiss = useAction(() => intercomApi.read(w.asked))
  const error = done.error ?? dismiss.error
  const go = (link: string) => (e: React.MouseEvent) => { e.preventDefault(); nav.goPath(link) }
  return (
    <div className="waiting-pane">
      <PlaceHead level={1} title={w.title} titleAttr={w.title} crumbs={crumbs}
                 detail={!w.open ? <StateWord>Done</StateWord> : undefined}
                 actions={<>
                   {w.open && (
                     <Button variant="primary" icon={CircleCheck} loading={done.busy} onClick={() => void done.run()}>
                       Mark as done
                     </Button>
                   )}
                   {w.open && <Button icon={CircleStop} onClick={() => setStopping(true)}>Stop</Button>}
                   {w.asked.length > 0 && (
                     <Button variant={!w.open ? 'primary' : 'secondary'} icon={CheckCheck}
                             loading={dismiss.busy} onClick={() => void dismiss.run()}>
                       Dismiss
                     </Button>
                   )}
                   {w.home && <Button icon={Flag} href={w.home} onClick={go(w.home)}>Open mission</Button>}
                 </>} />
      {error && <div className="list-page__note"><InlineError compact message={error} /></div>}
      {w.why && (
        <div className="waiting-why">
          <div className="prose"><Markdown text={w.why} /></div>
        </div>
      )}
      <div className="waiting-chat">
        <MissionChat cid={w.id} title={w.title} asked={w.asked} active={active} />
      </div>
      {stopping && <StopMission cid={w.id} name={w.title} onClose={() => setStopping(false)} />}
    </div>
  )
}

function MissionChat({ cid, title, asked, active }: {
  cid: string; title: string; asked: number[]; active: boolean
}) {
  const convo = useConversation(cid)
  const agentName = useName()
  const name = convo.conversation?.agent_name ?? agentName
  const send = useCallback(async (text: string, attachments: string[]) => {
    const r = await conversationApi.send(cid, text, attachments)
    if (asked.length > 0) void intercomApi.read(asked)
    return r
  }, [cid, asked])
  return (
    <Talk cid={cid} convo={convo} active={active} name={name} user=""
          placeholder={`Reply to ${title}`} send={send} closed={null} />
  )
}

function ApprovalSplit({ w, active, crumbs }: { w: ApprovalWait; active: boolean; crumbs?: Crumb[] }) {
  const nav = useNav()
  const ask = w.approval
  const cid = w.conversation || cidFromLink(ask.link)
  const answer = useAction((ok: boolean) => settingsApi.answerApproval(ask.id, ok))
  const go = (link: string) => (e: React.MouseEvent) => { e.preventDefault(); nav.goPath(link) }
  const openLabel = openLabelFor(ask.link)
  const title = ask.where || ask.title
  return (
    <div className="waiting-pane">
      <PlaceHead level={1} title={title} titleAttr={title} crumbs={crumbs}
                 actions={<>
                   <Button variant="primary" icon={Check} loading={answer.busy} onClick={() => void answer.run(true)}>
                     Approve
                   </Button>
                   <Button disabled={answer.busy} onClick={() => void answer.run(false)}>Deny</Button>
                   {ask.link && (
                     <Button icon={ArrowUpRight} href={ask.link} onClick={go(ask.link)}>{openLabel}</Button>
                   )}
                 </>} />
      {answer.error && <div className="list-page__note"><InlineError compact message={answer.error} /></div>}
      {cid ? (
        <div className="waiting-chat">
          <ApprovalChat cid={cid} ask={ask} active={active} />
        </div>
      ) : (
        <div className="page">
          <div className="page__col page__col--wide">
            <ApprovalCard ask={ask} alone onOpen={nav.goPath} />
          </div>
        </div>
      )}
    </div>
  )
}

function ApprovalChat({ cid, ask, active }: { cid: string; ask: Approval; active: boolean }) {
  const convo = useConversation(cid)
  const agentName = useName()
  const name = convo.conversation?.agent_name ?? agentName
  const shownInTranscript = useMemo(
    () => !!ask.message_id && convo.messages.some(m => m.id === ask.message_id)
          && convo.approvals.some(a => a.id === ask.id),
    [ask.id, ask.message_id, convo.messages, convo.approvals],
  )
  return (
    <Talk cid={cid} convo={convo} active={active} name={name} user=""
          send={(text, attachments) => conversationApi.send(cid, text, attachments)}
          closed={null}
          notices={!shownInTranscript && (
            <div className="waiting-ask-notice">
              <ApprovalCard ask={ask} alone />
            </div>
          )} />
  )
}

function LoginSplit({ w, crumbs }: { w: Extract<Wait, { kind: 'login' }>; crumbs?: Crumb[] }) {
  const nav = useNav()
  const go = (link: string) => (e: React.MouseEvent) => { e.preventDefault(); nav.goPath(link) }
  return (
    <div className="waiting-pane">
      <PlaceHead level={1} title={w.title} titleAttr={w.title} crumbs={crumbs}
                 actions={<Button variant="primary" icon={ArrowUpRight} href={w.link} onClick={go(w.link)}>Open Settings</Button>} />
      <div className="page">
        <div className="page__col">
          <Section>
            <p className="waiting-login__text">{w.line}</p>
          </Section>
        </div>
      </div>
    </div>
  )
}
