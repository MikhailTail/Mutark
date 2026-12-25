/**
 * Swarm REST API —— 对齐 Antigravity swarm_board 的 HTTP 契约
 *
 *   GET /api/swarm/:sid          快照（etag / since / limit / omitRaw）
 *   GET /api/swarm/:sid/messages 板分页（since/before/limit/channel/q/member）
 *   GET /api/swarm/:sid/raw      board|members|view|plan|prefs 原文
 *   GET /api/swarm/:sid/view.html  叙述者自定义页（附 CSP）
 *   GET /api/swarm/:sid/frame?path=  reel 图片（白名单 + 允许根 + ≤8MB）
 *
 * UI 策略：REST 快照 + WS 增量（board_post 等）。
 */

import type { SwarmManager } from '../swarm/SwarmManager.js'

export async function handleSwarmHttp(
  req: Request,
  url: URL,
  manager: SwarmManager,
  corsHeaders: Record<string, string>,
): Promise<Response | null> {
  const match = url.pathname.match(/^\/api\/swarm\/([^/]+)(\/[^/]*)?$/)
  if (!match) return null
  const rest = match[2] ?? ''

  if (rest === '' || rest === '/') {
    if (req.method !== 'GET') return json({ error: 'method not allowed' }, 405, corsHeaders)
    const since = num(url.searchParams.get('since'))
    const limit = num(url.searchParams.get('limit'))
    const omitRaw = url.searchParams.get('omitRaw') === '1'
    const snap = await manager.snapshotFull({ since, limit, omitRaw })
    const etag = `W/"${snap.headSeq}-${(snap.view as { updated_at?: string } | null)?.updated_at ?? 'runtime'}"`
    if (req.headers.get('if-none-match') === etag) {
      return new Response(null, { status: 304, headers: { ...corsHeaders, etag } })
    }
    return json(snap, 200, { ...corsHeaders, etag })
  }

  if (rest === '/messages') {
    if (req.method !== 'GET') return json({ error: 'method not allowed' }, 405, corsHeaders)
    const res = manager.readSwarmMessages({
      since: num(url.searchParams.get('since')),
      before: num(url.searchParams.get('before')),
      limit: num(url.searchParams.get('limit')),
      channel: url.searchParams.get('channel') ?? undefined,
      q: url.searchParams.get('q') ?? undefined,
      member: url.searchParams.get('member') ?? undefined,
    })
    return json(res, 200, corsHeaders)
  }

  if (rest === '/raw') {
    if (req.method !== 'GET') return json({ error: 'method not allowed' }, 405, corsHeaders)
    const file = url.searchParams.get('file') ?? ''
    const raw = await manager.rawSwarmFile(file)
    if (raw === null) return json({ error: 'file not found' }, 404, corsHeaders)
    return new Response(raw, {
      status: 200,
      headers: { ...corsHeaders, 'content-type': 'text/plain; charset=utf-8' },
    })
  }

  const memberMatch = rest.match(/^\/member\/([^/]+)$/)
  if (memberMatch) {
    if (req.method !== 'GET') return json({ error: 'method not allowed' }, 405, corsHeaders)
    let memberName: string
    try {
      memberName = decodeURIComponent(memberMatch[1]!)
    } catch {
      return json({ error: 'invalid member name' }, 400, corsHeaders)
    }
    const messages = await manager.getMemberTranscript(memberName)
    return json({ name: memberName, messages }, 200, corsHeaders)
  }

  if (rest === '/view.html') {
    if (req.method !== 'GET') return json({ error: 'method not allowed' }, 405, corsHeaders)
    const html = await manager.swarmViewHtml()
    if (html === null) return json({ error: 'view.html not found' }, 404, corsHeaders)
    return new Response(html, {
      status: 200,
      headers: {
        ...corsHeaders,
        'content-type': 'text/html; charset=utf-8',
        // 沙箱 iframe 仍会再包一层；这里再限制一次，避免被外部直接打开时联网
        'content-security-policy':
          "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; font-src data:; connect-src 'none'",
      },
    })
  }

  if (rest === '/frame') {
    if (req.method !== 'GET') return json({ error: 'method not allowed' }, 405, corsHeaders)
    const target = url.searchParams.get('path') ?? ''
    try {
      const frame = await manager.resolveSwarmFrame(target)
      return new Response(Bun.file(frame.abs), {
        status: 200,
        headers: {
          ...corsHeaders,
          'content-type': frame.contentType,
          'cache-control': 'private, max-age=60',
        },
      })
    } catch (err) {
      return json({ error: (err as Error).message }, 400, corsHeaders)
    }
  }

  return json({ error: 'not found' }, 404, corsHeaders)
}

function num(v: string | null): number | undefined {
  if (v === null || v === '') return undefined
  const n = Number(v)
  return Number.isFinite(n) ? n : undefined
}

function json(body: unknown, status: number, headers: Record<string, string>): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json', ...headers },
  })
}
