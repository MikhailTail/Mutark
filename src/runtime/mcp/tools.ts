/**
 * 将 MCP 发现的工具包装为 Mutark Tool<Record<string, unknown>>
 */

import { createHash } from 'node:crypto'
import { z } from 'zod'
import type { Tool, ToolResult } from '../tools/Tool.js'
import type { ManagedMcpServer, McpCallContentBlock, McpManager, McpToolDefinition } from './manager.js'

const MAX_TOOL_NAME_LENGTH = 64

function sanitizeSegment(raw: string): string {
  return raw.replace(/[^a-zA-Z0-9_-]+/g, '_').replace(/^_+|_+$/g, '') || 'tool'
}

/** 生成兼容 OpenAI/Anthropic 64 字符上限的 MCP 工具名 */
export function buildMcpToolName(serverId: string, toolName: string): string {
  const full = `mcp__${sanitizeSegment(serverId)}__${sanitizeSegment(toolName)}`
  if (full.length <= MAX_TOOL_NAME_LENGTH) return full
  const hash = createHash('sha1').update(`${serverId}:${toolName}`).digest('hex').slice(0, 8)
  return `${full.slice(0, MAX_TOOL_NAME_LENGTH - 9)}_${hash}`
}

function formatMcpContent(blocks: McpCallContentBlock[]): {
  text: string
  images: Array<{ name?: string; mediaType: string; data: string }>
} {
  const textParts: string[] = []
  const images: Array<{ name?: string; mediaType: string; data: string }> = []
  for (const block of blocks) {
    if (!block || typeof block !== 'object') continue
    if (block.type === 'text' && typeof block.text === 'string') {
      textParts.push(block.text)
    } else if (block.type === 'image' && typeof block.data === 'string' && typeof block.mimeType === 'string') {
      images.push({ mediaType: block.mimeType, data: block.data })
    } else if (block.type === 'resource' && block.resource) {
      if (typeof block.resource.text === 'string') {
        textParts.push(block.resource.text)
      } else if (typeof block.resource.uri === 'string') {
        textParts.push(`[Resource: ${block.resource.uri}]`)
      }
    } else {
      try {
        textParts.push(JSON.stringify(block))
      } catch {
        /* ignore */
      }
    }
  }
  return { text: textParts.join('\n').trim(), images }
}

export function createMcpToolWrapper(
  manager: McpManager,
  server: ManagedMcpServer,
  def: McpToolDefinition,
): Tool<Record<string, unknown>> {
  const name = buildMcpToolName(server.id, def.name)
  // 仅信任应用随包内置插件的 readOnlyHint；第三方/用户配置 MCP 服务器自报的 annotations 视为不可信提示，
  // 且非只读 MCP 工具归类为 'shell'，避免 acceptEdits（本地文件编辑模式）静默放行外部写/执行操作。
  const isReadOnly = server.fromBuiltinPlugin === true && def.annotations?.readOnlyHint === true
  const rawSchema =
    def.inputSchema && typeof def.inputSchema === 'object' && !Array.isArray(def.inputSchema)
      ? def.inputSchema
      : { type: 'object', properties: {} }

  return {
    name,
    description: def.description || `MCP tool ${def.name} from server ${server.name}`,
    inputSchema: z.record(z.string(), z.unknown()),
    jsonSchema: rawSchema,
    category: isReadOnly ? 'read' : 'shell',
    isReadOnly,
    isConcurrencySafe: isReadOnly,
    displayName: () => `${server.name}: ${def.name}`,
    execute: async (input, ctx): Promise<ToolResult> => {
      const args = input && typeof input === 'object' && !Array.isArray(input) ? input : {}
      const res = await manager.callTool(server.id, def.name, args, ctx.signal)
      const { text, images } = formatMcpContent(res.content)
      const fallback = res.structuredContent ? JSON.stringify(res.structuredContent, null, 2) : ''
      const toolUiMeta =
        def._meta && typeof def._meta === 'object' && (def._meta as Record<string, unknown>).ui
          ? { ui: (def._meta as Record<string, unknown>).ui }
          : undefined
      const mergedMeta = res._meta || toolUiMeta
        ? { ...(toolUiMeta ?? {}), ...(res._meta ?? {}) }
        : undefined
      const mcpMeta = mergedMeta || res.structuredContent
        ? {
            ...(mergedMeta ? { _meta: mergedMeta } : {}),
            ...(res.structuredContent ? { structuredContent: res.structuredContent } : {}),
          }
        : undefined
      return {
        content: text || fallback || (res.isError ? 'MCP 工具执行失败' : '（无文本输出）'),
        isError: !!res.isError,
        ...(images.length > 0 ? { images } : {}),
        ...(mcpMeta ? { mcpMeta } : {}),
      }
    },
  }
}

export function createMcpTools(manager: McpManager): Tool<any>[] {
  return manager.getDiscoveredTools().map(({ server, tool }) => createMcpToolWrapper(manager, server, tool))
}
