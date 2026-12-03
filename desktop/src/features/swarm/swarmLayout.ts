/**
 * Swarm Graph 纯函数：回放帧、节点布局、活跃判定（UI 与 GIF 导出共用，可单测）
 */
import type { SwarmBoardPost, SwarmMemberView } from '../../stores/swarmStore'

export interface GraphEdge {
  from: string
  to: string
  count: number
}

export interface GraphFrame {
  seq: number
  sender: string | null
  edges: Map<string, GraphEdge>
}

export function graphNames(members: SwarmMemberView[]): string[] {
  return ['coordinator', ...members.map(m => m.name)]
}

/** 一条帖子实际点到的人（组名/@all/频道 展开），用于飞行边 */
export function postTargets(post: SwarmBoardPost, members: SwarmMemberView[], includeAll = true): string[] {
  const names = graphNames(members)
  const targets = new Set<string>()
  if (includeAll && post.mentionsAll) {
    for (const n of names) if (n !== post.agent) targets.add(n)
  }
  for (const mention of post.mentions ?? []) {
    const lower = mention.toLowerCase()
    for (const n of names) {
      if (n === lower || (lower !== 'all' && n.startsWith(lower + '-') && /^\d+$/.test(n.slice(lower.length + 1)))) {
        targets.add(n)
      }
    }
  }
  for (const ch of post.mentionsChannels ?? []) {
    for (const m of members) {
      if (m.channels.includes(ch) && m.name !== post.agent) targets.add(m.name)
    }
  }
  targets.delete(post.agent)
  return [...targets]
}

/** 按板消息累计 @ 关系帧（@all 可按开关展开） */
export function buildGraphFrames(
  posts: SwarmBoardPost[],
  members: SwarmMemberView[],
  expandAll = false,
): GraphFrame[] {
  const frames: GraphFrame[] = []
  const cumulative = new Map<string, GraphEdge>()
  for (const post of posts) {
    if (post.control || post.kind === 'system') continue
    const targets = postTargets(post, members, expandAll)
    for (const t of targets) {
      const key = `${post.agent}->${t}`
      const cur = cumulative.get(key)
      if (cur) cur.count++
      else cumulative.set(key, { from: post.agent, to: t, count: 1 })
    }
    frames.push({
      seq: post.seq,
      sender: post.agent,
      edges: new Map([...cumulative.entries()].map(([k, v]) => [k, { ...v }])),
    })
  }
  return frames
}

/** coordinator 居中、成员环形布局（viewBox 坐标系） */
export function graphPositions(names: string[], w: number, h: number): Map<string, { x: number; y: number }> {
  const map = new Map<string, { x: number; y: number }>()
  map.set('coordinator', { x: w / 2, y: h / 2 })
  const others = names.filter(n => n !== 'coordinator')
  const radius = Math.min(w, h) * 0.36
  others.forEach((n, i) => {
    const ang = (Math.PI * 2 * i) / Math.max(1, others.length) - Math.PI / 2
    map.set(n, { x: w / 2 + Math.cos(ang) * radius, y: h / 2 + Math.sin(ang) * radius })
  })
  return map
}

export interface ActiveFilterInput {
  names: string[]
  hideInactive: boolean
  frame: GraphFrame | null
  liveEdges: GraphEdge[]
}

/** 当前应显示的节点（Hide inactive 时只保留有边或当前发送者） */
export function activeNodeNames(input: ActiveFilterInput): Set<string> {
  if (!input.hideInactive) return new Set(input.names)
  const set = new Set<string>(['coordinator'])
  for (const e of input.liveEdges) {
    set.add(e.from)
    set.add(e.to)
  }
  if (input.frame?.sender) set.add(input.frame.sender)
  return set
}
