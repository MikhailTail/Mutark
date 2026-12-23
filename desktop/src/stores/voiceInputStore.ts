/**
 * 语音输入 store（zustand）—— 管理 catalog、偏好、模型下载进度轮询
 */

import { create } from 'zustand'
import {
  voiceApi,
  type VoiceCatalog,
  type VoicePreferences,
  type VoiceProviderStatus,
} from '../api/voice'

let pollTimer: ReturnType<typeof setInterval> | null = null

function stopPolling() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

function isBusyPhase(status: VoiceProviderStatus | undefined): boolean {
  return status?.preparation.phase === 'downloading' || status?.preparation.phase === 'verifying'
}

interface VoiceInputState {
  baseUrl: string
  catalog: VoiceCatalog | null
  loading: boolean
  error: string | null
  loadCatalog: (opts?: { baseUrl?: string; force?: boolean }) => Promise<void>
  updatePreferences: (patch: Partial<VoicePreferences>) => Promise<void>
  prepare: (providerId: string) => Promise<void>
  cancelPrepare: (providerId: string) => Promise<void>
  removeAssets: (providerId: string) => Promise<void>
}

export const useVoiceInputStore = create<VoiceInputState>((set, get) => {
  const replaceProvider = (nextStatus: VoiceProviderStatus) => {
    const cur = get().catalog
    if (!cur) return
    set({
      catalog: {
        ...cur,
        providers: cur.providers.map(p => (p.info.id === nextStatus.info.id ? nextStatus : p)),
      },
    })
  }

  const ensurePolling = (providerId: string) => {
    if (pollTimer) return
    pollTimer = setInterval(async () => {
      const base = get().baseUrl
      try {
        const status = await voiceApi.providerStatus(providerId, base || undefined)
        replaceProvider(status)
        if (!isBusyPhase(status)) stopPolling()
      } catch {
        stopPolling()
      }
    }, 800)
  }

  return {
    baseUrl: '',
    catalog: null,
    loading: false,
    error: null,

    loadCatalog: async opts => {
      const nextBase = opts?.baseUrl ?? get().baseUrl
      if (!opts?.force && get().catalog && get().baseUrl === nextBase) return
      set({ baseUrl: nextBase, loading: true, error: null })
      try {
        const catalog = await voiceApi.catalog(nextBase || undefined)
        set({ catalog, loading: false, error: null })
        const busy = catalog.providers.find(isBusyPhase)
        if (busy) ensurePolling(busy.info.id)
      } catch (e) {
        set({ error: (e as Error).message, loading: false })
      }
    },

    updatePreferences: async patch => {
      const base = get().baseUrl
      const { preferences } = await voiceApi.updatePreferences(patch, base || undefined)
      if (patch.installDir !== undefined) {
        await get().loadCatalog({ baseUrl: base || undefined, force: true })
        return
      }
      const cur = get().catalog
      if (cur) set({ catalog: { ...cur, preferences } })
    },

    prepare: async providerId => {
      const base = get().baseUrl
      const status = await voiceApi.prepare(providerId, base || undefined)
      replaceProvider(status)
      if (isBusyPhase(status)) ensurePolling(providerId)
    },

    cancelPrepare: async providerId => {
      stopPolling()
      const base = get().baseUrl
      const status = await voiceApi.cancelPrepare(providerId, base || undefined)
      replaceProvider(status)
    },

    removeAssets: async providerId => {
      stopPolling()
      const base = get().baseUrl
      const status = await voiceApi.removeAssets(providerId, base || undefined)
      replaceProvider(status)
    },
  }
})

export function selectActiveVoiceProvider(state: Pick<VoiceInputState, 'catalog'>): VoiceProviderStatus | undefined {
  const cat = state.catalog
  if (!cat) return undefined
  return cat.providers.find(p => p.info.id === cat.preferences.providerId) ?? cat.providers[0]
}

export function selectVoiceInputReady(state: Pick<VoiceInputState, 'catalog'>): boolean {
  if (!state.catalog?.supported || !state.catalog.preferences.enabled) return false
  return selectActiveVoiceProvider(state)?.preparation.phase === 'ready'
}

export function selectVoiceInputNeedsModel(state: Pick<VoiceInputState, 'catalog'>): boolean {
  if (!state.catalog?.supported || !state.catalog.preferences.enabled) return false
  return selectActiveVoiceProvider(state)?.preparation.phase !== 'ready'
}
