/**
 * TaskLanes —— 任务泳道（按 blockedBy 依赖深度左→右分层）
 *
 * 每列＝一个深度（左前置→右后继）；卡片显示 #短id / 状态徽章 / 负责人 / 标题 / 依赖；
 * 依赖线用 SVG 贝塞尔虚线连接（随容器滚动重测）。
 */

import { useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useTeamAgents, useTeamTasks } from '../../stores/teamStore'
import { computeTaskDepths } from './teamLayout'
import { McAvatar } from './McAvatar'

const STATUS_LABEL: Record<string, string> = {
  blocked: '阻塞',
  ready: '待领取',
  in_progress: '进行中',
  done: '完成',
  failed: '失败',
}
const STATUS_ORDER: Record<string, number> = { in_progress: 0, ready: 1, blocked: 2, failed: 3, done: 4 }
const STATUS_COLOR: Record<string, string> = {
  blocked: 'var(--yellow)',
  ready: '#64748b',
  in_progress: 'var(--accent)',
  done: 'var(--green)',
  failed: 'var(--red)',
}

interface Edge {
  fromId: string
  toId: string
  x1: number
  y1: number
  x2: number
  y2: number
  color: string
}

export function TaskLanes({
  onSelectAgent,
  onStopTask,
}: {
  onSelectAgent?: (id: string) => void
  onStopTask?: (taskId: string) => void
}) {
  const tasks = useTeamTasks()
  const agents = useTeamAgents()
  const list = useMemo(() => Object.values(tasks), [tasks])
  const depths = useMemo(() => computeTaskDepths(tasks), [tasks])

  const containerRef = useRef<HTMLDivElement>(null)
  const cardRefs = useRef<Map<string, HTMLDivElement>>(new Map())
  const [edges, setEdges] = useState<Edge[]>([])

  // 按深度分列
  const columns = useMemo(() => {
    const byDepth = new Map<number, typeof list>()
    for (const t of list) {
      const d = depths[t.taskId] ?? 0
      const arr = byDepth.get(d) ?? []
      arr.push(t)
      byDepth.set(d, arr)
    }
    return [...byDepth.entries()]
      .sort((a, b) => a[0] - b[0])
      .map(([depth, items]) => ({
        depth,
        items: items.sort((a, b) => (STATUS_ORDER[a.status] ?? 9) - (STATUS_ORDER[b.status] ?? 9)),
      }))
  }, [list, depths])

  // 测量卡片位置 → 算依赖线
  useLayoutEffect(() => {
    const measure = () => {
      const container = containerRef.current
      if (!container) return
      const cRect = container.getBoundingClientRect()
      const es: Edge[] = []
      for (const t of list) {
        const toEl = cardRefs.current.get(t.taskId)
        if (!toEl) continue
        const toRect = toEl.getBoundingClientRect()
        for (const dep of t.blockedBy || []) {
          const fromEl = cardRefs.current.get(dep)
          if (!fromEl) continue
          const fromRect = fromEl.getBoundingClientRect()
          const src = tasks[dep]
          es.push({
            fromId: dep,
            toId: t.taskId,
            x1: fromRect.right - cRect.left,
            y1: fromRect.top + fromRect.height / 2 - cRect.top,
            x2: toRect.left - cRect.left,
            y2: toRect.top + toRect.height / 2 - cRect.top,
            color: src && src.status === 'done' ? '#16a34a' : '#cbd5e1',
          })
        }
      }
      setEdges(es)
    }
    measure()
    const ro = new ResizeObserver(measure)
    if (containerRef.current) ro.observe(containerRef.current)
    window.addEventListener('resize', measure)
    return () => {
      ro.disconnect()
      window.removeEventListener('resize', measure)
    }
  }, [list, tasks])

  const done = list.filter(t => t.status === 'done').length

  return (
    <div className="task-lanes-wrap">
      <div className="task-lanes-head">
        <span>任务 {list.length}</span>
        {list.length > 0 && (
          <span className="tpb-progress" style={{ width: 80 }}>
            <span className="tpb-progress-fill" style={{ width: `${(done / list.length) * 100}%`, background: 'var(--green)' }} />
          </span>
        )}
        <span className="tpb-count" style={{ minWidth: 'auto' }}>{done}/{list.length} 完成</span>
      </div>
      <div className="task-lanes" ref={containerRef}>
        <svg className="task-dep-svg">
          {edges.map((e, i) => (
            <path
              key={i}
              d={`M${e.x1},${e.y1} C${e.x1 + 40},${e.y1} ${e.x2 - 40},${e.y2} ${e.x2},${e.y2}`}
              fill="none"
              stroke={e.color}
              strokeWidth={1.5}
              strokeDasharray="4,4"
              markerEnd="url(#task-dep-arrow)"
            />
          ))}
          <defs>
            <marker id="task-dep-arrow" markerWidth="6" markerHeight="6" refX="5" refY="3" orient="auto">
              <path d="M0,0 L6,3 L0,6 Z" fill="#94a3b8" />
            </marker>
          </defs>
        </svg>
        {columns.length === 0 && <div className="empty">暂无任务</div>}
        {columns.map(col => (
          <div key={col.depth} className="lane">
            <div className="lane-head">
              {col.depth === 0 ? '无依赖 · 可立即领' : `第 ${col.depth} 层`}
            </div>
            {col.items.map(t => {
              const owner = t.ownerId ? agents[t.ownerId] : undefined
              return (
                <div
                  key={t.taskId}
                  ref={el => {
                    if (el) cardRefs.current.set(t.taskId, el)
                    else cardRefs.current.delete(t.taskId)
                  }}
                  className={`task-card ${t.status}`}
                  onClick={() => t.ownerId && onSelectAgent?.(t.ownerId)}
                >
                  <div className="task-card-head">
                    <span className="task-id">#{t.taskId.slice(0, 4)}</span>
                    <span className="task-badge" style={{ background: STATUS_COLOR[t.status] }}>
                      {STATUS_LABEL[t.status] ?? t.status}
                    </span>
                    {onStopTask && t.status !== 'done' && t.status !== 'failed' && (
                      <button
                        className="task-stop-btn"
                        title="标记完成并停止（子 agent 卡住时用）"
                        onClick={e => {
                          e.stopPropagation()
                          onStopTask(t.taskId)
                        }}
                      >
                        ✓ 完成
                      </button>
                    )}
                  </div>
                  <div className="task-card-title" title={t.subject}>{t.subject}</div>
                  <div className="task-card-foot">
                    {owner && (
                      <span className="task-owner-chip">
                        <McAvatar name={owner.name} agentId={owner.agentId} role={owner.role} color={owner.color} size={16} />
                        {owner.name}
                      </span>
                    )}
                    {t.blockedBy.length > 0 && (
                      <span className="task-deps">← {t.blockedBy.map(d => `#${d.slice(0, 4)}`).join(' ')}</span>
                    )}
                  </div>
                </div>
              )
            })}
          </div>
        ))}
      </div>
    </div>
  )
}
