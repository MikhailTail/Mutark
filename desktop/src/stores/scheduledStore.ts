/**
 * 定时任务 store（zustand）
 */

import { create } from 'zustand'
import {
  createScheduledTask,
  deleteScheduledTask,
  fetchScheduledTasks,
  runScheduledTaskNow,
  updateScheduledTask,
  type ProviderInput,
  type ScheduledTaskItem,
  type ScheduledTaskLogItem,
} from '../api/client'

interface ScheduledState {
  baseUrl: string
  tasks: ScheduledTaskItem[]
  logs: ScheduledTaskLogItem[]
  loading: boolean
  loaded: boolean
  error: string | null
  load: (baseUrl: string) => Promise<void>
  reload: () => Promise<void>
  create: (payload: {
    name: string
    prompt: string
    cron: string
    cwd: string
    permissionMode?: string
    model?: string
    provider?: ProviderInput
    enabled?: boolean
  }) => Promise<ScheduledTaskItem>
  update: (
    id: string,
    patch: Partial<{
      name: string
      prompt: string
      cron: string
      cwd: string
      permissionMode: string
      model: string
      provider: ProviderInput
      enabled: boolean
    }>,
  ) => Promise<ScheduledTaskItem>
  remove: (id: string) => Promise<void>
  runNow: (id: string, provider?: ProviderInput) => Promise<{ ok: boolean; log?: ScheduledTaskLogItem; error?: string }>
}

export const useScheduledStore = create<ScheduledState>((set, get) => ({
  baseUrl: '',
  tasks: [],
  logs: [],
  loading: false,
  loaded: false,
  error: null,

  load: async baseUrl => {
    if (!baseUrl) return
    set({ baseUrl, loading: true, error: null })
    try {
      const { tasks, logs } = await fetchScheduledTasks(baseUrl)
      set({ tasks, logs, loaded: true, loading: false, error: null })
    } catch (e) {
      set({ error: (e as Error).message, loading: false })
    }
  },

  reload: async () => {
    const { baseUrl } = get()
    if (!baseUrl) return
    await get().load(baseUrl)
  },

  create: async payload => {
    const { baseUrl } = get()
    if (!baseUrl) throw new Error('runtime 未就绪')
    const task = await createScheduledTask(baseUrl, payload)
    await get().reload()
    return task
  },

  update: async (id, patch) => {
    const { baseUrl } = get()
    if (!baseUrl) throw new Error('runtime 未就绪')
    const task = await updateScheduledTask(baseUrl, id, patch)
    await get().reload()
    return task
  },

  remove: async id => {
    const { baseUrl, tasks, logs } = get()
    if (!baseUrl) throw new Error('runtime 未就绪')
    await deleteScheduledTask(baseUrl, id)
    set({
      tasks: tasks.filter(t => t.id !== id),
      logs: logs.filter(l => l.taskId !== id),
    })
  },

  runNow: async (id, provider) => {
    const { baseUrl } = get()
    if (!baseUrl) throw new Error('runtime 未就绪')
    const res = await runScheduledTaskNow(baseUrl, id, provider)
    await get().reload()
    return res
  },
}))
