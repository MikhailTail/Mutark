/**
 * 统一扫码建机器人 / 扫码登录中间态 Hook（useQrBinding）
 *
 * 复刻 cc-haha 的抗抖动扫码体验：
 *   - 支持服务端返回的 qrDataUrl，缺失时本地使用 qrcode 兜底生成高清图；
 *   - 遵循平台动态轮询间隔（如飞书 RFC 8628 slow_down）；
 *   - 连续容忍最多 3 次瞬时网络轮询错误而不中断扫码会话；
 *   - 支持二维码轮换自动重绘（如 QQ）；
 *   - 组件卸载或主动取消时自动调用 cancel 清理后端会话。
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import QRCode from 'qrcode'
import type { ImAdapterConfig } from '../api/imAdapters'

export type QrBindingStatus =
  | 'idle'
  | 'starting'
  | 'waiting'
  | 'scanned'
  | 'success'
  | 'expired'
  | 'error'

export interface QrStartResponse {
  sessionKey: string
  qrDataUrl?: string
  verificationUrl?: string
  intervalMs: number
  expiresAt?: number
  message: string
}

export interface QrPollResponse {
  status: 'waiting' | 'scanned' | 'success' | 'expired' | 'error'
  message?: string
  intervalMs?: number
  qrDataUrl?: string
  verificationUrl?: string
  config?: ImAdapterConfig
}

export interface UseQrBindingOptions {
  start: () => Promise<QrStartResponse>
  poll: (sessionKey: string) => Promise<QrPollResponse>
  cancel?: (sessionKey: string) => Promise<void>
  onSuccess?: (config?: ImAdapterConfig) => void
}

const MAX_TRANSPORT_ERRORS = 3

async function ensureQrImage(qrDataUrl?: string, fallbackText?: string): Promise<string | null> {
  if (qrDataUrl) return qrDataUrl
  if (!fallbackText) return null
  try {
    return await QRCode.toDataURL(fallbackText, { margin: 1, width: 220 })
  } catch {
    return null
  }
}

export function useQrBinding(options: UseQrBindingOptions) {
  const [status, setStatus] = useState<QrBindingStatus>('idle')
  const [qrImage, setQrImage] = useState<string | null>(null)
  const [verificationUrl, setVerificationUrl] = useState<string | null>(null)
  const [message, setMessage] = useState<string>('')
  const [expiresAt, setExpiresAt] = useState<number | null>(null)

  const optsRef = useRef(options)
  optsRef.current = options
  const sessionKeyRef = useRef<string | null>(null)
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const generationRef = useRef(0)
  const transportErrorsRef = useRef(0)

  const clearTimer = useCallback(() => {
    if (timerRef.current) {
      clearTimeout(timerRef.current)
      timerRef.current = null
    }
  }, [])

  const stopSession = useCallback(
    (notifyBackend: boolean) => {
      generationRef.current += 1
      clearTimer()
      const key = sessionKeyRef.current
      sessionKeyRef.current = null
      if (notifyBackend && key && optsRef.current.cancel) {
        void optsRef.current.cancel(key)
      }
    },
    [clearTimer],
  )

  const cancel = useCallback(() => {
    stopSession(true)
    setStatus('idle')
    setQrImage(null)
    setVerificationUrl(null)
    setMessage('')
    setExpiresAt(null)
  }, [stopSession])

  const begin = useCallback(async () => {
    stopSession(true)
    const gen = generationRef.current
    transportErrorsRef.current = 0
    setStatus('starting')
    setQrImage(null)
    setVerificationUrl(null)
    setExpiresAt(null)
    setMessage('正在生成二维码...')

    try {
      const started = await optsRef.current.start()
      if (generationRef.current !== gen) return
      sessionKeyRef.current = started.sessionKey
      const img = await ensureQrImage(started.qrDataUrl, started.verificationUrl)
      if (generationRef.current !== gen) return
      setQrImage(img)
      setVerificationUrl(started.verificationUrl ?? null)
      setExpiresAt(started.expiresAt ?? null)
      setMessage(started.message)
      setStatus('waiting')

      const schedulePoll = (delayMs: number) => {
        clearTimer()
        timerRef.current = setTimeout(async () => {
          if (generationRef.current !== gen || !sessionKeyRef.current) return
          const activeKey = sessionKeyRef.current
          try {
            const polled = await optsRef.current.poll(activeKey)
            if (generationRef.current !== gen) return
            transportErrorsRef.current = 0

            if (polled.qrDataUrl || polled.verificationUrl) {
              const nextImg = await ensureQrImage(polled.qrDataUrl, polled.verificationUrl)
              if (generationRef.current !== gen) return
              if (nextImg) setQrImage(nextImg)
              if (polled.verificationUrl) setVerificationUrl(polled.verificationUrl)
            }

            if (polled.status === 'success') {
              sessionKeyRef.current = null
              clearTimer()
              setStatus('success')
              setMessage(polled.message || '绑定成功，正在启动机器人长连接...')
              optsRef.current.onSuccess?.(polled.config)
              return
            }

            if (polled.status === 'expired') {
              sessionKeyRef.current = null
              clearTimer()
              setStatus('expired')
              setMessage(polled.message || '二维码已过期，请重新生成。')
              return
            }

            if (polled.status === 'error') {
              sessionKeyRef.current = null
              clearTimer()
              setStatus('error')
              setMessage(polled.message || '授权失败，请重试。')
              return
            }

            setStatus(polled.status === 'scanned' ? 'scanned' : 'waiting')
            if (polled.message) setMessage(polled.message)
            schedulePoll(Math.max(1_000, polled.intervalMs ?? delayMs))
          } catch (err) {
            if (generationRef.current !== gen) return
            transportErrorsRef.current += 1
            if (transportErrorsRef.current >= MAX_TRANSPORT_ERRORS) {
              sessionKeyRef.current = null
              clearTimer()
              setStatus('error')
              setMessage(err instanceof Error ? err.message : '网络轮询失败，请重试。')
            } else {
              schedulePoll(Math.max(2_000, delayMs))
            }
          }
        }, delayMs)
      }

      schedulePoll(Math.max(1_500, started.intervalMs))
    } catch (err) {
      if (generationRef.current !== gen) return
      setStatus('error')
      setMessage(err instanceof Error ? err.message : '生成二维码失败')
    }
  }, [clearTimer, stopSession])

  useEffect(() => {
    return () => {
      stopSession(true)
    }
  }, [stopSession])

  return {
    status,
    qrImage,
    verificationUrl,
    message,
    expiresAt,
    begin,
    cancel,
  }
}
