/**
 * 操作电脑（Computer Use）store（zustand）—— 供设置页与输入框 + 菜单共享
 */

import { create } from 'zustand'
import {
  fetchComputerUse,
  updateComputerUse,
  type ComputerUseConfig,
} from '../api/client'

export const DEFAULT_COMPUTER_USE_CONFIG: ComputerUseConfig = {
  enabled: false,
  requireApproval: true,
  allowScreenshot: true,
  allowMouse: true,
  allowKeyboard: true,
  allowClipboard: false,
  blockedTitlePatterns: [],
  maxScreenshotWidth: 1440,
}

interface ComputerUseStore {
  baseUrl: string
  config: ComputerUseConfig
  platform: string
  supported: boolean
  loading: boolean
  loaded: boolean
  saving: boolean
  error: string | null
  load: (baseUrl: string) => Promise<void>
  reload: (baseUrl?: string) => Promise<void>
  update: (patch: Partial<ComputerUseConfig>, baseUrlOverride?: string) => Promise<void>
  toggleEnabled: (baseUrlOverride?: string) => Promise<void>
}

export const useComputerUseStore = create<ComputerUseStore>((set, get) => ({
  baseUrl: '',
  config: DEFAULT_COMPUTER_USE_CONFIG,
  platform: '',
  supported: true,
  loading: false,
  loaded: false,
  saving: false,
  error: null,

  load: async baseUrl => {
    if (!baseUrl) return
    if (get().loaded && get().baseUrl === baseUrl) return
    set({ baseUrl, loading: true, error: null })
    try {
      const data = await fetchComputerUse(baseUrl)
      set({
        config: data.config,
        platform: data.platform,
        supported: data.supported,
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
      const data = await fetchComputerUse(url)
      set({
        config: data.config,
        platform: data.platform,
        supported: data.supported,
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
      const saved = await updateComputerUse(url, patch)
      set({ config: saved, saving: false, loaded: true })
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
