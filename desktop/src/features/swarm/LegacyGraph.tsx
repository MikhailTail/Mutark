/**
 * LegacyGraph —— 经典同步团队（main + 子 agent + 通信流）的蜂巢关系图
 *
 * 与 SwarmGraph 共用 HiveGraphView：彩色六边形蜂巢 + 小蜜蜂 + 沿边飞行。
 * 支持回放（按通信记录逐帧）、倍速、回到最新、导出 GIF。
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import type { AgentNode, CommEntry } from '../../stores/teamStore'
import type { SwarmMemberView } from '../../stores/swarmStore'
import { HiveGraphView, hiveColorFor, type HiveEdge, type HiveNode, type HiveNodeState } from './HiveGraph'
import type { GraphEdge, GraphFrame } from './swarmLayout'
import { exportSwarmGif } from './gifExport'

interface Edge {
  from: string
  to: string
  count: number
}

function stateOf(status: string): HiveNodeState {
  if (status === 'running') return 'working'
  if (status === 'failed') return 'stopped'
  if (status === 'killed') return 'killed'
  return 'waiting'
}

export function LegacyGraph({
  agents,
  comms,
  onSelectAgent,
}: {
  agents: AgentNode[]
  comms: CommEntry[]
  onSelectAgent?: (agentId: string) => void
}) {
  const idToName = useMemo(() => {
    const map = new Map<string, string>()
    map.set('main', 'coordinator')
    for (const a of agents) map.set(a.agentId, a.name)
    return map
  }, [agents])

  /** 每条通信展开为 (from, to) 目标（@* 广播展开到所有成员） */
  const commPairs = useMemo(() => {
    const agentTargets = agents.filter(a => a.agentId !== 'main').map(a => a.name)
    return comms.map(c => {
      const from = c.from === 'main' ? 'coordinator' : idToName.get(c.from) ?? c.from
      const targets =
        c.to === '*'
          ? agentTargets
          : [c.to === 'main' ? 'coordinator' : idToName.get(c.to) ?? c.to]
      return { from, targets: targets.filter(t => t !== from), ts: c.ts }
    })
  }, [comms, agents, idToName])

  // 回放帧：逐条通信累计边
  const frames = useMemo<GraphFrame[]>(() => {
    const out: GraphFrame[] = []
    const cumulative = new Map<string, GraphEdge>()
    commPairs.forEach((cp, i) => {
      for (const t of cp.targets) {
        const key = `${cp.from}->${t}`
        const cur = cumulative.get(key)
        if (cur) cur.count++
        else cumulative.set(key, { from: cp.from, to: t, count: 1 })
      }
      out.push({
        seq: i + 1,
        sender: cp.from,
        edges: new Map([...cumulative.entries()].map(([k, v]) => [k, { ...v }])),
      })
    })
    return out
  }, [commPairs])

  const [frameIdx, setFrameIdx] = useState<number | null>(null)
  const [playing, setPlaying] = useState(false)
  const [speed, setSpeed] = useState(1)
  const [exporting, setExporting] = useState(false)
  const timer = useRef<number | null>(null)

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

  // 当前显示的边：回放中取帧内累计边，否则取全部通信边
  const liveEdges = useMemo<Edge[]>(() => {
    if (frameIdx !== null && frames[frameIdx]) return [...frames[frameIdx]!.edges.values()]
    const map = new Map<string, Edge>()
    for (const cp of commPairs) {
      for (const t of cp.targets) {
        const key = `${cp.from}->${t}`
        const cur = map.get(key)
        if (cur) cur.count++
        else map.set(key, { from: cp.from, to: t, count: 1 })
      }
    }
    return [...map.values()]
  }, [frameIdx, frames, commPairs])

  const sender = frameIdx !== null ? frames[frameIdx]?.sender ?? null : null

  const nodes = useMemo<HiveNode[]>(() => {
    const main = agents.find(a => a.agentId === 'main')
    const out: HiveNode[] = [
      {
        id: 'coordinator',
        name: 'coordinator',
        label: 'main',
        sub: 'leader',
        state: stateOf(main?.status ?? 'running'),
        color: '#F6B73C',
        isQueen: true,
        active: sender === 'coordinator',
      },
    ]
    for (const a of agents) {
      if (a.agentId === 'main') continue
      out.push({
        id: a.name,
        name: a.name,
        sub: a.agentType && a.agentType !== 'general-purpose' ? a.agentType : undefined,
        state: stateOf(a.status),
        color: hiveColorFor(a.name),
        active: sender === a.name,
      })
    }
    return out
  }, [agents, sender])

  const hiveEdges = useMemo<HiveEdge[]>(() => liveEdges.map(e => ({ from: e.from, to: e.to, count: e.count })), [liveEdges])

  // 飞行边：取最后一条（或当前帧对应通信）的通信目标
  const flightEdges = useMemo<HiveEdge[]>(() => {
    const idx = frameIdx !== null ? frameIdx : commPairs.length - 1
    const cp = commPairs[idx]
    if (!cp) return []
    return cp.targets.map(to => ({ from: cp.from, to, count: 1 }))
  }, [frameIdx, commPairs])

  const currentSeq = frameIdx !== null ? frames[frameIdx]?.seq : null

  const selectNode = (id: string) => {
    if (!onSelectAgent) return
    if (id === 'coordinator') {
      const main = agents.find(a => a.agentId === 'main')
      if (main) onSelectAgent(main.agentId)
      return
    }
    const agent = agents.find(a => a.name === id)
    if (agent) onSelectAgent(agent.agentId)
  }

  // 为 GIF 导出映射成员视图
  const memberViews: SwarmMemberView[] = useMemo(
    () =>
      agents
        .filter(a => a.agentId !== 'main')
        .map(a => ({ name: a.name, state: stateOf(a.status) }) as unknown as SwarmMemberView),
    [agents],
  )
  const coordinatorView = useMemo(
    () => ({ name: 'coordinator', state: stateOf(agents.find(a => a.agentId === 'main')?.status ?? 'running') }) as unknown as SwarmMemberView,
    [agents],
  )
  const graphNames = useMemo(() => ['coordinator', ...agents.filter(a => a.agentId !== 'main').map(a => a.name)], [agents])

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
          {frames.length === 0 ? '无通信记录' : `#${currentSeq ?? frames.length}`}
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
                names: graphNames,
                members: memberViews,
                coordinator: coordinatorView,
                speed,
                filename: 'team-graph.gif',
              })
            } catch (err) {
              window.alert((err as Error).message)
            } finally {
              setExporting(false)
            }
          }}
          title="把通信关系回放导出为 GIF"
        >
          {exporting ? '导出中…' : '导出 GIF'}
        </button>
      </div>
      <HiveGraphView
        nodes={nodes}
        edges={hiveEdges}
        onSelect={selectNode}
        flightKey={frameIdx ?? comms.length}
        flightEdges={flightEdges}
      />
      <div className="swarm-graph-legend swarm-dim">经典同步团队 · 边 = 通信次数；绿点=进行中 / 空心=等待 / 灰=已停止</div>
    </div>
  )
}
