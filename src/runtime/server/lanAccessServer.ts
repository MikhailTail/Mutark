/**
 * 局域网 H5 热启停监听服务器（0.0.0.0:<fixedPort || 0>）
 *
 * 与主服务（127.0.0.1 随机端口）物理隔离：
 *   - 桌面端开启「同一 Wi-Fi」立即起监听；关闭立即停监听并断开全部局域网 WS；
 *   - 修改固定端口时热重绑，无需重启整个桌面应用；
 *   - 仅放行手机端所需业务路由，拒绝任何桌面控制面与危险系统配置路由。
 */

import type { Server, ServerWebSocket } from 'bun'
import type { H5AccessService } from '../persist/h5Access.js'
import { parseResumeRequest, type ResumableSocketData } from './resumableStreams.js'
import { handleStaticH5Request } from './staticH5.js'

export type LanSocketData = ResumableSocketData & {
  lastSeq: number
  accessKind: 'lan-h5'
}

/** 局域网 H5 允许访问的业务路由白名单（拒绝控制面/密钥同步/系统级危险端点） */
export function isLanBusinessPathAllowed(url: URL, method: string): boolean {
  const parts = url.pathname.split('/').filter(Boolean)
  if (parts[0] === 'ws') return parts.length === 2 && /^[a-zA-Z0-9_-]{1,128}$/.test(parts[1]!)
  if (parts[0] !== 'api') return false

  // 禁止局域网控制面与桌面专属管理端点
  if (parts[1] === 'h5-access') return parts.length === 3 && parts[2] === 'verify' && method === 'POST'
  if (parts[1] === 'public-access') return false
  if (parts[1] === 'storage' || parts[1] === 'settings' || parts[1] === 'mcp' || parts[1] === 'plugins') return false
  if (parts[1] === 'computer-use' || parts[1] === 'browser-use') return false

  // 供应商仅允许只读脱敏列表和预设
  if (parts[1] === 'providers') {
    return method === 'GET' && (parts.length === 2 || (parts.length === 3 && parts[2] === 'presets'))
  }

  // 会话、附件上传、文件只读浏览/预览、Swarm 快照、技能/Agent 只读目录、定时任务、语音、提示词优化
  if (parts[1] === 'sessions') return true
  if (parts[1] === 'uploads') return method === 'POST' && parts.length === 2
  if (parts[1] === 'fs') {
    if (parts[2] === 'preview-token') return method === 'POST' && parts.length === 3
    return method === 'GET' && parts.length === 3 && ['tree', 'file', 'search', 'raw', 'browse'].includes(parts[2]!)
  }
  if (parts[1] === 'trajectory') return method === 'GET' && parts.length === 2
  if (parts[1] === 'swarm') return method === 'GET'
  if (parts[1] === 'skills') return method === 'GET'
  if (parts[1] === 'agents') return method === 'GET'
  if (parts[1] === 'scheduled-tasks') return ['GET', 'POST', 'PUT', 'PATCH', 'DELETE'].includes(method)
  if (parts[1] === 'voice') {
    return (
      (method === 'GET' && (parts[2] === 'catalog' || parts[2] === 'status')) ||
      (method === 'POST' && parts[2] === 'transcribe')
    )
  }
  if (parts[1] === 'prompt-optimize') return method === 'POST' && parts.length === 2
  if (parts[1] === 'memory') return method === 'GET'

  return false
}

function bearerOrQueryToken(req: Request, url: URL): string | null {
  const auth = req.headers.get('authorization') ?? ''
  const m = auth.match(/^Bearer\s+(.+)$/i)
  if (m?.[1]) return m[1].trim()
  const q = url.searchParams.get('token')
  return q ? q.trim() : null
}

function withLanSecurityHeaders(res: Response, corsHeaders: Record<string, string>): Response {
  const headers = new Headers(res.headers)
  for (const [k, v] of Object.entries(corsHeaders)) headers.set(k, v)
  if (!headers.has('Cache-Control')) headers.set('Cache-Control', 'no-store')
  headers.set('X-Content-Type-Options', 'nosniff')
  headers.set('Referrer-Policy', 'no-referrer')
  return new Response(res.body, { status: res.status, statusText: res.statusText, headers })
}

export class LanAccessServer {
  private server: Server<LanSocketData> | null = null
  private sockets = new Set<ServerWebSocket<LanSocketData>>()
  private boundPort: number | null = null

  constructor(
    private deps: {
      h5Access: H5AccessService
      handleBusinessRequest: (
        req: Request,
        url: URL,
        corsHeaders: Record<string, string>,
        ctx: { accessKind: 'lan-h5' },
      ) => Promise<Response>
      websocket: {
        open(ws: ServerWebSocket<LanSocketData>): void
        message(ws: ServerWebSocket<LanSocketData>, message: string | Buffer): void | Promise<void>
        close(ws: ServerWebSocket<LanSocketData>, code: number, reason: string): void
        drain?(ws: ServerWebSocket<LanSocketData>): void
      }
      verifyPreviewToken: (token: string, sessionId: string) => boolean
      staticDistDir?: string
      hostname?: string
    },
  ) {}

  get activePort(): number | null {
    return this.boundPort
  }

  get listening(): boolean {
    return this.server !== null
  }

  /** 启动或按目标端口重绑局域网监听 */
  start(port?: number | null): number {
    const targetPort = typeof port === 'number' && port >= 1024 && port <= 65535 ? port : 0
    if (this.server && (targetPort === 0 || this.boundPort === targetPort)) {
      return this.boundPort!
    }
    const prev = this.server
    const prevPort = this.boundPort
    if (prev && targetPort !== 0 && prevPort !== targetPort) {
      this.stop()
    }
    const host = this.deps.hostname ?? '0.0.0.0'
    const self = this
    const srv = Bun.serve<LanSocketData>({
      hostname: host,
      port: targetPort,
      idleTimeout: 0,
      maxRequestBodySize: 55 * 1024 * 1024,
      fetch: (req, server) => self.handleFetch(req, server),
      websocket: {
        maxPayloadLength: 16 * 1024 * 1024,
        open(ws) {
          self.sockets.add(ws)
          self.deps.websocket.open(ws)
        },
        message(ws, message) {
          return self.deps.websocket.message(ws, message)
        },
        close(ws, code, reason) {
          self.sockets.delete(ws)
          self.deps.websocket.close(ws, code, reason)
        },
        drain(ws) {
          self.deps.websocket.drain?.(ws)
        },
      },
    })
    this.server = srv
    this.boundPort = srv.port ?? targetPort
    return this.boundPort
  }

  /** 关闭局域网监听并立即断开所有已连接局域网客户端 */
  stop(): void {
    const srv = this.server
    this.server = null
    this.boundPort = null
    this.disconnectAllSockets(1012, 'LAN H5 access disabled')
    try { srv?.stop(true) } catch { /* ignore */ }
  }

  /** 轮换令牌时立即踢掉旧令牌建立的局域网 WS */
  disconnectAllSockets(code = 1008, reason = 'H5 token regenerated'): void {
    for (const ws of [...this.sockets]) {
      ws.data.terminal = true
      try { ws.close(code, reason) } catch { /* ignore */ }
    }
    this.sockets.clear()
  }

  private buildCorsHeaders(req: Request, url: URL): { allowed: boolean; headers: Record<string, string> } {
    const origin = req.headers.get('origin')
    const headers: Record<string, string> = {
      'Access-Control-Allow-Methods': 'GET, POST, PUT, PATCH, DELETE, OPTIONS',
      'Access-Control-Allow-Headers': 'content-type, authorization',
      'Access-Control-Max-Age': '86400',
      Vary: 'Origin',
    }
    if (!origin) return { allowed: true, headers }
    if (origin.toLowerCase() === 'null') return { allowed: false, headers }
    if (origin === url.origin) {
      headers['Access-Control-Allow-Origin'] = origin
      return { allowed: true, headers }
    }
    const allowedList = this.deps.h5Access.getAllowedOrigins()
    if (allowedList.includes(origin)) {
      headers['Access-Control-Allow-Origin'] = origin
      return { allowed: true, headers }
    }
    return { allowed: false, headers }
  }

  private async handleFetch(req: Request, server: Server<LanSocketData>): Promise<Response | undefined> {
    const url = new URL(req.url)
    const cors = this.buildCorsHeaders(req, url)

    if (req.method === 'OPTIONS') {
      return new Response(null, { status: cors.allowed ? 204 : 403, headers: cors.headers })
    }
    if (!cors.allowed) {
      return withLanSecurityHeaders(Response.json({ error: 'CORS origin not allowed' }, { status: 403 }), cors.headers)
    }

    if (url.pathname === '/health' && req.method === 'GET') {
      return withLanSecurityHeaders(Response.json({ ok: true, status: 'ok' }), cors.headers)
    }

    if (url.pathname === '/api/h5-access/verify' && req.method === 'POST') {
      const token = bearerOrQueryToken(req, url)
      if (!this.deps.h5Access.validateToken(token)) {
        return withLanSecurityHeaders(
          Response.json({ error: 'Unauthorized', message: 'Invalid or missing H5 access token' }, { status: 401 }),
          cors.headers,
        )
      }
      return withLanSecurityHeaders(Response.json({ ok: true }), cors.headers)
    }

    const first = url.pathname.split('/').filter(Boolean)[0] ?? ''
    if (first === 'api' || first === 'ws') {
      const previewOk =
        req.method === 'GET' &&
        url.pathname === '/api/fs/raw' &&
        this.deps.verifyPreviewToken(url.searchParams.get('previewToken') ?? '', url.searchParams.get('sessionId') ?? '')
      const token = bearerOrQueryToken(req, url)
      if (!previewOk && !this.deps.h5Access.validateToken(token)) {
        return withLanSecurityHeaders(
          Response.json({ error: 'Unauthorized', message: 'Invalid or missing H5 access token' }, { status: 401 }),
          cors.headers,
        )
      }
      if (!isLanBusinessPathAllowed(url, req.method)) {
        return withLanSecurityHeaders(
          Response.json({ error: 'Forbidden', message: '该能力仅限在电脑桌面端使用' }, { status: 403 }),
          cors.headers,
        )
      }
      if (first === 'ws') {
        const wsOrigin = req.headers.get('origin')
        if (wsOrigin && wsOrigin.toLowerCase() === 'null') {
          return withLanSecurityHeaders(Response.json({ error: 'Forbidden origin' }, { status: 403 }), cors.headers)
        }
        const rawSid = url.pathname.split('/')[2] ?? ''
        let sessionId = ''
        try { sessionId = decodeURIComponent(rawSid) } catch { sessionId = '' }
        if (!/^[a-zA-Z0-9_-]{1,128}$/.test(sessionId)) {
          return withLanSecurityHeaders(new Response('invalid sessionId', { status: 400 }), cors.headers)
        }
        const lastSeq = Number(url.searchParams.get('lastSeq') ?? 0)
        const resume = parseResumeRequest(url.searchParams)
        const ok = server.upgrade(req, {
          data: {
            sessionId,
            lastSeq: Number.isFinite(lastSeq) ? lastSeq : 0,
            ...(resume ? { resume } : {}),
            accessKind: 'lan-h5',
          },
        })
        return ok ? undefined : withLanSecurityHeaders(new Response('upgrade failed', { status: 400 }), cors.headers)
      }
      const res = await this.deps.handleBusinessRequest(req, url, cors.headers, { accessKind: 'lan-h5' })
      return withLanSecurityHeaders(res, cors.headers)
    }

    const staticRes = await handleStaticH5Request(req, url, this.deps.staticDistDir)
    if (staticRes) return withLanSecurityHeaders(staticRes, cors.headers)
    return withLanSecurityHeaders(new Response('Not found', { status: 404 }), cors.headers)
  }
}
