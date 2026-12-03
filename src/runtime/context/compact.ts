/**
 * 上下文压缩 —— 轻量三级
 *
 * 不实现 Claude Code 的 autoCompact token 计费循环，只做三件事：
 *   L1 截断超大 tool_result（保留头尾，防单条撑爆）
 *   L2 超过阈值时把旧轮次批量摘要成一条 system note（保最近 N 轮完整）
 *   L3 手动 /compact（全量压缩到摘要）
 *
 * 摘要用模型完成；调用方传入一个 summarize 函数，便于测试时 mock。
 */

import type { ChatMessage, ContentBlock } from '../proxy/types.js'

export interface CompactOptions {
  /** 最近保留完整内容的轮数（user+assistant 成对算 1 轮），默认 3 */
  keepRecentTurns?: number
  /** 单条工具结果保留的最大字符数，超出则头尾截断 */
  toolResultMaxChars?: number
  /** 截断时头部保留比例 */
  headRatio?: number
}

export interface CompactResult {
  messages: ChatMessage[]
  /** 是否实际做了压缩 */
  changed: boolean
  /** 被压缩掉的原始字符数估算 */
  savedChars: number
}

/** L1：截断超大 tool_result（就地返回新数组，不改原对象） */
export function truncateToolResults(
  messages: ChatMessage[],
  opts: CompactOptions = {},
): { messages: ChatMessage[]; changed: boolean; savedChars: number } {
  const max = opts.toolResultMaxChars ?? 8000
  const headRatio = opts.headRatio ?? 0.6
  let changed = false
  let savedChars = 0

  const next = messages.map(msg => {
    const newContent = msg.content.map((block): ContentBlock => {
      if (block.type === 'tool_result' && block.content.length > max) {
        changed = true
        const headLen = Math.floor(max * headRatio)
        const tailLen = max - headLen
        const head = block.content.slice(0, headLen)
        const tail = block.content.slice(-tailLen)
        const omitted = block.content.length - max
        savedChars += omitted
        return {
          ...block,
          content: `${head}\n\n... [已省略 ${omitted} 字符] ...\n\n${tail}`,
        }
      }
      return block
    })
    return { ...msg, content: newContent }
  })

  return { messages: next, changed, savedChars }
}

/** 估算消息数组的 token 数（粗估：4 字符 ≈ 1 token，中文按 1.5 字符/token） */
export function estimateTokens(messages: ChatMessage[]): number {
  let chars = 0
  for (const msg of messages) {
    for (const block of msg.content) {
      if (block.type === 'text') chars += block.text.length
      else if (block.type === 'thinking') chars += block.thinking.length
      else if (block.type === 'tool_use') chars += JSON.stringify(block.input).length + block.name.length
      else if (block.type === 'tool_result') chars += block.content.length
      // 图片按 base64 长度粗估（约 1 token / 3 字符）
      else if (block.type === 'image') chars += block.source.data.length
    }
  }
  return Math.ceil(chars / 3)
}

/**
 * L2：把"最近 N 轮之前"的历史摘要成一条文本。
 * summarize 返回一段摘要文本；如果为空或失败，则不压缩。
 */
export async function compactHistory(
  messages: ChatMessage[],
  summarize: (oldMessages: ChatMessage[]) => Promise<string>,
  opts: CompactOptions = {},
): Promise<CompactResult> {
  // 按 assistant 消息划分"轮"，每轮以一条 assistant 结束
  const turnEndIdx: number[] = []
  messages.forEach((m, i) => {
    if (m.role === 'assistant') turnEndIdx.push(i)
  })

  // 期望保留的最近轮数；若总轮数不足，则退而保留尽量少的最近轮（至少 1 轮），
  // 以便在窗口很小时也能压缩掉更早的历史。
  let keepTurns = opts.keepRecentTurns ?? 2
  if (turnEndIdx.length <= keepTurns) keepTurns = Math.max(1, turnEndIdx.length - 1)
  if (turnEndIdx.length < 2) {
    return { messages, changed: false, savedChars: 0 }
  }

  const cutoff = turnEndIdx[turnEndIdx.length - keepTurns - 1]! + 1
  const oldMessages = messages.slice(0, cutoff)
  const recent = messages.slice(cutoff)

  let summary: string
  try {
    summary = await summarize(oldMessages)
  } catch {
    return { messages, changed: false, savedChars: 0 }
  }
  if (!summary.trim()) return { messages, changed: false, savedChars: 0 }

  const savedChars = estimateChars(oldMessages) - summary.length
  const summaryMsg: ChatMessage = {
    role: 'user',
    content: [
      {
        type: 'text',
        text: `[历史对话摘要，早期的 ${oldMessages.length} 条消息已折叠]\n\n${summary}`,
      },
    ],
  }

  return {
    messages: [summaryMsg, ...recent],
    changed: true,
    savedChars: Math.max(0, savedChars),
  }
}

function estimateChars(messages: ChatMessage[]): number {
  let chars = 0
  for (const msg of messages) {
    for (const block of msg.content) {
      if (block.type === 'text') chars += block.text.length
      else if (block.type === 'thinking') chars += block.thinking.length
      else if (block.type === 'tool_use') chars += JSON.stringify(block.input).length
      else if (block.type === 'tool_result') chars += block.content.length
    }
  }
  return chars
}
