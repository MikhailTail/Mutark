/**
 * Swarm 视图状态 —— 按 sessionId 分桶（与 legacy teamStore 并列）
 *
 * 数据来源：
 *   - REST 快照（/api/swarm/:id）用于首次加载 / 重连 / view 更新
 *   - WS 增量（board_post / swarm_member / swarm_title / swarm_plan / swarm_view / swarm_channel）
 *
 * legacy 会话（mode='none'）复用本 store 只是为了让团队页统一入口；
 * 画布数据仍来自 teamStore。
 */

import { create } from 'zustand'
import { useSessionStore } from './sessionStore'

export type SwarmMemberState = 'waiting' | 'working' | 'stopped' | 'killed'

export interface SwarmMemberView {
  name: string
  role: string
  model: string
  state: SwarmMemberState
  wakeMode: 'mentions' | 'any'
  waitSince: number | null
  lastReadSeq: number
  lastPostSeq: number | null
  lastPostTime?: number | null
  unread: number
  addedBy?: string
  channels: string[]
  workspace?: { mode: string; path?: string; branch?: string }
  quotaBlocked?: boolean
  reason?: string
}

export interface SwarmBoardPost {
  seq: number
  agent: string
  text: string
  time: number
  kind?: string
  channel?: string
  control?: { op: string; channel?: string; topic?: string; member?: string; members?: string[] }
  mentions?: string[]
  mentionsAll?: boolean
  mentionsChannels?: string[]
}

export interface SwarmChannel {
  name: string
  topic?: string
  archived: boolean
  subscribers: string[]
}

export interface SwarmEdge {
  from: string
  to: string
  count: number
  lastSeq: number
}

export interface SwarmAttention {
  id: string
  kind: string
  severity: string
  title: string
  why: string
  detail?: string
  short?: { title: string; line: string }
  actions?: SwarmAction[]
  refs: Array<{ seq?: number; member?: string }>
  since?: number
}

export interface SwarmRef {
  seq?: number
  member?: string
}

export interface SwarmAction {
  type: 'open_conv' | 'board_post' | 'url' | 'file'
  target: string | number
  label: string
}

export interface SwarmViewItemBase {
  id: string
  title: string
  refs: SwarmRef[]
  actions?: SwarmAction[]
  short?: { title: string; line: string }
}

export interface SwarmViewFile {
  version: 1
  as_of_seq: number
  updated_at: string
  headline: string
  phase?: { label: string; index: number; total: number }
  goal?: { title: string; line: string }
  running_summary?: string
  attention?: Array<
    SwarmViewItemBase & {
      kind: string
      severity: string
      why: string
      refs: SwarmRef[]
    }
  >
  workstreams?: Array<
    SwarmViewItemBase & {
      owners: string[]
      state: string
      note?: string
      progress?: { done: number; total: number }
    }
  >
  milestones?: Array<{ id: string; text: string; refs: SwarmRef[] }>
  risks?: Array<{ id: string; text: string; refs: SwarmRef[] }>
  threads?: Array<{
    id: string
    title: string
    goal: string
    now?: string
    workstreams: string[]
    attention: string[]
  }>
  reel?: { frames: Array<{ path: string; seq: number; caption: string }> }
  now?: Record<string, string>
  feedback_ack?: { through_seq: number; text: string }
}

export interface SwarmPlanFile {
  goal?: { title: string; line: string }
  tasks?: Record<string, string>
  threads?: Array<{ id: string; title: string; goal: string; tasks: string[] }>
  updatedAt?: string
}

export interface SwarmSnapshot {
  mode: 'none' | 'swarm'
  sessionId: string
  restored?: boolean
  title: string
  headSeq: number
  asOf: string
  coordinator: SwarmMemberView
  members: SwarmMemberView[]
  messages: SwarmBoardPost[]
  channels: SwarmChannel[]
  edges: SwarmEdge[]
  plan: SwarmPlanFile | null
  view: SwarmViewFile | null
  viewSource: 'file' | 'runtime'
  viewStale: boolean
  viewError?: string
  hasViewHtml?: boolean
  allowedFiles: string[]
  systemAttention: SwarmAttention[]
  narratorState: string
}

export interface SwarmFilters {
  channel: string
  member: string
  q: string
  kind: string
}

export interface SwarmBucket {
  loaded: boolean
  mode: 'unknown' | 'none' | 'swarm'
  title: string
  headSeq: number
  asOf: string
  coordinator: SwarmMemberView | null
  members: Record<string, SwarmMemberView>
  messages: SwarmBoardPost[]
  channels: SwarmChannel[]
  edges: SwarmEdge[]
  plan: SwarmPlanFile | null
  view: SwarmViewFile | null
  viewSource: 'file' | 'runtime'
  viewStale: boolean
  viewError?: string
  hasViewHtml: boolean
  allowedFiles: string[]
  systemAttention: SwarmAttention[]
  narratorState: string
  memberMessages: Record<string, Array<Record<string, unknown>>>
  /** view.json 更新计数：UI 据此重新拉全量快照 */
  viewVersion: number
  unreadDividerSeq: number | null
  tab: 'overview' | 'board' | 'members' | 'graph' | 'raw' | null
  filters: SwarmFilters
}

export const EMPTY_SWARM_BUCKET: SwarmBucket = Object.freeze({
  loaded: false,
  mode: 'unknown',
  title: '',
  headSeq: 0,
  asOf: '',
  coordinator: null,
  members: Object.freeze({}) as Record<string, SwarmMemberView>,
  messages: Object.freeze([]) as unknown as SwarmBoardPost[],
  channels: Object.freeze([]) as unknown as SwarmChannel[],
  edges: Object.freeze([]) as unknown as SwarmEdge[],
  plan: null,
  view: null,
  viewSource: 'runtime',
  viewStale: false,
  hasViewHtml: false,
  allowedFiles: Object.freeze([]) as unknown as string[],
  systemAttention: Object.freeze([]) as unknown as SwarmAttention[],
  narratorState: 'absent',
  memberMessages: Object.freeze({}) as Record<string, Array<Record<string, unknown>>>,
  viewVersion: 0,
  unreadDividerSeq: null,
  tab: null,
  filters: Object.freeze({ channel: 'all', member: 'all', q: '', kind: 'all' }),
})

function newBucket(): SwarmBucket {
  return {
    loaded: false,
    mode: 'unknown',
    title: '',
    headSeq: 0,
    asOf: '',
    coordinator: null,
    members: {},
    messages: [],
    channels: [],
    edges: [],
    plan: null,
    view: null,
    viewSource: 'runtime',
    viewStale: false,
    hasViewHtml: false,
    allowedFiles: [],
    systemAttention: [],
    narratorState: 'absent',
    memberMessages: {},
    viewVersion: 0,
    unreadDividerSeq: null,
    tab: null,
    filters: { channel: 'all', member: 'all', q: '', kind: 'all' },
  }
}

interface SwarmState {
  buckets: Record<string, SwarmBucket>
  applySnapshot: (sessionId: string, snap: SwarmSnapshot, opts?: { reset?: boolean }) => void
  applyBoardPost: (sessionId: string, p: SwarmBoardPost) => void
  mergeMessages: (sessionId: string, posts: SwarmBoardPost[]) => void
  upsertMember: (sessionId: string, p: Partial<SwarmMemberView> & { name: string }) => void
  setCoordinator: (sessionId: string, p: Partial<SwarmMemberView> & { name: 'coordinator' }) => void
  setTitle: (sessionId: string, title: string) => void
  applyPlan: (sessionId: string, plan: SwarmPlanFile | null) => void
  bumpView: (sessionId: string) => void
  applyChannels: (sessionId: string) => void
  setMode: (sessionId: string, mode: 'unknown' | 'none' | 'swarm') => void
  addMemberMessage: (sessionId: string, agentId: string, item: Record<string, unknown>) => void
  setTab: (sessionId: string, tab: SwarmBucket['tab']) => void
  setFilter: (sessionId: string, patch: Partial<SwarmFilters>) => void
  markRead: (sessionId: string, seq: number) => void
  resetSession: (sessionId: string) => void
  removeSession: (sessionId: string) => void
  resetAll: () => void
}

export const useSwarmStore = create<SwarmState>((set, get) => {
  const updateBucket = (sessionId: string, fn: (b: SwarmBucket) => SwarmBucket) => {
    set(state => {
      const cur = state.buckets[sessionId] ?? newBucket()
      return { buckets: { ...state.buckets, [sessionId]: fn(cur) } }
    })
  }

  return {
    buckets: {},
    applySnapshot: (sessionId, snap, opts) =>
      updateBucket(sessionId, b => {
        const prevMessages = opts?.reset ? [] : b.messages
        const merged = mergeMessages(prevMessages, snap.messages)
        return {
          ...b,
          loaded: true,
          mode: snap.mode,
          title: snap.title,
          headSeq: Math.max(b.headSeq, snap.headSeq),
          asOf: snap.asOf,
          coordinator: snap.coordinator,
          members: Object.fromEntries(snap.members.map(m => [m.name, m])),
          messages: merged,
          channels: snap.channels,
          edges: snap.edges,
          plan: snap.plan,
          view: snap.view,
          viewSource: snap.viewSource,
          viewStale: snap.viewStale,
          viewError: snap.viewError,
          hasViewHtml: snap.hasViewHtml ?? false,
          allowedFiles: snap.allowedFiles,
          systemAttention: snap.systemAttention,
          narratorState: snap.narratorState,
          unreadDividerSeq:
            b.unreadDividerSeq ?? snap.coordinator?.lastReadSeq ?? null,
        }
      }),
    applyBoardPost: (sessionId, p) =>
      updateBucket(sessionId, b => {
        if (b.messages.some(m => m.seq === p.seq)) return b
        const messages = [...b.messages, p].sort((a, c) => a.seq - c.seq).slice(-1000)
        return { ...b, messages, headSeq: Math.max(b.headSeq, p.seq) }
      }),
    mergeMessages: (sessionId, posts) =>
      updateBucket(sessionId, b => ({ ...b, messages: mergeMessages(b.messages, posts) })),
    upsertMember: (sessionId, p) =>
      updateBucket(sessionId, b => ({
        ...b,
        members: { ...b.members, [p.name]: { ...(b.members[p.name] ?? ({} as SwarmMemberView)), ...p } as SwarmMemberView },
      })),
    setCoordinator: (sessionId, p) =>
      updateBucket(sessionId, b => ({
        ...b,
        coordinator: { ...(b.coordinator ?? ({} as SwarmMemberView)), ...p } as SwarmMemberView,
      })),
    setTitle: (sessionId, title) => updateBucket(sessionId, b => ({ ...b, title })),
    applyPlan: (sessionId, plan) => updateBucket(sessionId, b => ({ ...b, plan })),
    bumpView: (sessionId) =>
      updateBucket(sessionId, b => ({ ...b, viewVersion: b.viewVersion + 1, viewStale: true })),
    applyChannels: (sessionId) =>
      updateBucket(sessionId, b => ({ ...b })),
    setMode: (sessionId, mode) => updateBucket(sessionId, b => ({ ...b, mode })),
    addMemberMessage: (sessionId, agentId, item) =>
      updateBucket(sessionId, b => {
        const cur = b.memberMessages[agentId] ?? []
        return { ...b, memberMessages: { ...b.memberMessages, [agentId]: [...cur, item].slice(-500) } }
      }),
    setTab: (sessionId, tab) => updateBucket(sessionId, b => ({ ...b, tab })),
    setFilter: (sessionId, patch) =>
      updateBucket(sessionId, b => ({ ...b, filters: { ...b.filters, ...patch } })),
    markRead: (sessionId, seq) =>
      updateBucket(sessionId, b => ({ ...b, unreadDividerSeq: seq })),
    resetSession: (sessionId) => set(state => ({ buckets: { ...state.buckets, [sessionId]: newBucket() } })),
    removeSession: (sessionId) =>
      set(state => {
        const next = { ...state.buckets }
        delete next[sessionId]
        return { buckets: next }
      }),
    resetAll: () => set({ buckets: {} }),
  }
})

function mergeMessages(prev: SwarmBoardPost[], incoming: SwarmBoardPost[]): SwarmBoardPost[] {
  const map = new Map<number, SwarmBoardPost>()
  for (const m of prev) map.set(m.seq, m)
  for (const m of incoming) map.set(m.seq, m)
  return [...map.values()].sort((a, b) => a.seq - b.seq).slice(-1000)
}

export function useSwarmBucket(): SwarmBucket {
  const activeId = useSessionStore(s => s.activeId)
  return useSwarmStore(s => (activeId ? s.buckets[activeId] : undefined) ?? EMPTY_SWARM_BUCKET)
}

export function useSwarmMode(): 'unknown' | 'none' | 'swarm' {
  return useSwarmBucket().mode
}

export function useSwarmMembers(): SwarmMemberView[] {
  const b = useSwarmBucket()
  return Object.values(b.members)
}

export function useSwarmTab(): SwarmBucket['tab'] {
  const b = useSwarmBucket()
  return b.tab ?? (b.mode === 'swarm' ? 'overview' : 'graph')
}
