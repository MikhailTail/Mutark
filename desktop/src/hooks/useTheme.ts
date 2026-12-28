/**
 * useTheme —— 浅色 / 深色 / 跟随系统（跟随手机）三态主题
 *
 * 通过 <html data-theme="light|dark">、color-scheme 与 <meta name="theme-color">
 * 同步切换桌面与移动端主题（含 iOS Safari / Android 顶栏状态栏配色）；
 * 「跟随系统」时实时监听 prefers-color-scheme 变化，与手机/电脑系统外观保持一致。
 */

import { useCallback, useEffect, useState } from 'react'

export type ThemeChoice = 'light' | 'dark' | 'system'
export type EffectiveTheme = 'light' | 'dark'

const STORAGE_KEY = 'mutark-theme'
const THEME_SYNC_EVENT = 'mutark:theme-change'

/** 与 styles.css 中 --panel 保持一致，使 iOS Safari 顶栏状态区无缝融色 */
const THEME_BAR_COLOR: Record<EffectiveTheme, string> = {
  light: '#ffffff',
  dark: '#151619',
}

export function readStoredTheme(): ThemeChoice {
  try {
    const v = localStorage.getItem(STORAGE_KEY)
    if (v === 'light' || v === 'dark' || v === 'system') return v
  } catch {
    /* ignore */
  }
  return 'system'
}

export function systemPrefersDark(): boolean {
  return typeof window !== 'undefined' && typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-color-scheme: dark)').matches
    : false
}

export function resolveEffectiveTheme(choice: ThemeChoice): EffectiveTheme {
  return choice === 'system' ? (systemPrefersDark() ? 'dark' : 'light') : choice
}

function updateThemeColorMeta(effective: EffectiveTheme): void {
  if (typeof document === 'undefined') return
  const color = THEME_BAR_COLOR[effective]
  const metas = Array.from(document.querySelectorAll<HTMLMetaElement>('meta[name="theme-color"]'))
  if (metas.length === 0) {
    const meta = document.createElement('meta')
    meta.name = 'theme-color'
    meta.content = color
    document.head.appendChild(meta)
    return
  }
  // 去掉初始 media 限制，确保用户手动切浅色/深色时 iOS Safari 状态栏也即时生效
  const primary = metas[0]!
  primary.removeAttribute('media')
  primary.content = color
  for (let i = 1; i < metas.length; i++) metas[i]!.remove()
}

/** 把选择解析成实际生效的 light/dark，同步 <html data-theme>、color-scheme 与移动端状态栏配色 */
export function applyTheme(choice: ThemeChoice): EffectiveTheme {
  const effective = resolveEffectiveTheme(choice)
  if (typeof document !== 'undefined') {
    document.documentElement.setAttribute('data-theme', effective)
    document.documentElement.style.colorScheme = effective
    updateThemeColorMeta(effective)
  }
  return effective
}

let globalThemeListenerBound = false

/** 首帧前调用：立即应用持久化/系统主题，并挂载全局系统主题变更监听（覆盖配对页等早期页面） */
export function initThemeSync(): void {
  applyTheme(readStoredTheme())
  if (globalThemeListenerBound || typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
  globalThemeListenerBound = true
  const mq = window.matchMedia('(prefers-color-scheme: dark)')
  const onMediaChange = () => {
    if (readStoredTheme() === 'system') {
      applyTheme('system')
      window.dispatchEvent(new CustomEvent<ThemeChoice>(THEME_SYNC_EVENT, { detail: 'system' }))
    }
  }
  if (typeof mq.addEventListener === 'function') mq.addEventListener('change', onMediaChange)
  else (mq as MediaQueryList & { addListener?: (cb: () => void) => void }).addListener?.(onMediaChange)
}

export function useTheme(): {
  theme: ThemeChoice
  resolvedTheme: EffectiveTheme
  setTheme: (t: ThemeChoice) => void
} {
  const [theme, setThemeState] = useState<ThemeChoice>(() => readStoredTheme())
  const [resolvedTheme, setResolvedTheme] = useState<EffectiveTheme>(() => resolveEffectiveTheme(readStoredTheme()))

  useEffect(() => {
    setResolvedTheme(applyTheme(theme))
  }, [theme])

  useEffect(() => {
    if (typeof window === 'undefined') return
    const onCustom = (e: Event) => {
      const next = (e as CustomEvent<ThemeChoice>).detail ?? readStoredTheme()
      setThemeState(next)
      setResolvedTheme(resolveEffectiveTheme(next))
    }
    window.addEventListener(THEME_SYNC_EVENT, onCustom)

    let cleanupMq: (() => void) | undefined
    if (theme === 'system' && typeof window.matchMedia === 'function') {
      const mq = window.matchMedia('(prefers-color-scheme: dark)')
      const onChange = () => setResolvedTheme(applyTheme('system'))
      if (typeof mq.addEventListener === 'function') {
        mq.addEventListener('change', onChange)
        cleanupMq = () => mq.removeEventListener('change', onChange)
      } else {
        const legacyMq = mq as MediaQueryList & {
          addListener?: (cb: () => void) => void
          removeListener?: (cb: () => void) => void
        }
        legacyMq.addListener?.(onChange)
        cleanupMq = () => legacyMq.removeListener?.(onChange)
      }
    }
    return () => {
      window.removeEventListener(THEME_SYNC_EVENT, onCustom)
      cleanupMq?.()
    }
  }, [theme])

  const setTheme = useCallback((t: ThemeChoice) => {
    try {
      localStorage.setItem(STORAGE_KEY, t)
    } catch {
      /* ignore */
    }
    setThemeState(t)
    setResolvedTheme(applyTheme(t))
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent<ThemeChoice>(THEME_SYNC_EVENT, { detail: t }))
    }
  }, [])

  return { theme, resolvedTheme, setTheme }
}
