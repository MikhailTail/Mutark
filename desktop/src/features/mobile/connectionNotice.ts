/**
 * 手机端连接状态防抖提示 —— 移植自 cc-haha mobile/src/ui/chat/connectionNotice.ts
 *
 * 手机锁屏/切回前台/Wi-Fi 切 5G 的 1~2 秒短暂重连不打扰用户：
 *   - 断开 3s 后才在顶栏副标题显示连接状态；
 *   - 断开 10s 后（或连续失败 >= 2 次）才弹出「正在自动重连」横幅与手动重试按钮；
 *   - `pairing_required`（授权被撤销或过期）立刻提示。
 */

import { useEffect, useState } from 'react'
import type { WsConnectionState } from '../../api/websocket'

export const CONNECTION_LABEL_AFTER_MS = 3_000
export const CONNECTION_BANNER_AFTER_MS = 10_000
export const CONNECTION_BANNER_AFTER_FAILURES = 2

export interface ConnectionNotice {
  label: boolean
  banner: boolean
  recheckIn?: number
}

export function computeConnectionNotice(opts: {
  connection: WsConnectionState
  since: number
  now: number
  everReady: boolean
  failures?: number
}): ConnectionNotice {
  if (opts.connection === 'ready') return { label: false, banner: false }
  if (opts.connection === 'pairing_required') return { label: true, banner: true }
  const elapsed = Math.max(0, opts.now - opts.since)
  const failing = (opts.failures ?? 0) >= CONNECTION_BANNER_AFTER_FAILURES
  const label = !opts.everReady || failing || elapsed >= CONNECTION_LABEL_AFTER_MS
  const banner = failing || elapsed >= CONNECTION_BANNER_AFTER_MS
  const next = banner
    ? undefined
    : [CONNECTION_LABEL_AFTER_MS, CONNECTION_BANNER_AFTER_MS].find(t => t > elapsed)
  return {
    label,
    banner,
    ...(next !== undefined ? { recheckIn: next - elapsed } : {}),
  }
}

export function useConnectionNotice(
  connection: WsConnectionState,
  failures = 0,
  foregroundTick = 0,
): ConnectionNotice {
  const ready = connection === 'ready'
  const [track, setTrack] = useState(() => ({
    ready,
    since: Date.now(),
    everReady: ready,
    foregroundTick,
  }))
  const [, setTick] = useState(0)

  if (track.ready !== ready || (!ready && track.foregroundTick !== foregroundTick)) {
    setTrack({
      ready,
      since: Date.now(),
      everReady: track.everReady || ready,
      foregroundTick,
    })
  } else if (track.foregroundTick !== foregroundTick) {
    setTrack(prev => ({ ...prev, foregroundTick }))
  }

  const notice = computeConnectionNotice({
    connection,
    since: track.since,
    now: Date.now(),
    everReady: track.everReady,
    failures,
  })

  useEffect(() => {
    if (notice.recheckIn === undefined) return
    const timer = setTimeout(() => setTick(n => n + 1), notice.recheckIn)
    return () => clearTimeout(timer)
  }, [notice.recheckIn, track.since])

  return notice
}
