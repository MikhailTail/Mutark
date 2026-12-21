/**
 * 工具展示逻辑 —— 参照 cc-haha src/components/chat/toolCallPresentation.ts
 *
 * 要点：
 *   - 工具行以「动词」呈现（Read → 读取），原始工具名放进 tooltip
 *   - Edit/Write 计算 +N −N（行级，按位置比较，与 diff 块一致）
 *   - Grep/Glob 结果解析成 file:line 行
 */

/** 工具 → 中文动词 */
const TOOL_VERB: Record<string, string> = {
  Grep: '搜索',
  Glob: '搜索文件',
  Read: '读取',
  Edit: '编辑',
  MultiEdit: '编辑',
  Write: '创建',
  Bash: '运行',
  PowerShell: '运行',
  WebSearch: '搜索网页',
  WebFetch: '读取网页',
  TodoWrite: '管理任务',
  TaskCreate: '创建任务',
  TaskUpdate: '更新任务',
  TaskList: '查看任务',
  Agent: '派发代理',
  SendMessage: '发送消息',
  ComputerUse: '操作电脑',
  BrowserUse: '操控浏览器',
  Memory: '记忆',
  SessionReference: '会话引用',
}

export function toolVerb(toolName: string): string {
  return hasToolVerb(toolName) ? TOOL_VERB[toolName]! : toolName
}

export function hasToolVerb(toolName: string): boolean {
  return Object.hasOwn(TOOL_VERB, toolName)
}

export function isCommand(name: string): boolean {
  return name === 'Bash' || name === 'PowerShell'
}

export function commandDescription(input: Record<string, unknown>): string {
  return typeof input.description === 'string' ? input.description.trim() : ''
}

export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return '0ms'
  if (ms < 1000) return `${Math.round(ms)}ms`
  const seconds = Math.floor(ms / 1000)
  if (seconds < 60) return `${seconds}s`
  const minutes = Math.floor(seconds / 60)
  return `${minutes}m${String(seconds % 60).padStart(2, '0')}s`
}

/** 工具行的目标描述（文件路径 / 命令 / 参数摘要） */
export function toolTarget(toolName: string, input: Record<string, unknown>): string {
  const str = (k: string) => (typeof input[k] === 'string' ? (input[k] as string) : '')
  switch (toolName) {
    case 'Read':
    case 'Write':
    case 'Edit':
    case 'MultiEdit':
      return str('path') || str('file_path')
    case 'Bash':
    case 'PowerShell':
      return str('command')
    case 'WebFetch':
      return str('url')
    case 'WebSearch':
      return str('query')
    case 'Grep':
    case 'Glob':
      return str('pattern')
    case 'Agent':
      return str('name') || str('description')
    case 'SendMessage':
      return str('to')
    case 'ComputerUse':
      return str('action')
    case 'BrowserUse':
      return str('url') || str('action')
    case 'Memory':
      return str('query') || str('content').slice(0, 40) || str('action')
    case 'SessionReference':
      return str('query') || str('sessionId') || str('action')
    default:
      // 回退：取第一个字符串字段
      for (const v of Object.values(input)) if (typeof v === 'string' && v) return v
      return ''
  }
}

export interface DiffCounts {
  additions: number
  deletions: number
}

/** Edit/Write 的行级增删统计（与 cc-haha 相同的按位置比较） */
export function countDiffLines(oldString: string, newString: string): DiffCounts {
  const oldLines = oldString.length === 0 ? [] : oldString.split('\n')
  const newLines = newString.split('\n')
  return {
    additions: newLines.filter((line, i) => line !== (oldLines[i] ?? null)).length,
    deletions: oldLines.filter((line, i) => line !== (newLines[i] ?? null)).length,
  }
}

/** 从工具输入提取 old/new 字符串（兼容驼峰与下划线两种命名） */
export function extractOldNew(input: Record<string, unknown>): { oldString: string; newString: string } {
  const pick = (...keys: string[]): string => {
    for (const k of keys) if (typeof input[k] === 'string') return input[k] as string
    return ''
  }
  return {
    oldString: pick('oldString', 'old_string'),
    newString: pick('newString', 'new_string'),
  }
}

/** 从工具输入提取 diff 计数（Edit 用 old/new，Write 用空→content） */
export function diffCountsFor(toolName: string, input: Record<string, unknown>): DiffCounts | null {
  if (toolName === 'Edit' || toolName === 'MultiEdit') {
    const { oldString, newString } = extractOldNew(input)
    return countDiffLines(oldString, newString)
  }
  if (toolName === 'Write') {
    const content = typeof input.content === 'string' ? input.content : ''
    return countDiffLines('', content)
  }
  return null
}

/** 拆分路径：目录（可截断）+ 文件名（不截断） */
export function splitPath(p: string): { dir: string; file: string } {
  const slash = Math.max(p.lastIndexOf('/'), p.lastIndexOf('\\'))
  return slash >= 0 ? { dir: p.slice(0, slash + 1), file: p.slice(slash + 1) } : { dir: '', file: p }
}

export interface SearchRow {
  file: string
  line?: number
  code?: string
}

/** 解析 Grep/Glob 结果成 file:line 行；无法识别返回 null 回退纯文本 */
export function parseSearchResult(text: string): SearchRow[] | null {
  const lines = text
    .replace(/\r\n/g, '\n')
    .split('\n')
    .map(l => l.trimEnd())
    .filter(Boolean)
  if (lines.length === 0) return null
  if (lines.length === 1 && /^No (?:files|matches) found/i.test(lines[0]!)) return []

  const contentLines = lines.filter(l => l !== '--')
  const rows: SearchRow[] = []
  for (const line of contentLines) {
    const m = /^(.+?):(\d+)[:-](.*)$/.exec(line)
    if (!m) break
    rows.push({ file: m[1]!, line: Number(m[2]), code: m[3] ?? '' })
  }
  if (rows.length > 0 && rows.length === contentLines.length) return rows
  return null
}

/** 读取文件行数（忽略尾部空行） */
export function countReadLines(text: string): number {
  const body = text.replace(/<system-reminder>[\s\S]*?<\/system-reminder>/g, '').trimEnd()
  return body ? body.split('\n').length : 0
}
