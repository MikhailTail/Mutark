/**
 * 团队布局纯函数 —— 成员定位、任务依赖深度、Minecraft 皮肤映射
 */

import type { AgentNode, BoardTask } from '../../stores/teamStore'

export interface NodePos {
  xPct: number
  yPct: number
}

/**
 * 成员定位（百分比）：
 *   - leader(main) 居中顶部（y 28%）
 *   - 直接向 leader 汇报的子成员：第二行（y 58%）
 *   - 其余（有 parentAgentId 指向子成员的）：第三行（y 82%）
 *   同行按索引在 X 方向等距分布。
 */
export function layoutAgents(agents: Record<string, AgentNode>): Record<string, NodePos> {
  const all = Object.values(agents)
  const leader = all.find(a => a.agentId === 'main')
  const others = all.filter(a => a.agentId !== 'main')

  // 第二行：parent 是 main（或没有 parent）的成员；第三行：parent 是其他子成员
  const row2 = others.filter(a => !a.parentAgentId || a.parentAgentId === 'main')
  const row2Ids = new Set(row2.map(a => a.agentId))
  const row3 = others.filter(a => a.parentAgentId && a.parentAgentId !== 'main' && row2Ids.has(a.parentAgentId))

  const map: Record<string, NodePos> = {}
  if (leader) map['main'] = { xPct: 50, yPct: 28 }

  const place = (list: AgentNode[], yPct: number) => {
    const n = list.length
    if (n === 0) return
    // 子成员在中间 80% 宽度内均布
    list.forEach((a, i) => {
      const xPct = n === 1 ? 50 : 12 + (i / (n - 1)) * 76
      map[a.agentId] = { xPct, yPct }
    })
  }
  place(row2, row2.length && row3.length ? 56 : 60)
  place(row3, 82)
  return map
}

/**
 * 按 blockedBy 计算每个任务的依赖深度：
 *   depth(t) = blockedBy.length ? 1 + max(depth(dep)) : 0
 * 无效依赖 id 视为 0；自环/环按已访问栈截断避免死循环。
 */
export function computeTaskDepths(tasks: Record<string, BoardTask>): Record<string, number> {
  const memo: Record<string, number> = {}
  const visiting = new Set<string>()

  const depth = (id: string): number => {
    if (id in memo) return memo[id]!
    if (visiting.has(id)) return 0 // 环
    const task = tasks[id]
    if (!task) return 0 // 无效 id
    visiting.add(id)
    let d = 0
    if (task.blockedBy && task.blockedBy.length > 0) {
      const deps = task.blockedBy.map(dep => tasks[dep] ? depth(dep) : 0)
      d = 1 + Math.max(0, ...deps)
    }
    visiting.delete(id)
    memo[id] = d
    return d
  }

  for (const id of Object.keys(tasks)) depth(id)
  return memo
}

/**
 * 默认皮肤池 —— 对应 public/avatar/<name>.png（本地打包，离线也能显示）。
 * 名字同时是 mc-heads 的合法皮肤名，缺失时还能回退到远程。
 */
export const DEFAULT_SKINS = [
  'MHF_Steve',
  'MHF_Alex',
  'MHF_Villager',
  'MHF_Creeper',
  'MHF_Sheep',
  'MHF_Herobrine',
  'Notch',
  'jeb_',
  'Grumm',
  'Dinnerbone',
  'hypixel',
] as const

/** leader（main）固定使用这个皮肤，和孩子成员明显区分 */
export const LEADER_SKIN = 'Notch'

const skinCache = new Map<string, string>()

/** FNV-1a 32 位哈希 */
function fnv1a(s: string): number {
  let h = 0x811c9dc5
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i)
    h = Math.imul(h, 0x01000193) >>> 0
  }
  return h >>> 0
}

/** 成员可用皮肤池（排除 leader 专用，保证成员与 leader 不撞） */
function memberPool(): readonly string[] {
  return DEFAULT_SKINS.filter(s => s !== LEADER_SKIN)
}

/** 已分配给成员的皮肤 → 尽量不重复（同一实例内） */
const usedSkins = new Set<string>()

/**
 * 决定 agent 使用的皮肤名。
 *   1) main / leader → 固定 LEADER_SKIN（与成员区分）
 *   2) 按角色关键词匹配（且不与已用撞）
 *   3) 否则 agentId 哈希选一个，冲突时顺延到下一个未用皮肤
 */
export function memberSkinName(agent: { name?: string; role?: string; agentId: string }): string {
  const key = agent.agentId
  const cached = skinCache.get(key)
  if (cached) return cached

  const text = `${agent.role ?? ''} ${agent.name ?? ''}`.toLowerCase()
  let skin: string | null = null
  if (agent.agentId === 'main' || /leader|main|lead|coord/.test(text)) {
    skin = LEADER_SKIN
  } else if (/qa|test|review|verif|check/.test(text)) skin = 'MHF_Alex'
  else if (/frontend|ui|design|face/.test(text)) skin = 'Grumm'
  else if (/backend|api|server|db|data/.test(text)) skin = 'Dinnerbone'
  else if (/doc|writer|write|readme/.test(text)) skin = 'MHF_Herobrine'
  else if (/ops|deploy|release|devops|sre/.test(text)) skin = 'jeb_'

  if (!skin) {
    // 哈希起点 + 线性探测，避开已用皮肤
    const pool = memberPool()
    const start = fnv1a(agent.agentId) % pool.length
    for (let i = 0; i < pool.length; i++) {
      const cand = pool[(start + i) % pool.length]!
      if (!usedSkins.has(cand)) {
        skin = cand
        break
      }
    }
    skin ??= pool[start]!
  } else if (skin !== LEADER_SKIN && usedSkins.has(skin)) {
    // 关键词撞车时也顺延
    const pool = memberPool()
    const idx = pool.indexOf(skin)
    for (let i = 1; i <= pool.length; i++) {
      const cand = pool[(Math.max(0, idx) + i) % pool.length]!
      if (!usedSkins.has(cand)) {
        skin = cand
        break
      }
    }
  }

  if (skin !== LEADER_SKIN) usedSkins.add(skin)
  skinCache.set(key, skin)
  return skin
}
