/**
 * 持久化记忆 store（zustand）—— 供设置页「记忆」tab 使用
 */

import { create } from 'zustand'
import {
  addMemoryApi,
  deleteMemoryApi,
  fetchMemories,
  patchMemoryApi,
  updateMemorySettingsApi,
  type MemoryItem,
  type MemoryScope,
  type MemorySettings,
} from '../api/client'

interface MemoryStore {
  baseUrl: string
  items: MemoryItem[]
  settings: MemorySettings
  loading: boolean
  loaded: boolean
  error: string | null
  load: (baseUrl: string) => Promise<void>
  reload: (baseUrl?: string) => Promise<void>
  setAutoSave: (autoSave: boolean, baseUrlOverride?: string) => Promise<void>
  add: (payload: { content: string; scope: MemoryScope; cwd?: string; tags?: string[] }, baseUrlOverride?: string) => Promise<void>
  patch: (id: string, patch: Partial<Pick<MemoryItem, 'content' | 'scope' | 'cwd' | 'tags' | 'enabled'>>, baseUrlOverride?: string) => Promise<void>
  remove: (id: string, baseUrlOverride?: string) => Promise<void>
}

export const useMemoryStore = create<MemoryStore>((set, get) => ({
  baseUrl: '',
  items: [],
  settings: { autoSave: true },
  loading: false,
  loaded: false,
  error: null,

  load: async baseUrl => {
    if (!baseUrl) return
    if (get().loaded && get().baseUrl === baseUrl) return
    set({ baseUrl, loading: true, error: null })
    try {
      const { items, settings } = await fetchMemories(baseUrl)
      set({ items, settings, loaded: true, loading: false })
    } catch (e) {
      set({ error: (e as Error).message, loading: false })
    }
  },

  reload: async baseUrlOverride => {
    const url = baseUrlOverride || get().baseUrl
    if (!url) return
    set({ baseUrl: url, loading: true, error: null })
    try {
      const { items, settings } = await fetchMemories(url)
      set({ items, settings, loaded: true, loading: false })
    } catch (e) {
      set({ error: (e as Error).message, loading: false })
    }
  },

  setAutoSave: async (autoSave, baseUrlOverride) => {
    const url = baseUrlOverride || get().baseUrl
    if (!url) return
    const prev = get().settings
    set({ settings: { ...prev, autoSave }, error: null })
    try {
      const saved = await updateMemorySettingsApi(url, { autoSave })
      set({ settings: saved })
    } catch (e) {
      set({ settings: prev, error: (e as Error).message })
      throw e
    }
  },

  add: async (payload, baseUrlOverride) => {
    const url = baseUrlOverride || get().baseUrl
    if (!url) return
    set({ error: null })
    try {
      const items = await addMemoryApi(url, payload)
      set({ items, loaded: true })
    } catch (e) {
      set({ error: (e as Error).message })
      throw e
    }
  },

  patch: async (id, patch, baseUrlOverride) => {
    const url = baseUrlOverride || get().baseUrl
    if (!url) return
    const prev = get().items
    set({ items: prev.map(m => (m.id === id ? { ...m, ...patch } : m)), error: null })
    try {
      const items = await patchMemoryApi(url, id, patch)
      set({ items })
    } catch (e) {
      set({ items: prev, error: (e as Error).message })
      throw e
    }
  },

  remove: async (id, baseUrlOverride) => {
    const url = baseUrlOverride || get().baseUrl
    if (!url) return
    set({ error: null })
    try {
      const items = await deleteMemoryApi(url, id)
      set({ items })
    } catch (e) {
      set({ error: (e as Error).message })
      throw e
    }
  },
}))
