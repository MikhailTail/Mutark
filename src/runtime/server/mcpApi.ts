/**
 * MCP 服务器 REST API —— 供设置页「MCP」tab 管理与测试
 *
 *   GET    /api/mcp/servers            列出已配置的 MCP 服务器
 *   POST   /api/mcp/servers            新增或更新 MCP 服务器
 *   PATCH  /api/mcp/servers/:id        局部更新（如启停开关）
 *   DELETE /api/mcp/servers/:id        删除 MCP 服务器
 *   POST   /api/mcp/servers/:id/test   真实 handshake + tools/list 测试
 */

import { loadMcpServers, patchMcpServer, removeMcpServer, upsertMcpServer, type McpServerConfig } from '../mcp/config.js'
import { probeMcpServer } from '../mcp/client.js'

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

export async function handleMcpHttp(
  req: Request,
  url: URL,
  corsHeaders: Record<string, string>,
): Promise<Response | null> {
  if (!url.pathname.startsWith('/api/mcp')) return null

  if (url.pathname === '/api/mcp/servers' && req.method === 'GET') {
    return json({ servers: loadMcpServers() }, 200, corsHeaders)
  }

  if (url.pathname === '/api/mcp/servers' && req.method === 'POST') {
    const body = await readJson<Partial<McpServerConfig>>(req)
    try {
      const server = upsertMcpServer(body)
      return json({ ok: true, server, servers: loadMcpServers() }, 200, corsHeaders)
    } catch (err) {
      return json({ error: (err as Error).message }, 400, corsHeaders)
    }
  }

  const testMatch = url.pathname.match(/^\/api\/mcp\/servers\/([^/]+)\/test$/)
  if (testMatch && req.method === 'POST') {
    const id = decodeURIComponent(testMatch[1]!)
    const server = loadMcpServers().find(s => s.id === id)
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
      if (!server) return json({ error: 'MCP 服务器不存在' }, 404, corsHeaders)
      return json({ ok: true, server, servers: loadMcpServers() }, 200, corsHeaders)
    }
    if (req.method === 'DELETE') {
      const ok = removeMcpServer(id)
      if (!ok) return json({ error: 'MCP 服务器不存在' }, 404, corsHeaders)
      return json({ ok: true, servers: loadMcpServers() }, 200, corsHeaders)
    }
  }

  return null
}
