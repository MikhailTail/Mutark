/**
 * MCP 服务器管理 store（zustand）—— 供设置页「MCP」tab 使用
 */

import { create } from 'zustand'
import {
  deleteMcpServerApi,
  fetchMcpServers,
  patchMcpServerApi,
  testMcpServerApi,
  upsertMcpServerApi,
  type McpProbeResult,
  type McpServerConfig,
} from '../api/client'

interface McpStore {
  baseUrl: string
  servers: McpServerConfig[]
  loading: boolean
  loaded: boolean
  error: string | null
  probeResults: Record<string, McpProbeResult>
  testingId: string | null
  load: (baseUrl: string) => Promise<void>
  reload: (baseUrl?: string) => Promise<void>
  upsert: (server: Partial<McpServerConfig>, baseUrlOverride?: string) => Promise<void>
  toggle: (id: string, enabled: boolean, baseUrlOverride?: string) => Promise<void>
  remove: (id: string, baseUrlOverride?: string) => Promise<void>
  test: (id: string, baseUrlOverride?: string) => Promise<McpProbeResult>
}

export const useMcpStore = create<McpStore>((set, get) => ({
  baseUrl: '',
  servers: [],
  loading: false,
  loaded: false,
  error: null,
  probeResults: {},
  testingId: null,

  load: async baseUrl => {
    if (!baseUrl) return
    if (get().loaded && get().baseUrl === baseUrl) return
    set({ baseUrl, loading: true, error: null })
    try {
      const servers = await fetchMcpServers(baseUrl)
      set({ servers, loaded: true, loading: false })
    } catch (e) {
      set({ error: (e as Error).message, loading: false })
    }
  },

  reload: async baseUrlOverride => {
    const url = baseUrlOverride || get().baseUrl
    if (!url) return
    set({ baseUrl: url, loading: true, error: null })
    try {
      const servers = await fetchMcpServers(url)
      set({ servers, loaded: true, loading: false })
    } catch (e) {
      set({ error: (e as Error).message, loading: false })
    }
  },

  upsert: async (server, baseUrlOverride) => {
    const url = baseUrlOverride || get().baseUrl
    if (!url) return
    set({ error: null })
    try {
      const servers = await upsertMcpServerApi(url, server)
      set({ servers, loaded: true })
    } catch (e) {
      set({ error: (e as Error).message })
      throw e
    }
  },

  toggle: async (id, enabled, baseUrlOverride) => {
    const url = baseUrlOverride || get().baseUrl
    if (!url) return
    const prev = get().servers
    set({ servers: prev.map(s => (s.id === id ? { ...s, enabled } : s)), error: null })
    try {
      const servers = await patchMcpServerApi(url, id, { enabled })
      set({ servers })
    } catch (e) {
      set({ servers: prev, error: (e as Error).message })
      throw e
    }
  },

  remove: async (id, baseUrlOverride) => {
    const url = baseUrlOverride || get().baseUrl
    if (!url) return
    set({ error: null })
    try {
      const servers = await deleteMcpServerApi(url, id)
      const nextProbes = { ...get().probeResults }
      delete nextProbes[id]
      set({ servers, probeResults: nextProbes })
    } catch (e) {
      set({ error: (e as Error).message })
      throw e
    }
  },

  test: async (id, baseUrlOverride) => {
    const url = baseUrlOverride || get().baseUrl
    set({ testingId: id, error: null })
    try {
      const res = await testMcpServerApi(url, id)
      set(s => ({ testingId: null, probeResults: { ...s.probeResults, [id]: res } }))
      return res
    } catch (e) {
      const res: McpProbeResult = { ok: false, tools: [], error: (e as Error).message }
      set(s => ({ testingId: null, probeResults: { ...s.probeResults, [id]: res } }))
      return res
    }
  },
}))
