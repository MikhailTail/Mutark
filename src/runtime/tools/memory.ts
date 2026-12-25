/**
 * Memory —— 内置长期记忆工具
 *
 * 允许主 Agent 与子 Agent 保存、检索、列出与删除跨对话的长期记忆（全局 / 项目级）。
 * 数据持久化于 ~/.mutark/memory.json，可在「设置 → 记忆」中统一管理。
 */

import { z } from 'zod'
import { addMemory, deleteMemory, loadMemories, searchMemories } from '../memory/store.js'
import type { Tool, ToolResult } from './Tool.js'

export const MemoryInputSchema = z.object({
  action: z.enum(['save', 'list', 'search', 'delete']).describe('操作类型'),
  content: z.string().optional().describe('记忆内容（save 用）'),
  scope: z.enum(['global', 'project']).optional().describe('作用域：global 全局 / project 当前项目（默认 global）'),
  tags: z.array(z.string()).optional().describe('标签（可选）'),
  query: z.string().optional().describe('搜索关键词（search 用）'),
  id: z.string().optional().describe('记忆 ID（delete 用）'),
})

export type MemoryInput = z.infer<typeof MemoryInputSchema>

export const MemoryTool: Tool<MemoryInput> = {
  name: 'Memory',
  description:
    '管理跨对话的持久化记忆（全局或当前项目）。可用于记住用户偏好、项目规范、重要决策与环境约定；也可检索或删除已有记忆。',
  category: 'write',
  isReadOnly: false,
  inputSchema: MemoryInputSchema,
  displayName: input => {
    switch (input.action) {
      case 'save': return `记忆 · 保存（${input.scope === 'project' ? '项目' : '全局'}）`
      case 'list': return '记忆 · 列出'
      case 'search': return `记忆 · 搜索 ${input.query ?? ''}`
      case 'delete': return `记忆 · 删除 ${input.id ?? ''}`
    }
  },
  async execute(input, ctx): Promise<ToolResult> {
    switch (input.action) {
      case 'save': {
        if (!input.content?.trim()) return { isError: true, content: 'save 需要提供 content。' }
        const item = addMemory({
          content: input.content,
          scope: input.scope ?? 'global',
          cwd: input.scope === 'project' ? ctx.cwd : undefined,
          tags: input.tags,
        })
        return {
          isError: false,
          content: `已保存记忆（id: ${item.id}，作用域: ${item.scope === 'project' ? '当前项目' : '全局'}）：${item.content}`,
        }
      }
      case 'list': {
        // 按当前 cwd 作用域隔离（仅返回全局记忆 + 当前项目记忆，防止跨项目泄露）
        const items = searchMemories('', ctx.cwd)
        return {
          isError: false,
          content: items.length ? JSON.stringify(items, null, 2) : '当前没有保存任何记忆。',
        }
      }
      case 'search': {
        const items = searchMemories(input.query ?? '', ctx.cwd)
        return {
          isError: false,
          content: items.length ? JSON.stringify(items, null, 2) : '未找到匹配的记忆。',
        }
      }
      case 'delete': {
        if (!input.id) return { isError: true, content: 'delete 需要提供 id。' }
        const ok = deleteMemory(input.id)
        return ok
          ? { isError: false, content: `已删除记忆：${input.id}` }
          : { isError: true, content: `未找到记忆：${input.id}` }
      }
    }
  },
}
