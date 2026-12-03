/**
 * RunningIndicator —— 运行中的"思考中/进行中"反馈
 *
 * 参考 cc-haha 的 live status：转圈 + 状态文字（思考中…/执行工具中…）+ 计时 + token。
 * 仅在主对话运行中显示；结束（done/idle/failed）自动消失。
 */

import { useEffect, useState } from 'react'
import type { SessionBucket } from '../../stores/sessionStore'

const LABEL: Record<string, string> = {
  building_context: '准备中…',
  model_streaming: '思考中…',
  dispatching_tools: '执行工具中…',
  compacting: '上下文正在压缩…',
  awaiting_permission: '等待批准…',
}

export function RunningIndicator({ bucket }: { bucket: SessionBucket }) {
  const [now, setNow] = useState(Date.now())
  const running = ['building_context', 'model_streaming', 'dispatching_tools', 'compacting', 'awaiting_permission'].includes(
    bucket.runStatus,
  )

  useEffect(() => {
    if (!running) return
    const t = setInterval(() => setNow(Date.now()), 500)
    return () => clearInterval(t)
  }, [running])

  if (!running) return null

  const secs = bucket.turnStartedAt ? Math.max(0, Math.floor((now - bucket.turnStartedAt) / 1000)) : 0
  const label = LABEL[bucket.runStatus] ?? '处理中…'

  return (
    <div className="running-indicator">
      <span className="ri-spinner" aria-hidden />
      <span className="ri-label">{label}</span>
      <span className="ri-meta">
        {secs} 秒
        {bucket.lastOutputTokens > 0 && (
          <>
            <span className="ri-sep">·</span>↓ {bucket.lastOutputTokens} tokens
          </>
        )}
      </span>
    </div>
  )
}
