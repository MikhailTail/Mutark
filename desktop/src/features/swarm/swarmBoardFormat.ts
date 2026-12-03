/**
 * Board 文本格式化（@提及高亮 / #序号引用 / 时间）
 */
import type { SwarmBoardPost, SwarmMemberView } from '../../stores/swarmStore'

export type TextSegment =
  | { kind: 'text'; text: string }
  | { kind: 'mention'; text: string; name: string }
  | { kind: 'seq'; text: string; seq: number }

const TOKEN_RE = /(@[A-Za-z][A-Za-z0-9_-]{0,23}|@#?[A-Za-z][A-Za-z0-9_-]{0,23}|#\d+)/g

/** 把正文切成 text/mention/seq 片段（词首规则与后端一致，尽量宽松展示） */
export function tokenizeBoardText(text: string): TextSegment[] {
  const out: TextSegment[] = []
  let last = 0
  for (const m of text.matchAll(TOKEN_RE)) {
    const idx = m.index ?? 0
    const token = m[0]
    const prev = idx > 0 ? text[idx - 1]! : ''
    if (prev && /[A-Za-z0-9_-]/.test(prev)) continue // 词中不切
    if (idx > last) out.push({ kind: 'text', text: text.slice(last, idx) })
    if (token.startsWith('#')) {
      out.push({ kind: 'seq', text: token, seq: Number(token.slice(1)) })
    } else {
      out.push({ kind: 'mention', text: token, name: token.slice(1).toLowerCase() })
    }
    last = idx + token.length
  }
  if (last < text.length) out.push({ kind: 'text', text: text.slice(last) })
  return out
}

/** 一帖的收件人（用于 "→ @a @b" 展示） */
export function recipientsOf(post: SwarmBoardPost, members: SwarmMemberView[]): string[] {
  const names = new Set<string>()
  if (post.mentionsAll) names.add('all')
  for (const m of post.mentions ?? []) {
    const lower = m.toLowerCase()
    for (const member of members) {
      if (member.name === lower) names.add(member.name)
      else if (member.name.startsWith(lower + '-') && /^\d+$/.test(member.name.slice(lower.length + 1))) {
        names.add(member.name)
      }
    }
    if (lower === 'all' || lower === 'coordinator') names.add(lower)
  }
  for (const ch of post.mentionsChannels ?? []) names.add(`#${ch}`)
  names.delete(post.agent)
  return [...names]
}

export function formatClock(ts: number, now = Date.now()): string {
  const d = new Date(ts)
  const sameDay = new Date(now).toDateString() === d.toDateString()
  const hm = `${d.getHours()}:${String(d.getMinutes()).padStart(2, '0')}`
  return sameDay ? hm : `${d.getMonth() + 1}/${d.getDate()} ${hm}`
}

/** 相邻同人 10 分钟内合并为一组 */
export function shouldGroup(prev: SwarmBoardPost | undefined, cur: SwarmBoardPost): boolean {
  if (!prev) return false
  return prev.agent === cur.agent && cur.time - prev.time < 10 * 60_000
}
