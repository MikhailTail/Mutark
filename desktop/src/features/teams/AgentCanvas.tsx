/**
 * AgentCanvas —— 多 Agent 协作画布（参考 cc-haha AgentTeamsCanvas）
 *
 * 轻量关系画布：以 main（协调者）为中心，成员环绕排布，展示沟通连线。
 * 现主流程使用 Swarm 的 HiveGraphView 蜂巢图；本组件保留为经典画布呈现。
 */

import { useMemo } from 'react'
import { useTeamAgents, useTeamTasks } from '../../stores/teamStore'

export function AgentCanvas({ onSelectAgent }: { onSelectAgent?: (agentId: string) => void }) {
  const agents = useTeamAgents()
  const tasks = useTeamTasks()
  const list = Object.values(agents)

  // 环形布局：main 居中，其余成员均分在圆周
  const layout = useMemo(() => {
    const main = list.find(a => a.agentId === 'main')
    const others = list.filter(a => a.agentId !== 'main')
    const R = 42 // 百分比半径
    const pos = new Map<string, { x: number; y: number }>()
    pos.set('main', { x: 50, y: 50 })
    others.forEach((a, i) => {
      const ang = (Math.PI * 2 * i) / Math.max(1, others.length) - Math.PI / 2
      pos.set(a.agentId, { x: 50 + R * Math.cos(ang), y: 50 + R * Math.sin(ang) })
    })
    return { main, others, pos }
  }, [list])

  const taskCount = Object.keys(tasks).length

  return (
    <div className="agent-canvas" style={{ position: 'relative', width: '100%', height: '100%' }}>
      <svg viewBox="0 0 100 100" preserveAspectRatio="none" style={{ position: 'absolute', inset: 0, width: '100%', height: '100%' }}>
        {layout.others.map(a => {
          const m = layout.pos.get('main')!
          const p = layout.pos.get(a.agentId)!
          return <line key={a.agentId} x1={m.x} y1={m.y} x2={p.x} y2={p.y} stroke="var(--border)" strokeWidth={0.3} />
        })}
      </svg>
      {list.map(a => {
        const p = layout.pos.get(a.agentId)!
        return (
          <button
            key={a.agentId}
            className={`agent-node ${a.status === 'running' ? 'running' : ''}`}
            style={{
              position: 'absolute',
              left: `${p.x}%`,
              top: `${p.y}%`,
              transform: 'translate(-50%, -50%)',
              borderColor: a.color ?? 'var(--border)',
            }}
            onClick={() => onSelectAgent?.(a.agentId)}
            title={a.name}
          >
            {a.name}
          </button>
        )
      })}
      {list.length === 0 && <div className="empty">暂无 Agent · 任务 {taskCount}</div>}
    </div>
  )
}
