import { useId, useState } from 'react'
import type { ChatItem } from '../../stores/sessionStore'
import { ElapsedTime } from './ToolCallRow'
import { formatDuration } from './toolPresentation'
import './activity.css'

export function CompactionDivider({ item, startedAt }: { item?: ChatItem; startedAt?: number }) {
  const [mountedAt] = useState(Date.now)
  const [openId, setOpenId] = useState<string>()
  const detailsId = useId()
  const expanded = item && openId === item.id
  const hasStats = item && (item.savedChars != null || item.summaryChars != null || item.durationMs != null)
  const label = (
    <>
      <svg width="16" height="16" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden>
        <path d="M5 14H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v1" />
        <rect x="6" y="6" width="12" height="12" rx="2" />
        <path d="M9 10h6m-6 4h4" />
      </svg>
      上下文已压缩
    </>
  )
  return (
    <div className="compaction-divider">
      <div className="compaction-rule">
        {!item ? (
          <span className="compaction-label">
            <span className="activity-spinner" aria-hidden />
            <span role="status">上下文正在压缩</span>
            <ElapsedTime startedAt={startedAt ?? mountedAt} />
          </span>
        ) : hasStats ? (
          <button
            type="button"
            className="compaction-label"
            aria-expanded={expanded}
            aria-controls={expanded ? detailsId : undefined}
            onClick={() => setOpenId(expanded ? undefined : item.id)}
          >{label}</button>
        ) : <span className="compaction-label">{label}</span>}
      </div>
      {expanded && item && (
        <div id={detailsId} className="compaction-details">
          {item.savedChars != null && <span>释放 {item.savedChars.toLocaleString('zh-CN')} 字符</span>}
          {item.summaryChars != null && <span>摘要 {item.summaryChars.toLocaleString('zh-CN')} 字符</span>}
          {item.durationMs != null && <span>耗时 {formatDuration(item.durationMs)}</span>}
        </div>
      )}
    </div>
  )
}
