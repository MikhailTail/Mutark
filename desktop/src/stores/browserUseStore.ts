/**
 * 浏览器操控（Browser Use）store（zustand）—— 供设置页与输入框 + 菜单共享
 */

import { create } from 'zustand'
import {
  fetchBrowserUse,
  updateBrowserUse,
  type BrowserUseConfig,
} from '../api/client'

export const DEFAULT_BROWSER_USE_CONFIG: BrowserUseConfig = {
  enabled: false,
  requireApproval: true,
  headless: false,
  executablePath: '',
  debugPort: 9222,
  allowedDomains: [],
  blockedDomains: [],
  viewportWidth: 1280,
  viewportHeight: 800,
}

interface BrowserUseStore {
  baseUrl: string
  config: BrowserUseConfig
  detectedBrowser: string | null
  running: boolean
  tabCount: number
  loading: boolean
  loaded: boolean
  saving: boolean
  error: string | null
  load: (baseUrl: string) => Promise<void>
  reload: (baseUrl?: string) => Promise<void>
  update: (patch: Partial<BrowserUseConfig>, baseUrlOverride?: string) => Promise<void>
  toggleEnabled: (baseUrlOverride?: string) => Promise<void>
}

export const useBrowserUseStore = create<BrowserUseStore>((set, get) => ({
  baseUrl: '',
  config: DEFAULT_BROWSER_USE_CONFIG,
  detectedBrowser: null,
  running: false,
  tabCount: 0,
  loading: false,
  loaded: false,
  saving: false,
  error: null,

  load: async baseUrl => {
    if (!baseUrl) return
    if (get().loaded && get().baseUrl === baseUrl) return
    set({ baseUrl, loading: true, error: null })
    try {
      const data = await fetchBrowserUse(baseUrl)
      set({
        config: data.config,
        detectedBrowser: data.detectedBrowser,
        running: data.running,
        tabCount: data.tabCount,
        loaded: true,
        loading: false,
      })
    } catch (e) {
      set({ error: (e as Error).message, loading: false })
    }
  },

  reload: async baseUrlOverride => {
    const url = baseUrlOverride || get().baseUrl
    if (!url) return
    set({ baseUrl: url, loading: true, error: null })
    try {
      const data = await fetchBrowserUse(url)
      set({
        config: data.config,
        detectedBrowser: data.detectedBrowser,
        running: data.running,
        tabCount: data.tabCount,
        loaded: true,
        loading: false,
      })
    } catch (e) {
      set({ error: (e as Error).message, loading: false })
    }
  },

  update: async (patch, baseUrlOverride) => {
    const url = baseUrlOverride || get().baseUrl
    if (!url) return
    const prev = get().config
    set({ baseUrl: url, config: { ...prev, ...patch }, saving: true, error: null })
    try {
      const data = await updateBrowserUse(url, patch)
      set({
        config: data.config,
        detectedBrowser: data.detectedBrowser,
        running: data.running,
        tabCount: data.tabCount,
        saving: false,
        loaded: true,
      })
    } catch (e) {
      set({ config: prev, saving: false, error: (e as Error).message })
      throw e
    }
  },

  toggleEnabled: async baseUrlOverride => {
    const url = baseUrlOverride || get().baseUrl
    if (!url) return
    if (!get().loaded) {
      await get().load(url)
    }
    const next = !get().config.enabled
    await get().update({ enabled: next }, url)
  },
}))
