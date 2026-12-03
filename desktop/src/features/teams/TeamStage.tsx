/**
 * TeamStage —— 成员舞台（Minecraft 头像节点 + 通信飞行光点）
 *
 * 成员用百分比绝对定位 div；SVG overlay 画归属边与飞行光点（贝塞尔虚线 + animateMotion）。
 * 坐标用 ResizeObserver + getBoundingClientRect 实时测量。
 */

import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useTeamAgents, useTeamComms, useTeamTasks } from '../../stores/teamStore'
import { layoutAgents } from './teamLayout'
import { McAvatar } from './McAvatar'
import { getTeamPhase } from './teamPhase'

const STATUS_DOT: Record<string, string> = {
  pending: '#9ca3af',
  running: '#2563eb',
  idle: '#d97706',
  completed: '#16a34a',
  failed: '#dc2626',
  killed: '#6b7280',
}

interface Flight {
  id: string
  from: string
  to: string
  path: string
}

export function TeamStage({ onSelectAgent }: { onSelectAgent?: (id: string) => void }) {
  const agents = useTeamAgents()
  const comms = useTeamComms()
  const tasks = useTeamTasks()
  const list = useMemo(() => Object.values(agents), [agents])
  const pos = useMemo(() => layoutAgents(agents), [agents])
  const phase = getTeamPhase(agents, tasks)
  const allSettled = phase === 'completed'

  const stageRef = useRef<HTMLDivElement>(null)
  const nodeRefs = useRef<Map<string, HTMLDivElement>>(new Map())
  const [centers, setCenters] = useState<Record<string, { x: number; y: number }>>({})
  const [flights, setFlights] = useState<Flight[]>([])
  const prevLen = useRef(comms.length)

  // 测节点中心
  useLayoutEffect(() => {
    const measure = () => {
      const stage = stageRef.current
      if (!stage) return
      const sr = stage.getBoundingClientRect()
      const next: Record<string, { x: number; y: number }> = {}
      for (const [id, el] of nodeRefs.current) {
        const r = el.getBoundingClientRect()
        next[id] = { x: r.left - sr.left + r.width / 2, y: r.top - sr.top + r.height / 2 }
      }
      setCenters(next)
    }
    measure()
    const ro = new ResizeObserver(measure)
    if (stageRef.current) ro.observe(stageRef.current)
    return () => ro.disconnect()
  }, [list])

  // 新消息 → 生成飞行光点
  useEffect(() => {
    if (comms.length <= prevLen.current) {
      prevLen.current = comms.length
      return
    }
    if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
      prevLen.current = comms.length
      return
    }
    const added = comms.slice(prevLen.current)
    prevLen.current = comms.length
    const fresh: Flight[] = []
    for (const [idx, c] of added.entries()) {
      const targets = c.to === '*' ? list.map(a => a.agentId).filter(id => id !== c.from) : [c.to]
      for (const to of targets) {
        const a = centers[c.from]
        const b = centers[to]
        if (!a || !b || c.from === to) continue
        // 贝塞尔控制点：中垂线偏移
        const mx = (a.x + b.x) / 2
        const my = (a.y + b.y) / 2
        const dx = b.x - a.x
        const dy = b.y - a.y
        const len = Math.hypot(dx, dy) || 1
        const off = Math.min(60, len * 0.2)
        const cx = mx + (-dy / len) * off
        const cy = my + (dx / len) * off
        fresh.push({
          id: `${c.messageId}-${idx}-${to}`,
          from: c.from,
          to,
          path: `M${a.x},${a.y} Q${cx},${cy} ${b.x},${b.y}`,
        })
      }
    }
    if (fresh.length) {
      setFlights(f => [...f, ...fresh])
      const ids = new Set(fresh.map(x => x.id))
      setTimeout(() => setFlights(f => f.filter(x => !ids.has(x.id))), 1400)
    }
  }, [comms, centers, list])

  if (list.length === 0) {
    return <div className="team-stage team-stage-empty">尚无成员。让 leader 通过 Agent 工具生成团队成员。</div>
  }

  // 归属边（parent → child）
  const parentEdges = list
    .filter(a => a.parentAgentId && centers[a.parentAgentId] && centers[a.agentId])
    .map(a => ({ from: a.parentAgentId!, to: a.agentId }))

  return (
    <div className="team-stage" ref={stageRef}>
      {/* SVG overlay：归属边 + 飞行光点 */}
      <svg className="team-stage-svg">
        <defs>
          <filter id="ts-glow" x="-50%" y="-50%" width="200%" height="200%">
            <feGaussianBlur stdDeviation="3" result="b" />
            <feMerge>
              <feMergeNode in="b" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
          <marker id="ts-arrow" markerWidth="7" markerHeight="7" refX="5.5" refY="3" orient="auto">
            <path d="M0,0 L7,3 L0,6 Z" fill="#94a3b8" />
          </marker>
        </defs>
        {parentEdges.map((e, i) => {
          const a = centers[e.from]!
          const b = centers[e.to]!
          return (
            <line
              key={`e-${i}`}
              x1={a.x}
              y1={a.y}
              x2={b.x}
              y2={b.y}
              stroke={allSettled ? '#16a34a' : '#cbd5e1'}
              strokeWidth={allSettled ? 1.8 : 1.2}
            />
          )
        })}
        {flights.map(f => {
          const from = agents[f.from]
          const color = from?.color ?? '#2563eb'
          return (
            <g key={f.id}>
              <path d={f.path} fill="none" stroke={color} strokeWidth={1.6} strokeDasharray="6,5" opacity={0.5}>
                <animate attributeName="stroke-dashoffset" from={0} to={-22} dur="0.7s" repeatCount="indefinite" />
              </path>
              <circle r={4} fill={color} filter="url(#ts-glow)">
                <animateMotion dur="1.2s" fill="freeze" path={f.path} />
                <animate attributeName="opacity" values="0;1;1;0" keyTimes="0;0.1;0.85;1" dur="1.2s" fill="freeze" />
              </circle>
            </g>
          )
        })}
      </svg>

      {/* 成员节点 */}
      {list.map(a => {
        const p = pos[a.agentId] ?? { xPct: 50, yPct: 50 }
        const clickable = a.agentId !== 'main' && !!onSelectAgent
        const running = a.status === 'running' && a.agentId !== 'main' && !allSettled
        const dot = STATUS_DOT[a.status] ?? '#888'
        return (
          <div
            key={a.agentId}
            ref={el => {
              if (el) nodeRefs.current.set(a.agentId, el)
              else nodeRefs.current.delete(a.agentId)
            }}
            className={`team-node ${running ? 'is-running' : ''} ${clickable ? 'clickable' : ''}`}
            style={{ left: `${p.xPct}%`, top: `${p.yPct}%` }}
            onClick={clickable ? () => onSelectAgent!(a.agentId) : undefined}
            title={a.agentId === 'main' ? 'leader' : `点击查看 ${a.name} 的对话`}
          >
            <div className="team-node-avatar">
              <McAvatar name={a.name} agentId={a.agentId} role={a.role} color={a.color} size={56} />
              <span className="team-node-dot" style={{ background: dot }} />
            </div>
            <div className="team-node-name">{a.name}</div>
            {a.role && <div className="team-node-role">{a.role}</div>}
          </div>
        )
      })}
    </div>
  )
}
