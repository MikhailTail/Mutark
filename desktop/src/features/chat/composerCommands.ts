/**
 * 输入框 "/" 斜杠命令 与 "@" 上下文/技能引用 共享模型（对话页与欢迎页共用）
 *
 * 对齐 Antigravity 概念分层：
 *   - 插件（Plugin）：安装/启停的能力包（可携带 MCP + 规则 + 技能），在 设置 → 插件 中管理，不直接当作斜杠命令。
 *   - 技能（Skill）：可复用的指令手册（SKILL.md），标注来源（项目/用户/插件），优先通过 @技能名 引用。
 *   - "/" 斜杠命令：显式会话模式与动作命令（/swarm /plan /compact /clear /agents）+ 可触发工作流。
 *   - "@" 引用：在任意句子位置引用工作区文件（@path）、技能（@skill）或子代理/Swarm 成员（@Explore / @worker）。
 */

import type { SkillItem, WorkspaceFileHit } from '../../api/client'
import type { SwarmMemberView } from '../../stores/swarmStore'

export interface SlashEntry {
  id: string
  name: string
  category: 'builtin' | 'workflow'
  description: string
  /** 选中后的动作模式：prefix=回填 "/name " 等用户输参数；run=立即执行；skill=嵌入技能 */
  behavior: 'prefix' | 'run' | 'skill'
  badge?: string
  badgeTone?: 'accent' | 'plugin' | 'skill' | 'neutral'
  pluginName?: string
  hint?: string
}

export const BUILTIN_SLASH_COMMANDS: SlashEntry[] = [
  {
    id: 'builtin:swarm',
    name: 'swarm',
    category: 'builtin',
    behavior: 'prefix',
    description: '启动多 Agent Swarm 协作群（共享留言板、角色分工与工作区隔离，仅用户显式触发）',
    badge: '模式',
    badgeTone: 'accent',
    hint: '/swarm <协作目标>',
  },
  {
    id: 'builtin:plan',
    category: 'builtin',
    name: 'plan',
    behavior: 'prefix',
    description: '切换到计划模式（只读调研并先产出审批方案，批准后再实施）',
    badge: '模式',
    badgeTone: 'accent',
    hint: '/plan <任务描述>',
  },
  {
    id: 'builtin:compact',
    category: 'builtin',
    name: 'compact',
    behavior: 'run',
    description: '立即压缩当前会话历史上下文，释放 Token 空间',
    badge: '会话',
    badgeTone: 'neutral',
  },
  {
    id: 'builtin:clear',
    category: 'builtin',
    name: 'clear',
    behavior: 'run',
    description: '在当前项目目录开启一条干净的新对话',
    badge: '会话',
    badgeTone: 'neutral',
  },
  {
    id: 'builtin:agents',
    category: 'builtin',
    name: 'agents',
    behavior: 'run',
    description: '查看当前可用内置子代理类型、权限边界与模型配置',
    badge: '查询',
    badgeTone: 'neutral',
  },
]

export function skillSourceLabel(skill: Pick<SkillItem, 'source' | 'pluginName' | 'name'>): {
  label: string
  isPlugin: boolean
} {
  if (skill.pluginName) return { label: `插件 · ${skill.pluginName}`, isPlugin: true }
  if (skill.source === 'plugin' && skill.name.includes(':')) {
    return { label: `插件 · ${skill.name.split(':')[0]}`, isPlugin: true }
  }
  if (skill.source === 'mutark-project' || skill.source === 'claude-project' || skill.source === 'agents-project') {
    return { label: '项目技能', isPlugin: false }
  }
  return { label: '用户技能', isPlugin: false }
}

/** 过滤并组合 "/" 斜杠命令菜单项（内置命令始终置顶，欢迎页隐藏仅限已有会话的 /compact /agents /clear） */
export function buildSlashEntries(
  query: string,
  skills: SkillItem[],
  opts: { inActiveChat: boolean },
): SlashEntry[] {
  const q = query.trim().toLowerCase()
  const builtins = BUILTIN_SLASH_COMMANDS.filter(cmd => {
    if (!opts.inActiveChat && (cmd.name === 'compact' || cmd.name === 'clear' || cmd.name === 'agents')) {
      return false
    }
    if (!q) return true
    return cmd.name.includes(q) || cmd.description.toLowerCase().includes(q)
  })

  const invocable = skills.filter(s => s.enabled && s.userInvocable)
  const prefixHits: SlashEntry[] = []
  const subHits: SlashEntry[] = []
  for (const s of invocable) {
    const src = skillSourceLabel(s)
    const entry: SlashEntry = {
      id: `workflow:${s.name}`,
      name: s.name,
      category: 'workflow',
      behavior: 'skill',
      description: s.whenToUse || s.description || '（无描述）',
      badge: src.label,
      badgeTone: src.isPlugin ? 'plugin' : 'skill',
      pluginName: s.pluginName,
    }
    if (!q) {
      prefixHits.push(entry)
      continue
    }
    const lower = s.name.toLowerCase()
    const short = lower.includes(':') ? lower.split(':')[1] ?? '' : ''
    if (lower.startsWith(q) || (short && short.startsWith(q))) prefixHits.push(entry)
    else if (
      lower.includes(q) ||
      entry.description.toLowerCase().includes(q) ||
      (s.pluginName && s.pluginName.toLowerCase().includes(q))
    ) {
      subHits.push(entry)
    }
  }

  return [...builtins, ...prefixHits, ...subHits]
}

export interface TriggerSpan {
  query: string
  start: number
  end: number
}

/** 检测光标前的 "/" 触发（仅在行首触发，允许输入 /swarm 等） */
export function detectSlashTrigger(text: string, caret: number): TriggerSpan | null {
  const head = text.slice(0, caret)
  const m = /^\/([^\s]*)$/.exec(head)
  if (!m) return null
  // 只有光标后面没有紧邻非空字符时才视为命令输入
  const tail = text.slice(caret)
  if (tail.length > 0 && !/^\s/.test(tail)) return null
  return { query: m[1] ?? '', start: 0, end: caret }
}

/** 检测光标前的 "@" 触发（可在行首或任意空白/标点后触发，忽略邮箱如 a@b.com） */
export function detectMentionTrigger(text: string, caret: number): TriggerSpan | null {
  const before = text.slice(0, caret)
  const m = /(?:^|[\s(（[【,，;；])@([a-zA-Z0-9_.:/\\-]*)$/.exec(before)
  if (!m) return null
  const query = m[1] ?? ''
  const atIndex = caret - query.length - 1
  if (atIndex < 0 || text[atIndex] !== '@') return null
  return { query, start: atIndex, end: caret }
}

/** 将输入框 [start, end) 替换为新文本，并返回新光标位置 */
export function replaceTriggerSpan(
  text: string,
  span: TriggerSpan,
  replacement: string,
): { value: string; caret: number } {
  const value = text.slice(0, span.start) + replacement + text.slice(span.end)
  return { value, caret: span.start + replacement.length }
}

export interface MentionEntry {
  id: string
  kind: 'skill' | 'file' | 'agent'
  label: string
  insertText: string
  description: string
  badge?: string
  badgeTone?: 'plugin' | 'skill' | 'file' | 'agent'
  fileExt?: string
}

const SUBAGENT_MENTIONS: Array<{ name: string; desc: string; badge: string }> = [
  { name: 'Explore', desc: '只读快速代码库探索与搜索子代理', badge: '只读子代理' },
  { name: 'Plan', desc: '只读架构设计与实施规划子代理', badge: '只读子代理' },
  { name: 'verification', desc: '独立测试与变更验证子代理', badge: '验证子代理' },
  { name: 'general-purpose', desc: '通用可写并行开发子代理（独立 worktree）', badge: '开发子代理' },
]

/** 构造 "@" 引用菜单项（技能 + 工作区文件 + 子代理 / Swarm 成员） */
export function buildMentionEntries(opts: {
  query: string
  skills: SkillItem[]
  files: WorkspaceFileHit[]
  swarmMembers?: SwarmMemberView[]
  isSwarmMode?: boolean
}): MentionEntry[] {
  const q = opts.query.trim().toLowerCase()
  const out: MentionEntry[] = []

  // 1) 技能（含插件技能，清晰区分来源）
  const enabledSkills = opts.skills.filter(s => s.enabled)
  const matchedSkills: MentionEntry[] = []
  for (const s of enabledSkills) {
    const src = skillSourceLabel(s)
    const lower = s.name.toLowerCase()
    const short = lower.includes(':') ? lower.split(':')[1] ?? '' : ''
    const hit =
      !q ||
      lower.includes(q) ||
      (short && short.includes(q)) ||
      (s.description && s.description.toLowerCase().includes(q)) ||
      (s.pluginName && s.pluginName.toLowerCase().includes(q))
    if (!hit) continue
    matchedSkills.push({
      id: `m-skill:${s.name}`,
      kind: 'skill',
      label: `@${s.name}`,
      insertText: `@${s.name} `,
      description: s.whenToUse || s.description || '引用此技能指令',
      badge: src.label,
      badgeTone: src.isPlugin ? 'plugin' : 'skill',
    })
  }
  out.push(...matchedSkills.slice(0, q ? 8 : 5))

  // 2) 工作区文件
  for (const f of opts.files.slice(0, q ? 10 : 6)) {
    const dot = f.name.lastIndexOf('.')
    const ext = dot >= 0 ? f.name.slice(dot + 1).toLowerCase() : ''
    out.push({
      id: `m-file:${f.path}`,
      kind: 'file',
      label: `@${f.path}`,
      insertText: `@${f.path} `,
      description: f.type === 'dir' ? '目录' : f.path,
      badge: f.type === 'dir' ? '目录' : '文件',
      badgeTone: 'file',
      fileExt: ext,
    })
  }

  // 3) Swarm 成员（Swarm 模式）或内置子代理类型（普通对话）
  if (opts.isSwarmMode && opts.swarmMembers && opts.swarmMembers.length > 0) {
    for (const m of opts.swarmMembers) {
      if (m.state === 'killed') continue
      if (q && !m.name.toLowerCase().includes(q) && !m.role.toLowerCase().includes(q)) continue
      out.push({
        id: `m-swarm:${m.name}`,
        kind: 'agent',
        label: `@${m.name}`,
        insertText: `@${m.name} `,
        description: `Swarm 成员（${m.role} · ${m.model}）`,
        badge: 'Swarm',
        badgeTone: 'agent',
      })
    }
  } else {
    for (const a of SUBAGENT_MENTIONS) {
      if (q && !a.name.toLowerCase().includes(q) && !a.desc.toLowerCase().includes(q)) continue
      out.push({
        id: `m-agent:${a.name}`,
        kind: 'agent',
        label: `@${a.name}`,
        insertText: `@${a.name} `,
        description: a.desc,
        badge: a.badge,
        badgeTone: 'agent',
      })
    }
  }

  return out
}
