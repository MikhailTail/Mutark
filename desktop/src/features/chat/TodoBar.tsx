/**
 * TodoBar —— 输入框上方的常驻待办进度条（cc-haha 风格）
 *
 * 折叠态：进度条 + 「完成/总数」+ 当前进行中项；点击展开完整清单（可滚动）。
 * 数据来自 sessionStore 的 todos（模型 TodoWrite 事件驱动）。
 */

import { useState } from 'react'
import { useActiveBucket } from '../../stores/sessionStore'

const STATUS_META: Record<string, { tone: string; mark: string }> = {
  completed: { tone: 'done', mark: '✓' },
  in_progress: { tone: 'doing', mark: '•' },
  pending: { tone: 'todo', mark: '○' },
}

export function TodoBar() {
  const todos = useActiveBucket().todos ?? []
  const [open, setOpen] = useState(false)
  if (todos.length === 0) return null

  const done = todos.filter(t => t.status === 'completed').length
  const pct = Math.round((done / todos.length) * 100)
  const active = todos.find(t => t.status === 'in_progress')

  return (
    <div className={`todo-bar ${open ? 'open' : ''}`}>
      <button className="todo-bar-head" onClick={() => setOpen(v => !v)} title={open ? '收起' : '展开待办'}>
        <span className="todo-bar-label">待办</span>
        <div className="todo-bar-track">
          <div className="todo-bar-fill" style={{ width: `${pct}%` }} />
        </div>
        <span className="todo-bar-count">
          {done}/{todos.length}
        </span>
        <span className="todo-bar-current" title={active?.content}>
          {active ? active.content : done === todos.length ? '全部完成' : ''}
        </span>
        <span className="todo-bar-caret">{open ? '▾' : '▸'}</span>
      </button>
      {open && (
        <div className="todo-bar-list">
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
