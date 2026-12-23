/**
 * 技能 store（zustand）—— 全局技能列表，供设置页与 "/" 面板共用
 */

import { create } from 'zustand'
import { deleteSkill, fetchSkills, setSkillEnabled, type SkillItem } from '../api/client'

interface SkillState {
  baseUrl: string
  cwd: string
  skills: SkillItem[]
  loading: boolean
  loaded: boolean
  error: string | null
  load: (baseUrl: string, cwd: string) => Promise<void>
  reload: () => Promise<void>
  toggle: (name: string, enabled: boolean) => Promise<void>
  remove: (name: string) => Promise<{ deletedDir: string }>
}

export const useSkillStore = create<SkillState>((set, get) => ({
  baseUrl: '',
  cwd: '',
  skills: [],
  loading: false,
  loaded: false,
  error: null,

  load: async (baseUrl, cwd) => {
    if (!baseUrl) return
    const cur = get()
    // 同 baseUrl/cwd 且已成功加载（无错误）时跳过，避免频繁请求
    if (cur.loaded && !cur.error && cur.baseUrl === baseUrl && cur.cwd === cwd) return
    if (cur.loading && cur.baseUrl === baseUrl && cur.cwd === cwd) return
    set({ baseUrl, cwd, loading: true, error: null })
    try {
      const skills = await fetchSkills(baseUrl, cwd)
      if (get().baseUrl !== baseUrl || get().cwd !== cwd) return
      set({ skills, loaded: true, loading: false, error: null })
    } catch (e) {
      if (get().baseUrl !== baseUrl || get().cwd !== cwd) return
      set({ error: (e as Error).message, loading: false })
    }
  },

  reload: async () => {
    const { baseUrl, cwd } = get()
    if (!baseUrl) return
    set({ loading: true })
    try {
      const skills = await fetchSkills(baseUrl, cwd)
      set({ skills, loaded: true, loading: false, error: null })
    } catch (e) {
      set({ error: (e as Error).message, loading: false })
    }
  },

  toggle: async (name, enabled) => {
    const { baseUrl, cwd, skills } = get()
    if (!baseUrl) return
    // 乐观更新
    set({ skills: skills.map(s => (s.name === name ? { ...s, enabled } : s)) })
    try {
      await setSkillEnabled(baseUrl, cwd, name, enabled)
    } catch (e) {
      // 回滚
      set({ skills, error: (e as Error).message })
      throw e
    }
  },

  remove: async name => {
    const { baseUrl, cwd, skills } = get()
    if (!baseUrl) throw new Error('runtime 未就绪')
    const res = await deleteSkill(baseUrl, cwd, name)
    set({ skills: skills.filter(s => s.name !== name), error: null })
    return res
  },
}))
