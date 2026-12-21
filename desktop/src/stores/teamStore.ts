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
}

export const EMPTY_TEAM_BUCKET: TeamBucket = Object.freeze({
  runs: new Map(),
  agents: Object.freeze({}) as Record<string, AgentNode>,
  comms: Object.freeze([]) as unknown as CommEntry[],
  tasks: Object.freeze({}) as Record<string, BoardTask>,
  agentMessages: Object.freeze({}) as Record<string, AgentChatItem[]>,
})

const EMPTY_AGENT_MESSAGES: AgentChatItem[] = []

export function agentRunForItem(bucket: TeamBucket, item: ChatItem): AgentRun | undefined {
  if (item.kind !== 'tool_call' || item.toolName !== 'Agent' || !item.toolUseId) return undefined
  return bucket.runs.get(`item:${item.id}`) ?? bucket.runs.get(`call:${item.toolUseId}`)
}

/** 折叠独立结果事件，按调用 ID 配对并保留未匹配的结果，追加消息不改变旧行的键。 */
export function agentChatItems(items: AgentChatItem[]): ChatItem[] {
  const pending = new Map<string, ChatItem>()
  const out: ChatItem[] = []
  for (const [index, message] of items.entries()) {
    const id = `agent-item-${index}`
    const { kind, toolUseId, text } = message
    if (kind === 'tool_result') {
      const call = toolUseId && pending.get(toolUseId)
      if (call && toolUseId) {
        call.result = { content: text ?? '', isError: !!message.isError }
        pending.delete(toolUseId)
      } else out.push({ id, kind: 'system', text })
      continue
    }
    if (kind === 'user') pending.clear()
    const row: ChatItem = { ...message, kind, id }
    if (kind === 'tool_call' && toolUseId) pending.set(toolUseId, row)
    out.push(row)
  }
  return out
}

function newTeamBucket(): TeamBucket {
  return { runs: new Map(), agents: {}, comms: [], tasks: {}, agentMessages: {} }
}

interface TeamState {
  buckets: Record<string, TeamBucket>
  upsertAgent: (sessionId: string, a: Partial<AgentNode> & { agentId: string }) => void
  setAgentStatus: (sessionId: string, agentId: string, status: string, detail?: string) => void
  addComm: (sessionId: string, c: CommEntry) => void
  upsertTask: (sessionId: string, t: BoardTask) => void
  addAgentMessage: (sessionId: string, agentId: string, item: AgentChatItem) => void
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
        // 终态后切断路由，后续自动唤醒和团队页跟进只写入完整历史。
        const runs = key && run ? new Map(b.runs).set(key, { ...run, agent }) : b.runs
        return { ...b, runs, agents: { ...b.agents, [agentId]: agent } }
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
        return { ...b, runs, agentMessages: { ...b.agentMessages, [agentId]: history } }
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
