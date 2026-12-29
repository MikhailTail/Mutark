/**
 * 局域网 H5 热启停监听服务器（0.0.0.0:<fixedPort || 0>）
 *
 * 与主服务（127.0.0.1 随机端口）物理隔离：
 *   - 桌面端开启「同一 Wi-Fi」立即起监听；关闭立即停监听并断开全部局域网 WS；
 *   - 修改固定端口时热重绑，无需重启整个桌面应用；
 *   - 仅放行手机端所需业务路由，拒绝任何桌面控制面与危险系统配置路由。
 */

import type { Server, ServerWebSocket } from 'bun'
import { LanPairingError, type H5AccessService } from '../persist/h5Access.js'
import { extractClientMeta, type ClientMeta } from './deviceClientInfo.js'
import { parseResumeRequest, type ResumableSocketData } from './resumableStreams.js'
import { handleStaticH5Request } from './staticH5.js'

const ONLINE_IDLE_MS = 45_000
const MANUAL_SESSION_KEY = '__manual__'

export type LanSocketData = ResumableSocketData & {
  lastSeq: number
  accessKind: 'lan-h5'
  remoteDeviceId?: string
}

export interface DevicePresence {
  online: boolean
  activeConnections: number
  lastSeenAt: number | null
  ip: string | null
  os: string | null
}

/** 局域网 H5 允许访问的业务路由白名单（拒绝控制面/密钥同步/系统级危险端点） */
export function isLanBusinessPathAllowed(url: URL, method: string): boolean {
  const parts = url.pathname.split('/').filter(Boolean)
  if (parts[0] === 'ws') return parts.length === 2 && /^[a-zA-Z0-9_-]{1,128}$/.test(parts[1]!)
  if (parts[0] !== 'api') return false

  // 禁止局域网控制面与桌面专属管理端点（仅放行配对/会话校验端点）
  if (parts[1] === 'h5-access') {
    return (
      (parts.length === 3 && parts[2] === 'verify' && method === 'POST') ||
      (parts.length === 3 && parts[2] === 'session' && method === 'GET') ||
      (parts.length === 3 && parts[2] === 'pair' && method === 'POST') ||
      (parts.length === 3 && parts[2] === 'claim' && method === 'POST')
    )
  }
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
  private lastSeenAt = new Map<string, number>()
  private clientMeta = new Map<string, ClientMeta>()
  private rates = new Map<string, { start: number; count: number }>()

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
      terminateDeviceStreams?: (deviceId: string) => void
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
        idleTimeout: 960,
        sendPings: true,
        open(ws) {
          self.sockets.add(ws)
          self.touchPresence(ws.data.remoteDeviceId ?? MANUAL_SESSION_KEY)
          self.deps.websocket.open(ws)
        },
        message(ws, message) {
          self.touchPresence(ws.data.remoteDeviceId ?? MANUAL_SESSION_KEY)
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
    this.lastSeenAt.clear()
    this.clientMeta.clear()
    this.rates.clear()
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

  /** 撤销单台局域网已配对设备：立即断开其活跃 WS 并终结离线续传流 */
  disconnectDevice(deviceId: string): void {
    this.lastSeenAt.delete(deviceId)
    this.clientMeta.delete(deviceId)
    for (const ws of [...this.sockets]) {
      if (ws.data.remoteDeviceId === deviceId) {
        ws.data.terminal = true
        try { ws.close(1008, 'LAN device revoked') } catch { /* ignore */ }
        this.sockets.delete(ws)
      }
    }
    this.deps.terminateDeviceStreams?.(deviceId)
  }

  private touchPresence(key: string, meta?: ClientMeta): void {
    this.lastSeenAt.set(key, Date.now())
    if (meta && (meta.ip || meta.os)) {
      const prev = this.clientMeta.get(key)
      this.clientMeta.set(key, {
        ip: meta.ip ?? prev?.ip ?? null,
        // 已记录具体 iPadOS 提示时，不被后续普通请求里的 Macintosh UA 覆盖掉
        os: prev?.os && /^iPadOS\b/i.test(prev.os) && meta.os && /^macOS\b/i.test(meta.os)
          ? prev.os
          : (meta.os ?? prev?.os ?? null),
      })
    }
  }

  private rate(key: string, limit: number): boolean {
    const now = Date.now()
    const entry = this.rates.get(key)
    if (!entry || now - entry.start >= 60_000) {
      this.rates.set(key, { start: now, count: 1 })
      return true
    }
    entry.count++
    return entry.count <= limit
  }

  getDevicePresence(deviceId: string): DevicePresence {
    const now = Date.now()
    let activeConnections = 0
    for (const ws of this.sockets) {
      if ((ws.data.remoteDeviceId ?? MANUAL_SESSION_KEY) === deviceId) activeConnections++
    }
    const seen = this.lastSeenAt.get(deviceId) ?? null
    const meta = this.clientMeta.get(deviceId)
    const online = activeConnections > 0 || (seen !== null && now - seen < ONLINE_IDLE_MS)
    return {
      online,
      activeConnections,
      lastSeenAt: seen,
      ip: meta?.ip ?? null,
      os: meta?.os ?? null,
    }
  }

  getManualSessionPresence(): DevicePresence {
    return this.getDevicePresence(MANUAL_SESSION_KEY)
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

    const directIp = server.requestIP(req)?.address ?? null
    const reqMeta = extractClientMeta(req, directIp)

    if (url.pathname === '/api/h5-access/verify' && req.method === 'POST') {
      const token = bearerOrQueryToken(req, url)
      const auth = this.deps.h5Access.authenticateToken(token)
      if (!auth) {
        return withLanSecurityHeaders(
          Response.json({ error: 'Unauthorized', message: 'Invalid or missing H5 access token' }, { status: 401 }),
          cors.headers,
        )
      }
      this.touchPresence(auth.kind === 'device' ? auth.device.id : MANUAL_SESSION_KEY, reqMeta)
      return withLanSecurityHeaders(
        Response.json({
          ok: true,
          kind: auth.kind,
          ...(auth.kind === 'device' ? { deviceId: auth.device.id, deviceName: auth.device.name, expiresAt: auth.device.expiresAt } : {}),
        }),
        cors.headers,
      )
    }

    if (url.pathname === '/api/h5-access/session' && req.method === 'GET') {
      const token = bearerOrQueryToken(req, url)
      const auth = this.deps.h5Access.authenticateToken(token)
      if (!auth) {
        return withLanSecurityHeaders(Response.json({ authenticated: false }), cors.headers)
      }
      this.touchPresence(auth.kind === 'device' ? auth.device.id : MANUAL_SESSION_KEY, reqMeta)
      return withLanSecurityHeaders(
        Response.json(
          auth.kind === 'device'
            ? {
                authenticated: true,
                kind: 'device',
                deviceId: auth.device.id,
                deviceName: auth.device.name,
                expiresAt: auth.device.expiresAt,
              }
            : { authenticated: true, kind: 'master' },
        ),
        cors.headers,
      )
    }

    if (url.pathname === '/api/h5-access/pair' && req.method === 'POST') {
      if (!this.rate('lan-pair', 20)) {
        return withLanSecurityHeaders(Response.json({ error: '请求过于频繁，请稍后重试' }, { status: 429 }), cors.headers)
      }
      try {
        const text = await req.text()
        if (text.length > 4096) {
          return withLanSecurityHeaders(Response.json({ error: 'Request too large' }, { status: 400 }), cors.headers)
        }
        const body = (text ? JSON.parse(text) : {}) as Record<string, unknown>
        const pairMeta = extractClientMeta(req, directIp, { osHint: body.os })
        const result = this.deps.h5Access.requestPair(String(body.secret ?? ''), String(body.name ?? ''), pairMeta)
        return withLanSecurityHeaders(Response.json(result), cors.headers)
      } catch (err) {
        const status = err instanceof LanPairingError ? err.status : 400
        return withLanSecurityHeaders(Response.json({ error: (err as Error).message || '配对请求失败' }, { status }), cors.headers)
      }
    }

    if (url.pathname === '/api/h5-access/claim' && req.method === 'POST') {
      if (!this.rate('lan-claim', 180)) {
        return withLanSecurityHeaders(Response.json({ error: '请求过于频繁，请稍后重试' }, { status: 429 }), cors.headers)
      }
      try {
        const text = await req.text()
        if (text.length > 4096) {
          return withLanSecurityHeaders(Response.json({ error: 'Request too large' }, { status: 400 }), cors.headers)
        }
        const body = (text ? JSON.parse(text) : {}) as Record<string, unknown>
        const claimMeta = extractClientMeta(req, directIp, { osHint: body.os })
        const result = this.deps.h5Access.claimPair(String(body.id ?? ''), String(body.claimSecret ?? ''), claimMeta)
        if (result.status === 'approved') {
          this.touchPresence(result.deviceId, claimMeta)
        }
        return withLanSecurityHeaders(Response.json(result), cors.headers)
      } catch (err) {
        const status = err instanceof LanPairingError ? err.status : 400
        return withLanSecurityHeaders(Response.json({ error: (err as Error).message || '领取配对凭证失败' }, { status }), cors.headers)
      }
    }

    const first = url.pathname.split('/').filter(Boolean)[0] ?? ''
    if (first === 'api' || first === 'ws') {
      const previewOk =
        req.method === 'GET' &&
        url.pathname === '/api/fs/raw' &&
        this.deps.verifyPreviewToken(url.searchParams.get('previewToken') ?? '', url.searchParams.get('sessionId') ?? '')
      const token = bearerOrQueryToken(req, url)
      const auth = previewOk ? null : this.deps.h5Access.authenticateToken(token)
      if (!previewOk && !auth) {
        return withLanSecurityHeaders(
          Response.json({ error: 'Unauthorized', message: 'Invalid or missing H5 access token' }, { status: 401 }),
          cors.headers,
        )
      }
      if (auth) {
        this.touchPresence(auth.kind === 'device' ? auth.device.id : MANUAL_SESSION_KEY, reqMeta)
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
            ...(auth?.kind === 'device' ? { remoteDeviceId: auth.device.id } : {}),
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
