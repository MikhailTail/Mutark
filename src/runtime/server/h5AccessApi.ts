/**
 * 局域网 H5 访问控制面 HTTP API（仅限本地桌面端主服务调用，/verify 允许持有效 H5 令牌调用）
 */

import type { H5AccessService } from '../persist/h5Access.js'
import type { LanAccessServer } from './lanAccessServer.js'

function json(data: unknown, status = 200, corsHeaders: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'content-type': 'application/json', ...corsHeaders },
  })
}

export async function handleH5AccessHttp(
  req: Request,
  url: URL,
  corsHeaders: Record<string, string>,
  h5Access: H5AccessService,
  lanServer: LanAccessServer,
): Promise<Response | null> {
  if (url.pathname !== '/api/h5-access' && !url.pathname.startsWith('/api/h5-access/')) {
    return null
  }
  const sub = url.pathname.slice('/api/h5-access'.length).replace(/^\/+/, '')

  try {
    if (sub === '' && req.method === 'GET') {
      const port = lanServer.activePort
      return json(
        {
          settings: h5Access.getSettings(port),
          diagnostics: h5Access.getDiagnostics(port, lanServer.listening),
        },
        200,
        corsHeaders,
      )
    }

    if (sub === '' && req.method === 'PUT') {
      const body = (await req.json()) as Record<string, unknown>
      if (!body || typeof body !== 'object' || Array.isArray(body)) {
        return json({ error: '无效的 JSON 请求体' }, 400, corsHeaders)
      }
      const prev = h5Access.getSettings(lanServer.activePort)
      const updated = h5Access.updateSettings(
        {
          allowedOrigins: body.allowedOrigins as string[] | undefined,
          publicBaseUrl: body.publicBaseUrl as string | null | undefined,
          fixedPort: body.fixedPort as number | null | undefined,
          disconnectGraceSeconds: body.disconnectGraceSeconds as number | null | undefined,
        },
        lanServer.activePort,
      )
      // 若局域网正在监听且固定端口改变，热重绑到新端口
      if (updated.enabled && updated.fixedPort !== prev.fixedPort) {
        try {
          lanServer.start(updated.fixedPort)
        } catch (err) {
          // 端口被占时回滚 fixedPort 并明确告知用户
          h5Access.updateSettings({ fixedPort: prev.fixedPort }, lanServer.activePort)
          return json(
            { error: `无法绑定端口 ${updated.fixedPort ?? '自动'}：${(err as Error).message}` },
            409,
            corsHeaders,
          )
        }
      }
      const port = lanServer.activePort
      return json(
        {
          settings: h5Access.getSettings(port),
          diagnostics: h5Access.getDiagnostics(port, lanServer.listening),
        },
        200,
        corsHeaders,
      )
    }

    if (sub === 'enable' && req.method === 'POST') {
      const before = h5Access.getSettings(lanServer.activePort)
      let activePort = lanServer.activePort
      try {
        activePort = lanServer.start(before.fixedPort)
      } catch (err) {
        return json(
          { error: `局域网监听启动失败（端口 ${before.fixedPort ?? '自动'}）：${(err as Error).message}` },
          409,
          corsHeaders,
        )
      }
      const result = h5Access.enable(activePort)
      return json(
        {
          ...result,
          diagnostics: h5Access.getDiagnostics(lanServer.activePort, lanServer.listening),
        },
        200,
        corsHeaders,
      )
    }

    if (sub === 'disable' && req.method === 'POST') {
      lanServer.stop()
      const settings = h5Access.disable(null)
      return json(
        {
          settings,
          diagnostics: h5Access.getDiagnostics(null, false),
        },
        200,
        corsHeaders,
      )
    }

    if (sub === 'regenerate' && req.method === 'POST') {
      const before = h5Access.getSettings(lanServer.activePort)
      lanServer.disconnectAllSockets(1008, 'H5 token regenerated')
      let activePort = lanServer.activePort
      if (!lanServer.listening) {
        activePort = lanServer.start(before.fixedPort)
      }
      const result = h5Access.regenerateToken(activePort)
      return json(
        {
          ...result,
          diagnostics: h5Access.getDiagnostics(lanServer.activePort, lanServer.listening),
        },
        200,
        corsHeaders,
      )
    }

    if (sub === 'verify' && req.method === 'POST') {
      const auth = req.headers.get('authorization') ?? ''
      const m = auth.match(/^Bearer\s+(.+)$/i)
      const ok = h5Access.validateToken(m?.[1]?.trim())
      if (!ok) return json({ error: 'Invalid or missing H5 access token' }, 401, corsHeaders)
      return json({ ok: true }, 200, corsHeaders)
    }

    return json({ error: `Unknown h5-access endpoint: ${sub}` }, 404, corsHeaders)
  } catch (err) {
    return json({ error: (err as Error).message || '请求失败' }, 400, corsHeaders)
  }
}
