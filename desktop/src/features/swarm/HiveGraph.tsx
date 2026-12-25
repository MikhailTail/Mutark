/**
 * HiveGraph —— 基于 D:\swarm 的动态蜂巢关系图（彩色蜂巢 + 像素小蜜蜂 + rAF 沿边实时飞行动画）
 *
 * 视觉与动画特性：
 *   - 中心：coordinator（金色女王蜂六边形 + 皇冠）
 *   - 外围：各成员（彩色六边形蜂巢 + 像素小蜜蜂精灵）
 *   - 实时动画：
 *     1. 消息到达、回放推进或点击演示时，rAF 驱动小蜜蜂沿二次贝塞尔曲线真实飞行（自动按切线转向、振翅、拖尾发光路径与花粉星点、from→to 方向标签）
 *     2. 工作中节点（working）：绿色呼吸光晕 + 扩散脉冲涟漪 + 蜜蜂轻盈悬浮振翅
 *     3. 通信边：柔和流动虚线 + 交互频次徽章，A→B 与 B→A 自动分居两侧不重叠
 */

import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { PixelBeeSprite } from './PixelBee'

export type HiveNodeState = 'working' | 'waiting' | 'stopped' | 'killed'

export interface HiveNode {
  id: string
  name: string
  /** 显示名（默认 name） */
  label?: string
  sub?: string
  state: HiveNodeState
  color?: string
  isQueen?: boolean
  /** 悬浮/选中状态（用于回放高亮） */
  active?: boolean
  quotaBlocked?: boolean
}

export interface HiveEdge {
  from: string
  to: string
  count: number
}

const PALETTE = ['#F6B73C', '#7FB2F0', '#8FD6A3', '#E78AA6', '#B49CEC', '#F0A46E', '#66C7C2', '#D9C05B']

/** 稳定的成员配色（同一名字永远同色） */
export function hiveColorFor(name: string): string {
  if (name === 'coordinator') return '#F6B73C'
  let h = 0
  for (let i = 0; i < name.length; i++) h = (h * 31 + name.charCodeAt(i)) >>> 0
  return PALETTE[h % PALETTE.length]!
}

function hexPath(cx: number, cy: number, r: number): string {
  const pts: string[] = []
  for (let i = 0; i < 6; i++) {
    const ang = (Math.PI / 3) * i - Math.PI / 6
    pts.push(`${(cx + r * Math.cos(ang)).toFixed(2)},${(cy + r * Math.sin(ang)).toFixed(2)}`)
  }
  return `M ${pts.join(' L ')} Z`
}

function layout(nodes: HiveNode[], w: number, h: number): Map<string, { x: number; y: number }> {
  const map = new Map<string, { x: number; y: number }>()
  const queen = nodes.find(n => n.isQueen) ?? nodes[0]
  if (!queen) return map
  map.set(queen.id, { x: w / 2, y: h / 2 })
  const others = nodes.filter(n => n.id !== queen.id)
  const radius = Math.min(w, h) * 0.35
  others.forEach((n, i) => {
    const ang = (Math.PI * 2 * i) / Math.max(1, others.length) - Math.PI / 2
    map.set(n.id, { x: w / 2 + Math.cos(ang) * radius, y: h / 2 + Math.sin(ang) * radius })
  })
  return map
}

function easeInOutCubic(t: number): number {
  return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2
}

export function HiveGraphView({
  nodes,
  edges,
  width = 900,
  height = 480,
  onSelect,
  flightKey,
  flightEdges,
  flightDurationMs = 1150,
}: {
  nodes: HiveNode[]
  edges: HiveEdge[]
  width?: number
  height?: number
  onSelect?: (id: string) => void
  /** 变化时触发一次“消息传递”飞行动画（支持新消息、回放帧与手动演示） */
  flightKey?: string | number
  flightEdges?: HiveEdge[]
  flightDurationMs?: number
}) {
  const uid = useId().replace(/[:]/g, '')
  const wrapRef = useRef<HTMLDivElement | null>(null)
  const [size, setSize] = useState({ w: width, h: height })

  useEffect(() => {
    const el = wrapRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(entries => {
      const rect = entries[0]?.contentRect
      if (!rect || rect.width < 40 || rect.height < 40) return
      setSize(prev =>
        Math.abs(prev.w - rect.width) < 2 && Math.abs(prev.h - rect.height) < 2
          ? prev
          : { w: Math.round(rect.width), h: Math.round(rect.height) },
      )
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [])

  const W = size.w
  const H = size.h
  const positions = useMemo(() => layout(nodes, W, H), [nodes, W, H])
  const byId = useMemo(() => new Map(nodes.map(n => [n.id, n])), [nodes])
  const maxCount = Math.max(1, ...edges.map(e => e.count))

  /** 有向弯曲路径：控制点沿 from→to 的法向偏移，使 A→B 与 B→A 分居两侧互不重叠 */
  const curveCtrl = (a: { x: number; y: number }, b: { x: number; y: number }) => {
    const dx = b.x - a.x
    const dy = b.y - a.y
    const len = Math.hypot(dx, dy) || 1
    const CURVE = Math.min(54, Math.max(30, len * 0.18))
    const nx = (-dy / len) * CURVE
    const ny = (dx / len) * CURVE
    return { cx: (a.x + b.x) / 2 + nx, cy: (a.y + b.y) / 2 + ny }
  }

  const curvePath = (a: { x: number; y: number }, b: { x: number; y: number }): string => {
    const { cx, cy } = curveCtrl(a, b)
    return `M ${a.x.toFixed(1)} ${a.y.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)} ${b.x.toFixed(1)} ${b.y.toFixed(1)}`
  }

  const quadPoint = (
    a: { x: number; y: number },
    b: { x: number; y: number },
    t: number,
  ): { x: number; y: number; dx: number; dy: number } => {
    const { cx, cy } = curveCtrl(a, b)
    const mt = 1 - t
    const x = mt * mt * a.x + 2 * mt * t * cx + t * t * b.x
    const y = mt * mt * a.y + 2 * mt * t * cy + t * t * b.y
    const dx = 2 * mt * (cx - a.x) + 2 * t * (b.x - cx)
    const dy = 2 * mt * (cy - a.y) + 2 * t * (b.y - cy)
    return { x, y, dx, dy }
  }

  // 消息传递飞行动画：flightKey 变化（或首次挂载存在初始飞行边）时沿曲线飞一次
  const [flight, setFlight] = useState<{ key: string | number; edges: HiveEdge[] } | null>(null)
  const lastFlightKey = useRef<string | number | undefined>(undefined)
  const flightEdgesRef = useRef<HiveEdge[]>([])
  flightEdgesRef.current = flightEdges ?? []

  useEffect(() => {
    if (flightKey === undefined) return
    if (flightKey === lastFlightKey.current) return
    lastFlightKey.current = flightKey
    const list = flightEdgesRef.current
    if (list.length === 0) return
    setFlight({ key: flightKey, edges: list })
    const timer = window.setTimeout(() => setFlight(null), flightDurationMs + 160)
    return () => window.clearTimeout(timer)
  }, [flightKey, flightDurationMs])

  // 飞行进度 0→1：rAF 驱动（60fps 顺滑曲线飞行；多目标自动错峰起飞，标签永不重叠）
  const [flightRaw, setFlightRaw] = useState(0)
  useEffect(() => {
    if (!flight) {
      setFlightRaw(0)
      return
    }
    const start = performance.now()
    let raf = 0
    const step = (now: number) => {
      const raw = Math.min(1, (now - start) / flightDurationMs)
      setFlightRaw(raw)
      if (raw < 1) raf = requestAnimationFrame(step)
    }
    raf = requestAnimationFrame(step)
    return () => cancelAnimationFrame(raf)
  }, [flight, flightDurationMs])

  return (
    <div className="hive-graph-wrap" ref={wrapRef}>
      <svg
        className="hive-graph-svg"
        viewBox={`0 0 ${W} ${H}`}
        preserveAspectRatio="xMidYMid meet"
        role="img"
        aria-label="swarm hive graph"
      >
        <defs>
          {/* 蜂巢底纹 */}
          <pattern id={`honeycomb-${uid}`} width="56" height="48" patternUnits="userSpaceOnUse">
            <path d="M14 1 L27 8 L27 22 L14 29 L1 22 L1 8 Z" fill="none" stroke="rgba(234,179,76,0.12)" strokeWidth="1" />
            <path d="M42 17 L55 24 L55 38 L42 45 L29 38 L29 24 Z" fill="none" stroke="rgba(234,179,76,0.12)" strokeWidth="1" />
          </pattern>
          <radialGradient id={`hive-glow-${uid}`} cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="rgba(246,183,60,0.12)" />
            <stop offset="100%" stopColor="rgba(246,183,60,0)" />
          </radialGradient>
        </defs>

        <rect width={W} height={H} fill={`url(#honeycomb-${uid})`} />
        <rect width={W} height={H} fill={`url(#hive-glow-${uid})`} />

        {/* 静态/柔和流动的累计通信边 + 频次标签 */}
        {edges.map(e => {
          const a = positions.get(e.from)
          const b = positions.get(e.to)
          if (!a || !b) return null
          const d = curvePath(a, b)
          const mid = quadPoint(a, b, 0.5)
          const color = byId.get(e.from)?.color ?? '#F6B73C'
          return (
            <g key={`${e.from}->${e.to}`}>
              <path
                d={d}
                className="hive-edge"
                fill="none"
                stroke={color}
                strokeOpacity={0.4}
                strokeWidth={1.3 + (e.count / maxCount) * 2.2}
              />
              <g transform={`translate(${mid.x.toFixed(1)}, ${mid.y.toFixed(1)})`}>
                <rect x="-10" y="-8.5" width="20" height="17" rx="8.5" className="hive-edge-pill" />
                <text textAnchor="middle" dominantBaseline="central" className="hive-edge-count">
                  {e.count}
                </text>
              </g>
            </g>
          )
        })}

        {/* 节点：六边形蜂巢 + 像素小蜜蜂精灵 */}
        {nodes.map(n => {
          const p = positions.get(n.id)
          if (!p) return null
          const isQueen = Boolean(n.isQueen)
          const r = isQueen ? 38 : 28
          const color = n.color ?? (isQueen ? '#F6B73C' : hiveColorFor(n.name))
          const isWorking = n.state === 'working'
          const isSleeping = n.state === 'waiting'
          const isDimmed = n.state === 'stopped' || n.state === 'killed'
          const beeSize = isQueen ? 44 : 34
          const beeH = Math.round((beeSize * 18) / 20)

          return (
            <g
              key={n.id}
              className={`hive-node ${n.state} ${n.active ? 'active' : ''}`}
              transform={`translate(${p.x.toFixed(1)},${p.y.toFixed(1)})`}
              onClick={() => onSelect?.(n.id)}
              style={onSelect ? { cursor: 'pointer' } : undefined}
            >
              {/* 工作中节点的扩散脉冲蜂巢涟漪 */}
              {isWorking && (
                <path
                  className="hive-ripple"
                  d={hexPath(0, 0, r + 4)}
                  fill="none"
                  stroke={color}
                  strokeWidth={1.6}
                />
              )}
              <path
                className="hive-hex"
                d={hexPath(0, 0, r)}
                fill={color}
                fillOpacity={isQueen ? 0.24 : 0.16}
                stroke={color}
                strokeWidth={n.active ? 2.8 : 2}
              />
              <g transform={`translate(${(-beeSize / 2).toFixed(1)}, ${(-beeH / 2).toFixed(1)})`}>
                <g className={isWorking ? 'hive-bee-bob' : 'hive-bee'}>
                  <PixelBeeSprite
                    name={n.name}
                    size={beeSize}
                    facing={p.x < W / 2 ? 'right' : 'left'}
                    working={isWorking}
                    sleeping={isSleeping}
                    dimmed={isDimmed}
                  />
                </g>
              </g>
              <circle
                className={`hive-status ${n.quotaBlocked ? 'quota' : n.state}`}
                cx={r * 0.64}
                cy={r * 0.5}
                r={4.6}
              />
              <text className="hive-name" y={r + 18} textAnchor="middle">
                {n.label ?? n.name}
              </text>
              {n.sub && (
                <text className="hive-sub" y={r + 33} textAnchor="middle">
                  {n.sub}
                </text>
              )}
            </g>
          )
        })}

        {/* 实时消息传递飞行动画：像素小蜜蜂沿曲线振翅飞行 + 花粉尾迹 + 方向标签（多目标自动错峰） */}
        {flight &&
          flight.edges.map((e, idx) => {
            const a = positions.get(e.from)
            const b = positions.get(e.to)
            if (!a || !b) return null
            const total = flight.edges.length
            const stagger = total > 1 ? Math.min(0.18, 0.36 / total) : 0
            const startFrac = idx * stagger
            const span = Math.max(0.45, 1 - (total - 1) * stagger)
            const localRaw = Math.max(0, Math.min(1, (flightRaw - startFrac) / span))
            if (localRaw <= 0) return null
            const t = easeInOutCubic(localRaw)
            const d = curvePath(a, b)
            const color = byId.get(e.from)?.color ?? '#F6B73C'
            const pt = quadPoint(a, b, t)
            const facing: 'left' | 'right' = pt.dx >= 0 ? 'right' : 'left'
            const trail1 = quadPoint(a, b, Math.max(0, t - 0.06))
            const trail2 = quadPoint(a, b, Math.max(0, t - 0.12))
            const trail3 = quadPoint(a, b, Math.max(0, t - 0.18))
            const fromLabel = byId.get(e.from)?.label ?? byId.get(e.from)?.name ?? e.from
            const toLabel = byId.get(e.to)?.label ?? byId.get(e.to)?.name ?? e.to

            return (
              <g key={`flight-${flight.key}-${e.from}->${e.to}`} className="hive-flight-group">
                <path
                  d={d}
                  className="hive-edge-flight"
                  fill="none"
                  stroke={color}
                  strokeWidth={2.4}
                />
                {/* 跟随小蜜蜂的三颗渐隐花粉光点 */}
                {t > 0.05 && (
                  <>
                    <circle cx={trail3.x} cy={trail3.y} r={2.2} fill={color} opacity={0.32} />
                    <circle cx={trail2.x} cy={trail2.y} r={3} fill={color} opacity={0.55} />
                    <circle cx={trail1.x} cy={trail1.y} r={3.8} fill="#FEF08A" opacity={0.82} />
                  </>
                )}
                {/* 飞行中的像素小蜜蜂（振翅 + 自动转向） */}
                <g className="hive-flyer" transform={`translate(${(pt.x - 16).toFixed(1)}, ${(pt.y - 15).toFixed(1)})`}>
                  <PixelBeeSprite name={e.from} size={32} facing={facing} working />
                </g>
                <text className="hive-flight-label" x={pt.x} y={pt.y - 20} fontSize={11} textAnchor="middle">
                  {fromLabel} → {toLabel}
                </text>
              </g>
            )
          })}
      </svg>
    </div>
  )
}
