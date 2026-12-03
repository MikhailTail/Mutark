/**
 * 多 Agent 视图状态 —— Zustand（按 sessionId 分桶隔离）
 *
 * 从编排类事件（agent_spawned / agent_status / mailbox_event / task_updated）
 * 归约出可视化所需的三种视图数据，且严格按 sessionId 隔离，避免多 Tab 并发时
 * 后台会话的事件污染当前正在查看的团队页。
 */

import { create } from 'zustand'
import { useSessionStore } from './sessionStore'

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

export interface TeamBucket {
  agents: Record<string, AgentNode>
  comms: CommEntry[]
  tasks: Record<string, BoardTask>
  agentMessages: Record<string, AgentChatItem[]>
}

export const EMPTY_TEAM_BUCKET: TeamBucket = Object.freeze({
  agents: Object.freeze({}) as Record<string, AgentNode>,
  comms: Object.freeze([]) as unknown as CommEntry[],
  tasks: Object.freeze({}) as Record<string, BoardTask>,
  agentMessages: Object.freeze({}) as Record<string, AgentChatItem[]>,
})

const EMPTY_AGENT_MESSAGES: AgentChatItem[] = []

function newTeamBucket(): TeamBucket {
  return { agents: {}, comms: [], tasks: {}, agentMessages: {} }
}

interface TeamState {
  buckets: Record<string, TeamBucket>
  upsertAgent: (sessionId: string, a: Partial<AgentNode> & { agentId: string }) => void
  setAgentStatus: (sessionId: string, agentId: string, status: string) => void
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
        return {
          ...b,
          agents: {
            ...b.agents,
            [a.agentId]: {
              agentId: a.agentId,
              name: a.name ?? prev?.name ?? a.agentId,
              role: a.role ?? prev?.role,
              parentAgentId: a.parentAgentId ?? prev?.parentAgentId,
              status: a.status ?? prev?.status ?? 'pending',
              worktree: a.worktree ?? prev?.worktree,
              color: a.color ?? prev?.color,
              agentType: a.agentType ?? prev?.agentType ?? 'general-purpose',
              teamName: a.teamName ?? prev?.teamName,
            },
          },
        }
      }),

    setAgentStatus: (sessionId, agentId, status) =>
      updateBucket(sessionId, b => {
        const prev = b.agents[agentId]
        if (!prev) return b
        return { ...b, agents: { ...b.agents, [agentId]: { ...prev, status } } }
      }),

    addComm: (sessionId, c) => updateBucket(sessionId, b => ({ ...b, comms: [...b.comms, c] })),

    upsertTask: (sessionId, t) =>
      updateBucket(sessionId, b => ({ ...b, tasks: { ...b.tasks, [t.taskId]: t } })),

    addAgentMessage: (sessionId, agentId, item) =>
      updateBucket(sessionId, b => ({
        ...b,
        agentMessages: {
          ...b.agentMessages,
          [agentId]: [...(b.agentMessages[agentId] ?? []), item],
        },
      })),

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
