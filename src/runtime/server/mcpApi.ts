/**
 * MCP 服务器 REST API —— 供设置页「MCP」tab 管理、测试与热重载
 *
 *   GET    /api/mcp/servers            列出已配置的 MCP 服务器（含插件内置 + 运行态状态）
 *   POST   /api/mcp/servers            新增或更新用户 MCP 服务器
 *   PATCH  /api/mcp/servers/:id        局部更新（如启停开关）
 *   DELETE /api/mcp/servers/:id        删除用户 MCP 服务器
 *   POST   /api/mcp/servers/:id/test   真实 handshake + tools/list 测试
 *   POST   /api/mcp/reload             重新同步全部 MCP 连接并热更新会话工具池
 */

import {
  loadMcpServers,
  maskMcpServerSecrets,
  patchMcpServer,
  removeMcpServer,
  upsertMcpServer,
  type McpServerConfig,
} from '../mcp/config.js'
import { probeMcpServer } from '../mcp/client.js'
import { decidePermission } from '../permissions/mode.js'
import type { SessionManager } from './SessionManager.js'

function json(data: unknown, status = 200, cors: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'content-type': 'application/json', ...cors },
  })
}

async function readJson<T>(req: Request): Promise<T | null> {
  try {
    return (await req.json()) as T
  } catch {
    return null
  }
}

function serializeServers(manager?: SessionManager) {
  if (!manager) return loadMcpServers().map(s => maskMcpServerSecrets(s))
  const mcp = manager.getMcpManager()
  const stateById = new Map(mcp.getStates().map(s => [s.id, s]))
  return mcp.listConfiguredServers().map(s => {
    const st = stateById.get(s.id)
    const masked = maskMcpServerSecrets(s)
    return {
      id: masked.id,
      name: masked.name,
      transport: masked.transport,
      enabled: masked.enabled,
      command: masked.command,
      args: masked.args,
      cwd: masked.cwd,
      env: masked.env,
      url: masked.url,
      headers: masked.headers,
      description: masked.description,
      fromPlugin: masked.fromPlugin,
      pluginName: masked.pluginName,
      status: st?.status ?? 'idle',
      toolCount: st?.toolCount ?? 0,
      lastError: st?.lastError,
    }
  })
}

export async function handleMcpHttp(
  req: Request,
  url: URL,
  corsHeaders: Record<string, string>,
  manager?: SessionManager,
): Promise<Response | null> {
  if (!url.pathname.startsWith('/api/mcp')) return null

  if (url.pathname === '/api/mcp/servers' && req.method === 'GET') {
    return json({ servers: serializeServers(manager) }, 200, corsHeaders)
  }

  if (url.pathname === '/api/mcp/reload' && req.method === 'POST') {
    if (manager) await manager.syncMcp()
    return json({ ok: true, servers: serializeServers(manager) }, 200, corsHeaders)
  }

  // MCP Apps endpoints — reuse the single persistent McpManager connection
  if (url.pathname === '/api/mcp/apps/read-resource' && req.method === 'POST') {
    if (!manager) return json({ error: 'MCP 运行时未就绪' }, 503, corsHeaders)
    const body = await readJson<{ serverName?: string; uri?: string }>(req)
    const serverName = typeof body?.serverName === 'string' ? body.serverName.trim() : ''
    const uri = typeof body?.uri === 'string' ? body.uri.trim() : ''
    if (!serverName || !uri) return json({ error: 'serverName 和 uri 必填' }, 400, corsHeaders)
    try {
      const result = await manager.getMcpManager().readResource(serverName, uri)
      return json(result, 200, corsHeaders)
    } catch (err) {
      return json({ error: err instanceof Error ? err.message : String(err) }, 500, corsHeaders)
    }
  }

  if (url.pathname === '/api/mcp/apps/call-tool' && req.method === 'POST') {
    if (!manager) return json({ error: 'MCP 运行时未就绪' }, 503, corsHeaders)
    const body = await readJson<{
      serverName?: string
      name?: string
      arguments?: Record<string, unknown>
      sessionId?: string
    }>(req)
    const serverName = typeof body?.serverName === 'string' ? body.serverName.trim() : ''
    const name = typeof body?.name === 'string' ? body.name.trim() : ''
    const sessionId = typeof body?.sessionId === 'string' ? body.sessionId.trim() : ''
    if (!serverName || !name) return json({ error: 'serverName 和 name 必填' }, 400, corsHeaders)
    const args = body?.arguments && typeof body.arguments === 'object' && !Array.isArray(body.arguments) ? body.arguments : {}
    try {
      const mcp = manager.getMcpManager()
      const policy = await mcp.evaluateAppToolCall(serverName, name)
      if (!policy.allowed) {
        return json({ error: policy.reason || '禁止由 MCP App 调用该工具' }, policy.status ?? 403, corsHeaders)
      }
      if (policy.requiresApproval) {
        const runner = sessionId ? manager.getRunner(sessionId) : undefined
        if (!runner) {
          return json({ error: '该 MCP App 工具调用需要关联活跃会话并通过用户审批' }, 403, corsHeaders)
        }
        const fullToolName = `mcp__${serverName}__${name}`
        const decision = decidePermission(runner.getPermissionMode(), {
          name: fullToolName,
          isReadOnly: false,
          category: 'shell',
        })
        if (decision.kind === 'deny') {
          return json({ error: decision.reason }, 403, corsHeaders)
        }
        if (decision.kind === 'ask') {
          const resp = await runner.requestPermission({
            toolName: fullToolName,
            displayName: `MCP App (${serverName}): ${name}`,
            input: args,
            agentId: `mcp-app:${serverName}`,
          })
          if (!resp.allowed) {
            return json({ error: resp.denyMessage || '用户拒绝了 MCP App 工具调用' }, 403, corsHeaders)
          }
        }
      }
      const result = await mcp.callTool(serverName, name, args)
      return json(result, 200, corsHeaders)
    } catch (err) {
      return json({ error: err instanceof Error ? err.message : String(err) }, 500, corsHeaders)
    }
  }

  if (url.pathname === '/api/mcp/apps/tool-meta' && req.method === 'GET') {
    if (!manager) return json({ error: 'MCP 运行时未就绪' }, 503, corsHeaders)
    const serverName = (url.searchParams.get('serverName') ?? '').trim()
    const toolName = (url.searchParams.get('toolName') ?? '').trim()
    if (!serverName || !toolName) return json({ error: 'serverName 和 toolName 必填' }, 400, corsHeaders)
    try {
      const result = await manager.getMcpManager().getToolMeta(serverName, toolName)
      return json(result, 200, corsHeaders)
    } catch (err) {
      return json({ error: err instanceof Error ? err.message : String(err) }, 500, corsHeaders)
    }
  }

  if (url.pathname === '/api/mcp/servers' && req.method === 'POST') {
    const body = await readJson<Partial<McpServerConfig>>(req)
    try {
      const server = upsertMcpServer(body)
      if (manager) void manager.syncMcp().catch(() => {})
      return json({ ok: true, server: maskMcpServerSecrets(server), servers: serializeServers(manager) }, 200, corsHeaders)
    } catch (err) {
      return json({ error: (err as Error).message }, 400, corsHeaders)
    }
  }

  const testMatch = url.pathname.match(/^\/api\/mcp\/servers\/([^/]+)\/test$/)
  if (testMatch && req.method === 'POST') {
    const id = decodeURIComponent(testMatch[1]!)
    const server = manager
      ? manager.getMcpManager().listConfiguredServers().find(s => s.id === id)
      : loadMcpServers().find(s => s.id === id)
    if (!server) return json({ error: 'MCP 服务器不存在' }, 404, corsHeaders)
    const res = await probeMcpServer(server)
    return json(res, res.ok ? 200 : 500, corsHeaders)
  }

  const itemMatch = url.pathname.match(/^\/api\/mcp\/servers\/([^/]+)$/)
  if (itemMatch) {
    const id = decodeURIComponent(itemMatch[1]!)
    if (req.method === 'PATCH') {
      const patch = await readJson<Partial<McpServerConfig>>(req)
      if (!patch) return json({ error: '无效请求体' }, 400, corsHeaders)
      const server = patchMcpServer(id, patch)
      if (!server) return json({ error: 'MCP 服务器不存在（内置插件 MCP 请在插件页启停）' }, 404, corsHeaders)
      if (manager) void manager.syncMcp().catch(() => {})
      return json({ ok: true, server: maskMcpServerSecrets(server), servers: serializeServers(manager) }, 200, corsHeaders)
    }
    if (req.method === 'DELETE') {
      const ok = removeMcpServer(id)
      if (!ok) return json({ error: 'MCP 服务器不存在（内置插件 MCP 请在插件页启停）' }, 404, corsHeaders)
      if (manager) void manager.syncMcp().catch(() => {})
      return json({ ok: true, servers: serializeServers(manager) }, 200, corsHeaders)
    }
  }

  return null
}
