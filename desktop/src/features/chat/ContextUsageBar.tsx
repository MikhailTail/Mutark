/**
 * ContextUsageBar —— 输入框下方的上下文用量条
 *
 * 展示：进度条 + 已使用 / 窗口 / 剩余%；点击展开明细（来源、自动压缩阈值）。
 * 数据来自后端 `context_usage` 事件（真实输入 token）。窗口为 0（尚无数据）时不渲染。
 */

import { useState } from 'react'
import type { SessionBucket } from '../../stores/sessionStore'

const SOURCE_LABEL: Record<string, string> = {
  api: 'API 返回',
  known: '已知模型表',
  default: '默认值',
  measured: '运行时探测',
  '': '自动',
}

function fmt(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2).replace(/0$/, '').replace(/\.$/, '')}M`
  if (n >= 1000) return n.toLocaleString('en-US')
  return String(n)
}

export function ContextUsageBar({ bucket }: { bucket: SessionBucket }) {
  const [open, setOpen] = useState(false)
  if (!bucket.contextWindow) return null

  const used = bucket.contextUsed
  const win = bucket.contextWindow
  const remaining = Math.max(0, win - used)
  const remPct = Math.round((remaining / win) * 100)
  const usedPct = Math.min(100, Math.max(0, (used / win) * 100))
  // 颜色：>25% 剩余 绿，>10% 黄，否则红
  const tone = remPct > 25 ? 'ok' : remPct > 10 ? 'warn' : 'danger'

  return (
    <div className="ctx-usage">
      <button className="ctx-usage-head" onClick={() => setOpen(v => !v)} title="查看上下文明细">
        <span className="ctx-usage-label">上下文</span>
        <span className={`ctx-usage-pct ${tone}`}>{remPct}%</span>
        <span className="ctx-usage-caret">{open ? '▾' : '▸'}</span>
      </button>
      <div className="ctx-usage-bar" aria-hidden>
        <div className={`ctx-usage-fill ${tone}`} style={{ width: `${usedPct}%` }} />
      </div>
      <div className="ctx-usage-line">
        已使用 {fmt(used)} · 窗口 {fmt(win)} · 剩余 {remPct}%
      </div>
      {open && (
        <div className="ctx-usage-detail">
          <div className="ctx-usage-row">
            <span>窗口来源</span>
            <span>{SOURCE_LABEL[bucket.contextSource] ?? bucket.contextSource}</span>
          </div>
          <div className="ctx-usage-row">
            <span>自动压缩阈值</span>
            <span>{fmt(bucket.contextThreshold)}（窗口 {Math.round((bucket.contextThreshold / win) * 100)}%）</span>
          </div>
          <div className="ctx-usage-row">
            <span>剩余</span>
            <span>{fmt(remaining)} tokens</span>
          </div>
        </div>
      )}
    </div>
  )
}
