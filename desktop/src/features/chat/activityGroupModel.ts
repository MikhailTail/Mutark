import type { ChatItem } from '../../stores/sessionStore'
import { commandDescription, isCommand, splitPath, toolTarget, toolVerb } from './toolPresentation'

export { formatDuration } from './toolPresentation'

export type ActivityGroupItem = { kind: 'activity' | 'agents'; id: string; items: ChatItem[] }

/** 仅创建展示分组，消息本身仍由会话维护。追加并行结果时首项键不变。 */
export function groupChatItems(items: ChatItem[]): Array<ChatItem | ActivityGroupItem> {
  const grouped: Array<ChatItem | ActivityGroupItem> = []
  let group: ActivityGroupItem | undefined
  for (const item of items) {
    if (item.kind !== 'tool_call') {
      group = undefined
      grouped.push(item)
      continue
    }
    const kind = item.toolName === 'Agent' ? 'agents' : 'activity'
    if (group?.kind !== kind) {
      group = { kind, id: `${kind}-${item.id}`, items: [] }
      grouped.push(group)
    }
    group.items.push(item)
  }
  return grouped
}

function category(name: string): string {
  if (name === 'MultiEdit') return 'Edit'
  if (name === 'Glob' || name === 'Grep' || name === 'WebSearch') return 'Grep'
  if (name === 'TodoWrite' || name.startsWith('Task')) return 'TodoWrite'
  if (isCommand(name)) return 'Bash'
  return name
}

/** Map 保留类别第一次出现的顺序，文件在各自的操作类别内按完整路径去重。 */
export function activityTitle(items: ChatItem[]): string {
  const categories = new Map<string, ChatItem[]>()
  for (const item of items) {
    const key = category(item.toolName || '工具')
    const calls = categories.get(key)
    if (calls) calls.push(item)
    else categories.set(key, [item])
  }
  return Array.from(categories, ([name, calls]) => {
    const verb = toolVerb(name)
    if (name === 'Read' || name === 'Edit' || name === 'Write') {
      const paths = new Set<string>()
      for (const call of calls) {
        const path = toolTarget(name, call.input ?? {})
        if (path) paths.add(path.replaceAll('\\', '/'))
      }
      if (!paths.size) return verb
      const file = paths.size === 1 ? splitPath([...paths][0]!).file : ''
      return `${verb} ${paths.size} 个文件${file ? ` · ${file}` : ''}`
    }
    if (name === 'TodoWrite') return verb
    if (name === 'Bash') {
      const description = calls.length === 1 && commandDescription(calls[0]!.input ?? {})
      return description || `运行 ${calls.length} 条命令`
    }
    return calls.length > 1 || name === 'Grep' ? `${verb} ${calls.length} 次` : verb
  }).join('、')
}

export const statusLabel = {
  queued: '排队中', running: '运行中', success: '已完成', error: '失败',
  denied: '已拒绝', cancelled: '已取消', invalid: '参数无效',
}

export type ToolStatus = keyof typeof statusLabel

export function toolStatus({ result, startedAt }: ChatItem): ToolStatus {
  if (!result) return startedAt == null ? 'queued' : 'running'
  switch (result.outcome) {
    case 'success': case 'error': case 'denied': case 'cancelled': case 'invalid':
      return result.outcome
    default:
      return result.cancelled ? 'cancelled' : result.isError ? 'error' : 'success'
  }
}

export function activityStatus(items: ChatItem[]): { failed: number; running: boolean; queued: boolean } {
  let failed = 0
  let running = false
  let queued = false
  for (const item of items) {
    const status = toolStatus(item)
    if (status === 'queued') queued = true
    else if (status === 'running') running = true
    else if (status !== 'success') failed++
  }
  return { failed, running, queued }
}

/** 运行时只返回计时起点。已结束的旧记录不能用当前时间补结束时间。 */
export function activityTiming(items: ChatItem[]): { startedAt?: number; durationMs?: number } {
  let start = Infinity
  let end = -Infinity
  let running = false
  for (const { startedAt, finishedAt, durationMs, result } of items) {
    if (!result) {
      if (startedAt != null) {
        start = Math.min(start, startedAt)
        running = true
      }
      continue
    }
    if (items.length === 1 && durationMs != null) return { durationMs }
    const from = startedAt ?? (finishedAt != null && durationMs != null ? finishedAt - durationMs : undefined)
    const to = finishedAt ?? (startedAt != null && durationMs != null ? startedAt + durationMs : undefined)
    if (from == null || to == null) continue
    start = Math.min(start, from)
    end = Math.max(end, to)
  }
  if (running) return { startedAt: start }
  return end >= start ? { durationMs: end - start } : {}
}
