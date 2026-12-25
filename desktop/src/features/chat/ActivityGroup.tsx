import { useId, useState } from 'react'
import type { ChatItem } from '../../stores/sessionStore'
import { activityStatus, activityTiming, activityTitle } from './activityGroupModel'
import { ElapsedTime, ToolCallRow, ToolDetails } from './ToolCallRow'
import { McpAppFrame } from './McpAppFrame'
import { formatDuration } from './toolPresentation'
import './activity.css'

export function ActivityGroup({ items, live }: { items: ChatItem[]; live: boolean }) {
  const firstId = items[0]?.id
  const [choice, setChoice] = useState<{ id: string | undefined; expanded: boolean }>()
  const detailsId = useId()
  const { running, queued, failed } = activityStatus(items)
  const timing = activityTiming(items)
  // live 表示当前工作段。工具全部返回后到下一段正文到来之间仍保持展开。
  const expanded = choice && choice.id === firstId ? choice.expanded : live
  if (!items.length) return null
  const title = activityTitle(items)
  // 将 MCP App 交互视图（如 CAD 3D 视口）提升至折叠区外常驻展示，
  // 避免单工具分支（items.length === 1）跳过 ToolCallRow 不渲染，也避免回合结束后折叠卸载视口。
  const mcpAppItems = items.filter(it => it.result && (it.toolName ?? '').startsWith('mcp__'))
  return (
    <section className="activity-group" aria-label="工具活动">
      <button
        type="button"
        className="activity-summary"
        aria-expanded={expanded}
        aria-controls={expanded ? detailsId : undefined}
        title={title}
        onClick={() => setChoice({ id: firstId, expanded: !expanded })}
      >
        {running && live && <span className="activity-spinner" aria-hidden />}
        <span className="activity-title">{title}</span>
        {queued && !running && <span className="activity-state">排队中</span>}
        {failed > 0 && <span className="activity-failed">{failed} 项未成功</span>}
        {live && timing.startedAt != null && <ElapsedTime startedAt={timing.startedAt} />}
        {timing.durationMs != null && <span className="activity-duration">{formatDuration(timing.durationMs)}</span>}
        <span className={`activity-chevron${expanded ? ' open' : ''}`} aria-hidden>›</span>
      </button>
      {mcpAppItems.map(item => (
        <McpAppFrame
          key={`app-${item.id}`}
          toolName={item.toolName!}
          input={(item.input ?? {}) as Record<string, unknown>}
          result={item.result!}
        />
      ))}
      {expanded && (
        <div id={detailsId} className="activity-details">
          {items.length === 1 ? <ToolDetails item={items[0]!} /> : items.map(item => (
            <ToolCallRow key={item.id} item={item} live={live} hideMcpApp />
          ))}
        </div>
      )}
    </section>
  )
}
