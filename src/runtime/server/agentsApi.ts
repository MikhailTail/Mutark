/**
 * 内置 Agent REST API —— 供设置页 Agents 栏
 *
 *   GET   /api/agents           列出 6 个内置 agent（含模型覆盖与工具数）
 *   PATCH /api/agents           body {agentType, model: string|null} 设置/清除模型覆盖
 *
 * 风格同 skillApi：返回 Response 或 null（不处理则继续由上层 404）。
 */

import type { SessionManager } from './SessionManager.js'

function json(data: unknown, status = 200, cors: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'content-type': 'application/json', ...cors },
  })
}

export async function handleAgentsHttp(
  req: Request,
  url: URL,
  manager: SessionManager,
  corsHeaders: Record<string, string>,
): Promise<Response | null> {
  if (url.pathname !== '/api/agents') return null

  if (req.method === 'GET') {
    return json({ agents: manager.listAgents() }, 200, corsHeaders)
  }

  if (req.method === 'PATCH' || req.method === 'POST') {
    let body: { agentType?: string; model?: string | null }
    try {
      body = (await req.json()) as { agentType?: string; model?: string | null }
    } catch {
      return json({ error: '无效 JSON' }, 400, corsHeaders)
    }
    const agentType = body.agentType?.trim()
    if (!agentType) return json({ error: '缺少 agentType' }, 400, corsHeaders)
    if (body.model !== undefined && body.model !== null && typeof body.model !== 'string') {
      return json({ error: 'model 必须是字符串或 null' }, 400, corsHeaders)
    }
    const ok = manager.setAgentModel(agentType, body.model ?? null)
    if (!ok) return json({ error: 'agent 不存在' }, 404, corsHeaders)
    const model = typeof body.model === 'string' && body.model.trim() ? body.model.trim() : null
    return json({ ok: true, agentType, model }, 200, corsHeaders)
  }

  return json({ error: 'method not allowed' }, 405, corsHeaders)
}
