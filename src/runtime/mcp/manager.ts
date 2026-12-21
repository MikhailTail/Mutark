/**
 * 持久化 MCP 运行时管理器（零依赖 JSON-RPC 2.0）
 *
 * 合并两类 MCP 服务器配置：
 *   1. 用户配置：~/.mutark/mcp.json（通过 loadMcpServers 读取）
 *   2. 已启用插件（含 builtin-plugins/<name>/）声明的 mcp_config.json / plugin.json mcpServers
 *
 * 提供：
 *   - 持久化 stdio / Streamable HTTP 连接（initialize → initialized → tools/list → tools/call）
 *   - 按 id 关联并发请求、支持超时与 AbortSignal
 *   - stdio 进程崩溃后自动重连一次
 *   - 会话级 / 全局优雅关闭
 */

import { spawn, type ChildProcessWithoutNullStreams } from 'node:child_process'
import { loadMcpServers, type McpServerConfig } from './config.js'
import { loadPluginMcpServers } from '../plugins/registry.js'

export interface ManagedMcpServer extends McpServerConfig {
  cwd?: string
  timeoutSeconds?: number
  /** 来源插件名（仅插件声明的服务器有值） */
  pluginName?: string
  /** 是否为只读的插件内置/托管服务器 */
  fromPlugin?: boolean
}

export interface McpToolDefinition {
  name: string
  description?: string
  inputSchema?: Record<string, unknown>
  _meta?: Record<string, unknown>
  annotations?: {
    title?: string
    readOnlyHint?: boolean
    destructiveHint?: boolean
    openWorldHint?: boolean
  }
}

export interface McpResourceContent {
  uri: string
  mimeType?: string
  text?: string
  blob?: string
  _meta?: Record<string, unknown>
}

export interface McpReadResourceResult {
  contents: McpResourceContent[]
}

export interface McpCallContentBlock {
  type: string
  text?: string
  data?: string
  mimeType?: string
  resource?: { uri?: string; text?: string; mimeType?: string }
}

export interface McpCallToolResult {
  content: McpCallContentBlock[]
  isError?: boolean
  structuredContent?: Record<string, unknown>
  _meta?: Record<string, unknown>
}

export interface McpServerState {
  id: string
  name: string
  transport: 'stdio' | 'http'
  enabled: boolean
  fromPlugin?: boolean
  pluginName?: string
  status: 'idle' | 'connecting' | 'connected' | 'error'
  toolCount: number
  lastError?: string
  tools: McpToolDefinition[]
}

const INIT_PARAMS = {
  protocolVersion: '2024-11-05',
  capabilities: {},
  clientInfo: { name: 'mutark', version: '0.1.0' },
}

const DEFAULT_CONNECT_TIMEOUT_MS = 20_000
const DEFAULT_CALL_TIMEOUT_MS = 180_000
const MAX_RESOURCE_BYTES = 128 * 1024 * 1024

/** Windows 下仅对需要 cmd 解析的命令（.cmd/.bat 或 npx/npm/pnpm）启用 shell */
export function needsWindowsShell(command: string): boolean {
  if (process.platform !== 'win32') return false
  const lower = command.trim().toLowerCase()
  if (/\.(cmd|bat)$/.test(lower)) return true
  if (['npx', 'npm', 'pnpm', 'yarn'].includes(lower)) return true
  return false
}

function parseJsonOrSse(text: string): Record<string, unknown> | null {
  const trimmed = text.trim()
  if (!trimmed) return null
  try {
    return JSON.parse(trimmed) as Record<string, unknown>
  } catch {
    const lines = trimmed.split(/\r?\n/)
    for (let i = lines.length - 1; i >= 0; i--) {
      const line = lines[i]!.trim()
      if (!line.startsWith('data:')) continue
      const payload = line.slice(5).trim()
      if (!payload || payload === '[DONE]') continue
      try {
        return JSON.parse(payload) as Record<string, unknown>
      } catch {
        /* continue */
      }
    }
    return null
  }
}

interface PendingRpc {
  resolve: (value: Record<string, unknown>) => void
  reject: (err: Error) => void
  timer: ReturnType<typeof setTimeout>
}

interface McpConnection {
  server: ManagedMcpServer
  signature: string
  request: (method: string, params: Record<string, unknown>, timeoutMs: number, signal?: AbortSignal) => Promise<Record<string, unknown>>
  close: () => Promise<void>
  isAlive: () => boolean
}

function serverSignature(s: ManagedMcpServer): string {
  return JSON.stringify({
    transport: s.transport,
    command: s.command,
    args: s.args,
    cwd: s.cwd,
    env: s.env,
    url: s.url,
    headers: s.headers,
  })
}

async function createStdioConnection(server: ManagedMcpServer, connectTimeoutMs: number): Promise<McpConnection> {
  if (!server.command) {
    throw new Error(`MCP 服务器 "${server.name}" 缺少 command`)
  }
  const proc: ChildProcessWithoutNullStreams = spawn(server.command, server.args ?? [], {
    cwd: server.cwd || undefined,
    env: { ...process.env, ...(server.env ?? {}) },
    stdio: ['pipe', 'pipe', 'pipe'],
    windowsHide: true,
    shell: needsWindowsShell(server.command),
  })

  let alive = true
  let buf = ''
  let stderrTail = ''
  let nextId = 1
  const pending = new Map<number, PendingRpc>()

  const failAll = (reason: string) => {
    alive = false
    for (const [, p] of pending) {
      clearTimeout(p.timer)
      p.reject(new Error(reason))
    }
    pending.clear()
  }

  proc.stderr.on('data', chunk => {
    stderrTail = (stderrTail + String(chunk)).slice(-2000)
  })

  proc.stdout.on('data', chunk => {
    buf += String(chunk)
    const lines = buf.split(/\r?\n/)
    buf = lines.pop() ?? ''
    for (const line of lines) {
      const trimmed = line.trim()
      if (!trimmed) continue
      let msg: { id?: number; result?: Record<string, unknown>; error?: { code?: number; message?: string } }
      try {
        msg = JSON.parse(trimmed)
      } catch {
        continue
      }
      if (typeof msg.id !== 'number') continue
      const entry = pending.get(msg.id)
      if (!entry) continue
      pending.delete(msg.id)
      clearTimeout(entry.timer)
      if (msg.error) {
        entry.reject(new Error(msg.error.message || `MCP RPC error ${msg.error.code ?? ''}`))
      } else {
        entry.resolve(msg.result ?? {})
      }
    }
  })

  proc.on('error', err => failAll(`MCP 进程错误 (${server.name}): ${err.message}`))
  proc.on('close', code => failAll(`MCP 进程已退出 (${server.name}, code=${code})${stderrTail.trim() ? `: ${stderrTail.trim()}` : ''}`))

  const request: McpConnection['request'] = (method, params, timeoutMs, signal) => {
    if (!alive) return Promise.reject(new Error(`MCP 进程已断开 (${server.name})`))
    const id = nextId++
    return new Promise((resolve, reject) => {
      const cleanupAbort = () => {
        if (signal && onAbort) signal.removeEventListener('abort', onAbort)
      }
      const onAbort = signal
        ? () => {
            const p = pending.get(id)
            if (!p) return
            pending.delete(id)
            clearTimeout(p.timer)
            cleanupAbort()
            try {
              proc.stdin.write(JSON.stringify({ jsonrpc: '2.0', method: 'notifications/cancelled', params: { requestId: id } }) + '\n')
            } catch {
              /* ignore */
            }
            reject(new Error(`MCP 请求已取消: ${method}`))
          }
        : undefined
      if (signal?.aborted) {
        reject(new Error(`MCP 请求已取消: ${method}`))
        return
      }
      const timer = setTimeout(() => {
        const p = pending.get(id)
        if (!p) return
        pending.delete(id)
        cleanupAbort()
        reject(new Error(`MCP 请求超时 (${method}, ${Math.round(timeoutMs / 1000)}s)`))
      }, timeoutMs)
      pending.set(id, {
        resolve: v => {
          cleanupAbort()
          resolve(v)
        },
        reject: e => {
          cleanupAbort()
          reject(e)
        },
        timer,
      })
      if (signal && onAbort) signal.addEventListener('abort', onAbort, { once: true })
      try {
        proc.stdin.write(JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n')
      } catch (err) {
        pending.delete(id)
        clearTimeout(timer)
        cleanupAbort()
        reject(err instanceof Error ? err : new Error(String(err)))
      }
    })
  }

  try {
    await request('initialize', INIT_PARAMS, connectTimeoutMs)
    proc.stdin.write(JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }) + '\n')
  } catch (err) {
    alive = false
    try {
      proc.kill()
    } catch {
      /* ignore */
    }
    throw err
  }

  return {
    server,
    signature: serverSignature(server),
    request,
    isAlive: () => alive && proc.exitCode === null && !proc.killed,
    close: async () => {
      failAll(`MCP 连接已关闭 (${server.name})`)
      try {
        proc.kill()
      } catch {
        /* ignore */
      }
    },
  }
}

async function createHttpConnection(server: ManagedMcpServer, connectTimeoutMs: number): Promise<McpConnection> {
  if (!server.url) {
    throw new Error(`MCP 服务器 "${server.name}" 缺少 URL`)
  }
  const endpoint = server.url
  const baseHeaders: Record<string, string> = {
    'content-type': 'application/json',
    accept: 'application/json, text/event-stream',
    ...(server.headers ?? {}),
  }
  let sessionId: string | null = null
  let nextId = 1
  let closed = false

  const request: McpConnection['request'] = async (method, params, timeoutMs, signal) => {
    if (closed) throw new Error(`MCP HTTP 连接已关闭 (${server.name})`)
    const id = nextId++
    const headers = sessionId ? { ...baseHeaders, 'mcp-session-id': sessionId } : baseHeaders
    const timeoutSignal = AbortSignal.timeout(timeoutMs)
    const combinedSignal = signal ? AbortSignal.any([signal, timeoutSignal]) : timeoutSignal
    const res = await fetch(endpoint, {
      method: 'POST',
      headers,
      body: JSON.stringify({ jsonrpc: '2.0', id, method, params }),
      signal: combinedSignal,
    })
    const sid = res.headers.get('mcp-session-id')
    if (sid) sessionId = sid
    if (!res.ok) {
      throw new Error(`HTTP ${res.status} ${res.statusText}`)
    }
    const json = parseJsonOrSse(await res.text())
    if (!json) throw new Error(`MCP HTTP 响应无效 (${method})`)
    if (json.error) {
      const errObj = json.error as { message?: string; code?: number }
      throw new Error(errObj.message || `MCP HTTP error ${errObj.code ?? ''}`)
    }
    return (json.result as Record<string, unknown>) ?? {}
  }

  await request('initialize', INIT_PARAMS, connectTimeoutMs)
  // Best-effort initialized notification
  try {
    const headers = sessionId ? { ...baseHeaders, 'mcp-session-id': sessionId } : baseHeaders
    await fetch(endpoint, {
      method: 'POST',
      headers,
      body: JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }),
      signal: AbortSignal.timeout(5_000),
    })
  } catch {
    /* ignore */
  }

  return {
    server,
    signature: serverSignature(server),
    request,
    isAlive: () => !closed,
    close: async () => {
      closed = true
    },
  }
}

export interface McpManagerOptions {
  homeDir?: string
  builtinDir?: string | null
  connectTimeoutMs?: number
  onChange?: () => void
}

export class McpManager {
  private connections = new Map<string, McpConnection>()
  private connecting = new Map<string, Promise<McpConnection>>()
  private states = new Map<string, McpServerState>()
  private connectTimeoutMs: number
  private homeDir?: string
  private builtinDir?: string | null
  private onChange?: () => void

  constructor(opts: McpManagerOptions = {}) {
    this.homeDir = opts.homeDir
    this.builtinDir = opts.builtinDir
    this.connectTimeoutMs = opts.connectTimeoutMs ?? DEFAULT_CONNECT_TIMEOUT_MS
    this.onChange = opts.onChange
  }

  /** 合并用户 mcp.json 与已启用插件声明的 MCP 服务器（用户配置同名优先） */
  listConfiguredServers(): ManagedMcpServer[] {
    const userServers: ManagedMcpServer[] = loadMcpServers(this.homeDir).map(s => ({ ...s }))
    const userIds = new Set(userServers.map(s => s.id))
    const pluginServers: ManagedMcpServer[] = loadPluginMcpServers({
      homeDir: this.homeDir,
      builtinDir: this.builtinDir,
    })
      .filter(s => !userIds.has(s.id))
      .map(s => ({
        id: s.id,
        name: s.name,
        transport: s.transport,
        enabled: true,
        command: s.command,
        args: s.args,
        cwd: s.cwd,
        env: s.env,
        url: s.url,
        headers: s.headers,
        timeoutSeconds: s.timeoutSeconds,
        description: s.description,
        pluginName: s.pluginName,
        fromPlugin: true,
      }))
    return [...pluginServers, ...userServers]
  }

  getStates(): McpServerState[] {
    const configured = this.listConfiguredServers()
    return configured.map(s => {
      const existing = this.states.get(s.id)
      if (existing) {
        return { ...existing, enabled: s.enabled, name: s.name, fromPlugin: s.fromPlugin, pluginName: s.pluginName }
      }
      return {
        id: s.id,
        name: s.name,
        transport: s.transport,
        enabled: s.enabled,
        fromPlugin: s.fromPlugin,
        pluginName: s.pluginName,
        status: 'idle',
        toolCount: 0,
        tools: [],
      }
    })
  }

  getDiscoveredTools(): Array<{ server: ManagedMcpServer; tool: McpToolDefinition }> {
    const configured = this.listConfiguredServers()
    const byId = new Map(configured.filter(s => s.enabled).map(s => [s.id, s]))
    const out: Array<{ server: ManagedMcpServer; tool: McpToolDefinition }> = []
    for (const [id, state] of this.states) {
      const server = byId.get(id)
      if (!server || state.status !== 'connected') continue
      for (const tool of state.tools) {
        out.push({ server, tool })
      }
    }
    return out
  }

  async ensureConnected(server: ManagedMcpServer): Promise<McpConnection> {
    const sig = serverSignature(server)
    const existing = this.connections.get(server.id)
    if (existing && existing.isAlive() && existing.signature === sig) {
      return existing
    }
    if (existing) {
      this.connections.delete(server.id)
      await existing.close().catch(() => {})
    }

    const inflight = this.connecting.get(server.id)
    if (inflight) return inflight

    this.states.set(server.id, {
      id: server.id,
      name: server.name,
      transport: server.transport,
      enabled: server.enabled,
      fromPlugin: server.fromPlugin,
      pluginName: server.pluginName,
      status: 'connecting',
      toolCount: 0,
      tools: [],
    })

    const promise = (async () => {
      try {
        const conn = server.transport === 'http'
          ? await createHttpConnection(server, this.connectTimeoutMs)
          : await createStdioConnection(server, this.connectTimeoutMs)
        const listRes = await conn.request('tools/list', {}, this.connectTimeoutMs)
        const rawTools = Array.isArray(listRes.tools) ? (listRes.tools as McpToolDefinition[]) : []
        const tools = rawTools.filter(t => typeof t?.name === 'string' && t.name.trim().length > 0)
        this.connections.set(server.id, conn)
        this.states.set(server.id, {
          id: server.id,
          name: server.name,
          transport: server.transport,
          enabled: server.enabled,
          fromPlugin: server.fromPlugin,
          pluginName: server.pluginName,
          status: 'connected',
          toolCount: tools.length,
          tools,
        })
        this.onChange?.()
        return conn
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err)
        this.states.set(server.id, {
          id: server.id,
          name: server.name,
          transport: server.transport,
          enabled: server.enabled,
          fromPlugin: server.fromPlugin,
          pluginName: server.pluginName,
          status: 'error',
          toolCount: 0,
          lastError: message,
          tools: [],
        })
        throw err
      }
    })().finally(() => {
      this.connecting.delete(server.id)
    })

    this.connecting.set(server.id, promise)
    return promise
  }

  /** 同步所有已配置服务器：关闭已移除/禁用的连接，连接新增/启用的服务器 */
  async syncAll(): Promise<void> {
    const configured = this.listConfiguredServers()
    const enabledMap = new Map(configured.filter(s => s.enabled).map(s => [s.id, s]))

    for (const [id, conn] of this.connections) {
      const target = enabledMap.get(id)
      if (!target || serverSignature(target) !== conn.signature) {
        this.connections.delete(id)
        this.states.delete(id)
        await conn.close().catch(() => {})
      }
    }

    await Promise.allSettled(
      Array.from(enabledMap.values()).map(server => this.ensureConnected(server)),
    )
    this.onChange?.()
  }

  /** 调用指定 MCP 服务器的工具；断线自动重连一次 */
  async callTool(
    serverId: string,
    toolName: string,
    args: Record<string, unknown>,
    signal?: AbortSignal,
  ): Promise<McpCallToolResult> {
    const server = this.listConfiguredServers().find(s => s.id === serverId && s.enabled)
    if (!server) {
      throw new Error(`MCP 服务器未找到或已禁用: ${serverId}`)
    }
    const timeoutMs = server.timeoutSeconds
      ? Math.max(10_000, server.timeoutSeconds * 1000)
      : DEFAULT_CALL_TIMEOUT_MS

    const invoke = async (): Promise<McpCallToolResult> => {
      const conn = await this.ensureConnected(server)
      const res = await conn.request('tools/call', { name: toolName, arguments: args }, timeoutMs, signal)
      const content = Array.isArray(res.content) ? (res.content as McpCallContentBlock[]) : []
      return {
        content,
        isError: !!res.isError,
        ...(res.structuredContent && typeof res.structuredContent === 'object'
          ? { structuredContent: res.structuredContent as Record<string, unknown> }
          : {}),
        ...(res._meta && typeof res._meta === 'object' ? { _meta: res._meta as Record<string, unknown> } : {}),
      }
    }

    try {
      return await invoke()
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      if (!/已退出|已断开|已关闭|broken pipe|eof|econnreset/i.test(msg)) {
        throw err
      }
      const old = this.connections.get(serverId)
      this.connections.delete(serverId)
      await old?.close().catch(() => {})
      return invoke()
    }
  }

  /** 读取指定 MCP 服务器的 UI/数据资源（复用同一持久化连接，避免内存态 chunk 丢失） */
  async readResource(
    serverId: string,
    uri: string,
    signal?: AbortSignal,
  ): Promise<McpReadResourceResult> {
    const trimmed = uri.trim()
    if (!trimmed) throw new Error('uri is required')
    if (!/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(trimmed)) {
      throw new Error(`Invalid MCP resource URI: ${trimmed}`)
    }
    const server = this.listConfiguredServers().find(s => s.id === serverId && s.enabled)
    if (!server) {
      throw new Error(`MCP 服务器未找到或已禁用: ${serverId}`)
    }
    const timeoutMs = server.timeoutSeconds
      ? Math.max(10_000, server.timeoutSeconds * 1000)
      : DEFAULT_CALL_TIMEOUT_MS

    const invoke = async (): Promise<McpReadResourceResult> => {
      const conn = await this.ensureConnected(server)
      const res = await conn.request('resources/read', { uri: trimmed }, timeoutMs, signal)
      const contents = Array.isArray(res.contents) ? (res.contents as McpResourceContent[]) : []
      let totalBytes = 0
      for (const item of contents) {
        if (typeof item?.text === 'string') totalBytes += Buffer.byteLength(item.text, 'utf8')
        else if (typeof item?.blob === 'string') totalBytes += Math.floor((item.blob.length * 3) / 4)
      }
      if (totalBytes > MAX_RESOURCE_BYTES) {
        throw new Error(`MCP resource exceeds ${Math.round(MAX_RESOURCE_BYTES / (1024 * 1024))} MB limit`)
      }
      return { contents }
    }

    try {
      return await invoke()
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      if (!/已退出|已断开|已关闭|broken pipe|eof|econnreset/i.test(msg)) {
        throw err
      }
      const old = this.connections.get(serverId)
      this.connections.delete(serverId)
      await old?.close().catch(() => {})
      return invoke()
    }
  }

  /** 查询某个 MCP 工具声明的 MCP App 元信息（_meta.ui.resourceUri / title） */
  async getToolMeta(
    serverId: string,
    toolName: string,
  ): Promise<{ serverName: string; toolName: string; meta: { resourceUri?: string; visibility?: string[]; title?: string } | null }> {
    const server = this.listConfiguredServers().find(s => s.id === serverId && s.enabled)
    if (!server) {
      throw new Error(`MCP 服务器未找到或已禁用: ${serverId}`)
    }
    await this.ensureConnected(server)
    const state = this.states.get(server.id)
    const found = state?.tools.find(t => t.name === toolName)
    if (!found) {
      return { serverName: server.name, toolName, meta: null }
    }
    const metaRec = found._meta && typeof found._meta === 'object' ? found._meta : null
    const ui = metaRec?.ui && typeof metaRec.ui === 'object' ? (metaRec.ui as Record<string, unknown>) : null
    const resourceUri = typeof ui?.resourceUri === 'string' && ui.resourceUri.trim() ? ui.resourceUri.trim() : undefined
    const visibility = Array.isArray(ui?.visibility) ? ui.visibility.filter((v): v is string => typeof v === 'string') : undefined
    const title = typeof found.annotations?.title === 'string' && found.annotations.title.trim() ? found.annotations.title.trim() : undefined
    return {
      serverName: server.name,
      toolName,
      meta: resourceUri ? { resourceUri, ...(visibility?.length ? { visibility } : {}), ...(title ? { title } : {}) } : null,
    }
  }

  async shutdown(): Promise<void> {
    const conns = Array.from(this.connections.values())
    this.connections.clear()
    this.connecting.clear()
    await Promise.allSettled(conns.map(c => c.close()))
  }
}
