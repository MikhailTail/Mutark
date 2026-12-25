/**
 * 定时任务 REST API
 *
 *   GET    /api/scheduled-tasks          列出全部任务与执行记录
 *   POST   /api/scheduled-tasks          创建任务
 *   PATCH  /api/scheduled-tasks/:id      更新任务 / 启停
 *   DELETE /api/scheduled-tasks/:id      删除任务及其日志
 *   POST   /api/scheduled-tasks/:id/run  立即手动触发一次
 */

import type { ScheduledTaskService } from '../scheduled/store.js'
import type { ProviderConfig } from '../proxy/provider.js'
import { isPermissionMode, type PermissionMode } from '../permissions/mode.js'

function safeDecode(raw: string): string | null {
  try {
    return decodeURIComponent(raw)
  } catch {
    return null
  }
}

function json(data: unknown, status = 200, cors: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'content-type': 'application/json', ...cors },
  })
}

export async function handleScheduledTasksHttp(
  req: Request,
  url: URL,
  service: ScheduledTaskService,
  corsHeaders: Record<string, string>,
): Promise<Response | null> {
  if (!url.pathname.startsWith('/api/scheduled-tasks')) return null

  if (url.pathname === '/api/scheduled-tasks' && req.method === 'GET') {
    return json(service.list(), 200, corsHeaders)
  }

  if (url.pathname === '/api/scheduled-tasks' && req.method === 'POST') {
    let body: Record<string, unknown>
    try {
      body = (await req.json()) as Record<string, unknown>
    } catch {
      return json({ error: '无效 JSON' }, 400, corsHeaders)
    }
    if (body.permissionMode !== undefined && !isPermissionMode(body.permissionMode)) {
      return json({ error: `无效的权限模式: ${String(body.permissionMode)}` }, 400, corsHeaders)
    }
    try {
      const task = service.create({
        name: String(body.name ?? ''),
        prompt: String(body.prompt ?? ''),
        cron: String(body.cron ?? ''),
        cwd: String(body.cwd ?? ''),
        permissionMode: body.permissionMode as PermissionMode | undefined,
        model: typeof body.model === 'string' ? body.model : undefined,
        provider: body.provider as ProviderConfig | undefined,
        enabled: typeof body.enabled === 'boolean' ? body.enabled : true,
      })
      return json({ ok: true, task }, 201, corsHeaders)
    } catch (err) {
      return json({ error: (err as Error).message }, 400, corsHeaders)
    }
  }

  const runMatch = url.pathname.match(/^\/api\/scheduled-tasks\/([^/]+)\/run$/)
  if (runMatch && req.method === 'POST') {
    const id = safeDecode(runMatch[1]!)
    if (!id) return json({ error: '无效的任务 ID' }, 400, corsHeaders)
    let body: { provider?: ProviderConfig } = {}
    try {
      body = (await req.json()) as { provider?: ProviderConfig }
    } catch {
      /* optional body */
    }
    const res = await service.runNow(id, body.provider)
    return json(res, res.ok ? 200 : 400, corsHeaders)
  }

  const itemMatch = url.pathname.match(/^\/api\/scheduled-tasks\/([^/]+)$/)
  if (itemMatch) {
    const id = safeDecode(itemMatch[1]!)
    if (!id) return json({ error: '无效的任务 ID' }, 400, corsHeaders)
    if (req.method === 'PATCH') {
      let body: Record<string, unknown>
      try {
        body = (await req.json()) as Record<string, unknown>
      } catch {
        return json({ error: '无效 JSON' }, 400, corsHeaders)
      }
      if (body.permissionMode !== undefined && !isPermissionMode(body.permissionMode)) {
        return json({ error: `无效的权限模式: ${String(body.permissionMode)}` }, 400, corsHeaders)
      }
      try {
        const task = service.update(id, {
          ...(body.name !== undefined ? { name: String(body.name) } : {}),
          ...(body.prompt !== undefined ? { prompt: String(body.prompt) } : {}),
          ...(body.cron !== undefined ? { cron: String(body.cron) } : {}),
          ...(body.cwd !== undefined ? { cwd: String(body.cwd) } : {}),
          ...(body.permissionMode !== undefined ? { permissionMode: body.permissionMode as PermissionMode } : {}),
          ...(body.model !== undefined ? { model: String(body.model) } : {}),
          ...(body.provider !== undefined ? { provider: body.provider as ProviderConfig } : {}),
          ...(body.enabled !== undefined ? { enabled: Boolean(body.enabled) } : {}),
        })
        if (!task) return json({ error: '定时任务不存在' }, 404, corsHeaders)
        return json({ ok: true, task }, 200, corsHeaders)
      } catch (err) {
        return json({ error: (err as Error).message }, 400, corsHeaders)
      }
    }

    if (req.method === 'DELETE') {
      const ok = service.delete(id)
      if (!ok) return json({ error: '定时任务不存在' }, 404, corsHeaders)
      return json({ ok: true }, 200, corsHeaders)
    }
  }

  return json({ error: 'not found' }, 404, corsHeaders)
}
