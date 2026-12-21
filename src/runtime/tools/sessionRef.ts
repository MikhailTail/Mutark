/**
 * SessionReference —— 跨对话 / 跨项目会话引用工具
 *
 * 允许主 Agent 与子 Agent 列出其他历史对话（可跨项目 cwd 过滤或关键词搜索），
 * 并读取指定会话的最近消息摘要（只读）。
 */

import { z } from 'zod'
import type { Tool, ToolResult } from './Tool.js'

export interface SessionRefSummary {
  id: string
  title: string
  cwd: string
  model?: string
  updatedAt?: number
}

export interface SessionRefHooks {
  listSessions: () => SessionRefSummary[]
  readSession: (sessionId: string, limit?: number) => Promise<{
    title: string
    cwd: string
    messages: Array<{ role: string; text: string }>
  } | null>
}

let hooks: SessionRefHooks | null = null

export function registerSessionRefHooks(h: SessionRefHooks): void {
  hooks = h
}

export const SessionReferenceInputSchema = z.object({
  action: z.enum(['list_sessions', 'read_session']).describe('操作类型'),
  query: z.string().optional().describe('按标题/目录关键字过滤会话（list_sessions 用）'),
  cwd: z.string().optional().describe('可选：仅查看指定项目目录的会话（留空则跨项目搜索全部）'),
  sessionId: z.string().optional().describe('要读取的历史会话 ID（read_session 用）'),
  limit: z.number().int().min(1).max(60).optional().describe('最多读取最近多少条消息（默认 20）'),
})

export type SessionReferenceInput = z.infer<typeof SessionReferenceInputSchema>

export const SessionReferenceTool: Tool<SessionReferenceInput> = {
  name: 'SessionReference',
  description:
    '跨对话、跨项目引用历史会话（只读）：可列出并搜索全部项目下的历史对话，也可读取指定会话的最近消息内容以复用上下文。',
  category: 'read',
  isReadOnly: true,
  inputSchema: SessionReferenceInputSchema,
  displayName: input =>
    input.action === 'list_sessions'
      ? `会话引用 · 搜索${input.query ? ` ${input.query}` : '历史对话'}`
      : `会话引用 · 读取 ${input.sessionId ?? ''}`,
  async execute(input): Promise<ToolResult> {
    if (!hooks) {
      return { isError: true, content: 'SessionReference 尚未初始化。' }
    }
    if (input.action === 'list_sessions') {
      const q = (input.query ?? '').trim().toLowerCase()
      const cwdFilter = (input.cwd ?? '').trim().replace(/\\/g, '/').toLowerCase()
      const items = hooks
        .listSessions()
        .filter(s => {
          if (cwdFilter && !s.cwd.replace(/\\/g, '/').toLowerCase().includes(cwdFilter)) return false
          if (q && !s.title.toLowerCase().includes(q) && !s.cwd.toLowerCase().includes(q)) return false
          return true
        })
        .slice(0, 30)
      return {
        isError: false,
        content: items.length ? JSON.stringify(items, null, 2) : '未找到匹配的历史会话。',
      }
    }
    if (!input.sessionId?.trim()) {
      return { isError: true, content: 'read_session 需要提供 sessionId。' }
    }
    const data = await hooks.readSession(input.sessionId.trim(), input.limit ?? 20)
    if (!data) {
      return { isError: true, content: `未找到会话：${input.sessionId}` }
    }
    return {
      isError: false,
      content: JSON.stringify(data, null, 2),
    }
  },
}
