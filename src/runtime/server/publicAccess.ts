/**
 * 独立受限公网网关 —— 移植自 cc-haha src/server/publicAccess.ts
 *
 * 安全架构：
 *   - 独立监听 `127.0.0.1:<localPort>`（默认 17463），仅供 cloudflared 映射，永不映射主服务端口；
 *   - 默认拒绝白名单 `isPublicBusinessPathAllowed`：手机端只可访问会话/审批/脱敏模型/只读文件/Swarm/定时任务，
 *     严禁访问 API Key 同步、控制面、MCP、插件、存储路径、操作电脑等桌面专属能力；
 *   - 5 分钟一次性配对码 → 手机提交配对申请 → 桌面人工批准 → 浏览器获发 30 天 `__Host-mutark-remote`
 *     HttpOnly Secure SameSite=Strict Cookie（同时预留 `native_` Bearer 协议）；
 *   - 设备撤销 / 过期 / 关闭入口时立即断开该设备全部 WS 并终结其离线可续传流；
 *   - 严格校验 `Origin`、`Sec-Fetch-Site`、限流与连接数上限。
 */

import { createHash, createHmac, randomBytes, timingSafeEqual } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import type { Server, ServerWebSocket } from 'bun'
import { extractClientMeta, type ClientMeta } from './deviceClientInfo.js'
import { parseResumeRequest, type ResumableSocketData } from './resumableStreams.js'
import { handleStaticH5Request } from './staticH5.js'

const PREFIX = '/api/public-access'
const COOKIE = '__Host-mutark-remote'
const NATIVE_TOKEN_PREFIX = 'native_'
const WS_TICKET_PREFIX = 'wst_'
const PAIR_TTL_MS = 5 * 60_000
const WS_TICKET_TTL_MS = 30_000
const SESSION_TTL_MS = 30 * 24 * 60 * 60_000
const ONLINE_IDLE_MS = 45_000

const sha256Hex = (value: string) => createHash('sha256').update(value).digest('hex')
const randomSecret = () => randomBytes(32).toString('base64url')

function safeHexEqual(a: string, b: string): boolean {
  const ab = Buffer.from(a, 'utf8')
  const bb = Buffer.from(b, 'utf8')
  if (ab.length !== bb.length) {
    timingSafeEqual(bb, bb)
    return false
  }
  return timingSafeEqual(ab, bb)
}

export interface PairedDevice {
  id: string
  name: string
  createdAt: number
  expiresAt: number
  tokenHash: string
  os?: string
  lastIp?: string
}

interface PendingPair {
  id: string
  name: string
  expiresAt: number
  claimHash: string
  status: 'pending' | 'approved' | 'rejected'
  clientType: 'browser' | 'native'
  os: string | null
  ip: string | null
}

interface StoredDevices {
  version: number
  devices: PairedDevice[]
  lastPublicUrl?: string
}

export type RemoteSocketData = ResumableSocketData & {
  lastSeq: number
  remoteDeviceId: string
  accessKind: 'remote-gateway'
}

export const deviceMac = (tokenHash: string, message: string) =>
  createHmac('sha256', tokenHash).update(message).digest('base64url')

function migrateDeviceStore(value: unknown): StoredDevices {
  const old = value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {}
  if (typeof old.version === 'number' && old.version > 1) {
    throw new Error('Unsupported remote device store version')
  }
  const devices = Array.isArray(old.devices)
    ? old.devices.flatMap((item): PairedDevice[] => {
        if (!item || typeof item !== 'object') return []
        const d = item as PairedDevice
        if (
          typeof d.id !== 'string' ||
          typeof d.name !== 'string' ||
          !Number.isFinite(d.createdAt) ||
          !Number.isFinite(d.expiresAt) ||
          !/^[a-f0-9]{64}$/.test(d.tokenHash)
        ) {
          return []
        }
        return [
          {
            id: d.id,
            name: d.name,
            createdAt: d.createdAt,
            expiresAt: d.expiresAt,
            tokenHash: d.tokenHash,
            ...(typeof d.os === 'string' && d.os ? { os: d.os } : {}),
            ...(typeof d.lastIp === 'string' && d.lastIp ? { lastIp: d.lastIp } : {}),
          },
        ]
      })
    : []
  return {
    version: 1,
    devices,
    ...(typeof old.lastPublicUrl === 'string' ? { lastPublicUrl: old.lastPublicUrl } : {}),
  }
}

/** 公网受限网关默认拒绝白名单（仅开放手机浏览器值守必需的业务路径） */
export function isPublicBusinessPathAllowed(url: URL, method: string): boolean {
  const parts = url.pathname.split('/').filter(Boolean)
  if (parts[0] === 'ws') return parts.length === 2 && /^[a-zA-Z0-9_-]{1,128}$/.test(parts[1]!)
  if (parts[0] !== 'api') return false

  // 会话核心 CRUD、恢复、fork、导出、活性聚合
  if (parts[1] === 'sessions') return true
  // 附件流式上传
  if (parts[1] === 'uploads') return method === 'POST' && parts.length === 2
  // 脱敏供应商目录与只读预设（绝不放行 sync/test/models）
  if (parts[1] === 'providers') {
    return method === 'GET' && (parts.length === 2 || (parts.length === 3 && parts[2] === 'presets'))
  }
  // 工作区只读文件树、预览、搜索、目录浏览与预览子令牌
  if (parts[1] === 'fs') {
    if (parts[2] === 'preview-token') return method === 'POST' && parts.length === 3
    return method === 'GET' && parts.length === 3 && ['tree', 'file', 'search', 'raw', 'browse'].includes(parts[2]!)
  }
  if (parts[1] === 'trajectory') return method === 'GET' && parts.length === 2
  // Swarm 只读快照与回放
  if (parts[1] === 'swarm') return method === 'GET'
  // 技能 / Agents 只读目录（供 @ 引用与 / 命令补全）
  if (parts[1] === 'skills') return method === 'GET'
  if (parts[1] === 'agents') return method === 'GET'
  // 定时任务管理
  if (parts[1] === 'scheduled-tasks') return ['GET', 'POST', 'PUT', 'PATCH', 'DELETE'].includes(method)
  // 语音识别（复用电脑已就绪引擎；模型下载与删除保留在桌面端）
  if (parts[1] === 'voice') {
    return (
      (method === 'GET' && (parts[2] === 'catalog' || parts[2] === 'status')) ||
      (method === 'POST' && parts[2] === 'transcribe')
    )
  }
  // 提示词优化
  if (parts[1] === 'prompt-optimize') return method === 'POST' && parts.length === 2

  return false
}

function secure(response: Response): Response {
  const headers = new Headers(response.headers)
  if (!headers.has('Cache-Control')) headers.set('Cache-Control', 'no-store')
  headers.set('Referrer-Policy', 'no-referrer')
  headers.set('X-Content-Type-Options', 'nosniff')
  headers.set('X-Frame-Options', 'DENY')
  headers.set('Content-Security-Policy', "frame-ancestors 'none'; object-src 'none'; base-uri 'self'")
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  })
}

const jsonRes = (value: unknown, status = 200) => secure(Response.json(value, { status }))

export interface PublicAccessDeps {
  handleBusinessRequest: (
    req: Request,
    url: URL,
    corsHeaders: Record<string, string>,
    ctx: { accessKind: 'remote-gateway'; remoteDeviceId: string },
  ) => Promise<Response>
  websocket: {
    open(ws: ServerWebSocket<RemoteSocketData>): void
    message(ws: ServerWebSocket<RemoteSocketData>, message: string | Buffer): void | Promise<void>
    close(ws: ServerWebSocket<RemoteSocketData>, code: number, reason: string): void
    drain?(ws: ServerWebSocket<RemoteSocketData>): void
  }
  terminateDeviceStreams?: (deviceId: string) => void
  verifyPreviewToken: (token: string, sessionId: string) => boolean
  resolveProxy: () => Promise<{ proxyUrl: string | null }>
  verifyGateway: (origin: string, gatewayId: string) => Promise<boolean>
  verifyGatewayDetailed?: (origin: string, gatewayId: string) => Promise<{ ok: boolean; inconclusive: boolean }>
  storePath?: string
  staticDistDir?: string
  now?: () => number
}

export class PublicAccessServer {
  private server: Server<RemoteSocketData> | null = null
  private publicUrl: string | null = null
  private verifiedPublicUrl: string | null = null
  private gatewayId: string | null = null
  private stored: StoredDevices = { version: 1, devices: [] }
  private loaded = false
  private pairing: { hash: string; expiresAt: number } | null = null
  private pending = new Map<string, PendingPair>()
  private wsTickets = new Map<string, { deviceId: string; sessionId: string | null; expiresAt: number }>()
  private sockets = new Set<ServerWebSocket<RemoteSocketData>>()
  private lastSeenAt = new Map<string, number>()
  private clientMeta = new Map<string, ClientMeta>()
  private timer: ReturnType<typeof setInterval> | null = null
  private rates = new Map<string, { start: number; count: number }>()
  private readonly now: () => number
  private readonly storePath: string

  constructor(private deps: PublicAccessDeps) {
    this.now = deps.now ?? Date.now
    this.storePath = deps.storePath ?? path.join(os.homedir(), '.mutark', 'public-access-devices.json')
  }

  private load() {
    if (this.loaded) return
    let raw: unknown = {}
    if (existsSync(this.storePath)) {
      raw = JSON.parse(readFileSync(this.storePath, 'utf-8'))
    }
    this.stored = migrateDeviceStore(raw)
    this.persist()
    this.loaded = true
  }

  private persist() {
    mkdirSync(path.dirname(this.storePath), { recursive: true })
    const tmp = `${this.storePath}.${randomSecret()}.tmp`
    try {
      writeFileSync(tmp, JSON.stringify(this.stored, null, 2) + '\n', { encoding: 'utf-8', mode: 0o600 })
      renameSync(tmp, this.storePath)
    } finally {
      try { rmSync(tmp, { force: true }) } catch { /* ignore */ }
    }
  }

  status() {
    this.prune()
    const now = this.now()
    return {
      enabled: this.server !== null,
      port: this.server?.port ?? null,
      publicUrl: this.publicUrl,
      gatewayId: this.gatewayId,
      pending: [...this.pending.values()]
        .filter(p => p.status === 'pending')
        .map(({ id, name, os, ip }) => ({ id, name, os, ip })),
      devices: this.stored.devices.map(({ id, name, createdAt, expiresAt, os: storedOs, lastIp }) => {
        let activeConnections = 0
        for (const ws of this.sockets) {
          if (ws.data.remoteDeviceId === id) activeConnections++
        }
        const seen = this.lastSeenAt.get(id) ?? null
        const liveMeta = this.clientMeta.get(id)
        const online = this.server !== null && (activeConnections > 0 || (seen !== null && now - seen < ONLINE_IDLE_MS))
        const os =
          storedOs && /^iPadOS\b/i.test(storedOs) && liveMeta?.os && /^macOS\b/i.test(liveMeta.os)
            ? storedOs
            : (liveMeta?.os ?? storedOs ?? null)
        return {
          id,
          name,
          createdAt,
          expiresAt,
          ip: liveMeta?.ip ?? lastIp ?? null,
          os,
          online,
          activeConnections,
          lastSeenAt: seen,
        }
      }),
    }
  }

  private prune() {
    const now = this.now()
    for (const [k, r] of this.rates) if (now - r.start >= 60_000) this.rates.delete(k)
    for (const [id, p] of this.pending) if (p.expiresAt <= now) this.pending.delete(id)
    for (const [h, t] of this.wsTickets) if (t.expiresAt <= now) this.wsTickets.delete(h)
    const before = this.stored.devices
    this.stored.devices = before.filter(d => d.expiresAt > now)
    for (const d of before) {
      if (!this.stored.devices.includes(d)) {
        this.lastSeenAt.delete(d.id)
        this.clientMeta.delete(d.id)
        this.revokeDeviceTickets(d.id)
        this.deps.terminateDeviceStreams?.(d.id)
      }
    }
    for (const ws of [...this.sockets]) {
      if (!this.authorizedDevice(ws.data.remoteDeviceId)) {
        this.closeTerminal(ws, 1008, 'Remote access revoked')
      }
    }
  }

  private revokeDeviceTickets(deviceId: string) {
    for (const [h, t] of this.wsTickets) {
      if (t.deviceId === deviceId) this.wsTickets.delete(h)
    }
  }

  private issueWsTicket(deviceId: string, sessionId: string | null): { ticket: string; expiresAt: number } {
    const now = this.now()
    for (const [h, t] of this.wsTickets) if (t.expiresAt <= now) this.wsTickets.delete(h)
    while (this.wsTickets.size >= 64) {
      const oldestKey = this.wsTickets.keys().next().value
      if (!oldestKey) break
      this.wsTickets.delete(oldestKey)
    }
    const ticket = `${WS_TICKET_PREFIX}${randomSecret()}`
    const expiresAt = now + WS_TICKET_TTL_MS
    this.wsTickets.set(sha256Hex(ticket), { deviceId, sessionId, expiresAt })
    return { ticket, expiresAt }
  }

  private discardWsTicket(ticket: string | null | undefined) {
    if (!ticket || !ticket.startsWith(WS_TICKET_PREFIX) || ticket.length > 128) return
    this.wsTickets.delete(sha256Hex(ticket))
  }

  private consumeWsTicket(ticket: string, sessionId: string, meta?: ClientMeta): PairedDevice | undefined {
    if (!this.server || !ticket.startsWith(WS_TICKET_PREFIX) || ticket.length > 128) return undefined
    const h = sha256Hex(ticket)
    const entry = this.wsTickets.get(h)
    if (!entry) return undefined
    // 一次性票据：命中即原子销毁，绝不二次复用
    this.wsTickets.delete(h)
    const now = this.now()
    if (entry.expiresAt <= now) return undefined
    if (entry.sessionId && entry.sessionId !== sessionId) return undefined
    const matched = this.stored.devices.find(d => d.id === entry.deviceId && d.expiresAt > now)
    if (matched) {
      this.lastSeenAt.set(matched.id, now)
      if (meta) this.recordClientMeta(matched.id, meta)
    }
    return matched
  }

  private closeTerminal(ws: ServerWebSocket<RemoteSocketData>, code: number, reason: string) {
    ws.data.terminal = true
    try { ws.close(code, reason) } catch { /* ignore */ }
  }

  private terminateAllStreams() {
    for (const d of this.stored.devices) this.deps.terminateDeviceStreams?.(d.id)
  }

  private authorizedDevice(id: string): boolean {
    return this.server !== null && this.stored.devices.some(d => d.id === id && d.expiresAt > this.now())
  }

  private recordClientMeta(deviceId: string, meta: ClientMeta) {
    if (!meta.ip && !meta.os) return
    const prev = this.clientMeta.get(deviceId)
    this.clientMeta.set(deviceId, {
      ip: meta.ip ?? prev?.ip ?? null,
      os: prev?.os && /^iPadOS\b/i.test(prev.os) && meta.os && /^macOS\b/i.test(meta.os)
        ? prev.os
        : (meta.os ?? prev?.os ?? null),
    })
  }

  private deviceFor(req: Request, meta?: ClientMeta): PairedDevice | undefined {
    const authorization = req.headers.get('Authorization')
    // 原生凭据必须显式以 Bearer native_ 提交；无 Authorization 时才读 HttpOnly Cookie
    const token =
      authorization !== null
        ? /^Bearer (native_[A-Za-z0-9_-]{43})$/i.exec(authorization)?.[1]
        : req.headers
            .get('Cookie')
            ?.split(';')
            .map(s => s.trim())
            .find(s => s.startsWith(`${COOKIE}=`))
            ?.slice(COOKIE.length + 1)
    if (authorization === null && /^native_[A-Za-z0-9_-]{43}$/.test(token ?? '')) return undefined
    if (!token || token.length > 128 || !this.server) return undefined
    const h = sha256Hex(token)
    const now = this.now()
    const matched = this.stored.devices.find(d => d.expiresAt > now && safeHexEqual(d.tokenHash, h))
    if (matched) {
      this.lastSeenAt.set(matched.id, now)
      if (meta) this.recordClientMeta(matched.id, meta)
    }
    return matched
  }

  private rate(key: string, limit: number): boolean {
    const now = this.now()
    const current = this.rates.get(key)
    if (!current || now - current.start >= 60_000) {
      this.rates.set(key, { start: now, count: 1 })
      return true
    }
    return ++current.count <= limit
  }

  setOrigin(value: unknown) {
    if (typeof value !== 'string') throw new Error('HTTPS origin required')
    const url = new URL(value)
    if (url.protocol !== 'https:' || url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
      throw new Error('HTTPS origin required')
    }
    if (this.publicUrl && this.publicUrl !== url.origin) {
      this.pending.clear()
      this.wsTickets.clear()
      this.pairing = null
      for (const ws of [...this.sockets]) this.closeTerminal(ws, 1008, 'Remote origin changed')
      this.terminateAllStreams()
    }
    if (this.verifiedPublicUrl !== url.origin) this.verifiedPublicUrl = null
    this.publicUrl = url.origin
  }

  private confirmOriginVerified(origin: string) {
    this.verifiedPublicUrl = origin
    this.load()
    if (this.stored.lastPublicUrl === origin) return
    this.stored.lastPublicUrl = origin
    this.persist()
  }

  enable(publicUrl?: string, port?: number) {
    if (port !== undefined && (!Number.isInteger(port) || port < 1024 || port > 65535)) {
      throw new Error('Invalid remote listener port')
    }
    if (this.server && port !== undefined && this.server.port !== port) {
      throw new Error('Remote listener already uses another port')
    }
    this.load()
    if (publicUrl !== undefined) this.setOrigin(publicUrl)
    if (this.server) return this.status()

    this.gatewayId = randomSecret()
    const self = this
    this.server = Bun.serve<RemoteSocketData>({
      hostname: '127.0.0.1',
      port: port ?? 0,
      idleTimeout: 0,
      maxRequestBodySize: 55 * 1024 * 1024,
      fetch: (req, srv) => self.fetch(req, srv),
      websocket: {
        maxPayloadLength: 16 * 1024 * 1024,
        idleTimeout: 960,
        sendPings: true,
        open(ws) {
          if (!self.authorizedDevice(ws.data.remoteDeviceId)) {
            ws.close(1008, 'Remote access revoked')
            return
          }
          // 同一设备弱网重连时旧的半开 TCP 连接可能尚未触发 close；优先淘汰该设备最旧连接，绝不锁死新连接
          const sameDeviceSockets = [...self.sockets].filter(s => s.data.remoteDeviceId === ws.data.remoteDeviceId)
          while (sameDeviceSockets.length >= 8) {
            const oldest = sameDeviceSockets.shift()!
            self.sockets.delete(oldest)
            try { oldest.close(4000, 'Superseded by newer connection') } catch { /* ignore */ }
          }
          if (self.sockets.size >= 64) {
            ws.close(1008, 'Remote connection limit')
            return
          }
          self.sockets.add(ws)
          self.lastSeenAt.set(ws.data.remoteDeviceId, self.now())
          self.deps.websocket.open(ws)
        },
        message(ws, message) {
          if (!self.authorizedDevice(ws.data.remoteDeviceId)) {
            self.closeTerminal(ws, 1008, 'Remote access revoked')
            return
          }
          self.lastSeenAt.set(ws.data.remoteDeviceId, self.now())
          if (!self.rate(`ws:${ws.data.remoteDeviceId}`, 600)) {
            ws.close(1008, 'Remote rate limit')
            return
          }
          return self.deps.websocket.message(ws, message)
        },
        close(ws, code, reason) {
          if (self.sockets.delete(ws)) self.deps.websocket.close(ws, code, reason)
        },
        drain(ws) {
          self.deps.websocket.drain?.(ws)
        },
      },
    })
    this.timer = setInterval(() => this.prune(), 10_000)
    this.timer.unref?.()
    return this.status()
  }

  disable(options: { restart?: boolean } = {}) {
    const listener = this.server
    this.server = null
    this.publicUrl = null
    this.verifiedPublicUrl = null
    this.gatewayId = null
    this.pairing = null
    this.pending.clear()
    this.wsTickets.clear()
    this.rates.clear()
    if (this.timer) clearInterval(this.timer)
    this.timer = null
    for (const ws of [...this.sockets]) {
      if (options.restart) {
        try { ws.close(1012, 'Remote access restarting') } catch { /* ignore */ }
      } else {
        this.closeTerminal(ws, 1012, 'Remote access disabled')
      }
    }
    this.sockets.clear()
    if (!options.restart) {
      this.lastSeenAt.clear()
      this.clientMeta.clear()
      this.terminateAllStreams()
    }
    try { listener?.stop(true) } catch { /* ignore */ }
    return this.status()
  }

  /** 控制面（仅限主服务已通过本地 MUTARK_TOKEN 鉴权后路由进入） */
  async control(request: Request, corsHeaders: Record<string, string> = {}): Promise<Response> {
    const respond = (data: unknown, status = 200) =>
      new Response(JSON.stringify(data), {
        status,
        headers: { 'content-type': 'application/json', 'cache-control': 'no-store', ...corsHeaders },
      })
    try {
      this.load()
      const route = new URL(request.url).pathname.split('/').filter(Boolean).slice(2).join('/')
      if ((route === 'status' || route === '') && request.method === 'GET') {
        return respond(this.status())
      }
      if (route === 'network' && request.method === 'GET') {
        try {
          return respond(await this.deps.resolveProxy())
        } catch {
          return respond({ error: 'Network proxy unavailable', code: 'proxy' }, 503)
        }
      }
      const input = request.method === 'GET' ? {} : await this.readInput(request)
      if (route === 'enable' && request.method === 'POST') {
        if (input.publicUrl !== undefined && typeof input.publicUrl !== 'string') throw new Error('HTTPS origin required')
        if (input.port !== undefined && typeof input.port !== 'number') throw new Error('Invalid remote listener port')
        return respond(this.enable(input.publicUrl as string | undefined, input.port as number | undefined))
      }
      if (route === 'origin' && request.method === 'PUT') {
        this.setOrigin(input.publicUrl)
        return respond(this.status())
      }
      if (route === 'verify' && request.method === 'POST') {
        if (!this.server || !this.publicUrl || !this.gatewayId) return respond({ ok: false, inconclusive: false })
        const origin = this.publicUrl
        const gatewayId = this.gatewayId
        // 后台健康巡检：只要网关当前存在活跃手机 WS 或近 2 分钟有已鉴权流量，直接说明隧道畅通，避免本机外发探测超时误杀正在使用的隧道
        if (input.allowRecentTraffic === true && this.verifiedPublicUrl === origin) {
          const now = this.now()
          const hasRecentClient =
            this.sockets.size > 0 || [...this.lastSeenAt.values()].some(ts => now - ts < 120_000)
          if (hasRecentClient) {
            return respond({ ok: true, activeTraffic: true })
          }
        }
        const detailed = this.deps.verifyGatewayDetailed
          ? await this.deps.verifyGatewayDetailed(origin, gatewayId)
          : { ok: await this.deps.verifyGateway(origin, gatewayId), inconclusive: false }
        if (detailed.ok && this.server !== null && this.publicUrl === origin && this.gatewayId === gatewayId) {
          this.confirmOriginVerified(origin)
        }
        return respond({ ok: detailed.ok, inconclusive: detailed.inconclusive })
      }
      if (route === 'disable' && request.method === 'POST') {
        return respond(this.disable({ restart: input.reason === 'restart' }))
      }
      if (route === 'pairing' && request.method === 'POST') {
        if (!this.server || !this.publicUrl) return respond({ error: 'Remote access is not ready' }, 409)
        const token = randomSecret()
        this.pairing = { hash: sha256Hex(token), expiresAt: this.now() + PAIR_TTL_MS }
        return respond({ secret: token, expiresAt: this.pairing.expiresAt })
      }
      const id = typeof input.id === 'string' ? input.id : ''
      if (route === 'revoke' && request.method === 'POST') {
        this.stored.devices = this.stored.devices.filter(d => d.id !== id)
        this.persist()
        if (id) {
          this.lastSeenAt.delete(id)
          this.clientMeta.delete(id)
          this.revokeDeviceTickets(id)
          this.deps.terminateDeviceStreams?.(id)
        }
        this.prune()
        return respond(this.status())
      }
      if (['approve', 'reject'].includes(route) && request.method === 'POST') {
        this.prune()
        const p = this.pending.get(id)
        if (!p || p.status !== 'pending') return respond({ error: 'Pairing request expired' }, 404)
        p.status = route === 'approve' ? 'approved' : 'rejected'
        return respond(this.status())
      }
      return respond({ error: 'Not found' }, 404)
    } catch (err) {
      return respond({ error: (err as Error).message || 'Invalid remote access request' }, 400)
    }
  }

  private async readInput(request: Request, limit = 4096): Promise<Record<string, unknown>> {
    const text = await request.text()
    if (text.length > limit) throw new Error('Request too large')
    if (!text) return {}
    const parsed: unknown = JSON.parse(text)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('Object required')
    return parsed as Record<string, unknown>
  }

  async fetch(request: Request, server: Server<RemoteSocketData>): Promise<Response | undefined> {
    try {
      if (!this.server || !this.publicUrl) return jsonRes({ error: 'Remote access unavailable' }, 503)
      const url = new URL(request.url)
      const origin = request.headers.get('Origin')
      const firstSeg = url.pathname.split('/').filter(Boolean)[0] ?? ''
      const isApiOrSocket = firstSeg === 'api' || firstSeg === 'ws'
      const crossSite = ['cross-site', 'same-site'].includes(request.headers.get('Sec-Fetch-Site') ?? '')
      if ((origin && origin !== this.publicUrl) || (isApiOrSocket && crossSite)) {
        return jsonRes({ error: 'Origin rejected' }, 403)
      }
      if ((request.method !== 'GET' && request.method !== 'HEAD') || url.pathname.startsWith('/ws/')) {
        if (origin !== this.publicUrl) return jsonRes({ error: 'Origin required' }, 403)
      }

      if (url.pathname === '/health' && request.method === 'GET') {
        return jsonRes({ ok: true, status: 'ok', gatewayId: this.gatewayId })
      }

      const directIp = server.requestIP(request)?.address ?? null
      const reqMeta = extractClientMeta(request, directIp, { trustProxyHeaders: true })

      const route = url.pathname.split('/').filter(Boolean).join('/')
      if (route === 'api/public-access/ws-ticket' && request.method === 'POST') {
        const device = this.deviceFor(request, reqMeta)
        if (!device) return jsonRes({ error: 'Device pairing required' }, 401)
        if (!this.rate(`ws-ticket:${device.id}`, 120)) return jsonRes({ error: 'Too many requests' }, 429)
        const input = await this.readInput(request)
        let sessionId: string | null = null
        if (input.sessionId !== undefined && input.sessionId !== null && input.sessionId !== '') {
          if (typeof input.sessionId !== 'string' || !/^[a-zA-Z0-9_-]{1,128}$/.test(input.sessionId)) {
            return jsonRes({ error: 'Invalid sessionId' }, 400)
          }
          sessionId = input.sessionId
        }
        return jsonRes(this.issueWsTicket(device.id, sessionId))
      }
      if (route.startsWith('api/public-access/')) {
        if (!this.rate('pairing-global', 180)) return jsonRes({ error: 'Too many requests' }, 429)
        if (route === 'api/public-access/session' && request.method === 'GET') {
          const device = this.deviceFor(request, reqMeta)
          return jsonRes(device ? { authenticated: true, expiresAt: device.expiresAt, deviceName: device.name } : { authenticated: false })
        }
        const input = await this.readInput(request)
        this.prune()
        if (route === 'api/public-access/pair' && request.method === 'POST') {
          if (!this.rate('pair-attempts', 20)) return jsonRes({ error: 'Too many attempts' }, 429)
          if (input.clientType !== undefined && input.clientType !== 'browser' && input.clientType !== 'native') {
            return jsonRes({ error: 'Unsupported pairing client type' }, 400)
          }
          if (
            !this.pairing ||
            this.pairing.expiresAt <= this.now() ||
            typeof input.secret !== 'string' ||
            !safeHexEqual(sha256Hex(input.secret), this.pairing.hash)
          ) {
            return jsonRes({ error: 'Pairing code expired or invalid' }, 401)
          }
          if (this.stored.devices.length >= 32 || this.pending.size >= 8) {
            return jsonRes({ error: 'Device limit reached' }, 429)
          }
          const expiresAt = this.pairing.expiresAt
          this.pairing = null
          const id = randomSecret()
          const claimSecret = randomSecret()
          const clientType = input.clientType === 'native' ? 'native' : 'browser'
          const rawName = typeof input.name === 'string' ? input.name.replace(/[\u0000-\u001f\u007f]/g, '').trim().slice(0, 80) : ''
          const name = rawName || (clientType === 'native' ? 'Mobile app' : '手机浏览器')
          const pairMeta = extractClientMeta(request, directIp, { trustProxyHeaders: true, osHint: input.os })
          this.pending.set(id, {
            id,
            name,
            claimHash: sha256Hex(claimSecret),
            status: 'pending',
            expiresAt,
            clientType,
            os: pairMeta.os,
            ip: pairMeta.ip,
          })
          return jsonRes({ id, claimSecret })
        }
        if (route === 'api/public-access/claim' && request.method === 'POST') {
          const p = typeof input.id === 'string' ? this.pending.get(input.id) : undefined
          if (!p || typeof input.claimSecret !== 'string' || !safeHexEqual(sha256Hex(input.claimSecret), p.claimHash)) {
            return jsonRes({ error: 'Pairing request expired or invalid' }, 401)
          }
          if (p.status !== 'approved') return jsonRes({ status: p.status })
          const token = `${p.clientType === 'native' ? NATIVE_TOKEN_PREFIX : ''}${randomSecret()}`
          const claimMeta = extractClientMeta(request, directIp, { trustProxyHeaders: true, osHint: input.os })
          const resolvedOs = p.os ?? claimMeta.os
          const resolvedIp = claimMeta.ip ?? p.ip
          const device: PairedDevice = {
            id: p.id,
            name: p.name,
            createdAt: this.now(),
            expiresAt: this.now() + SESSION_TTL_MS,
            tokenHash: sha256Hex(token),
            ...(resolvedOs ? { os: resolvedOs } : {}),
            ...(resolvedIp ? { lastIp: resolvedIp } : {}),
          }
          this.stored.devices.push(device)
          try {
            this.persist()
          } catch (err) {
            this.stored.devices.pop()
            throw err
          }
          this.pending.delete(p.id)
          this.lastSeenAt.set(device.id, this.now())
          this.recordClientMeta(device.id, { ip: resolvedIp, os: resolvedOs })
          if (p.clientType === 'native') {
            return jsonRes({
              status: 'approved',
              token,
              tokenType: 'Bearer',
              deviceId: device.id,
              expiresAt: device.expiresAt,
            })
          }
          return secure(
            Response.json(
              { status: 'approved', expiresAt: device.expiresAt },
              {
                headers: {
                  'Set-Cookie': `${COOKIE}=${token}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=${SESSION_TTL_MS / 1000}`,
                },
              },
            ),
          )
        }
        return jsonRes({ error: 'Not found' }, 404)
      }

      if (isApiOrSocket) {
        const previewOk =
          request.method === 'GET' &&
          url.pathname === '/api/fs/raw' &&
          this.deps.verifyPreviewToken(url.searchParams.get('previewToken') ?? '', url.searchParams.get('sessionId') ?? '')
        let device = this.deviceFor(request, reqMeta)
        let wsSessionId = ''
        if (firstSeg === 'ws') {
          const rawSid = url.pathname.split('/')[2] ?? ''
          try { wsSessionId = decodeURIComponent(rawSid) } catch { wsSessionId = '' }
          if (!/^[a-zA-Z0-9_-]{1,128}$/.test(wsSessionId)) return jsonRes({ error: 'Invalid sessionId' }, 400)
          const wsTicket = url.searchParams.get('wsTicket')
          if (!device && wsTicket) {
            device = this.consumeWsTicket(wsTicket, wsSessionId, reqMeta)
          } else if (device && wsTicket) {
            this.discardWsTicket(wsTicket)
          }
        }
        if (!device && !previewOk) return jsonRes({ error: 'Device pairing required' }, 401)
        if (!isPublicBusinessPathAllowed(url, request.method)) {
          return jsonRes({ error: 'Desktop-only capability' }, 403)
        }
        if (device && !this.rate(`api:${device.id}`, 1200)) {
          return jsonRes({ error: 'Too many requests' }, 429)
        }
        if (firstSeg === 'ws') {
          if (!device) return jsonRes({ error: 'Device pairing required' }, 401)
          const lastSeq = Number(url.searchParams.get('lastSeq') ?? 0)
          const resume = parseResumeRequest(url.searchParams)
          const upgraded = server.upgrade(request, {
            data: {
              sessionId: wsSessionId,
              lastSeq: Number.isFinite(lastSeq) ? lastSeq : 0,
              ...(resume ? { resume } : {}),
              remoteDeviceId: device.id,
              accessKind: 'remote-gateway',
            },
          })
          return upgraded ? undefined : jsonRes({ error: 'Upgrade failed' }, 400)
        }
        const response = await this.deps.handleBusinessRequest(request, url, {}, {
          accessKind: 'remote-gateway',
          remoteDeviceId: device?.id ?? 'preview',
        })
        return secure(response)
      }

      if (url.pathname === '/') {
        return secure(new Response(null, { status: 302, headers: { Location: '/remote' } }))
      }
      const staticRes = await handleStaticH5Request(request, url, this.deps.staticDistDir)
      return secure(staticRes ?? new Response('Not found', { status: 404 }))
    } catch {
      return jsonRes({ error: 'Remote request failed' }, 400)
    }
  }
}

export function isPublicAccessControlPath(pathname: string): boolean {
  const normalized = `/${pathname.split('/').filter(Boolean).join('/')}`
  return normalized === PREFIX || normalized.startsWith(`${PREFIX}/`)
}
