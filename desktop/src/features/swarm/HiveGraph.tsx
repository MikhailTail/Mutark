/**
 * HiveGraph —— Antigravity 蜂巢风格关系图（彩色蜂巢 + 小蜜蜂 + 沿边飞行）
 *
 * 两套团队数据（legacy 同步团队 / swarm 成员）共用这一个渲染器：
 *   - 中心：coordinator/main（女王蜂，金色蜂巢）
 *   - 外围：各成员（不同颜色的六边形蜂巢 + 🐝）
 *   - 边：通信/提及关系，小蜜蜂沿曲线飞行；工作节点呼吸发光
 */

import { useEffect, useId, useMemo, useRef, useState } from 'react'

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
}

export interface HiveEdge {
  from: string
  to: string
  count: number
}

const PALETTE = ['#F6B73C', '#7FB2F0', '#8FD6A3', '#E78AA6', '#B49CEC', '#F0A46E', '#66C7C2', '#D9C05B']

/** 稳定的成员配色（同一名字永远同色） */
export function hiveColorFor(name: string): string {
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
  const radius = Math.min(w, h) * 0.36
  others.forEach((n, i) => {
    const ang = (Math.PI * 2 * i) / Math.max(1, others.length) - Math.PI / 2
    map.set(n.id, { x: w / 2 + Math.cos(ang) * radius, y: h / 2 + Math.sin(ang) * radius })
  })
  return map
}

export function HiveGraphView({
  nodes,
  edges,
  width = 900,
  height = 480,
  onSelect,
  flightKey,
  flightEdges,
}: {
  nodes: HiveNode[]
  edges: HiveEdge[]
  width?: number
  height?: number
  onSelect?: (id: string) => void
  /** 变化时触发一次“消息传递”动画（只在有新消息时飞一次） */
  flightKey?: number
  flightEdges?: HiveEdge[]
}) {
  const uid = useId().replace(/[:]/g, '')
  // 跟随容器尺寸重排，图会铺满整个关系图面板而不是缩成一小块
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

  /**
   * 有向弯曲路径：控制点沿 from→to 的法向偏移，使 A→B 与 B→A 分居两侧、互不重叠。
   */
  const curveCtrl = (a: { x: number; y: number }, b: { x: number; y: number }) => {
    const dx = b.x - a.x
    const dy = b.y - a.y
    const len = Math.hypot(dx, dy) || 1
    const CURVE = 46
    const nx = (-dy / len) * CURVE
    const ny = (dx / len) * CURVE
    return { cx: (a.x + b.x) / 2 + nx, cy: (a.y + b.y) / 2 + ny }
  }
  const curvePath = (a: { x: number; y: number }, b: { x: number; y: number }): string => {
    const { cx, cy } = curveCtrl(a, b)
    return `M ${a.x} ${a.y} Q ${cx} ${cy} ${b.x} ${b.y}`
  }
  // 二次贝塞尔上参数 t∈[0,1] 的点
  const quadPoint = (
    a: { x: number; y: number },
    b: { x: number; y: number },
    t: number,
  ): { x: number; y: number } => {
    const { cx, cy } = curveCtrl(a, b)
    const mt = 1 - t
    return {
      x: mt * mt * a.x + 2 * mt * t * cx + t * t * b.x,
      y: mt * mt * a.y + 2 * mt * t * cy + t * t * b.y,
    }
  }

  // 一次性的传递动画：收到 flightKey 变化时飞 1.1s，然后卸载，不做常驻动画
  const [flight, setFlight] = useState<{ key: number; edges: HiveEdge[] } | null>(null)
  const lastFlightKey = useRef<number | undefined>(undefined)
  const mounted = useRef(false)
  const flightEdgesRef = useRef<HiveEdge[]>([])
  flightEdgesRef.current = flightEdges ?? []
  useEffect(() => {
    // 首次挂载不飞：只有真正的新消息（flightKey 变化）才触发一次
    if (!mounted.current) {
      mounted.current = true
      lastFlightKey.current = flightKey
      return
    }
    if (flightKey === undefined || flightKey === lastFlightKey.current) return
    lastFlightKey.current = flightKey
    const list = flightEdgesRef.current
    if (list.length === 0) return
    setFlight({ key: flightKey, edges: list })
    const timer = window.setTimeout(() => setFlight(null), 1250)
    return () => window.clearTimeout(timer)
  }, [flightKey])

  // 飞行进度 0→1：用 rAF 驱动（比 SMIL animateMotion 在各渲染器更可靠）
  const [flightT, setFlightT] = useState(0)
  useEffect(() => {
    if (!flight) {
      setFlightT(0)
      return
    }
    const start = performance.now()
    const DUR = 1100
    let raf = 0
    const step = (now: number) => {
      const t = Math.min(1, (now - start) / DUR)
      setFlightT(t)
      if (t < 1) raf = requestAnimationFrame(step)
    }
    raf = requestAnimationFrame(step)
    return () => cancelAnimationFrame(raf)
  }, [flight])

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
          <path d="M14 1 L27 8 L27 22 L14 29 L1 22 L1 8 Z" fill="none" stroke="rgba(234,179,76,0.13)" strokeWidth="1" />
          <path d="M42 17 L55 24 L55 38 L42 45 L29 38 L29 24 Z" fill="none" stroke="rgba(234,179,76,0.13)" strokeWidth="1" />
        </pattern>
        <radialGradient id={`hive-glow-${uid}`} cx="50%" cy="50%" r="50%">
          <stop offset="0%" stopColor="rgba(246,183,60,0.10)" />
          <stop offset="100%" stopColor="rgba(246,183,60,0)" />
        </radialGradient>
      </defs>

      <rect width={W} height={H} fill={`url(#honeycomb-${uid})`} />
      <rect width={W} height={H} fill={`url(#hive-glow-${uid})`} />

      {/* 边：蜂蜜色曲线 + 起飞的小蜜蜂 */}
      {edges.map(e => {
        const a = positions.get(e.from)
        const b = positions.get(e.to)
        if (!a || !b) return null
        const d = curvePath(a, b)
        const color = byId.get(e.from)?.color ?? '#F6B73C'
        return (
          <path
            key={`${e.from}->${e.to}`}
            d={d}
            className="hive-edge"
            fill="none"
            stroke={color}
            strokeOpacity={0.38}
            strokeWidth={1.2 + (e.count / maxCount) * 2.4}
          />
        )
      })}

      {/* 一次性消息传递：新消息到达时飞一只，1.1 秒后卸载 */}
      {flight &&
        flight.edges.map(e => {
          const a = positions.get(e.from)
          const b = positions.get(e.to)
          if (!a || !b) return null
          const d = curvePath(a, b)
          const color = byId.get(e.from)?.color ?? '#F6B73C'
          const pt = quadPoint(a, b, flightT)
          // 显示发送者 → 接收者标签，明确方向
          const fromLabel = byId.get(e.from)?.name ?? e.from
          const toLabel = byId.get(e.to)?.name ?? e.to
          return (
            <g key={`flight-${flight.key}-${e.from}->${e.to}`}>
              <path d={d} className="hive-edge-flight" fill="none" stroke={color} strokeWidth={2.2} />
              <text className="hive-flyer" x={pt.x} y={pt.y + 4} fontSize={18} textAnchor="middle">
                🐝
              </text>
              <text className="hive-flight-label" x={pt.x} y={pt.y - 14} fontSize={11} textAnchor="middle">
                {fromLabel}→{toLabel}
              </text>
            </g>
          )
        })}

      {/* 节点：六边形蜂巢 + 蜜蜂 */}
      {nodes.map(n => {
        const p = positions.get(n.id)
        if (!p) return null
        const isQueen = Boolean(n.isQueen)
        const r = isQueen ? 34 : 25
        const color = n.color ?? (isQueen ? '#F6B73C' : hiveColorFor(n.name))
        return (
          <g
            key={n.id}
            className={`hive-node ${n.state} ${n.active ? 'active' : ''}`}
            transform={`translate(${p.x},${p.y})`}
            onClick={() => onSelect?.(n.id)}
            style={onSelect ? { cursor: 'pointer' } : undefined}
          >
            <path className="hive-hex" d={hexPath(0, 0, r)} fill={color} fillOpacity={isQueen ? 0.34 : 0.2} stroke={color} strokeWidth={2} />
            {isQueen && (
              <text className="hive-crown" y={-r - 8} textAnchor="middle" fontSize={14}>
                👑
              </text>
            )}
            <text className="hive-bee" y={isQueen ? 8 : 6} textAnchor="middle" fontSize={isQueen ? 22 : 18}>
              🐝
            </text>
            <circle className={`hive-status ${n.state}`} cx={r * 0.62} cy={r * 0.5} r={4.5} />
            <text className="hive-name" y={r + 17} textAnchor="middle">
              {n.label ?? n.name}
            </text>
            {n.sub && (
              <text className="hive-sub" y={r + 32} textAnchor="middle">
                {n.sub}
              </text>
            )}
          </g>
        )
      })}
    </svg>
    </div>
  )
}
