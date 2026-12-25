/**
 * MCP Apps JSON-RPC 2.0 协议工具函数（对话内嵌交互式 UI）
 */

export const MCP_APP_PROTOCOL_VERSION = '2026-01-26'
export const MCP_APP_MIN_HEIGHT = 200
export const MCP_APP_DEFAULT_HEIGHT = 480
export const MCP_APP_MAX_INLINE_HEIGHT = 760

/** 宿主强制注入到 MCP App srcDoc 的最小权限 CSP（与离线 CAD 视口一致，阻断外联/嵌套/表单外泄） */
export const MCP_APP_CSP =
  "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'"

/**
 * 在 MCP App HTML 文档最前端注入宿主 CSP，防止未声明或放宽 CSP 的第三方 MCP App
 * 继承宿主页面宽松策略，也防止通过 HTML 注释伪造 <head> 绕过注入。
 */
export function injectMcpAppCsp(html: string): string {
  const meta = `<meta http-equiv="Content-Security-Policy" content="${MCP_APP_CSP}">`
  const body = html.replace(/^\uFEFF?\s*(?:<!doctype\b[^>]*>\s*)?/i, '')
  return `<!DOCTYPE html>${meta}\n${body}`
}

/** 沙箱 srcDoc iframe（无 allow-same-origin）的合法消息来源恒为不透明源 "null"；自导航至外部站点后必须拒绝 */
export function isAllowedMcpAppMessageOrigin(origin: string): boolean {
  return origin === 'null'
}

export interface McpToolResultMeta {
  _meta?: Record<string, unknown>
  structuredContent?: Record<string, unknown>
}

export interface ParsedMcpToolName {
  serverName: string
  toolName: string
}

export function parseMcpToolName(fullName: string): ParsedMcpToolName | null {
  if (!fullName.startsWith('mcp__')) return null
  const parts = fullName.split('__')
  const [, serverName, ...rest] = parts
  if (!serverName || rest.length === 0) return null
  const toolName = rest.join('__')
  if (!toolName) return null
  return { serverName, toolName }
}

function readRecord(value: unknown): Record<string, unknown> | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  return value as Record<string, unknown>
}

export function extractMcpAppResourceUri(mcpMeta?: McpToolResultMeta | null): string | undefined {
  const meta = readRecord(mcpMeta?._meta)
  const ui = readRecord(meta?.ui)
  const uri = ui?.resourceUri
  if (typeof uri !== 'string') return undefined
  const trimmed = uri.trim()
  return trimmed.length > 0 ? trimmed : undefined
}

export function clampMcpAppHeight(height: unknown): number | null {
  if (typeof height !== 'number' || !Number.isFinite(height) || height <= 0) {
    return null
  }
  return Math.max(MCP_APP_MIN_HEIGHT, Math.min(MCP_APP_MAX_INLINE_HEIGHT, Math.round(height)))
}

export function isSafeExternalUrl(raw: unknown): raw is string {
  if (typeof raw !== 'string') return false
  try {
    const parsed = new URL(raw)
    return parsed.protocol === 'https:' || parsed.protocol === 'http:'
  } catch {
    return false
  }
}

export function readCurrentHostTheme(): 'light' | 'dark' {
  if (typeof document === 'undefined') return 'light'
  const theme = document.documentElement.getAttribute('data-theme')
  return theme === 'dark' ? 'dark' : 'light'
}

export function buildMcpAppHostContext(displayMode: 'inline' | 'fullscreen') {
  return {
    theme: readCurrentHostTheme(),
    displayMode,
    availableDisplayModes: ['inline', 'fullscreen'],
  }
}

export function buildMcpAppInitializeResult(displayMode: 'inline' | 'fullscreen') {
  return {
    protocolVersion: MCP_APP_PROTOCOL_VERSION,
    hostInfo: {
      name: 'mutark',
      version: '0.1.0',
    },
    hostCapabilities: {
      openLinks: {},
      serverTools: {},
      serverResources: {},
      message: {},
      updateModelContext: {},
    },
    hostContext: buildMcpAppHostContext(displayMode),
  }
}

export function extractHtmlFromResourceContents(
  contents: Array<{ uri?: string; mimeType?: string; text?: string; blob?: string }> | undefined,
): string | null {
  if (!Array.isArray(contents) || contents.length === 0) return null
  const first = contents[0]
  if (!first) return null
  if (typeof first.text === 'string' && first.text.length > 0) {
    return first.text
  }
  if (typeof first.blob === 'string' && first.blob.length > 0) {
    try {
      const binary = atob(first.blob)
      const bytes = new Uint8Array(binary.length)
      for (let i = 0; i < binary.length; i += 1) {
        bytes[i] = binary.charCodeAt(i)
      }
      return new TextDecoder().decode(bytes)
    } catch {
      return null
    }
  }
  return null
}

export function buildMcpAppToolResultNotificationParams(result: {
  content: string
  isError: boolean
  mcpMeta?: McpToolResultMeta
}): Record<string, unknown> {
  return {
    content: result.content ? [{ type: 'text', text: result.content }] : [],
    isError: result.isError,
    ...(result.mcpMeta?.structuredContent
      ? { structuredContent: result.mcpMeta.structuredContent }
      : {}),
    ...(result.mcpMeta?._meta ? { _meta: result.mcpMeta._meta } : {}),
  }
}

export interface JsonRpcIncomingMessage {
  jsonrpc: '2.0'
  id?: string | number | null
  method?: string
  params?: Record<string, unknown>
}

export function isJsonRpcMessage(data: unknown): data is JsonRpcIncomingMessage {
  const record = readRecord(data)
  return record !== null && record.jsonrpc === '2.0'
}

/** 从 MCP App 的 ui/message 或 ui/update-model-context 参数中提取可附加到输入框的文本 */
export function extractPromptTextFromMcpAppParams(params: Record<string, unknown>): string {
  const parts: string[] = []
  if (typeof params.text === 'string' && params.text.trim()) {
    parts.push(params.text.trim())
  }
  const content = params.content
  if (typeof content === 'string' && content.trim()) {
    parts.push(content.trim())
  } else if (Array.isArray(content)) {
    for (const block of content) {
      const rec = readRecord(block)
      if (!rec) continue
      if (rec.type === 'text' && typeof rec.text === 'string' && rec.text.trim()) {
        parts.push(rec.text.trim())
      } else if (rec.type === 'resource') {
        const res = readRecord(rec.resource)
        if (typeof res?.text === 'string' && res.text.trim()) {
          parts.push(res.text.trim())
        } else if (typeof res?.uri === 'string' && res.uri.trim()) {
          parts.push(`[Resource: ${res.uri.trim()}]`)
        }
      }
    }
  }
  const structured = readRecord(params.structuredContent)
  if (structured && Object.keys(structured).length > 0 && parts.length === 0) {
    try {
      parts.push(JSON.stringify(structured, null, 2))
    } catch {
      /* ignore */
    }
  }
  return parts.join('\n').trim()
}

export const MCP_APP_ATTACH_EVENT = 'mutark:attach-to-prompt' as const

export interface McpAppAttachDetail {
  text: string
  mode: 'message' | 'context'
  source?: string
}
