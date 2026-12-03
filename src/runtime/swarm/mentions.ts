/**
 * @ 提及解析 —— 对齐 Antigravity board/mentions.go 的规则
 *
 * 规则：
 *   - @name / @all 必须出现在词首（前一个字符不是名字字符），大小写不敏感，
 *     后面不能再接名字字符。
 *   - @#channel 是频道寻址；@#main 等同 @all（由调用方处理）。
 *   - 组寻址：@parser 唤醒 parser-1..k；@parser-1 只唤醒单个。
 */

export interface ParsedMentions {
  names: string[]
  mentionedAll: boolean
  channels: string[]
}

/** 名字：字母开头，最多 24 个 a-z0-9_- */
const NAME_RE = /(^|[^A-Za-z0-9_-])@([A-Za-z][A-Za-z0-9_-]{0,23})/g
const CHANNEL_RE = /(^|[^A-Za-z0-9_-])@#([A-Za-z][A-Za-z0-9-]{0,23})/g

export function parseMentions(text: string): ParsedMentions {
  const names = new Set<string>()
  let mentionedAll = false
  for (const m of text.matchAll(NAME_RE)) {
    const raw = (m[2] ?? '').toLowerCase()
    if (!raw) continue
    if (raw === 'all') {
      mentionedAll = true
      continue
    }
    names.add(raw)
  }
  const channels = new Set<string>()
  for (const m of text.matchAll(CHANNEL_RE)) {
    const raw = (m[2] ?? '').toLowerCase()
    if (raw) channels.add(raw)
  }
  return { names: [...names], mentionedAll, channels: [...channels] }
}

/** n 是否属于 base 编号组（base-1, base-2, ...） */
export function isMemberOfGroup(name: string, base: string): boolean {
  if (!name.startsWith(base + '-')) return false
  const suffix = name.slice(base.length + 1)
  return /^\d+$/.test(suffix)
}

/** 把 @name 展开成实际成员名（支持编号组） */
export function expandName(name: string, rosterNames: string[]): string[] {
  const lower = name.toLowerCase()
  const exact = rosterNames.includes(lower)
  const group = rosterNames.filter(n => n === lower || isMemberOfGroup(n, lower))
  if (exact && group.length === 1) return group
  if (group.length > 0) return group
  return exact ? [lower] : []
}

/** 名字合法性与保留字校验（用于 add / rename） */
export function isValidMemberName(name: string): boolean {
  return /^[a-z][a-z0-9_-]{0,23}$/.test(name) && name !== 'all' && name !== 'coordinator' && name !== 'main'
}

/** 一个帖子对指定成员的可见性 */
export interface MemberView {
  name: string
  channels: string[]
  role?: string
}

export function isVisibleTo(
  record: { channel?: string; mentions?: string[]; mentionsAll?: boolean; mentionsChannels?: string[] },
  viewer: MemberView,
): boolean {
  const channel = record.channel ?? 'main'
  if (channel === 'main') return true
  if (viewer.role === 'coordinator' || viewer.role === 'narrator' || viewer.role === 'monitor') return true
  if (viewer.channels.includes(channel)) return true
  if (record.mentionsAll) return true
  if (record.mentions?.includes(viewer.name)) return true
  if (record.mentionsChannels?.some(c => c === channel || viewer.channels.includes(c))) return true
  return false
}

/** 帖子是否会唤醒某成员（不处理 sender 排除） */
export function postWakes(
  record: {
    channel?: string
    mentions?: string[]
    mentionsAll?: boolean
    mentionsChannels?: string[]
  },
  member: MemberView,
  rosterNames: string[],
): boolean {
  if (record.mentionsAll) return true
  if (record.mentionsChannels?.some(c => member.channels.includes(c))) return true
  const targets = new Set<string>()
  for (const name of record.mentions ?? []) {
    for (const expanded of expandName(name, rosterNames)) targets.add(expanded)
  }
  return targets.has(member.name)
}
