/**
 * 手机 / 平板 / 桌面壳层判定 —— 移植自 cc-haha desktop/src/components/mobile/mobileShellLayout.ts
 *
 * - Electron 桌面端永远是 `desktop`；
 * - 浏览器宽度 < 768px 为 `phone`（单栈导航 + 系统返回手势）；
 * - 浏览器宽度 >= 768px 且主指针为粗触控（pointer: coarse，如 iPad / Android 平板）为 `tablet`（左 340px 列表 + 右内容）；
 * - 带触控屏的 Windows/Mac 笔记本主指针为细指针（pointer: fine），保持 `desktop`。
 */

import { useEffect, useState } from 'react'

export type MobileShellLayout = 'desktop' | 'phone' | 'tablet'

const PHONE_QUERY = '(max-width: 767px)'
const COARSE_QUERY = '(pointer: coarse)'
const FINE_QUERY = '(pointer: fine)'

function isTouchPrimaryPointer(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false
  try {
    const coarse = window.matchMedia(COARSE_QUERY).matches
    const fine = window.matchMedia(FINE_QUERY).matches
    if (coarse) return true
    if (fine) return false
    return (navigator.maxTouchPoints || 0) > 0
  } catch {
    return false
  }
}

export function resolveMobileShellLayout(opts: {
  desktopRuntime: boolean
  coarsePointer: boolean
  narrow: boolean
}): MobileShellLayout {
  if (opts.desktopRuntime) return 'desktop'
  if (opts.narrow) return 'phone'
  return opts.coarsePointer ? 'tablet' : 'desktop'
}

export function useMobileShellLayout(desktopRuntime: boolean): MobileShellLayout {
  const [narrow, setNarrow] = useState(() =>
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia(PHONE_QUERY).matches
      : false,
  )
  const [, setTick] = useState(0)

  useEffect(() => {
    if (desktopRuntime || typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
    const mqPhone = window.matchMedia(PHONE_QUERY)
    const mqCoarse = window.matchMedia(COARSE_QUERY)
    const mqFine = window.matchMedia(FINE_QUERY)
    const onPhone = () => setNarrow(mqPhone.matches)
    const onPointer = () => setTick(n => n + 1)
    onPhone()
    mqPhone.addEventListener?.('change', onPhone)
    mqCoarse.addEventListener?.('change', onPointer)
    mqFine.addEventListener?.('change', onPointer)
    return () => {
      mqPhone.removeEventListener?.('change', onPhone)
      mqCoarse.removeEventListener?.('change', onPointer)
      mqFine.removeEventListener?.('change', onPointer)
    }
  }, [desktopRuntime])

  return resolveMobileShellLayout({
    desktopRuntime,
    coarsePointer: isTouchPrimaryPointer(),
    narrow,
  })
}
