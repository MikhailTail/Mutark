/**
 * SwarmGraph —— 基于 D:\swarm 的动态蜂巢关系图 + 时间轴回放 + 实时飞行动画 + GIF 导出
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import type { SwarmBoardPost, SwarmEdge, SwarmMemberView } from '../../stores/swarmStore'
import { activeNodeNames, buildGraphFrames, graphNames, postTargets } from './swarmLayout'
import { HiveGraphView, hiveColorFor, type HiveEdge, type HiveNode, type HiveNodeState } from './HiveGraph'
import { exportSwarmGif } from './gifExport'
import { formatClock, recipientsOf } from './swarmBoardFormat'
import { appAlert } from '../../lib/appDialog'

export function SwarmGraph({
  members,
  coordinator,
  edges,
  posts,
  onSelectMember,
  onOpenCoordinator,
}: {
  members: SwarmMemberView[]
  coordinator: SwarmMemberView | null
  edges: SwarmEdge[]
  posts: SwarmBoardPost[]
  onSelectMember?: (name: string) => void
  onOpenCoordinator?: () => void
}) {
  const names = useMemo(() => graphNames(members), [members])
  const [expandAll, setExpandAll] = useState(false)
  const [hideInactive, setHideInactive] = useState(false)
  const [frameIdx, setFrameIdx] = useState<number | null>(null)
  const [playing, setPlaying] = useState(false)
  const [speed, setSpeed] = useState(1)
  const [exporting, setExporting] = useState(false)
  const [replayNonce, setReplayNonce] = useState(0)
  const timer = useRef<number | null>(null)

  const frames = useMemo(() => buildGraphFrames(posts, members, expandAll), [posts, members, expandAll])
  const postBySeq = useMemo(() => new Map(posts.map(p => [p.seq, p])), [posts])

  // 打开关系图时自动演示一次最新一条消息的蜜蜂飞行动画（让画布立即可见动态效果）
  useEffect(() => {
    if (frames.length === 0) return
    const t = window.setTimeout(() => setReplayNonce(n => n + 1), 160)
    return () => window.clearTimeout(t)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // 回放步进定时器：每一步同步触发真实飞行动画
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
    }, Math.max(380, Math.round(1250 / speed)))
    return () => {
      if (timer.current) window.clearInterval(timer.current)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [playing, speed, frames.length])

  const liveEdges: Array<{ from: string; to: string; count: number }> = useMemo(() => {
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

  const effectiveFrame =
    frameIdx !== null ? frames[frameIdx] ?? null : frames.length > 0 ? frames[frames.length - 1]! : null
  const currentSeq = effectiveFrame?.seq ?? null
  const currentPost = currentSeq != null ? postBySeq.get(currentSeq) ?? null : null
  const sender = effectiveFrame?.sender ?? null

  const hiveNodes = useMemo<HiveNode[]>(() => {
    return names
      .filter(n => activeNames.has(n))
      .map(n => {
        if (n === 'coordinator') {
          return {
            id: n,
            name: n,
            label: 'coordinator',
            sub: 'leader',
            state: (coordinator?.state ?? 'waiting') as HiveNodeState,
            color: '#F6B73C',
            isQueen: true,
            active: sender === 'coordinator',
          }
        }
        const m = members.find(x => x.name === n)
        return {
          id: n,
          name: n,
          sub: m && m.role && m.role !== 'worker' ? m.role : undefined,
          state: (m?.state ?? 'waiting') as HiveNodeState,
          color: hiveColorFor(n),
          active: sender === n,
          quotaBlocked: m?.quotaBlocked,
        }
      })
  }, [names, activeNames, members, coordinator, sender])

  const hiveEdges = useMemo<HiveEdge[]>(
    () => liveEdges.filter(e => activeNames.has(e.from) && activeNames.has(e.to)),
    [liveEdges, activeNames],
  )

  // 当前步（实时最新消息 或 回放中的该帧）对应的飞行边
  const flightEdges = useMemo<HiveEdge[]>(() => {
    if (!currentPost || currentPost.control || currentPost.kind === 'system') return []
    return postTargets(currentPost, members, true)
      .filter(to => activeNames.has(currentPost.agent) && activeNames.has(to))
      .map(to => ({ from: currentPost.agent, to, count: 1 }))
  }, [currentPost, members, activeNames])

  // 任何新消息、回放步进或点击“演示飞行”都触发一次顺滑飞行动画
  const flightKey =
    currentSeq != null ? `${frameIdx === null ? 'live' : `step-${frameIdx}`}-${currentSeq}-${replayNonce}` : undefined
  const flightDurationMs = Math.max(320, Math.round(1150 / speed))
  const currentRecipients = currentPost ? recipientsOf(currentPost, members) : []

  const togglePlay = () => {
    if (frames.length === 0) return
    if (!playing && (frameIdx === null || frameIdx >= frames.length - 1)) {
      setFrameIdx(0)
    }
    setPlaying(p => !p)
  }

  return (
    <div className="swarm-graph">
      <div className="swarm-graph-controls">
        <button type="button" className="swarm-btn" onClick={togglePlay} disabled={frames.length === 0}>
          {playing ? '⏸ 暂停' : '▶ 回放'}
        </button>
        <input
          type="range"
          min={0}
          max={Math.max(0, frames.length - 1)}
          value={frameIdx ?? Math.max(0, frames.length - 1)}
          onChange={e => {
            setPlaying(false)
            setFrameIdx(Number(e.target.value))
          }}
          disabled={frames.length === 0}
        />
        <span className="swarm-dim">
          {frames.length === 0 ? '无 @ 记录' : `#${currentSeq ?? 0}`}
        </span>
        <select value={speed} onChange={e => setSpeed(Number(e.target.value))} title="回放速度">
          <option value={0.5}>0.5x</option>
          <option value={1}>1x</option>
          <option value={2}>2x</option>
          <option value={4}>4x</option>
        </select>
        <button
          type="button"
          className="swarm-link"
          onClick={() => {
            setPlaying(false)
            setFrameIdx(null)
            setReplayNonce(n => n + 1)
          }}
        >
          回到最新
        </button>
        <button
          type="button"
          className="swarm-btn ghost"
          disabled={flightEdges.length === 0}
          onClick={() => setReplayNonce(n => n + 1)}
          title="重新播放当前消息的蜜蜂飞行动画"
        >
          演示飞行
        </button>
        <button
          type="button"
          className="swarm-btn"
          disabled={frames.length === 0 || exporting}
          onClick={async () => {
            setExporting(true)
            try {
              await exportSwarmGif({
                frames,
                names,
                members,
                coordinator,
                hideInactive,
                speed,
                filename: 'swarm-graph.gif',
              })
            } catch (err) {
              appAlert((err as Error).message)
            } finally {
              setExporting(false)
            }
          }}
          title="把 @ 关系回放导出为动态 GIF"
        >
          {exporting ? '导出中…' : '导出 GIF'}
        </button>
        <label className="swarm-follow">
          <input type="checkbox" checked={hideInactive} onChange={e => setHideInactive(e.target.checked)} />
          隐藏无活动
        </label>
        <label className="swarm-follow">
          <input type="checkbox" checked={expandAll} onChange={e => setExpandAll(e.target.checked)} />
          展开 @all
        </label>
      </div>

      <HiveGraphView
        nodes={hiveNodes}
        edges={hiveEdges}
        flightKey={flightKey}
        flightEdges={flightEdges}
        flightDurationMs={flightDurationMs}
        onSelect={id => {
          if (id === 'coordinator') onOpenCoordinator?.()
          else onSelectMember?.(id)
        }}
      />

      {currentPost && (
        <div className="swarm-graph-caption">
          <span className="swarm-chip">#{currentPost.seq}</span>
          <strong>@{currentPost.agent}</strong>
          {currentRecipients.length > 0 && (
            <span className="swarm-dim">→ {currentRecipients.map(r => (r.startsWith('#') ? r : `@${r}`)).join(' ')}</span>
          )}
          <span className="swarm-graph-caption-text">{currentPost.text}</span>
          <span className="swarm-post-time">{formatClock(currentPost.time)}</span>
        </div>
      )}

      <div className="swarm-graph-legend swarm-dim">
        蜂巢 = 成员（点击可查看实时详情）；边 = @ 通信频次；飞行蜜蜂 = 消息实时传递；绿点呼吸 = 工作中，空心点 = 等待
      </div>
    </div>
  )
}
