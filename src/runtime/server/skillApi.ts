/**
 * 技能 REST API —— 供设置页技能列表/详情/启停
 *
 *   GET   /api/skills?cwd=          列出 cwd 下技能（含已禁用）
 *   GET   /api/skills/preview?cwd=&name=  某技能详情（正文去 frontmatter）
 *   PATCH /api/skills?cwd=          body {name, enabled} 启用/禁用
 *
 * 风格同 swarmApi：返回 Response 或 null（不处理则继续由上层 404）。
 */

import type { SessionManager } from './SessionManager.js'

function json(data: unknown, status = 200, cors: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'content-type': 'application/json', ...cors },
  })
}

export async function handleSkillsHttp(
  req: Request,
  url: URL,
  manager: SessionManager,
  corsHeaders: Record<string, string>,
): Promise<Response | null> {
  if (!url.pathname.startsWith('/api/skills')) return null

  // 用 cwd 查询参数；缺省回退到某会话 cwd 或进程 cwd
  const cwdParam = url.searchParams.get('cwd') || ''
  const cwd = cwdParam || process.cwd()

  if (url.pathname === '/api/skills/preview' && req.method === 'GET') {
    const name = url.searchParams.get('name') || ''
    if (!name) return json({ error: '缺少 name' }, 400, corsHeaders)
    const detail = manager.getSkillDetail(cwd, name)
    if (!detail) return json({ error: '技能不存在' }, 404, corsHeaders)
    const { record, body } = detail
    return json(
      {
        name: record.name,
        source: record.source,
        pluginName: record.pluginName,
        enabled: record.enabled,
        version: record.version,
        userInvocable: record.userInvocable,
        body,
      },
      200,
      corsHeaders,
    )
  }

  if (url.pathname === '/api/skills' && req.method === 'GET') {
    const skills = manager.listSkills(cwd).map(s => ({
      name: s.name,
      description: s.description,
      whenToUse: s.whenToUse,
      version: s.version,
      source: s.source,
      pluginName: s.pluginName,
      userInvocable: s.userInvocable,
      disableModelInvocation: s.disableModelInvocation,
      enabled: s.enabled,
      estTokens: s.estTokens,
      shadowedBy: s.shadowedBy,
      dir: s.dir,
    }))
    return json({ skills }, 200, corsHeaders)
  }

  if (url.pathname === '/api/skills' && req.method === 'PATCH') {
    let body: { name?: string; enabled?: boolean }
    try {
      body = (await req.json()) as { name?: string; enabled?: boolean }
    } catch {
      return json({ error: '无效 JSON' }, 400, corsHeaders)
    }
    if (!body.name || typeof body.enabled !== 'boolean') {
      return json({ error: '缺少 name 或 enabled' }, 400, corsHeaders)
    }
    const ok = manager.setSkillEnabled(cwd, body.name, body.enabled)
    if (!ok) return json({ error: '技能不存在' }, 404, corsHeaders)
    return json({ ok: true }, 200, corsHeaders)
  }

  if (url.pathname === '/api/skills' && req.method === 'DELETE') {
    let name = url.searchParams.get('name') || ''
    if (!name) {
      try {
        const body = (await req.json()) as { name?: string }
        name = body.name || ''
      } catch {
        /* ignore */
      }
    }
    if (!name) return json({ error: '缺少 name' }, 400, corsHeaders)
    const res = manager.deleteSkill(cwd, name)
    if (!res.ok) return json({ error: res.error }, res.status, corsHeaders)
    return json({ ok: true, deletedDir: res.deletedDir }, 200, corsHeaders)
  }

  return json({ error: 'not found' }, 404, corsHeaders)
}
