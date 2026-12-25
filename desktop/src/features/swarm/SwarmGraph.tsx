/**
 * SwarmGraph —— Antigravity 风格协作拓扑图与时间轴回放
 *
 * 采用干净的现代节点-连线拓扑图：
 * - Coordinator 居中，成员按角色分组围绕分布，显示状态呼吸点与模型/角色标识。
 * - 有向二次贝塞尔曲线承载通信流量（线宽与计数徽章随交互次数变化），最新消息沿边脉冲高亮。
 * - 点击节点可直接打开右侧成员实时详情抽屉或返回协调者对话。
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import type { SwarmBoardPost, SwarmEdge, SwarmMemberView } from '../../stores/swarmStore'
import { activeNodeNames, buildGraphFrames, graphNames, graphPositions, postTargets } from './swarmLayout'
import { memberAccent, memberStateLabel, roleLabel } from './swarmColors'

const W = 920
const H = 520

export function SwarmGraph({
  members,
  coordinator,
  edges,
  posts,
  selectedMember,
  onSelectMember,
  onOpenCoordinator,
}: {
  members: SwarmMemberView[]
  coordinator: SwarmMemberView | null
  edges: SwarmEdge[]
  posts: SwarmBoardPost[]
  selectedMember: string | null
  onSelectMember: (name: string) => void
  onOpenCoordinator: () => void
}) {
  const names = useMemo(() => graphNames(members), [members])
  const [expandAll, setExpandAll] = useState(false)
  const [hideInactive, setHideInactive] = useState(false)
  const [frameIdx, setFrameIdx] = useState<number | null>(null)
  const [playing, setPlaying] = useState(false)
  const [speed, setSpeed] = useState(1)
  const timer = useRef<number | null>(null)

  const frames = useMemo(() => buildGraphFrames(posts, members, expandAll), [posts, members, expandAll])

  useEffect(() => {
    if (!playing) {
      if (timer.current) window.clearInterval(timer.current)
      timer.current = null
      return
    }
    if (frames.length === 0) return
    timer.current = window.setInterval(() => {
      setFrameIdx(prev => {
        const next = (prev ?? -1) + 1
        if (next >= frames.length - 1) {
          setPlaying(false)
          return frames.length - 1
        }
        return next
      })
    }, Math.max(90, 760 / speed))
    return () => {
      if (timer.current) window.clearInterval(timer.current)
    }
  }, [playing, speed, frames.length])

  const liveEdges = useMemo(() => {
    if (frameIdx !== null && frames[frameIdx]) return [...frames[frameIdx]!.edges.values()]
    return edges.map(e => ({ from: e.from, to: e.to, count: e.count }))
  }, [frameIdx, frames, edges])

  const activeNames = useMemo(
    () =>
      activeNodeNames({
        names,
        hideInactive,
        frame: frameIdx !== null ? frames[frameIdx] ?? null : null,
        liveEdges,
      }),
    [hideInactive, liveEdges, names, frameIdx, frames],
  )

  const visibleNames = useMemo(() => names.filter(n => activeNames.has(n)), [names, activeNames])
  const positions = useMemo(() => graphPositions(visibleNames, W, H), [visibleNames])
  const memberMap = useMemo(() => new Map(members.map(m => [m.name, m])), [members])

  const currentSeq = frameIdx !== null ? frames[frameIdx]?.seq : null
  const activeSender = frameIdx !== null ? frames[frameIdx]?.sender ?? null : null

  const lastPost = posts[posts.length - 1]
  const recentTargets = useMemo(() => {
    if (frameIdx !== null) return new Set<string>()
    if (!lastPost || lastPost.control || lastPost.kind === 'system') return new Set<string>()
    return new Set(postTargets(lastPost, members, false).map(t => `${lastPost.agent}->${t}`))
  }, [frameIdx, lastPost, members])

  const visibleEdges = useMemo(
    () => liveEdges.filter(e => activeNames.has(e.from) && activeNames.has(e.to)),
    [liveEdges, activeNames],
  )
  const edgePairSet = useMemo(() => new Set(visibleEdges.map(e => `${e.from}->${e.to}`)), [visibleEdges])

  return (
    <div className="sw-graph">
      <div className="sw-graph-bar">
        <button
          type="button"
          className="sw-ctrl-btn"
          onClick={() => {
            if (!playing && (frameIdx === null || frameIdx >= frames.length - 1)) setFrameIdx(0)
            setPlaying(p => !p)
          }}
          disabled={frames.length === 0}
        >
          {playing ? '⏸ 暂停' : '▶ 回放'}
        </button>
        <input
          type="range"
          className="sw-graph-slider"
          min={0}
          max={Math.max(0, frames.length - 1)}
          value={frameIdx ?? Math.max(0, frames.length - 1)}
          onChange={e => {
            setPlaying(false)
            setFrameIdx(Number(e.target.value))
          }}
          disabled={frames.length === 0}
        />
        <span className="sw-graph-seq">
          {frames.length === 0 ? '暂无 @ 轨迹' : `#${currentSeq ?? frames[frames.length - 1]?.seq ?? 0}`}
        </span>
        <select value={speed} onChange={e => setSpeed(Number(e.target.value))} title="回放倍率">
          <option value={0.5}>0.5×</option>
          <option value={1}>1×</option>
          <option value={2}>2×</option>
          <option value={4}>4×</option>
        </select>
        {frameIdx !== null && (
          <button
            type="button"
            className="sw-link-btn"
            onClick={() => {
              setPlaying(false)
              setFrameIdx(null)
            }}
          >
            回到实时
          </button>
        )}
        <span className="sw-graph-spacer" />
        <label className="sw-toggle">
          <input type="checkbox" checked={hideInactive} onChange={e => setHideInactive(e.target.checked)} />
          <span>仅活跃节点</span>
        </label>
        <label className="sw-toggle">
          <input type="checkbox" checked={expandAll} onChange={e => setExpandAll(e.target.checked)} />
          <span>展开 @all</span>
        </label>
      </div>

      <div className="sw-graph-stage">
        <svg viewBox={`0 0 ${W} ${H}`} className="sw-graph-svg" role="img" aria-label="Swarm 成员协作拓扑图">
          <defs>
            <marker
              id="sw-arrow"
              viewBox="0 0 10 10"
              refX="8.5"
              refY="5"
              markerWidth="6"
              markerHeight="6"
              orient="auto-start-reverse"
            >
              <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="currentColor" />
            </marker>
          </defs>

          {/* 轻网格底纹 */}
          <pattern id="sw-grid" width="32" height="32" patternUnits="userSpaceOnUse">
            <circle cx="1.5" cy="1.5" r="1" fill="var(--border)" opacity="0.65" />
          </pattern>
          <rect width={W} height={H} fill="url(#sw-grid)" />

          {/* 有向贝塞尔通信边 */}
          {visibleEdges.map(edge => {
            const p1 = positions.get(edge.from)
            const p2 = positions.get(edge.to)
            if (!p1 || !p2) return null
            const dx = p2.x - p1.x
            const dy = p2.y - p1.y
            const dist = Math.hypot(dx, dy) || 1
            const nx = dx / dist
            const ny = dy / dist
            // 让起止点停在节点矩形边缘外侧
            const startX = p1.x + nx * 64
            const startY = p1.y + ny * 26
            const endX = p2.x - nx * 68
            const endY = p2.y - ny * 28
            const bidirectional = edgePairSet.has(`${edge.to}->${edge.from}`)
            const curveOffset = bidirectional ? 26 : 12
            const midX = (startX + endX) / 2 - ny * curveOffset
            const midY = (startY + endY) / 2 + nx * curveOffset
            const d = `M ${startX} ${startY} Q ${midX} ${midY} ${endX} ${endY}`
            const isRecent = recentTargets.has(`${edge.from}->${edge.to}`) || activeSender === edge.from
            const strokeW = Math.min(3.2, 1.2 + Math.log2(edge.count + 1) * 0.7)
            return (
              <g key={`${edge.from}->${edge.to}`} className={`sw-edge ${isRecent ? 'is-recent' : ''}`}>
                <path
                  d={d}
                  fill="none"
                  stroke="currentColor"
                  strokeWidth={strokeW}
                  markerEnd="url(#sw-arrow)"
                />
                {edge.count > 0 && (
                  <g transform={`translate(${(startX + 2 * midX + endX) / 4}, ${(startY + 2 * midY + endY) / 4})`}>
                    <rect x="-11" y="-9" width="22" height="18" rx="9" className="sw-edge-pill" />
                    <text textAnchor="middle" dominantBaseline="central" className="sw-edge-count">
                      {edge.count}
                    </text>
                  </g>
                )}
              </g>
            )
          })}

          {/* 节点卡片 */}
          {visibleNames.map(name => {
            const pos = positions.get(name)
            if (!pos) return null
            const isCoord = name === 'coordinator'
            const m = isCoord ? coordinator : memberMap.get(name)
            const state = m?.state ?? 'waiting'
            const working = state === 'working'
            const selected = !isCoord && selectedMember === name
            const accent = memberAccent(name)
            const sub = isCoord ? '协调者' : roleLabel(m?.role ?? 'worker')
            const cardW = isCoord ? 148 : 136
            const cardH = 54

            return (
              <g
                key={name}
                transform={`translate(${pos.x - cardW / 2}, ${pos.y - cardH / 2})`}
                className={`sw-node state-${state} ${isCoord ? 'is-coord' : ''} ${selected ? 'is-selected' : ''} ${activeSender === name ? 'is-sender' : ''}`}
                style={{ '--node-color': accent } as React.CSSProperties}
                onClick={() => (isCoord ? onOpenCoordinator() : onSelectMember(name))}
              >
                <rect width={cardW} height={cardH} rx="12" className="sw-node-bg" />
                <rect x="0" y="10" width="3.5" height={cardH - 20} rx="2" fill={accent} />
                <circle cx="19" cy="20" r="4" className={`sw-node-dot state-${state}`} />
                <text x="29" y="24" className="sw-node-name">
                  {isCoord ? 'coordinator' : `@${name}`.slice(0, 14)}
                </text>
                <text x="16" y="42" className="sw-node-sub">
                  {sub} · {memberStateLabel(state)}
                </text>
                {working && (
                  <rect
                    x="-2"
                    y="-2"
                    width={cardW + 4}
                    height={cardH + 4}
                    rx="14"
                    fill="none"
                    stroke={accent}
                    strokeWidth="1.5"
                    className="sw-node-ring"
                  />
                )}
              </g>
            )
          })}
        </svg>
      </div>

      <footer className="sw-graph-legend">
        <span><i className="sw-dot state-working is-live" /> 工作中</span>
        <span><i className="sw-dot state-waiting" /> 待命（零消耗）</span>
        <span><i className="sw-dot state-stopped" /> 已暂停</span>
        <span className="sw-legend-tip">点击任意节点可立即打开成员实时详情</span>
      </footer>
    </div>
  )
}
