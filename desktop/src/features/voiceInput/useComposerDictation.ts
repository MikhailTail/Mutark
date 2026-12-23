/**
 * 输入框语音听写状态机（参考 cc-haha useComposerDictation.ts）
 */

import { useCallback, useEffect, useRef, useState, type RefObject } from 'react'
import { voiceApi } from '../../api/voice'
import { useVoiceInputStore } from '../../stores/voiceInputStore'
import { startRecording, VoiceRecorderError, type ActiveRecording } from './recorder'

export type DictationPhase = 'idle' | 'starting' | 'recording' | 'transcribing'

const MIN_SECONDS = 0.4
const ISSUE_TIMEOUT_MS = 8_000

const RECORDER_MSG: Record<string, string> = {
  permission: '麦克风权限被拒绝，请在系统或应用设置中允许访问麦克风。',
  'no-device': '未检测到可用的麦克风设备。',
  'device-busy': '麦克风正被其他程序占用，请关闭后重试。',
  unavailable: '当前环境不支持语音录制。',
  interrupted: '录音中断：麦克风意外断开。',
}

export interface ComposerDictation {
  phase: DictationPhase
  startedAt: number
  limitSeconds: number
  sendRequested: boolean
  issue: string | null
  toggle: () => void
  stopAndSend: () => void
  cancel: () => void
  dismissIssue: () => void
  getLevel: () => number
}

export function useComposerDictation(options: {
  baseUrl?: string
  textareaRef: RefObject<HTMLTextAreaElement | null>
  value: string
  onChange: (next: string) => void
  onSubmit?: () => void
  disabled?: boolean
}): ComposerDictation {
  const { baseUrl, textareaRef, value, onChange, onSubmit, disabled } = options
  const catalog = useVoiceInputStore(s => s.catalog)

  const [phase, setPhase] = useState<DictationPhase>('idle')
  const [startedAt, setStartedAt] = useState(0)
  const [limitSeconds, setLimitSeconds] = useState(120)
  const [sendRequested, setSendRequested] = useState(false)
  const [issue, setIssue] = useState<string | null>(null)

  const recRef = useRef<ActiveRecording | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const sendFlagRef = useRef(false)
  const valueRef = useRef(value)
  const onChangeRef = useRef(onChange)
  const onSubmitRef = useRef(onSubmit)
  const submitAfterWriteRef = useRef(false)

  valueRef.current = value
  onChangeRef.current = onChange
  onSubmitRef.current = onSubmit

  useEffect(() => {
    if (!submitAfterWriteRef.current) return
    submitAfterWriteRef.current = false
    onSubmitRef.current?.()
  }, [value])

  useEffect(() => {
    if (!issue) return
    const t = setTimeout(() => setIssue(null), ISSUE_TIMEOUT_MS)
    return () => clearTimeout(t)
  }, [issue])

  const cleanup = useCallback(() => {
    abortRef.current?.abort()
    abortRef.current = null
    recRef.current?.cancel()
    recRef.current = null
    sendFlagRef.current = false
    setSendRequested(false)
    setPhase('idle')
  }, [])

  useEffect(() => cleanup, [cleanup])

  const insertText = useCallback((rawText: string, shouldSend: boolean) => {
    const text = rawText.trim()
    if (!text) {
      setIssue('未检测到有效语音内容。')
      return
    }
    const el = textareaRef.current
    const cur = valueRef.current
    const start = el && typeof el.selectionStart === 'number' ? el.selectionStart : cur.length
    const end = el && typeof el.selectionEnd === 'number' ? el.selectionEnd : cur.length
    const before = cur.slice(0, start)
    const after = cur.slice(end)
    const sepBefore = before && !/\s$/.test(before) ? ' ' : ''
    const sepAfter = after && !/^\s/.test(after) ? ' ' : ''
    const next = `${before}${sepBefore}${text}${sepAfter}${after}`
    if (shouldSend) submitAfterWriteRef.current = true
    onChangeRef.current(next)
    requestAnimationFrame(() => {
      const target = textareaRef.current
      if (!target) return
      target.focus()
      const pos = before.length + sepBefore.length + text.length
      try { target.setSelectionRange(pos, pos) } catch { /* ignore */ }
    })
  }, [textareaRef])

  const finishRecording = useCallback(async (shouldSend: boolean) => {
    const rec = recRef.current
    if (!rec) return
    sendFlagRef.current = shouldSend
    setSendRequested(shouldSend)
    setPhase('transcribing')

    const controller = new AbortController()
    abortRef.current = controller
    try {
      const { wav, seconds } = await rec.stop()
      recRef.current = null
      if (seconds < MIN_SECONDS) {
        setIssue('说话时间太短，请按住或稍后再停止。')
        setPhase('idle')
        setSendRequested(false)
        return
      }
      const prefs = useVoiceInputStore.getState().catalog?.preferences
      const res = await voiceApi.transcribe(wav, {
        baseUrl: baseUrl || undefined,
        providerId: prefs?.providerId || 'sensevoice-local',
        language: prefs?.language || 'auto',
        signal: controller.signal,
      })
      if (controller.signal.aborted) return
      insertText(res.text, sendFlagRef.current)
    } catch (err) {
      if (!controller.signal.aborted) {
        const msg =
          err instanceof VoiceRecorderError
            ? RECORDER_MSG[err.code] || err.message
            : (err as Error).message || '语音识别失败'
        setIssue(msg)
      }
    } finally {
      if (abortRef.current === controller) abortRef.current = null
      recRef.current = null
      sendFlagRef.current = false
      setSendRequested(false)
      setPhase('idle')
    }
  }, [baseUrl, insertText])

  const start = useCallback(async () => {
    if (disabled || phase !== 'idle') return
    setIssue(null)
    const maxSec = catalog?.limits.maxAudioSeconds ?? 120
    setLimitSeconds(maxSec)
    setPhase('starting')
    const controller = new AbortController()
    abortRef.current = controller
    try {
      const rec = await startRecording({
        maxSeconds: maxSec,
        signal: controller.signal,
        onLimitReached: () => { void finishRecording(false) },
        onInterrupted: err => {
          setIssue(RECORDER_MSG[err.code] || err.message)
          cleanup()
        },
      })
      if (controller.signal.aborted) {
        rec.cancel()
        return
      }
      recRef.current = rec
      abortRef.current = null
      setStartedAt(Date.now())
      setPhase('recording')
    } catch (err) {
      if (!controller.signal.aborted) {
        const msg =
          err instanceof VoiceRecorderError
            ? RECORDER_MSG[err.code] || err.message
            : (err as Error).message || '无法打开麦克风'
        setIssue(msg)
      }
      setPhase('idle')
      abortRef.current = null
    }
  }, [disabled, phase, catalog, finishRecording, cleanup])

  const toggle = useCallback(() => {
    if (phase === 'idle') void start()
    else if (phase === 'recording') void finishRecording(false)
    else if (phase === 'starting') cleanup()
  }, [phase, start, finishRecording, cleanup])

  const stopAndSend = useCallback(() => {
    if (phase === 'recording') void finishRecording(true)
    else if (phase === 'transcribing') {
      sendFlagRef.current = true
      setSendRequested(true)
    }
  }, [phase, finishRecording])

  const getLevel = useCallback(() => recRef.current?.getLevel() ?? 0, [])

  return {
    phase,
    startedAt,
    limitSeconds,
    sendRequested,
    issue,
    toggle,
    stopAndSend,
    cancel: cleanup,
    dismissIssue: () => setIssue(null),
    getLevel,
  }
}
