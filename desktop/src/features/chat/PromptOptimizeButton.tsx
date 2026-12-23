/**
 * PromptOptimizeButton —— 输入框一键「优化提示词」按钮（对齐 cc-haha v0.9.6）
 *
 * 中间态与交互：
 *   - 空白或以 `/` 开头的斜杠命令禁用优化
 *   - 优化中：按钮切换为填充强调色 + Spinner，再次点击即可取消（同步发 DELETE 取消后端请求）
 *   - 切换会话或手动修改草稿时自动取消在途请求，防止旧结果覆盖新草稿
 *   - 优化结果与原文相同：弹出轻量提示「提示词已足够清晰，无需调整」
 *   - 优化完成：弹出「✓ 已优化提示词 | 恢复原文」玻璃胶囊，悬停/聚焦暂停倒计时，8s 后自动收起
 */

import { useCallback, useEffect, useRef, useState, type FocusEvent } from 'react'
import { cancelOptimizePrompt, optimizePrompt, type ProviderInput } from '../../api/client'
import { IconSparkle } from '../../components/icons'

const PROMPT_OPTIMIZE_NOTICE_MS = 8_000

export function isOptimizablePrompt(text: string): boolean {
  const trimmed = text.trim()
  return trimmed.length > 0 && !trimmed.startsWith('/')
}

export function PromptOptimizeButton({
  baseUrl,
  sessionId,
  workDir,
  value,
  onChange,
  provider,
  model,
  disabled,
}: {
  baseUrl?: string
  sessionId?: string | null
  workDir?: string
  value: string
  onChange: (next: string) => void
  provider?: ProviderInput
  model?: string
  disabled?: boolean
}) {
  const [isOptimizing, setIsOptimizing] = useState(false)
  const [restoreSnapshot, setRestoreSnapshot] = useState<{ id: number; text: string } | null>(null)
  const [notice, setNotice] = useState<{ tone: 'info' | 'err'; text: string } | null>(null)
  const [attended, setAttended] = useState(false)

  const activeRef = useRef<{
    requestId: string
    sessionId: string | null | undefined
    controller: AbortController
    baselineText: string
  } | null>(null)
  const applyingRef = useRef(false)
  const latestValueRef = useRef(value)
  const noticeIdRef = useRef(0)
  const toastTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  latestValueRef.current = value

  const showNotice = useCallback((tone: 'info' | 'err', text: string) => {
    setNotice({ tone, text })
    if (toastTimerRef.current) clearTimeout(toastTimerRef.current)
    toastTimerRef.current = setTimeout(() => setNotice(null), 5_000)
  }, [])

  const cancel = useCallback(() => {
    const active = activeRef.current
    if (!active) return
    activeRef.current = null
    active.controller.abort()
    setIsOptimizing(false)
    if (baseUrl) {
      void cancelOptimizePrompt(baseUrl, active.requestId, active.sessionId)
    }
  }, [baseUrl])

  // 切换会话或卸载时中止在途请求，防止覆盖其他会话草稿
  useEffect(() => {
    setRestoreSnapshot(null)
    setNotice(null)
    return () => {
      cancel()
    }
  }, [sessionId, cancel])

  // 草稿被用户手动改动时：中止在途优化并收起恢复条
  useEffect(() => {
    if (applyingRef.current) {
      applyingRef.current = false
      return
    }
    if (activeRef.current && value !== activeRef.current.baselineText) {
      cancel()
    }
    if (!value.trim() && restoreSnapshot) {
      setRestoreSnapshot(null)
    }
  }, [value, cancel, restoreSnapshot])

  // 恢复提示条 8s 自动收起；鼠标悬停或键盘聚焦时暂停计时
  const snapshotId = restoreSnapshot?.id
  useEffect(() => {
    setAttended(false)
  }, [snapshotId])

  useEffect(() => {
    if (snapshotId === undefined || attended) return
    const timer = setTimeout(() => setRestoreSnapshot(null), PROMPT_OPTIMIZE_NOTICE_MS)
    return () => clearTimeout(timer)
  }, [attended, snapshotId])

  useEffect(() => {
    return () => {
      if (toastTimerRef.current) clearTimeout(toastTimerRef.current)
    }
  }, [])

  const canOptimize = !disabled && isOptimizablePrompt(value)

  const optimize = async () => {
    if (disabled || !canOptimize || activeRef.current) return
    if (!baseUrl) {
      showNotice('err', 'runtime 尚未就绪，请稍后再试')
      return
    }
    if (!provider?.apiKey) {
      showNotice('err', '请先在「设置 → 模型与供应商」中配置 API Key')
      return
    }

    const requestId =
      typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
        ? crypto.randomUUID()
        : `${Date.now()}-${Math.random().toString(16).slice(2)}`
    const controller = new AbortController()
    const active = {
      requestId,
      sessionId,
      controller,
      baselineText: value,
    }
    activeRef.current = active
    setRestoreSnapshot(null)
    setNotice(null)
    setIsOptimizing(true)

    try {
      const res = await optimizePrompt(
        baseUrl,
        {
          requestId,
          sessionId,
          prompt: value,
          workDir,
          provider,
          model: model || provider.defaultModel,
        },
        controller.signal,
      )
      if (activeRef.current !== active || controller.signal.aborted) return
      if (latestValueRef.current !== active.baselineText) return

      const nextText = res.optimizedPrompt.trim()
      if (!nextText) return

      if (nextText === active.baselineText.trim()) {
        showNotice('info', '提示词已足够清晰，无需调整')
        return
      }

      applyingRef.current = true
      onChange(nextText)
      setRestoreSnapshot({ id: ++noticeIdRef.current, text: active.baselineText })
    } catch (e) {
      if (activeRef.current !== active || controller.signal.aborted) return
      const err = e as Error & { name?: string; code?: string }
      if (err.name === 'AbortError' || err.code === 'PROMPT_OPTIMIZE_CANCELLED') return
      showNotice('err', err.message || '优化提示词失败')
    } finally {
      if (activeRef.current === active) {
        activeRef.current = null
        setIsOptimizing(false)
      }
    }
  }

  const restore = () => {
    if (!restoreSnapshot) return
    const prev = restoreSnapshot.text
    setRestoreSnapshot(null)
    applyingRef.current = true
    onChange(prev)
  }

  const handleBlur = (e: FocusEvent<HTMLDivElement>) => {
    if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
      setAttended(false)
    }
  }

  return (
    <div className="prompt-opt-wrap" data-testid="prompt-optimize">
      <button
        type="button"
        className={`prompt-opt-btn ${isOptimizing ? 'optimizing' : ''} ${restoreSnapshot ? 'active' : ''}`}
        disabled={!isOptimizing && !canOptimize}
        aria-busy={isOptimizing ? 'true' : undefined}
        title={
          isOptimizing
            ? '取消优化'
            : value.trim().startsWith('/')
              ? '斜杠命令无需优化'
              : canOptimize
                ? '优化提示词'
                : '请先输入提示词'
        }
        aria-label={isOptimizing ? '取消优化' : '优化提示词'}
        onMouseDown={e => e.preventDefault()}
        onClick={() => {
          if (isOptimizing) cancel()
          else void optimize()
        }}
      >
        {isOptimizing ? <span className="prompt-opt-spinner" aria-hidden="true" /> : <IconSparkle size={15} />}
      </button>

      {notice && !isOptimizing && (
        <div className={`prompt-opt-popover ${notice.tone === 'err' ? 'err' : 'info'}`} role="alert">
          <span>{notice.text}</span>
          <button type="button" onClick={() => setNotice(null)} aria-label="关闭提示">×</button>
        </div>
      )}

      {restoreSnapshot && !isOptimizing && !notice && (
        <div
          role="status"
          className="prompt-opt-popover ok"
          onPointerEnter={() => setAttended(true)}
          onPointerLeave={() => setAttended(false)}
          onFocus={() => setAttended(true)}
          onBlur={handleBlur}
        >
          <span className="prompt-opt-check" aria-hidden="true">✓</span>
          <span className="prompt-opt-tag">已优化提示词</span>
          <button
            type="button"
            className="prompt-opt-link"
            onMouseDown={e => e.preventDefault()}
            onClick={restore}
          >
            恢复原文
          </button>
        </div>
      )}
    </div>
  )
}
