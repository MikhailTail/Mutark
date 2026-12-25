/**
 * SwarmGraph —— 严格对齐 Antigravity Swarm Graph（3 室蜂巢 Hive + Mentions 双视图）
 *
 * 布局与交互对齐 Antigravity 截图：
 *   - 顶部双行回放控制栏：|< < ▶ > + 细白时间轴滑条 + ● Live；下方显示 "3 of 4 · #3 at ... (+5s)" + Hive|Mentions 切换 + 倍速
 *   - Hive 模式：3 个互锁的平顶深色六边形蜂室（左上 Working / 右上 Waiting / 中下 Coordinator），
 *     每个成员以 16×16 像素小蜜蜂精灵呈现在对应蜂室内，当前消息以蓝弧/黄虚线箭头精准连向目标蜜蜂！
 *   - Mentions 模式：成员辐射状 @ 关系图，保留像素小蜜蜂节点与交互频次
 *   - 底部图例 + 当前步对应的完整留言卡片
 */

import { useEffect, useId, useMemo, useRef, useState } from 'react'
import type { SwarmBoardPost, SwarmEdge, SwarmMemberView } from '../../stores/swarmStore'
import { buildGraphFrames, graphNames, graphPositions, postTargets } from './swarmLayout'
import { beePaletteFor, PixelBeeSprite } from './PixelBee'
import { recipientsOf } from './swarmBoardFormat'

interface Point {
  x: number
  y: number
}

/** 平顶六边形（flat-top，左右尖角、上下平边 —— 与 Antigravity 截图中的 3 大蜂室完全一致） */
function flatHexPath(cx: number, cy: number, r: number): string {
  const pts: string[] = []
  for (let i = 0; i < 6; i++) {
    const ang = (Math.PI / 3) * i
    pts.push(`${(cx + r * Math.cos(ang)).toFixed(1)},${(cy + r * Math.sin(ang)).toFixed(1)}`)
  }
  return `M ${pts.join(' L ')} Z`
}

function formatGraphTime(ts: number): string {
  const d = new Date(ts)
  const m = d.getMonth() + 1
  const day = d.getDate()
  const hh = String(d.getHours()).padStart(2, '0')
  const mm = String(d.getMinutes()).padStart(2, '0')
  return `${m}月${day}日 ${hh}:${mm}`
}

function formatDeltaSec(deltaMs: number): string {
  const sec = Math.max(0, Math.round(deltaMs / 1000))
  if (sec < 60) return `+${sec}s`
  const min = Math.floor(sec / 60)
  const rem = sec % 60
  return rem > 0 ? `+${min}m${rem}s` : `+${min}m`
}

/** 在蜂室内部为 N 只蜜蜂排布整齐位置 */
function slotPositions(center: Point, count: number): Point[] {
  if (count <= 0) return []
  if (count === 1) return [{ x: center.x, y: center.y + 8 }]
  if (count === 2) {
    return [
      { x: center.x - 44, y: center.y + 8 },
      { x: center.x + 44, y: center.y + 8 },
    ]
  }
  if (count === 3) {
    return [
      { x: center.x - 44, y: center.y - 6 },
      { x: center.x + 44, y: center.y - 6 },
      { x: center.x, y: center.y + 44 },
    ]
  }
  const cols = count <= 4 ? 2 : 3
  const dx = cols === 2 ? 84 : 62
  const dy = 52
  const rows = Math.ceil(count / cols)
  const out: Point[] = []
  for (let i = 0; i < count; i++) {
    const r = Math.floor(i / cols)
    const c = i % cols
    const colsInRow = r === rows - 1 ? count - r * cols : cols
    out.push({
      x: center.x + (c - (colsInRow - 1) / 2) * dx,
      y: center.y - 10 + (r - (rows - 1) / 2) * dy + 12,
    })
  }
  return out
}

function renderInlinePills(text: string): Array<string | { type: 'mention' | 'seq'; value: string }> {
  const parts: Array<string | { type: 'mention' | 'seq'; value: string }> = []
  let last = 0
  for (const m of text.matchAll(/#\d+|@[A-Za-z][A-Za-z0-9_-]{0,23}/g)) {
    const idx = m.index ?? 0
    if (idx > last) parts.push(text.slice(last, idx))
    const v = m[0]
    parts.push({ type: v.startsWith('#') ? 'seq' : 'mention', value: v })
    last = idx + v.length
  }
  if (last < text.length) parts.push(text.slice(last))
  return parts
}

export function SwarmGraph({
  members,
  coordinator,
  edges,
  posts,
  tasksDone,
  tasksTotal,
  onSelectMember,
  onOpenCoordinator,
}: {
  members: SwarmMemberView[]
  coordinator: SwarmMemberView | null
  edges: SwarmEdge[]
  posts: SwarmBoardPost[]
  tasksDone: number
  tasksTotal: number
  onSelectMember: (name: string) => void
  onOpenCoordinator: () => void
}) {
  const uid = useId().replace(/:/g, '')
  const [graphMode, setGraphMode] = useState<'hive' | 'mentions'>('hive')
  const [stepIdx, setStepIdx] = useState<number | null>(null)
  const [playing, setPlaying] = useState(false)
  const [speed, setSpeed] = useState(1)
  const timer = useRef<number | null>(null)

  const timelinePosts = useMemo(
    () => posts.filter(p => !p.control && p.kind !== 'system'),
    [posts],
  )
  const frames = useMemo(() => buildGraphFrames(posts, members, false), [posts, members])

  const effectiveIdx =
    timelinePosts.length === 0
      ? -1
      : stepIdx === null
        ? timelinePosts.length - 1
        : Math.min(stepIdx, timelinePosts.length - 1)
  const isLive = stepIdx === null
  const currentPost = effectiveIdx >= 0 ? timelinePosts[effectiveIdx] ?? null : null
  const firstTime = timelinePosts[0]?.time ?? currentPost?.time ?? Date.now()

  useEffect(() => {
    if (!playing) {
      if (timer.current) window.clearInterval(timer.current)
      timer.current = null
      return
    }
    if (timelinePosts.length === 0) return
    timer.current = window.setInterval(() => {
      setStepIdx(prev => {
        const next = (prev ?? -1) + 1
        if (next >= timelinePosts.length - 1) {
          setPlaying(false)
          return null
        }
        return next
      })
    }, Math.max(180, 1100 / speed))
    return () => {
      if (timer.current) window.clearInterval(timer.current)
    }
  }, [playing, speed, timelinePosts.length])

  // 在回放历史步时，根据当前消息推演当时谁在 Working（被点名接收者）谁在 Waiting（发完消息的人）；实时态直接用真实 state
  const { workingList, waitingList } = useMemo(() => {
    const alive = members.filter(m => m.state !== 'killed')
    if (isLive || !currentPost) {
      return {
        workingList: alive.filter(m => m.state === 'working'),
        waitingList: alive.filter(m => m.state !== 'working'),
      }
    }
    const targets = new Set(postTargets(currentPost, members, true))
    const working: SwarmMemberView[] = []
    const waiting: SwarmMemberView[] = []
    for (const m of alive) {
      if (targets.has(m.name)) working.push(m)
      else waiting.push(m)
    }
    return { workingList: working, waitingList: waiting }
  }, [members, isLive, currentPost])

  // 3 大紧密互锁平顶蜂室（860 × 356 视口，斜边保持等宽 ~10px 蜂巢壁缝，严格对齐 Antigravity 截图且整屏展示底部消息卡）
  const W = 860
  const H = 356
  const R = 114
  const workingCenter: Point = { x: 248, y: 120 }
  const waitingCenter: Point = { x: 612, y: 120 }
  const coordCenter: Point = { x: 430, y: 226 }

  const beePos = useMemo(() => {
    const map = new Map<string, Point>()
    map.set('coordinator', { x: coordCenter.x, y: coordCenter.y - 16 })
    const wSlots = slotPositions(workingCenter, workingList.length)
    workingList.forEach((m, i) => map.set(m.name, wSlots[i]!))
    const waitSlots = slotPositions(waitingCenter, waitingList.length)
    waitingList.forEach((m, i) => map.set(m.name, waitSlots[i]!))
    return map
  }, [workingList, waitingList])

  // 当前消息的蓝弧（Message just sent）与等待关系（Waiting on）
  const messageArcs = useMemo(() => {
    if (!currentPost) return []
    const fromPt = beePos.get(currentPost.agent)
    if (!fromPt) return []
    const targets = postTargets(currentPost, members, true)
    return targets
      .map(to => {
        const toPt = beePos.get(to)
        if (!toPt || to === currentPost.agent) return null
        return { from: currentPost.agent, to, fromPt, toPt }
      })
      .filter((x): x is { from: string; to: string; fromPt: Point; toPt: Point } => Boolean(x))
  }, [currentPost, beePos, members])

  const makeGentleArc = (a: Point, b: Point) => {
    const dx = b.x - a.x
    const dy = b.y - a.y
    const dist = Math.hypot(dx, dy) || 1
    const ux = dx / dist
    const uy = dy / dist
    const start = { x: a.x + ux * 28, y: a.y + uy * 24 }
    const end = { x: b.x - ux * 32, y: b.y - uy * 24 }
    const lift = Math.min(48, Math.max(20, dist * 0.14))
    const ctrl = { x: (start.x + end.x) / 2, y: Math.min(start.y, end.y) - lift }
    return `M ${start.x.toFixed(1)} ${start.y.toFixed(1)} Q ${ctrl.x.toFixed(1)} ${ctrl.y.toFixed(1)} ${end.x.toFixed(1)} ${end.y.toFixed(1)}`
  }

  // Mentions 模式数据
  const mentionNames = useMemo(() => graphNames(members), [members])
  const mentionPos = useMemo(() => graphPositions(mentionNames, W, H), [mentionNames])
  const mentionEdges = useMemo(() => {
    if (!isLive && currentPost) {
      const f = frames.find(x => x.seq === currentPost.seq)
      if (f) return [...f.edges.values()]
    }
    return edges.map(e => ({ from: e.from, to: e.to, count: e.count }))
  }, [isLive, currentPost, frames, edges])

  const currentRecipients = currentPost ? recipientsOf(currentPost, members) : []
  const scrubPct =
    timelinePosts.length > 1
      ? Math.round((Math.max(0, effectiveIdx) / (timelinePosts.length - 1)) * 100)
      : 100

  return (
    <div className="ag-graph">
      {/* 第 1 行：极简 SVG 回放按钮 + 细白滑条 + ● Live */}
      <div className="ag-graph-controls">
        <div className="ag-play-btns">
          <button
            type="button"
            className="ag-play-btn"
            disabled={timelinePosts.length === 0}
            onClick={() => {
              setPlaying(false)
              setStepIdx(0)
            }}
            title="跳到第一条消息"
            aria-label="跳到第一条消息"
          >
            <svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
              <line x1="3.5" y1="3.5" x2="3.5" y2="12.5" />
              <polyline points="11.5 3.5 6.5 8 11.5 12.5" />
            </svg>
          </button>
          <button
            type="button"
            className="ag-play-btn"
            disabled={effectiveIdx <= 0}
            onClick={() => {
              setPlaying(false)
              setStepIdx(Math.max(0, effectiveIdx - 1))
            }}
            title="上一条"
            aria-label="上一条"
          >
            <svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
              <polyline points="10 3.5 5.5 8 10 12.5" />
            </svg>
          </button>
          <button
            type="button"
            className="ag-play-btn primary"
            disabled={timelinePosts.length === 0}
            onClick={() => {
              if (!playing && (stepIdx === null || stepIdx >= timelinePosts.length - 1)) setStepIdx(0)
              setPlaying(p => !p)
            }}
            title={playing ? '暂停回放' : '播放协作回放'}
            aria-label={playing ? '暂停回放' : '播放协作回放'}
          >
            {playing ? (
              <svg width="12" height="12" viewBox="0 0 16 16" fill="currentColor">
                <rect x="3.5" y="3" width="3.2" height="10" rx="0.8" />
                <rect x="9.3" y="3" width="3.2" height="10" rx="0.8" />
              </svg>
            ) : (
              <svg width="12" height="12" viewBox="0 0 16 16" fill="currentColor">
                <path d="M4.5 3.2L12.8 8L4.5 12.8V3.2Z" />
              </svg>
            )}
          </button>
          <button
            type="button"
            className="ag-play-btn"
            disabled={effectiveIdx < 0 || effectiveIdx >= timelinePosts.length - 1}
            onClick={() => {
              setPlaying(false)
              const next = effectiveIdx + 1
              setStepIdx(next >= timelinePosts.length - 1 ? null : next)
            }}
            title="下一条"
            aria-label="下一条"
          >
            <svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
              <polyline points="6 3.5 10.5 8 6 12.5" />
            </svg>
          </button>
        </div>

        <input
          type="range"
          className="ag-scrubber"
          style={{ '--scrub-pct': `${scrubPct}%` } as React.CSSProperties}
          min={0}
          max={Math.max(0, timelinePosts.length - 1)}
          value={Math.max(0, effectiveIdx)}
          disabled={timelinePosts.length === 0}
          onChange={e => {
            setPlaying(false)
            const v = Number(e.target.value)
            setStepIdx(v >= timelinePosts.length - 1 ? null : v)
          }}
        />

        <button
          type="button"
          className={`ag-live-pill ${isLive ? 'active' : ''}`}
          onClick={() => {
            setPlaying(false)
            setStepIdx(null)
          }}
          title="回到实时最新状态"
        >
          <span className="ag-live-dot" />
          Live
        </button>
      </div>

      {/* 第 2 行：步数时间戳 + Hive | Mentions 切换 + 倍速 */}
      <div className="ag-graph-subbar">
        <span className="ag-step-meta">
          {currentPost ? (
            <>
              <strong>{effectiveIdx + 1}</strong> of {timelinePosts.length} · #{currentPost.seq} at{' '}
              {formatGraphTime(currentPost.time)} ({formatDeltaSec(currentPost.time - firstTime)})
            </>
          ) : (
            '等待留言板产生首条协作记录…'
          )}
        </span>

        <div className="ag-graph-subright">
          <div className="ag-mode-seg" role="tablist" aria-label="关系图视图模式">
            <button
              type="button"
              role="tab"
              aria-selected={graphMode === 'hive'}
              className={graphMode === 'hive' ? 'active' : ''}
              onClick={() => setGraphMode('hive')}
            >
              Hive
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={graphMode === 'mentions'}
              className={graphMode === 'mentions' ? 'active' : ''}
              onClick={() => setGraphMode('mentions')}
            >
              Mentions
            </button>
          </div>
          <select
            className="ag-speed-select"
            value={speed}
            onChange={e => setSpeed(Number(e.target.value))}
            aria-label="回放速度"
          >
            <option value={0.5}>0.5×</option>
            <option value={1}>1×</option>
            <option value={2}>2×</option>
            <option value={4}>4×</option>
          </select>
        </div>
      </div>

      {/* 主画布：Hive 三蜂室 或 Mentions 辐射图 */}
      <div className="ag-graph-canvas">
        {graphMode === 'hive' ? (
          <svg viewBox={`0 0 ${W} ${H}`} className="ag-hive-svg" role="img" aria-label="Antigravity 3 室蜂巢协作图">
            <defs>
              <marker id={`ag-arrow-blue-${uid}`} viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#60A5FA" />
              </marker>
              <marker id={`ag-arrow-gold-${uid}`} viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#EAB308" />
              </marker>
            </defs>

            {/* 左上蜂室：Working */}
            <g className="ag-chamber">
              <path d={flatHexPath(workingCenter.x, workingCenter.y, R)} className="ag-chamber-hex" />
              <text x={workingCenter.x} y={workingCenter.y - R + 34} textAnchor="middle" className="ag-chamber-title">
                Working
              </text>
              <text x={workingCenter.x} y={workingCenter.y - R + 51} textAnchor="middle" className="ag-chamber-count">
                {workingList.length}
              </text>
              {workingList.map(m => {
                const pt = beePos.get(m.name)!
                return (
                  <g
                    key={m.name}
                    transform={`translate(${pt.x}, ${pt.y})`}
                    className="ag-chamber-bee"
                    onClick={() => onSelectMember(m.name)}
                  >
                    <g transform="translate(-22, -20)">
                      <PixelBeeSprite name={m.name} size={44} facing="right" working />
                    </g>
                    <text y="32" textAnchor="middle" className="ag-bee-name">
                      {m.name}
                    </text>
                  </g>
                )
              })}
            </g>

            {/* 右上蜂室：Waiting */}
            <g className="ag-chamber">
              <path d={flatHexPath(waitingCenter.x, waitingCenter.y, R)} className="ag-chamber-hex" />
              <text x={waitingCenter.x} y={waitingCenter.y - R + 34} textAnchor="middle" className="ag-chamber-title">
                Waiting
              </text>
              <text x={waitingCenter.x} y={waitingCenter.y - R + 51} textAnchor="middle" className="ag-chamber-count">
                {waitingList.length}
              </text>
              {waitingList.map(m => {
                const pt = beePos.get(m.name)!
                return (
                  <g
                    key={m.name}
                    transform={`translate(${pt.x}, ${pt.y})`}
                    className="ag-chamber-bee"
                    onClick={() => onSelectMember(m.name)}
                  >
                    <g transform="translate(-22, -20)">
                      <PixelBeeSprite name={m.name} size={44} facing="left" dimmed={m.state === 'stopped'} />
                    </g>
                    {/* 右上等待状态小圆点（quota 为红点，待命为暖黄点，对齐 Antigravity） */}
                    <circle
                      cx="20"
                      cy="-14"
                      r="3.2"
                      fill={m.quotaBlocked ? '#EF4444' : '#FACC15'}
                    />
                    <text y="32" textAnchor="middle" className="ag-bee-name">
                      {m.name}
                    </text>
                  </g>
                )
              })}
            </g>

            {/* 中下蜂室：Coordinator */}
            <g className="ag-chamber is-coord" onClick={onOpenCoordinator} style={{ cursor: 'pointer' }}>
              <path d={flatHexPath(coordCenter.x, coordCenter.y, R)} className="ag-chamber-hex coord" />
              <g transform={`translate(${coordCenter.x - 30}, ${coordCenter.y - 46})`}>
                <PixelBeeSprite
                  name="coordinator"
                  size={60}
                  facing="left"
                  working={coordinator?.state === 'working'}
                />
              </g>
              <text x={coordCenter.x} y={coordCenter.y + 38} textAnchor="middle" className="ag-chamber-title">
                Coordinator
              </text>
              <text x={coordCenter.x} y={coordCenter.y + 56} textAnchor="middle" className="ag-chamber-count">
                {tasksDone} of {tasksTotal} done
              </text>
            </g>

            {/* 当前消息传递弧线（蓝色实线 + 黄色虚线等待叠层，精准对接蜜蜂之间） */}
            {messageArcs.map(arc => {
              const d = makeGentleArc(arc.fromPt, arc.toPt)
              return (
                <g key={`${arc.from}->${arc.to}`}>
                  <path
                    d={d}
                    fill="none"
                    stroke="#60A5FA"
                    strokeWidth="2.2"
                    strokeOpacity="0.9"
                    markerEnd={`url(#ag-arrow-blue-${uid})`}
                  />
                  <path
                    d={d}
                    fill="none"
                    stroke="#EAB308"
                    strokeWidth="1.4"
                    strokeDasharray="4 6"
                    strokeOpacity="0.72"
                    className="ag-arc-flow"
                  />
                </g>
              )
            })}
          </svg>
        ) : (
          <svg viewBox={`0 0 ${W} ${H}`} className="ag-hive-svg" role="img" aria-label="Swarm @ 提及关系图">
            <defs>
              <marker id={`ag-m-arrow-${uid}`} viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#60A5FA" />
              </marker>
            </defs>
            {mentionEdges.map(edge => {
              const p1 = mentionPos.get(edge.from)
              const p2 = mentionPos.get(edge.to)
              if (!p1 || !p2) return null
              const d = makeGentleArc(p1, p2)
              const mx = (p1.x + p2.x) / 2
              const my = Math.min(p1.y, p2.y) - 18
              return (
                <g key={`${edge.from}->${edge.to}`}>
                  <path
                    d={d}
                    fill="none"
                    stroke="#60A5FA"
                    strokeOpacity="0.55"
                    strokeWidth={Math.min(3, 1.3 + edge.count * 0.4)}
                    markerEnd={`url(#ag-m-arrow-${uid})`}
                  />
                  <g transform={`translate(${mx}, ${my})`}>
                    <rect x="-11" y="-9" width="22" height="18" rx="9" className="sw-edge-pill" />
                    <text textAnchor="middle" dominantBaseline="central" className="sw-edge-count">
                      {edge.count}
                    </text>
                  </g>
                </g>
              )
            })}
            {mentionNames.map(name => {
              const p = mentionPos.get(name)
              if (!p) return null
              const isCoord = name === 'coordinator'
              const m = members.find(x => x.name === name)
              const pal = beePaletteFor(name)
              return (
                <g
                  key={name}
                  transform={`translate(${p.x}, ${p.y})`}
                  className="ag-chamber-bee"
                  onClick={() => (isCoord ? onOpenCoordinator() : onSelectMember(name))}
                >
                  <path
                    d={flatHexPath(0, 0, isCoord ? 36 : 30)}
                    fill={pal.bg}
                    stroke={pal.main}
                    strokeWidth="1.6"
                  />
                  <g transform={`translate(${isCoord ? -20 : -17}, ${isCoord ? -20 : -17})`}>
                    <PixelBeeSprite
                      name={name}
                      size={isCoord ? 40 : 34}
                      working={isCoord ? coordinator?.state === 'working' : m?.state === 'working'}
                    />
                  </g>
                  <text y={isCoord ? 50 : 44} textAnchor="middle" className="ag-bee-name">
                    {isCoord ? 'Coordinator' : `@${name}`}
                  </text>
                </g>
              )
            })}
          </svg>
        )}
      </div>

      {/* 图例行（对齐 Antigravity: — Tasks done  — Message just sent  --> Waiting on） */}
      <div className="ag-graph-legend">
        <span>
          <i className="ag-leg-line green" /> Tasks done
        </span>
        <span>
          <i className="ag-leg-line blue" /> Message just sent
        </span>
        <span>
          <i className="ag-leg-line gold" /> Waiting on
        </span>
      </div>

      {/* 底部当前步留言预览卡片（对齐 Antigravity Graph 底部帖子卡片） */}
      {currentPost && (
        <div className="ag-graph-post-card">
          <div className="ag-graph-post-head">
            <strong>{currentPost.agent}</strong>
            {currentRecipients.length > 0 && (
              <span className="ag-post-to">
                → {currentRecipients.map(r => (r.startsWith('#') ? r : `@${r}`)).join(' ')}
              </span>
            )}
            <span className="ag-post-spacer" />
            <span className="ag-post-meta">{formatGraphTime(currentPost.time)}</span>
          </div>
          <div className="ag-graph-post-body">
            {renderInlinePills(currentPost.text).map((part, idx) =>
              typeof part === 'string' ? (
                <span key={idx}>{part}</span>
              ) : (
                <span
                  key={idx}
                  className={part.type === 'seq' ? 'ag-seq-pill' : 'ag-mention-pill'}
                  onClick={() => {
                    if (part.type === 'mention') {
                      const target = part.value.slice(1).toLowerCase()
                      if (target === 'coordinator') onOpenCoordinator()
                      else onSelectMember(target)
                    }
                  }}
                >
                  {part.value}
                </span>
              ),
            )}
          </div>
        </div>
      )}
    </div>
  )
}
