/**
 * ContextUsagePopover —— 输入框工具栏上下文圆环按钮与悬浮明细卡片（cc-haha 风格）
 *
 * 替代原来堆在输入框上方的横条：点击工具栏上下文圆环后，在按钮上方弹出详情卡片，
 * 包含模型名、剩余比例进度条、来源/压缩阈值/输出/条目指标网格，以及可折叠的「构成明细」。
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import type { SessionBucket } from '../../stores/sessionStore'

const SOURCE_LABEL: Record<string, string> = {
  api: 'API 返回',
  known: '已知模型表',
  default: '默认值',
  measured: '运行时探测',
  '': '自动',
}

function fmt(n: number): string {
  return Math.round(n).toLocaleString('en-US')
}

function fmtShort(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1).replace(/\.0$/, '')}M`
  if (n >= 1_000) return `${Math.round(n / 1_000)}K`
  return String(Math.round(n))
}

export function ContextUsagePopover({
  bucket,
  model,
}: {
  bucket: SessionBucket
  model?: string
}) {
  const [open, setOpen] = useState(false)
  const [detailOpen, setDetailOpen] = useState(true)
  const triggerRef = useRef<HTMLButtonElement | null>(null)
  const panelRef = useRef<HTMLDivElement | null>(null)
  const [pos, setPos] = useState<{ left: number; top?: number; bottom?: number } | null>(null)

  const hasCtx = bucket.contextWindow > 0
  const used = bucket.contextUsed
  const win = bucket.contextWindow
  const remaining = Math.max(0, win - used)
  const remPct = hasCtx ? Math.round((remaining / win) * 100) : 0
  const usedPct = hasCtx ? Math.min(100, Math.max(0, Math.round((used / win) * 100))) : 0
  const tone = !hasCtx ? 'empty' : remPct > 25 ? 'ok' : remPct > 10 ? 'warn' : 'danger'
  const r = 6
  const c = 2 * Math.PI * r
  const dash = hasCtx ? (usedPct / 100) * c : 0

  const updatePos = () => {
    if (!triggerRef.current) return
    const rect = triggerRef.current.getBoundingClientRect()
    const cardW = 304
    const estH = 340
    const openUp = rect.top - estH > 12 || rect.top > window.innerHeight - rect.bottom
    setPos({
      left: Math.max(8, Math.min(rect.right - cardW, window.innerWidth - cardW - 8)),
      ...(openUp ? { bottom: window.innerHeight - rect.top + 8 } : { top: rect.bottom + 8 }),
    })
  }

  useEffect(() => {
    if (!open) return
    updatePos()
    const onDown = (e: MouseEvent) => {
      const t = e.target as Node
      if (triggerRef.current?.contains(t) || panelRef.current?.contains(t)) return
      setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false)
    }
    const onResize = () => updatePos()
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    window.addEventListener('resize', onResize)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
      window.removeEventListener('resize', onResize)
    }
  }, [open])

  // 按字符量占比估算当前会话构成（Messages vs 工具调用/结果）
  const breakdown = useMemo(() => {
    if (!hasCtx || used <= 0) return []
    let msgChars = 0
    let toolChars = 0
    for (const it of bucket.items) {
      if (it.kind === 'user' || it.kind === 'assistant_text') {
        msgChars += (it.text?.length ?? 0)
      } else if (it.kind === 'tool_call') {
        toolChars += JSON.stringify(it.input ?? {}).length + (it.result?.content?.length ?? 0)
      }
    }
    const total = msgChars + toolChars
    if (total <= 0) {
      return [{ label: 'Messages', tokens: used, color: '#7c3aed' }]
    }
    const msgTokens = Math.round((msgChars / total) * used)
    const toolTokens = Math.max(0, used - msgTokens)
    return [
      { label: 'Messages', tokens: msgTokens, color: '#7c3aed' },
      ...(toolTokens > 0 ? [{ label: '工具调用与输出', tokens: toolTokens, color: '#0ea5e9' }] : []),
    ]
  }, [bucket.items, hasCtx, used])

  const thresholdPct = hasCtx && bucket.contextThreshold > 0
    ? Math.round((bucket.contextThreshold / win) * 100)
    : 0

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        className={`composer-ctx-btn ${tone} ${open ? 'active' : ''}`}
        title={hasCtx ? `上下文已用 ${usedPct}%（点击查看明细）` : '上下文用量（暂无数据）'}
        disabled={!hasCtx}
        aria-expanded={open}
        onClick={() => setOpen(v => !v)}
      >
        <svg width="16" height="16" viewBox="0 0 16 16" className="composer-ctx-svg" aria-hidden="true">
          <circle cx="8" cy="8" r={r} fill="none" stroke="currentColor" strokeOpacity="0.22" strokeWidth="1.8" />
          {hasCtx && (
            <circle
              cx="8"
              cy="8"
              r={r}
              fill="none"
              stroke="currentColor"
              strokeWidth="1.8"
              strokeDasharray={`${dash} ${c}`}
              strokeLinecap="round"
              transform="rotate(-90 8 8)"
            />
          )}
        </svg>
        <span className="composer-ctx-text">{hasCtx ? `${usedPct}%` : '--'}</span>
      </button>

      {open &&
        pos &&
        hasCtx &&
        createPortal(
          <div
            ref={panelRef}
            className="ctx-popover"
            role="dialog"
            aria-label="上下文用量明细"
            style={{ position: 'fixed', left: pos.left, top: pos.top, bottom: pos.bottom }}
          >
            <div className="ctx-pop-head">
              <div className="ctx-pop-title">上下文</div>
              {model && <div className="ctx-pop-model">{model}</div>}
            </div>

            <div className="ctx-pop-remain">
              <div className="ctx-pop-remain-row">
                <span className="ctx-pop-label">已使用</span>
                <span className={`ctx-pop-big ${tone}`}>{usedPct}%</span>
              </div>
              <div className="ctx-pop-bar" aria-hidden="true">
                <div className={`ctx-pop-fill ${tone}`} style={{ width: `${usedPct}%` }} />
              </div>
              <div className="ctx-pop-sub">
                已使用 {fmt(used)} · 剩余 {fmt(remaining)} ({remPct}%) · 窗口 {fmt(win)}
              </div>
            </div>

            <div className="ctx-pop-divider" />

            <div className="ctx-pop-grid">
              <div className="ctx-pop-cell">
                <span className="ctx-pop-label">窗口来源</span>
                <span className="ctx-pop-val">{SOURCE_LABEL[bucket.contextSource] ?? bucket.contextSource}</span>
              </div>
              <div className="ctx-pop-cell">
                <span className="ctx-pop-label">自动压缩阈值</span>
                <span className="ctx-pop-val">
                  {bucket.contextThreshold > 0 ? `${fmtShort(bucket.contextThreshold)} (${thresholdPct}%)` : '--'}
                </span>
              </div>
              <div className="ctx-pop-cell">
                <span className="ctx-pop-label">最近输出</span>
                <span className="ctx-pop-val">
                  {bucket.lastOutputTokens > 0 ? `${fmt(bucket.lastOutputTokens)} tok` : '--'}
                </span>
              </div>
              <div className="ctx-pop-cell">
                <span className="ctx-pop-label">剩余空间</span>
                <span className="ctx-pop-val">{fmtShort(remaining)}</span>
              </div>
            </div>

            <div className="ctx-pop-divider" />

            <button
              type="button"
              className="ctx-pop-collapse"
              onClick={() => setDetailOpen(v => !v)}
              aria-expanded={detailOpen}
            >
              <span className={`ctx-pop-caret ${detailOpen ? 'open' : ''}`}>›</span>
              <span>构成明细</span>
              <span className="ctx-pop-collapse-total">{fmtShort(used)}</span>
            </button>

            {detailOpen && (
              <div className="ctx-pop-breakdown">
                {breakdown.map(row => {
                  const pct = Math.min(100, Math.max(0, (row.tokens / win) * 100))
                  return (
                    <div key={row.label} className="ctx-pop-bk-item">
                      <div className="ctx-pop-bk-row">
                        <span className="ctx-pop-bk-name">{row.label}</span>
                        <span className="ctx-pop-bk-val">{fmt(row.tokens)}</span>
                      </div>
                      <div className="ctx-pop-bar thin">
                        <div
                          className="ctx-pop-fill"
                          style={{ width: `${Math.max(2, pct)}%`, background: row.color }}
                        />
                      </div>
                    </div>
                  )
                })}
                <div className="ctx-pop-bk-note">按当前会话字符占比估算</div>
              </div>
            )}
          </div>,
          document.body,
        )}
    </>
  )
}

