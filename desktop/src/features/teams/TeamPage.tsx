/**
 * TeamPage —— 独立的全屏 Agent 团队页（占满主内容区）
 *
 * 展示「概览 / 成员 / 关系图」三视图。当前主流程使用 SwarmPage / LegacySwarmView，
 * 本页保留为独立的团队可视化容器。
 */

import { useState } from 'react'
import { useTeamAgents, useTeamTasks } from '../../stores/teamStore'
import { TaskBoard } from './TaskBoard'

export function TeamPage({
  sessionId,
  onBack,
}: {
  sessionId: string
  onBack: () => void
}) {
  const agents = useTeamAgents()
  const tasks = useTeamTasks()
  const [tab, setTab] = useState<'overview' | 'members' | 'tasks'>('overview')
  const agentList = Object.values(agents)
  const taskList = Object.values(tasks)

  return (
    <section className="team-page" data-session={sessionId}>
      <div className="team-page-head">
        <button className="swarm-btn" onClick={onBack}>
          ← 返回对话
        </button>
        <span className="swarm-dim">
          成员 {agentList.length} · 任务 {taskList.length}
        </span>
      </div>
      <div className="team-tabs">
        {(['overview', 'members', 'tasks'] as const).map(k => (
          <button key={k} className={`right-tab ${tab === k ? 'active' : ''}`} onClick={() => setTab(k)}>
            {k === 'overview' ? '概览' : k === 'members' ? '成员' : '任务'}
          </button>
        ))}
      </div>
      <div className="team-page-body">
        {tab === 'members' ? (
          <div className="team-members">
            {agentList.map(a => (
              <div key={a.agentId} className="team-member-row">
                <span className="team-member-dot" style={{ background: a.color ?? '#61afef' }} />
                <span>{a.name}</span>
                <span className="swarm-dim">{a.status}</span>
              </div>
            ))}
            {agentList.length === 0 && <div className="empty">暂无成员</div>}
          </div>
        ) : tab === 'tasks' ? (
          <TaskBoard />
        ) : (
          <div className="empty">团队概览：{agentList.length} 名成员，{taskList.length} 个任务</div>
        )}
      </div>
    </section>
  )
}
