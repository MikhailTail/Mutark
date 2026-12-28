/**
 * 全局 IM 接入状态缓存（Zustand）
 *
 * 解决切出设置页再切回「IM 接入」时反复闪屏/慢加载问题：
 *   - 应用就绪时预加载一次 `/api/adapters/bootstrap`；
 *   - 切换回「IM 接入」时 0ms 直接渲染缓存数据，并在后台静默 stale-while-revalidate 刷新；
 *   - 记住用户选中的平台标签页（首次加载自动聚焦到第一个已绑定平台，例如 QQ）；
 *   - 请求带 in-flight 去重，避免并发轮询堆积。
 */

import { create } from 'zustand'
import {
  imAdaptersApi,
  type AdapterRuntimeStatus,
  type ImAdapterConfig,
  type ImPlatform,
} from '../api/imAdapters'

interface ImAdapterStoreState {
  config: ImAdapterConfig | null
  statuses: AdapterRuntimeStatus[]
  loaded: boolean
  loading: boolean
  error: string | null
  activePlatform: ImPlatform
  userSelectedPlatform: boolean

  setActivePlatform: (p: ImPlatform) => void
  setConfig: (cfg: ImAdapterConfig) => void
  setStatuses: (list: AdapterRuntimeStatus[]) => void
  bootstrap: (baseUrl: string, force?: boolean) => Promise<void>
  refreshStatus: (baseUrl: string) => Promise<AdapterRuntimeStatus[] | null>
}

let inFlightBootstrap: Promise<void> | null = null
let inFlightStatus: Promise<AdapterRuntimeStatus[] | null> | null = null

export const useImAdapterStore = create<ImAdapterStoreState>((set, get) => ({
  config: null,
  statuses: [],
  loaded: false,
  loading: false,
  error: null,
  activePlatform: 'feishu',
  userSelectedPlatform: false,

  setActivePlatform: p => set({ activePlatform: p, userSelectedPlatform: true }),

  setConfig: cfg => set({ config: cfg, loaded: true, error: null }),

  setStatuses: list => {
    const state = get()
    let nextPlatform = state.activePlatform
    if (!state.userSelectedPlatform) {
      const firstConfigured = list.find(p => p.configured)
      if (firstConfigured) nextPlatform = firstConfigured.platform
    }
    set({ statuses: list, activePlatform: nextPlatform })
  },

  bootstrap: async (baseUrl, force = false) => {
    if (!baseUrl) return
    if (inFlightBootstrap && !force) return inFlightBootstrap

    const alreadyLoaded = get().loaded
    if (!alreadyLoaded) {
      set({ loading: true, error: null })
    }

    let task: Promise<void> | null = null
    task = (async () => {
      try {
        const res = await imAdaptersApi.bootstrap(baseUrl)
        const state = get()
        let nextPlatform = state.activePlatform
        if (!state.userSelectedPlatform) {
          const firstConfigured = res.platforms.find(p => p.configured)
          if (firstConfigured) nextPlatform = firstConfigured.platform
        }
        set({
          config: res.config,
          statuses: res.platforms,
          loaded: true,
          loading: false,
          error: null,
          activePlatform: nextPlatform,
        })
      } catch (err) {
        set({
          loading: false,
          error: err instanceof Error ? err.message : '加载 IM 配置失败',
        })
      } finally {
        if (inFlightBootstrap === task) inFlightBootstrap = null
      }
    })()

    inFlightBootstrap = task
    return task
  },

  refreshStatus: async baseUrl => {
    if (!baseUrl) return null
    if (inFlightStatus) return inFlightStatus

    let task: Promise<AdapterRuntimeStatus[] | null> | null = null
    task = (async () => {
      try {
        const res = await imAdaptersApi.getRuntimeStatus(baseUrl)
        get().setStatuses(res.platforms)
        return res.platforms
      } catch {
        return null
      } finally {
        if (inFlightStatus === task) inFlightStatus = null
      }
    })()

    inFlightStatus = task
    return task
  },
}))
