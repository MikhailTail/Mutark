/**
 * 技能 store（zustand）—— 全局技能列表，供设置页与 "/" 面板共用
 */

import { create } from 'zustand'
import { fetchSkills, setSkillEnabled, type SkillItem } from '../api/client'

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
    // 首次或 cwd 变化才重新加载，避免频繁请求
    if (get().loaded && get().cwd === cwd) return
    set({ baseUrl, cwd, loading: true, error: null })
    try {
      const skills = await fetchSkills(baseUrl, cwd)
      set({ skills, loaded: true, loading: false })
    } catch (e) {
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
}))
