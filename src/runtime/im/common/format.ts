/**
 * IM 消息安全分段与展示格式化工具
 *
 * - splitMessage：按 UTF-16 字符数切分（不破坏 Emoji 代理对、优先段落/行边界）
 * - splitMessageByBytes：按 UTF-8 字节数切分（企业微信 19KB / 4KB 限制）
 * - convertMarkdownTablesToBullets：将宽 GFM 表格转为移动端友好的列表
 * - 统一帮助/状态/权限/提问/计划审批/工具摘要格式化
 */

import type {
  AskUserRequestPayload,
  PermissionRequestPayload,
} from '../../shared/events.js'

export function utf8Length(text: string): number {
  return Buffer.byteLength(text, 'utf8')
}

function isHighSurrogate(code: number): boolean {
  return code >= 0xd800 && code <= 0xdbff
}

function clampSurrogateBoundary(text: string, index: number): number {
  if (index <= 0 || index >= text.length) return index
  return isHighSurrogate(text.charCodeAt(index - 1)) ? index - 1 : index
}

/** 按最大 UTF-16 长度安全切分长文本 */
export function splitMessage(text: string, maxLen = 3_500): string[] {
  if (!text) return []
  const limit = Math.max(64, maxLen)
  if (text.length <= limit) return [text]

  const chunks: string[] = []
  let remaining = text

  while (remaining.length > limit) {
    let splitAt = remaining.lastIndexOf('\n\n', limit)
    if (splitAt < limit * 0.4) {
      splitAt = remaining.lastIndexOf('\n', limit)
    }
    if (splitAt < limit * 0.3) {
      splitAt = remaining.lastIndexOf(' ', limit)
    }
    if (splitAt <= 0) {
      splitAt = limit
    }
    splitAt = clampSurrogateBoundary(remaining, splitAt)
    if (splitAt <= 0) splitAt = Math.min(remaining.length, limit)

    const piece = remaining.slice(0, splitAt).trimEnd()
    if (piece) chunks.push(piece)
    remaining = remaining.slice(splitAt).replace(/^\n+/, '')
  }
  if (remaining.trim()) chunks.push(remaining)
  return chunks
}

/** 按 UTF-8 最大字节数安全切分（企业微信等按字节限流平台使用） */
export function splitMessageByBytes(text: string, maxBytes: number): string[] {
  if (!text) return []
  const limit = Math.max(64, maxBytes)
  if (utf8Length(text) <= limit) return [text]

  const chunks: string[] = []
  let remaining = text
  while (utf8Length(remaining) > limit) {
    // 二分查找能容纳的最大字符边界
    let lo = 1
    let hi = remaining.length
    while (lo < hi) {
      const mid = Math.ceil((lo + hi) / 2)
      const safeMid = clampSurrogateBoundary(remaining, mid)
      if (utf8Length(remaining.slice(0, safeMid)) <= limit) {
        lo = safeMid
      } else {
        hi = safeMid - 1
      }
    }
    let cut = clampSurrogateBoundary(remaining, Math.max(1, lo))
    const nl = remaining.lastIndexOf('\n', cut)
    if (nl > cut * 0.4) cut = nl
    const piece = remaining.slice(0, cut).trimEnd()
    if (piece) chunks.push(piece)
    remaining = remaining.slice(cut).replace(/^\n+/, '')
  }
  if (remaining.trim()) chunks.push(remaining)
  return chunks
}

/** 将 GFM 表格转为移动端友好的条目列表（避免小屏列挤压） */
export function convertMarkdownTablesToBullets(md: string): string {
  const lines = md.split('\n')
  const out: string[] = []
  let i = 0
  let inFence = false

  while (i < lines.length) {
    const line = lines[i]!
    if (/^\s*```/.test(line)) {
      inFence = !inFence
      out.push(line)
      i++
      continue
    }
    if (
      !inFence &&
      line.includes('|') &&
      i + 1 < lines.length &&
      /^\s*\|?(\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$/.test(lines[i + 1]!)
    ) {
      const headers = parseTableRow(line)
      i += 2
      const rows: string[][] = []
      while (i < lines.length && lines[i]!.includes('|') && lines[i]!.trim() !== '') {
        rows.push(parseTableRow(lines[i]!))
        i++
      }
      if (rows.length === 0) {
        out.push(line)
        continue
      }
      for (const row of rows) {
        const parts = headers.map((h, idx) => `${h}: ${row[idx] ?? ''}`).filter(Boolean)
        out.push(`• ${parts.join(' | ')}`)
      }
      continue
    }
    out.push(line)
    i++
  }
  return out.join('\n')
}

function parseTableRow(line: string): string[] {
  return line
    .trim()
    .replace(/^\|/, '')
    .replace(/\|$/, '')
    .split('|')
    .map(cell => cell.trim())
}

/** 格式化工具执行简报 */
export function formatToolSummary(toolName: string, input?: Record<string, unknown>): string {
  if (!input) return `🔧 ${toolName}`
  const target =
    typeof input.file_path === 'string'
      ? input.file_path
      : typeof input.path === 'string'
        ? input.path
        : typeof input.command === 'string'
          ? input.command.slice(0, 60)
          : typeof input.pattern === 'string'
            ? input.pattern
            : typeof input.query === 'string'
              ? input.query.slice(0, 60)
              : ''
  return target ? `🔧 ${toolName} · ${target}` : `🔧 ${toolName}`
}

export function formatImHelp(): string {
  return [
    '🤖 Mutark IM 远程控制指令',
    '',
    '• 直接发消息：向当前会话发送指令或提问（支持图片/文件附件）',
    '• /status 或 状态：查看当前绑定的项目、会话与模型状态',
    '• /projects 或 项目列表：浏览并切换本地允许访问的项目目录',
    '• /new [项目名或序号] 或 新会话：创建新会话',
    '• /sessions 或 /resume 或 会话列表：查看并恢复历史会话（与桌面端互通）',
    '• /model [模型名]：查看可用模型或热切换当前会话模型',
    '• /mode [default|auto-edit|plan]：查看或切换当前会话权限模式',
    '• /stop 或 停止：立即中断当前执行中的任务',
    '• /cancel 或 取消选择：取消当前的项目/会话选择菜单',
    '• /help 或 帮助：查看本帮助',
    '',
    '审批快捷回复：收到工具权限请求时，直接回复 1（允许）、2（本会话永久允许）或 3（拒绝）。',
  ].join('\n')
}

export function formatImStatus(info: {
  sessionId: string
  workDir: string
  projectName: string
  state: string
  model?: string
  permissionMode?: string
  pendingCount: number
} | null): string {
  if (!info) {
    return '当前聊天尚未绑定会话。请直接发送消息（自动在默认项目创建会话），或发送 /projects 选择项目、/sessions 恢复历史会话。'
  }
  const lines = [
    '📌 当前 Mutark 会话状态',
    `• 项目：${info.projectName}`,
    `• 目录：${info.workDir}`,
    `• 会话：${info.sessionId}`,
    `• 状态：${info.state}`,
  ]
  if (info.model) lines.push(`• 模型：${info.model}`)
  if (info.permissionMode) lines.push(`• 权限模式：${info.permissionMode}`)
  if (info.pendingCount > 0) lines.push(`• 待你处理：${info.pendingCount} 项`)
  return lines.join('\n')
}

export function formatPermissionRequestText(
  req: PermissionRequestPayload,
  includeInstructions = true,
): string {
  const inputSummary = summarizePermissionInput(req.input)
  const lines = [
    `🔐 权限审批请求`,
    `工具：${req.displayName || req.toolName}`,
  ]
  if (inputSummary) lines.push(`详情：${inputSummary}`)
  if (req.agentId) lines.push(`来源子代理：${req.agentId}`)
  if (includeInstructions) {
    lines.push('')
    lines.push('请回复：1（允许） / 2（本会话永久允许） / 3（拒绝）')
  }
  return lines.join('\n')
}

function summarizePermissionInput(input: Record<string, unknown> | undefined): string {
  if (!input) return ''
  if (typeof input.command === 'string') return `\`${input.command.slice(0, 240)}\``
  if (typeof input.file_path === 'string') return input.file_path
  if (typeof input.path === 'string') return input.path
  const raw = JSON.stringify(input)
  return raw.length > 260 ? `${raw.slice(0, 260)}...` : raw
}

export function formatAskUserRequestText(req: AskUserRequestPayload): string {
  const lines = ['❓ Mutark 需要你确认以下问题：', '']
  req.questions.forEach((q, idx) => {
    const prefix = req.questions.length > 1 ? `${idx + 1}. ` : ''
    lines.push(`${prefix}${q.question}`)
    if (q.options?.length) {
      q.options.forEach((opt, optIdx) => {
        const desc = opt.description ? ` — ${opt.description}` : ''
        lines.push(`   ${optIdx + 1}) ${opt.label}${desc}`)
      })
    }
  })
  lines.push('')
  lines.push('请直接回复选项编号（多个选项用逗号分隔）或输入你的自定义回答；回复「取消」可跳过。')
  return lines.join('\n')
}

export function formatPlanApprovalRequestText(plan: string): string {
  const preview = plan.length > 2_000 ? `${plan.slice(0, 2_000)}\n...(已截断，完整计划可在桌面端查看)` : plan
  return [
    '📋 实施计划待审批',
    '',
    preview,
    '',
    '请回复「同意 / 1 / approve」批准执行，或直接回复修改意见（或「拒绝 / 3」）驳回计划。',
  ].join('\n')
}
