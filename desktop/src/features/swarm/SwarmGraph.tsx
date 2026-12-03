/**
 * Graph —— @关系图 + 回放（P5 增强：GIF 导出）
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import type { SwarmBoardPost, SwarmEdge, SwarmMemberView } from '../../stores/swarmStore'
import { activeNodeNames, buildGraphFrames, graphNames, postTargets } from './swarmLayout'
import { HiveGraphView, hiveColorFor, type HiveEdge, type HiveNode, type HiveNodeState } from './HiveGraph'
import { exportSwarmGif } from './gifExport'

export function SwarmGraph({
  members,
  coordinator,
  edges,
  posts,
}: {
  members: SwarmMemberView[]
  coordinator: SwarmMemberView | null
  edges: SwarmEdge[]
  posts: SwarmBoardPost[]
}) {
  const names = useMemo(() => graphNames(members), [members])
  const [expandAll, setExpandAll] = useState(false)
  const [hideInactive, setHideInactive] = useState(false)
  const [frameIdx, setFrameIdx] = useState<number | null>(null)
  const [playing, setPlaying] = useState(false)
  const [speed, setSpeed] = useState(1)
  const [exporting, setExporting] = useState(false)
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
    }, Math.max(80, 800 / speed))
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

  const currentSeq = frameIdx !== null ? frames[frameIdx]?.seq : null

  const sender = frameIdx !== null ? frames[frameIdx]?.sender ?? null : null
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
        }
      })
  }, [names, activeNames, members, coordinator, sender])

  const hiveEdges = useMemo<HiveEdge[]>(
    () => liveEdges.filter(e => activeNames.has(e.from) && activeNames.has(e.to)),
    [liveEdges, activeNames],
  )

  // 只有“新消息”才飞一次：取最后一条板消息的提及目标
  const lastPost = posts[posts.length - 1]
  const flightEdges = useMemo<HiveEdge[]>(() => {
    if (!lastPost || lastPost.control || lastPost.kind === 'system') return []
    return postTargets(lastPost, members, true).map(to => ({ from: lastPost.agent, to, count: 1 }))
  }, [lastPost, members])

  return (
    <div className="swarm-graph">
      <div className="swarm-graph-controls">
        <button className="swarm-btn" onClick={() => setPlaying(p => !p)} disabled={frames.length === 0}>
          {playing ? '⏸ 暂停' : '▶ 回放'}
        </button>
        <input
          type="range"
          min={0}
          max={Math.max(0, frames.length - 1)}
          value={frameIdx ?? frames.length - 1}
          onChange={e => {
            setPlaying(false)
            setFrameIdx(Number(e.target.value))
          }}
          disabled={frames.length === 0}
        />
        <span className="swarm-dim">
          {frames.length === 0 ? '无 @ 记录' : `#${currentSeq ?? frames[frames.length - 1]?.seq ?? 0}`}
        </span>
        <select value={speed} onChange={e => setSpeed(Number(e.target.value))} title="回放速度">
          <option value={0.5}>0.5x</option>
          <option value={1}>1x</option>
          <option value={2}>2x</option>
          <option value={4}>4x</option>
        </select>
        <button className="swarm-link" onClick={() => { setPlaying(false); setFrameIdx(null) }}>
          回到最新
        </button>
        <button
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
              window.alert((err as Error).message)
            } finally {
              setExporting(false)
            }
          }}
          title="把 @ 关系回放导出为 GIF"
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
        flightKey={lastPost?.seq}
        flightEdges={flightEdges}
      />
      <div className="swarm-graph-legend swarm-dim">
        蜂巢 = 成员（不同颜色）；边 = @/通信次数；绿点呼吸=进行中，空心点=等待
      </div>
    </div>
  )
}
