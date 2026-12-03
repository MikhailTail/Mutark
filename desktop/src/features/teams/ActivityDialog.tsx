/**
 * 活动弹窗 —— 点击顶栏"活动"按钮弹出，卡片式展示任务列表（下拉分组）。
 * 顶部展示模型通过 TodoWrite 创建的会话待办清单，下方复用 TaskBoard 渲染团队任务板。
 */

import { useEffect } from 'react'
import { TaskBoard } from './TaskBoard'
import { useActiveBucket } from '../../stores/sessionStore'
import { useTeamTasks } from '../../stores/teamStore'

const STATUS_META: Record<string, { label: string; tone: string; mark: string }> = {
  completed: { label: '已完成', tone: 'done', mark: '✓' },
  in_progress: { label: '进行中', tone: 'doing', mark: '•' },
  pending: { label: '待处理', tone: 'todo', mark: '○' },
}

function TodoSection() {
  const todos = useActiveBucket().todos ?? []
  const done = todos.filter(t => t.status === 'completed').length
  const pct = todos.length ? Math.round((done / todos.length) * 100) : 0

  return (
    <div className="todo-section">
      <div className="todo-head">
        <span className="todo-title">待办</span>
        <span className="todo-count">{todos.length}</span>
        {todos.length > 0 && (
          <div className="todo-progress-wrap">
            <div className="todo-progress-bar">
              <div className="todo-progress-fill" style={{ width: `${pct}%` }} />
            </div>
            <span className="todo-progress-text">
              {done}/{todos.length}
            </span>
          </div>
        )}
      </div>
      {todos.length === 0 ? (
        <div className="empty">暂无任务</div>
      ) : (
        <div className="todo-list">
          {todos.map(t => {
            const meta = STATUS_META[t.status] ?? STATUS_META.pending!
            return (
              <div key={t.id} className={`todo-item todo-${meta.tone}`}>
                <span className="todo-mark">{meta.mark}</span>
                <span className="todo-content" title={t.content}>
                  {t.content}
                </span>
                {t.priority === 'high' && <span className="todo-prio">高</span>}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}

export function ActivityDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  // 持久停靠面板：不遮挡/不拦截外部点击（点到别处也不会关闭），
  // 仅通过 ✕ 或再次点顶栏「活动」按钮关闭；Esc 关闭。
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [open, onClose])

  if (!open) return null
  // 浮动弹层（右上角悬浮）；主内容通过 .main.activity-open 收窄，避免被遮挡
  return (
    <div className="activity-float">
      <div className="activity-card">
        <div className="activity-head">
          <span>活动</span>
          <button className="activity-close" onClick={onClose} aria-label="关闭">
            ✕
          </button>
        </div>
        <div className="activity-body">
          <TodoSection />
          <TeamTaskSection />
        </div>
      </div>
    </div>
  )
}

/** 团队任务板分组：仅在有团队任务时显示，避免与待办区重复出现"任务 0 / 暂无任务" */
function TeamTaskSection() {
  const tasks = useTeamTasks()
  if (Object.keys(tasks).length === 0) return null
  return (
    <div className="activity-task-section">
      <div className="activity-section-title">团队任务</div>
      <TaskBoard />
    </div>
  )
}
