/**
 * 插件 / 连接器 store（zustand）
 *
 * 状态同步照搬 cc-haha：无事件总线，mutation → POST reload → refetch
 * （plugins + connectors + skillStore 全部刷新）。
 */

import { create } from 'zustand'
import {
  fetchPlugins,
  fetchConnectors,
  postPluginAction,
  postConnectorAction,
  type PluginItem,
  type ConnectorItem,
} from '../api/client'
import { useSkillStore } from './skillStore'

interface PluginState {
  baseUrl: string
  plugins: PluginItem[]
  connectors: ConnectorItem[]
  loading: boolean
  loaded: boolean
  /** 串行队列：同一时间只跑一个 mutation（成功后统一 reload） */
  queue: Promise<void>
  error: string | null
  load: (baseUrl: string) => Promise<void>
  refresh: () => Promise<void>
  /** 入队一个 mutation，跑完后 reload 全部数据 */
  enqueue: (op: () => Promise<void>) => Promise<void>
  enable: (name: string) => Promise<void>
  disable: (name: string) => Promise<void>
  uninstall: (name: string) => Promise<void>
  prepareConnector: (id: string, apiKey?: string) => Promise<void>
  configureConnector: (id: string, apiKey?: string) => Promise<void>
  removeConnector: (id: string) => Promise<void>
}

async function fetchAll(baseUrl: string) {
  const [plugins, connectors] = await Promise.all([fetchPlugins(baseUrl), fetchConnectors(baseUrl)])
  return { plugins, connectors }
}

export const usePluginStore = create<PluginState>((set, get) => ({
  baseUrl: '',
  plugins: [],
  connectors: [],
  loading: false,
  loaded: false,
  queue: Promise.resolve(),
  error: null,

  load: async baseUrl => {
    if (!baseUrl) return
    if (get().loaded) return
    set({ baseUrl, loading: true, error: null })
    try {
      const { plugins, connectors } = await fetchAll(baseUrl)
      set({ plugins, connectors, loaded: true, loading: false })
    } catch (e) {
      set({ error: (e as Error).message, loading: false })
    }
  },

  refresh: async () => {
    const { baseUrl } = get()
    if (!baseUrl) return
    try {
      const { plugins, connectors } = await fetchAll(baseUrl)
      set({ plugins, connectors, error: null })
    } catch (e) {
      set({ error: (e as Error).message })
    }
  },

  enqueue: async op => {
    // 串行队列：前一个失败也不阻塞后续；自己成功后 reload
    const run = get().queue.then(async () => {
      try {
        await op()
        await postPluginAction(get().baseUrl, 'reload')
        await get().refresh()
        await useSkillStore.getState().reload()
      } catch (e) {
        set({ error: (e as Error).message })
        throw e
      }
    })
    set({ queue: run.catch(() => undefined) })
    return run
  },

  enable: name => get().enqueue(() => postPluginAction(get().baseUrl, 'enable', name)),
  disable: name => get().enqueue(() => postPluginAction(get().baseUrl, 'disable', name)),
  uninstall: name => get().enqueue(() => postPluginAction(get().baseUrl, 'uninstall', name)),
  prepareConnector: (id, apiKey) => get().enqueue(() => postConnectorAction(get().baseUrl, id, 'prepare', apiKey ? { apiKey } : {})),
  configureConnector: (id, apiKey) => get().enqueue(() => postConnectorAction(get().baseUrl, id, 'configure', apiKey ? { apiKey } : {})),
  removeConnector: id => get().enqueue(() => postConnectorAction(get().baseUrl, id, 'remove')),
}))
