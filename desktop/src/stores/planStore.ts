/**
 * 团队计划状态 —— 从 plan_changed 事件归约（按 sessionId 分桶隔离）
 */

import { create } from 'zustand'
import { useSessionStore } from './sessionStore'

export interface PlanMemberView {
  id: string
  name: string
  agentType: string
}

export interface PlanTaskView {
  id: string
  subject: string
  assignee?: string
}

export interface PlanView {
  planId: string
  teamName: string
  revision: number
  state: string
  members: PlanMemberView[]
  tasks: PlanTaskView[]
}

const EMPTY_PLANS: Record<string, PlanView> = Object.freeze({})

interface PlanState {
  buckets: Record<string, Record<string, PlanView>>
  upsert: (sessionId: string, p: Partial<PlanView> & { planId: string }) => void
  resetSession: (sessionId: string) => void
  removeSession: (sessionId: string) => void
  resetAll: () => void
}

export const usePlanStore = create<PlanState>((set, get) => ({
  buckets: {},

  upsert: (sessionId, p) => {
    const cur = get().buckets[sessionId] ?? {}
    set(st => ({
      buckets: {
        ...st.buckets,
        [sessionId]: {
          ...cur,
          [p.planId]: {
            ...cur[p.planId],
            ...p,
            members: p.members ?? cur[p.planId]?.members ?? [],
            tasks: p.tasks ?? cur[p.planId]?.tasks ?? [],
          } as PlanView,
        },
      },
    }))
  },

  resetSession: sessionId =>
    set(st => ({ buckets: { ...st.buckets, [sessionId]: {} } })),

  removeSession: sessionId =>
    set(st => {
      if (!(sessionId in st.buckets)) return st
      const buckets = { ...st.buckets }
      delete buckets[sessionId]
      return { buckets }
    }),

  resetAll: () => set({ buckets: {} }),
}))

export function useActivePlans(): Record<string, PlanView> {
  const activeId = useSessionStore(s => s.activeId)
  return usePlanStore(s => (activeId ? s.buckets[activeId] : undefined) ?? EMPTY_PLANS)
}
