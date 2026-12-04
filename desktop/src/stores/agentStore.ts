/**
 * 内置 Agent store（zustand）
 *
 * 只读列表 + 每项模型覆盖；无启用开关（照搬 cc-haha，6 个全部生效）。
 */

import { create } from 'zustand'
import { fetchAgents, setAgentModel as apiSetAgentModel, type AgentItem } from '../api/client'

interface AgentState {
  baseUrl: string
  agents: AgentItem[]
  loading: boolean
  loaded: boolean
  error: string | null
  load: (baseUrl: string) => Promise<void>
  refresh: () => Promise<void>
  setModel: (agentType: string, model: string | null) => Promise<void>
}

export const useAgentStore = create<AgentState>((set, get) => ({
  baseUrl: '',
  agents: [],
  loading: false,
  loaded: false,
  error: null,

  load: async baseUrl => {
    if (!baseUrl) return
    if (get().loaded && get().baseUrl === baseUrl) return
    set({ baseUrl, loading: true, error: null })
    try {
      const agents = await fetchAgents(baseUrl)
      set({ agents, loaded: true, loading: false })
    } catch (e) {
      set({ error: (e as Error).message, loading: false })
    }
  },

  refresh: async () => {
    const { baseUrl } = get()
    if (!baseUrl) return
    set({ loading: true })
    try {
      const agents = await fetchAgents(baseUrl)
      set({ agents, loaded: true, loading: false, error: null })
    } catch (e) {
      set({ error: (e as Error).message, loading: false })
    }
  },

  setModel: async (agentType, model) => {
    const { baseUrl, agents } = get()
    if (!baseUrl) return
    // 乐观更新
    set({
      agents: agents.map(a => (a.agentType === agentType ? { ...a, model: model ?? 'inherit', modelOverride: model } : a)),
    })
    try {
      await apiSetAgentModel(baseUrl, agentType, model)
      const fresh = await fetchAgents(baseUrl)
      set({ agents: fresh, error: null })
    } catch (e) {
      set({ agents, error: (e as Error).message })
      throw e
    }
  },
}))
