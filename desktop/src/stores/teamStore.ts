/**
 * 多 Agent 视图状态 —— Zustand（按 sessionId 分桶隔离）
 *
 * 从编排类事件（agent_spawned / agent_status / mailbox_event / task_updated）
 * 归约出可视化所需的三种视图数据，且严格按 sessionId 隔离，避免多 Tab 并发时
 * 后台会话的事件污染当前正在查看的团队页。
 */

import { create } from 'zustand'
import { useSessionStore, type ChatItem } from './sessionStore'

export interface AgentNode {
  agentId: string
  name: string
  role?: string
  parentAgentId?: string
  status: string
  worktree?: string
  color?: string
  agentType: string
  teamName?: string
  parentToolUseId?: string
  detail?: string
  runKey?: string
}

export interface CommEntry {
  messageId: string
  from: string
  to: string
  type: string
  summary: string
  ts: number
}

export interface BoardTask {
  taskId: string
  subject: string
  status: string
  ownerId?: string
  blockedBy: string[]
}

export interface AgentChatItem {
  kind: 'user' | 'assistant_text' | 'tool_call' | 'tool_result'
  text?: string
  toolName?: string
  toolUseId?: string
  isError?: boolean
  input?: Record<string, unknown>
}

export interface AgentLiveState {
  phase?: string
  streamingText: string
  streamingThinking: number
  activeToolUseId?: string
  toolStartedAt: Record<string, number>
  toolPreviews: Record<string, string>
  updatedAt: number
}

export interface AgentActivityInput {
  agentId: string
  kind: 'phase' | 'text_delta' | 'thinking_delta' | 'tool_started' | 'tool_preview'
  phase?: string
  delta?: string
  toolUseId?: string
  input?: Record<string, unknown>
  preview?: string
  startedAt?: number
}

/** 一个成员可连续接单或被唤醒。卡片只订阅本次派发期间的记录。 */
export interface AgentRun {
  agent: AgentNode
  messages: AgentChatItem[]
}

export interface TeamBucket {
  runs: ReadonlyMap<string, AgentRun>
  agents: Record<string, AgentNode>
  comms: CommEntry[]
  tasks: Record<string, BoardTask>
  agentMessages: Record<string, AgentChatItem[]>
  liveByAgent: Record<string, AgentLiveState>
}

export const EMPTY_TEAM_BUCKET: TeamBucket = Object.freeze({
  runs: new Map(),
  agents: Object.freeze({}) as Record<string, AgentNode>,
  comms: Object.freeze([]) as unknown as CommEntry[],
  tasks: Object.freeze({}) as Record<string, BoardTask>,
  agentMessages: Object.freeze({}) as Record<string, AgentChatItem[]>,
  liveByAgent: Object.freeze({}) as Record<string, AgentLiveState>,
})

const EMPTY_AGENT_MESSAGES: AgentChatItem[] = []

function emptyLiveState(): AgentLiveState {
  return {
    streamingText: '',
    streamingThinking: 0,
    toolStartedAt: {},
    toolPreviews: {},
    updatedAt: Date.now(),
  }
}

export function agentRunForItem(bucket: TeamBucket, item: ChatItem): AgentRun | undefined {
  if (item.kind !== 'tool_call' || item.toolName !== 'Agent' || !item.toolUseId) return undefined
  return bucket.runs.get(`item:${item.id}`) ?? bucket.runs.get(`call:${item.toolUseId}`)
}

/** 折叠独立结果事件，按调用 ID 配对并保留未匹配的结果，追加消息不改变旧行的键。 */
export function agentChatItems(items: AgentChatItem[], live?: AgentLiveState): ChatItem[] {
  const pending = new Map<string, ChatItem>()
  const out: ChatItem[] = []
  for (const [index, message] of items.entries()) {
    const id = `agent-item-${index}`
    const { kind, toolUseId, text } = message
    if (kind === 'tool_result') {
      const call = toolUseId && pending.get(toolUseId)
      if (call && toolUseId) {
        call.result = { content: text ?? '', isError: !!message.isError }
        call.preview = undefined
        pending.delete(toolUseId)
      } else out.push({ id, kind: 'system', text })
      continue
    }
    if (kind === 'user') pending.clear()
    const row: ChatItem = {
      ...message,
      kind,
      id,
      ...(kind === 'tool_call' && toolUseId && live?.toolStartedAt[toolUseId] != null
        ? { startedAt: live.toolStartedAt[toolUseId] }
        : {}),
      ...(kind === 'tool_call' && toolUseId && live?.toolPreviews[toolUseId]
        ? { preview: live.toolPreviews[toolUseId] }
        : {}),
    }
    if (kind === 'tool_call' && toolUseId) pending.set(toolUseId, row)
    out.push(row)
  }
  return out
}

function newTeamBucket(): TeamBucket {
  return { runs: new Map(), agents: {}, comms: [], tasks: {}, agentMessages: {}, liveByAgent: {} }
}

interface TeamState {
  buckets: Record<string, TeamBucket>
  upsertAgent: (sessionId: string, a: Partial<AgentNode> & { agentId: string }) => void
  setAgentStatus: (sessionId: string, agentId: string, status: string, detail?: string) => void
  addComm: (sessionId: string, c: CommEntry) => void
  upsertTask: (sessionId: string, t: BoardTask) => void
  addAgentMessage: (sessionId: string, agentId: string, item: AgentChatItem) => void
  applyAgentActivity: (sessionId: string, act: AgentActivityInput) => void
  resetSession: (sessionId: string) => void
  removeSession: (sessionId: string) => void
  resetAll: () => void
}

export const useTeamStore = create<TeamState>((set, get) => {
  const updateBucket = (sessionId: string, fn: (b: TeamBucket) => TeamBucket) => {
    const cur = get().buckets[sessionId] ?? newTeamBucket()
    set(st => ({ buckets: { ...st.buckets, [sessionId]: fn(cur) } }))
  }

  return {
    buckets: {},

    upsertAgent: (sessionId, a) =>
      updateBucket(sessionId, b => {
        const prev = b.agents[a.agentId]
        const parent = a.parentToolUseId
        // 部分模型会在下一轮复用 call_0。优先锁定当前会话中实际的父工具行。
        let runKey = prev?.runKey
        if (parent) {
          runKey = `call:${parent}`
          const items = useSessionStore.getState().buckets[sessionId]?.items ?? []
          for (let i = items.length - 1; i >= 0; i--) {
            const item = items[i]!
            if (item.kind === 'tool_call' && item.toolName === 'Agent' && item.toolUseId === parent) {
              runKey = `item:${item.id}`
              break
            }
          }
        }
        if (parent && runKey && b.runs.has(runKey)) return b
        const agent: AgentNode = {
          agentId: a.agentId,
          name: a.name ?? prev?.name ?? a.agentId,
          role: a.role ?? prev?.role,
          parentAgentId: a.parentAgentId ?? prev?.parentAgentId,
          status: a.status ?? (parent ? 'pending' : prev?.status ?? 'pending'),
          worktree: a.worktree ?? prev?.worktree,
          color: a.color ?? prev?.color,
          agentType: a.agentType ?? prev?.agentType ?? 'general-purpose',
          teamName: a.teamName ?? prev?.teamName,
          parentToolUseId: parent ?? prev?.parentToolUseId,
          detail: parent ? undefined : prev?.detail,
          runKey,
        }
        const runs = parent && runKey ? new Map(b.runs).set(runKey, { agent, messages: [] }) : b.runs
        return { ...b, runs, agents: { ...b.agents, [a.agentId]: agent } }
      }),

    setAgentStatus: (sessionId, agentId, status, detail) =>
      updateBucket(sessionId, b => {
        const prev = b.agents[agentId]
        if (!prev) return b
        const key = prev.runKey
        const run = key && b.runs.get(key)
        const terminal = ['completed', 'failed', 'killed', 'idle'].includes(status)
        const agent = {
          ...prev, status,
          detail: detail ?? (status === prev.status ? prev.detail : undefined),
          runKey: terminal ? undefined : key,
        }
        // 终态后切断路由，后续自动唤醒和团队页跟进只写入完整历史，并清理瞬态流式缓存
        const runs = key && run ? new Map(b.runs).set(key, { ...run, agent }) : b.runs
        let liveByAgent = b.liveByAgent
        if (terminal && b.liveByAgent[agentId]) {
          const nextLive = { ...b.liveByAgent }
          delete nextLive[agentId]
          liveByAgent = nextLive
        }
        return { ...b, runs, liveByAgent, agents: { ...b.agents, [agentId]: agent } }
      }),

    addComm: (sessionId, c) => updateBucket(sessionId, b => ({ ...b, comms: [...b.comms, c] })),

    upsertTask: (sessionId, t) =>
      updateBucket(sessionId, b => ({ ...b, tasks: { ...b.tasks, [t.taskId]: t } })),

    addAgentMessage: (sessionId, agentId, item) =>
      updateBucket(sessionId, b => {
        const key = b.agents[agentId]?.runKey
        const run = key && b.runs.get(key)
        const runs = key && run
          ? new Map(b.runs).set(key, { ...run, messages: [...run.messages, item] })
          : b.runs
        const history = [...(b.agentMessages[agentId] ?? []), item]
        // 定稿正文或工具结果到达时清理对应的瞬态流式文本与输出预览
        let liveByAgent = b.liveByAgent
        const curLive = b.liveByAgent[agentId]
        if (curLive) {
          if (item.kind === 'assistant_text' || item.kind === 'tool_call') {
            if (curLive.streamingText || curLive.streamingThinking) {
              liveByAgent = {
                ...b.liveByAgent,
                [agentId]: { ...curLive, streamingText: '', streamingThinking: 0, updatedAt: Date.now() },
              }
            }
          } else if (item.kind === 'tool_result' && item.toolUseId && curLive.toolPreviews[item.toolUseId] !== undefined) {
            const nextPreviews = { ...curLive.toolPreviews }
            delete nextPreviews[item.toolUseId]
            liveByAgent = {
              ...b.liveByAgent,
              [agentId]: {
                ...curLive,
                toolPreviews: nextPreviews,
                activeToolUseId: curLive.activeToolUseId === item.toolUseId ? undefined : curLive.activeToolUseId,
                updatedAt: Date.now(),
              },
            }
          }
        }
        return { ...b, runs, liveByAgent, agentMessages: { ...b.agentMessages, [agentId]: history } }
      }),

    applyAgentActivity: (sessionId, act) =>
      updateBucket(sessionId, b => {
        const cur = b.liveByAgent[act.agentId] ?? emptyLiveState()
        const next: AgentLiveState = { ...cur, updatedAt: Date.now() }
        switch (act.kind) {
          case 'phase':
            next.phase = act.phase
            if (act.phase === 'done' || act.phase === 'failed' || act.phase === 'interrupted') {
              next.streamingText = ''
              next.streamingThinking = 0
              next.activeToolUseId = undefined
            }
            break
          case 'text_delta':
            if (act.delta) {
              next.phase = 'model_streaming'
              next.streamingText = (cur.streamingText + act.delta).slice(-16_000)
            }
            break
          case 'thinking_delta':
            if (act.delta) {
              next.phase = 'model_streaming'
              next.streamingThinking = cur.streamingThinking + act.delta.length
            }
            break
          case 'tool_started':
            if (act.toolUseId) {
              next.phase = 'dispatching_tools'
              next.activeToolUseId = act.toolUseId
              next.toolStartedAt = { ...cur.toolStartedAt, [act.toolUseId]: act.startedAt ?? Date.now() }
            }
            break
          case 'tool_preview':
            if (act.toolUseId && typeof act.preview === 'string') {
              next.phase = 'dispatching_tools'
              next.activeToolUseId = act.toolUseId
              next.toolPreviews = { ...cur.toolPreviews, [act.toolUseId]: act.preview }
            }
            break
        }
        return { ...b, liveByAgent: { ...b.liveByAgent, [act.agentId]: next } }
      }),

    resetSession: sessionId =>
      set(st => ({ buckets: { ...st.buckets, [sessionId]: newTeamBucket() } })),

    removeSession: sessionId =>
      set(st => {
        if (!(sessionId in st.buckets)) return st
        const buckets = { ...st.buckets }
        delete buckets[sessionId]
        return { buckets }
      }),

    resetAll: () => set({ buckets: {} }),
  }
})

/** 当前激活会话的团队桶 */
export function useActiveTeamBucket(): TeamBucket {
  const activeId = useSessionStore(s => s.activeId)
  return useTeamStore(s => (activeId ? s.buckets[activeId] : undefined) ?? EMPTY_TEAM_BUCKET)
}

export function useTeamAgents(): Record<string, AgentNode> {
  const activeId = useSessionStore(s => s.activeId)
  return useTeamStore(s => (activeId ? s.buckets[activeId]?.agents : undefined) ?? EMPTY_TEAM_BUCKET.agents)
}

export function useTeamComms(): CommEntry[] {
  const activeId = useSessionStore(s => s.activeId)
  return useTeamStore(s => (activeId ? s.buckets[activeId]?.comms : undefined) ?? EMPTY_TEAM_BUCKET.comms)
}

export function useTeamTasks(): Record<string, BoardTask> {
  const activeId = useSessionStore(s => s.activeId)
  return useTeamStore(s => (activeId ? s.buckets[activeId]?.tasks : undefined) ?? EMPTY_TEAM_BUCKET.tasks)
}

export function useTeamAgent(agentId: string): AgentNode | undefined {
  const activeId = useSessionStore(s => s.activeId)
  return useTeamStore(s => (activeId ? s.buckets[activeId]?.agents[agentId] : undefined))
}

export function useTeamAgentMessages(agentId: string): AgentChatItem[] {
  const activeId = useSessionStore(s => s.activeId)
  return useTeamStore(
    s => (activeId ? s.buckets[activeId]?.agentMessages[agentId] : undefined) ?? EMPTY_AGENT_MESSAGES,
  )
}

export function useTeamAgentLive(agentId: string): AgentLiveState | undefined {
  const activeId = useSessionStore(s => s.activeId)
  return useTeamStore(s => (activeId ? s.buckets[activeId]?.liveByAgent[agentId] : undefined))
}
