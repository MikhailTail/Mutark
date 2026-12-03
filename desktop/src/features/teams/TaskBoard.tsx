/**
 * 任务看板 —— 下拉式（参考 cc-haha「活动」面板）
 *
 * 顶部一行总览（任务 N · 完成 X/Y），下面按状态分组折叠，每组是列表行：
 * 状态色点 + 任务标题 + 负责人。点击分组头折叠/展开。
 */

import { useMemo, useState } from 'react'
import { useTeamTasks } from '../../stores/teamStore'

const GROUPS: Array<{ key: string; label: string; color: string }> = [
  { key: 'in_progress', label: '进行中', color: '#2563eb' },
  { key: 'ready', label: '待领取', color: '#64748b' },
  { key: 'blocked', label: '阻塞', color: '#d97706' },
  { key: 'done', label: '完成', color: '#16a34a' },
  { key: 'failed', label: '失败', color: '#dc2626' },
]

export function TaskBoard() {
  const tasks = useTeamTasks()
  const list = useMemo(() => Object.values(tasks), [tasks])
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set())

  const done = list.filter(t => t.status === 'done').length

  const toggle = (k: string) =>
    setCollapsed(prev => {
      const n = new Set(prev)
      n.has(k) ? n.delete(k) : n.add(k)
      return n
    })

  return (
    <div className="task-panel">
      <div className="tp-summary">
        <span>任务 {list.length}</span>
        {list.length > 0 && <span className="tp-progress">{done}/{list.length} 已完成</span>}
      </div>

      {list.length === 0 && <div className="empty">暂无任务</div>}

      <div className="tp-groups">
        {GROUPS.map(g => {
          const items = list.filter(t => t.status === g.key)
          if (items.length === 0) return null
          const isCollapsed = collapsed.has(g.key)
          return (
            <div key={g.key} className="tp-group">
              <button className="tp-group-head" onClick={() => toggle(g.key)}>
                <span className="tp-chevron">{isCollapsed ? '▸' : '▾'}</span>
                <span className="tp-group-label">{g.label}</span>
                <span className="tp-group-count">{items.length}</span>
              </button>
              {!isCollapsed &&
                items.map(t => (
                  <div key={t.taskId} className="tp-item">
                    <span className="tp-dot" style={{ background: g.color }} />
                    <span className="tp-item-title" title={t.subject}>{t.subject}</span>
                    {t.ownerId && <span className="tp-item-owner">@{t.ownerId}</span>}
                  </div>
                ))}
            </div>
          )
        })}
      </div>
    </div>
  )
}
