/**
 * useTheme —— 浅色 / 深色 / 跟随系统 三态主题
 *
 * 通过 <html data-theme="light|dark"> 切换；「跟随系统」时读
 * prefers-color-scheme 并监听其变化。选择持久化到 localStorage。
 */

import { useCallback, useEffect, useState } from 'react'

export type ThemeChoice = 'light' | 'dark' | 'system'

const STORAGE_KEY = 'mutark-theme'

export function readStoredTheme(): ThemeChoice {
  try {
    const v = localStorage.getItem(STORAGE_KEY)
    if (v === 'light' || v === 'dark' || v === 'system') return v
  } catch {
    /* ignore */
  }
  return 'system'
}

function systemPrefersDark(): boolean {
  return typeof window !== 'undefined' && window.matchMedia
    ? window.matchMedia('(prefers-color-scheme: dark)').matches
    : false
}

/** 把选择解析成实际生效的 light/dark，并写到 <html data-theme> */
function applyTheme(choice: ThemeChoice): void {
  const effective = choice === 'system' ? (systemPrefersDark() ? 'dark' : 'light') : choice
  document.documentElement.setAttribute('data-theme', effective)
}

export function useTheme(): { theme: ThemeChoice; setTheme: (t: ThemeChoice) => void } {
  const [theme, setThemeState] = useState<ThemeChoice>(() => readStoredTheme())

  // 首次挂载与切换时应用
  useEffect(() => {
    applyTheme(theme)
  }, [theme])

  // 跟随系统时，监听系统主题变化
  useEffect(() => {
    if (theme !== 'system' || !window.matchMedia) return
    const mq = window.matchMedia('(prefers-color-scheme: dark)')
    const onChange = () => applyTheme('system')
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [theme])

  const setTheme = useCallback((t: ThemeChoice) => {
    try {
      localStorage.setItem(STORAGE_KEY, t)
    } catch {
      /* ignore */
    }
    setThemeState(t)
  }, [])

  return { theme, setTheme }
}
