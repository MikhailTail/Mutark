/**
 * Memory REST API —— 供设置页「记忆」tab 增删改查
 *
 *   GET    /api/memories          列出记忆（可选 ?query=...&scope=global|project）
 *   POST   /api/memories          新增记忆
 *   PATCH  /api/memories/:id      更新内容 / 作用域 / 启停 / 标签
 *   DELETE /api/memories/:id      删除记忆
 */

import {
  addMemory,
  deleteMemory,
  loadMemories,
  loadMemorySettings,
  patchMemory,
  saveMemorySettings,
  type MemoryScope,
  type MemorySettings,
} from '../memory/store.js'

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

export async function handleMemoryHttp(
  req: Request,
  url: URL,
  corsHeaders: Record<string, string>,
): Promise<Response | null> {
  if (!url.pathname.startsWith('/api/memories')) return null

  if (url.pathname === '/api/memories' && req.method === 'GET') {
    const q = (url.searchParams.get('query') ?? '').trim().toLowerCase()
    const scope = url.searchParams.get('scope')
    let items = loadMemories()
    if (scope === 'global' || scope === 'project') {
      items = items.filter(m => m.scope === scope)
    }
    if (q) {
      items = items.filter(
        m =>
          m.content.toLowerCase().includes(q) ||
          m.tags.some(t => t.toLowerCase().includes(q)) ||
          (m.cwd ?? '').toLowerCase().includes(q),
      )
    }
    return json({ items, settings: loadMemorySettings() }, 200, corsHeaders)
  }

  if (url.pathname === '/api/memories/settings' && req.method === 'POST') {
    const body = await readJson<Partial<MemorySettings>>(req)
    if (!body || typeof body !== 'object') return json({ error: '无效请求体' }, 400, corsHeaders)
    const settings = saveMemorySettings(body)
    return json({ ok: true, settings }, 200, corsHeaders)
  }

  if (url.pathname === '/api/memories' && req.method === 'POST') {
    const body = await readJson<{ content?: string; scope?: MemoryScope; cwd?: string; tags?: string[]; enabled?: boolean }>(req)
    if (!body?.content?.trim()) return json({ error: '记忆内容不能为空' }, 400, corsHeaders)
    try {
      const item = addMemory({
        content: body.content,
        scope: body.scope,
        cwd: body.cwd,
        tags: body.tags,
        enabled: body.enabled,
      })
      return json({ ok: true, item, items: loadMemories() }, 200, corsHeaders)
    } catch (err) {
      return json({ error: (err as Error).message }, 400, corsHeaders)
    }
  }

  const m = url.pathname.match(/^\/api\/memories\/([^/]+)$/)
  if (m) {
    const id = decodeURIComponent(m[1]!)
    if (req.method === 'PATCH') {
      const body = await readJson<{ content?: string; scope?: MemoryScope; cwd?: string; tags?: string[]; enabled?: boolean }>(req)
      if (!body) return json({ error: '无效请求体' }, 400, corsHeaders)
      try {
        const item = patchMemory(id, body)
        if (!item) return json({ error: '记忆不存在' }, 404, corsHeaders)
        return json({ ok: true, item, items: loadMemories() }, 200, corsHeaders)
      } catch (err) {
        return json({ error: (err as Error).message }, 400, corsHeaders)
      }
    }
    if (req.method === 'DELETE') {
      const ok = deleteMemory(id)
      if (!ok) return json({ error: '记忆不存在' }, 404, corsHeaders)
      return json({ ok: true, items: loadMemories() }, 200, corsHeaders)
    }
  }

  return null
}
