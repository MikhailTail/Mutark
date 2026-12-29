/**
 * Meta Muse Remote Streamable HTTP MCP Server（兼容 MCP 2025-03-26 & 2024-11-05）
 *
 * 完整支持 Meta Muse Custom Connector 的两种官方接入方式：
 *   1. Bearer Token / API Key 鉴权（Authorization: Bearer <token> 或 x-api-key: <token>）
 *      — 适配在 Meta Muse 对话中创建 Remote Streamable HTTP Custom Connector 并在安全凭证窗中填入密钥；
 *   2. OAuth 2.1 + PKCE (S256) + Dynamic Client Registration（RFC 9728 / RFC 8414 / RFC 7591）
 *      — 适配 Meta Muse Settings → Connectors → Add Custom Connector 流程；
 *      — 授权页强制验证 Mutark 桌面端当前有效的 6 位一次性配对码，防止未授权访问。
 *
 * 安全设计：
 *   - 独立回环监听，不暴露 Mutark 主服务或主 token；
 *   - 常量时间密钥比较、请求体上限 2 MB、速率限制、脱敏错误与最近 20 条调用审计；
 *   - 所有 MCP 工具携带标准 annotations（readOnlyHint / destructiveHint / idempotentHint / openWorldHint），
 *     对齐 Meta Muse Connector Platform 工具风险分级与人工确认（HITL）规范。
 */

import { createHash, randomBytes, randomUUID, timingSafeEqual } from 'node:crypto'
import type { MuseToolAuditEntry } from '../types.js'

const SUPPORTED_PROTOCOL_VERSIONS = new Set(['2025-03-26', '2024-11-05'])
const DEFAULT_PROTOCOL_VERSION = '2025-03-26'
const MAX_BODY_BYTES = 2 * 1024 * 1024
const MAX_OAUTH_CLIENTS = 32
const MAX_MCP_SESSIONS = 64
const MAX_AUDIT_ENTRIES = 20
const AUTH_CODE_TTL_MS = 5 * 60_000
const ACCESS_TOKEN_TTL_MS = 24 * 60 * 60_000
const REFRESH_TOKEN_TTL_MS = 30 * 24 * 60 * 60_000
const RATE_WINDOW_MS = 60_000
const RATE_MAX_REQ = 240

export interface MuseMcpToolAnnotations {
  title: string
  readOnlyHint: boolean
  destructiveHint: boolean
  idempotentHint: boolean
  openWorldHint: boolean
}

export interface MuseMcpToolDefinition {
  name: string
  description: string
  inputSchema: Record<string, unknown>
  annotations: MuseMcpToolAnnotations
}

export interface MuseMcpToolResult {
  text: string
  structuredContent?: Record<string, unknown>
  isError?: boolean
  denied?: boolean
  sessionId?: string
  summary?: string
}

export interface MuseMcpServerHandlers {
  tools: MuseMcpToolDefinition[]
  callTool: (name: string, args: Record<string, unknown>) => Promise<MuseMcpToolResult>
  verifyPairingCode: (
    code: string,
    clientName: string,
  ) => Promise<{ ok: true } | { ok: false; reason: 'none' | 'expired' | 'mismatch' | 'error' }>
  onInbound?: () => void
  onOutbound?: () => void
  onStatsChange?: (stats: {
    activeMcpSessions: number
    oauthClientCount: number
    recentCalls: MuseToolAuditEntry[]
  }) => void
}

export interface MuseMcpServerOptions {
  /** 静态 Bearer / API Key 令牌（可热更新或轮换） */
  getAccessToken: () => string
  /** 当前公网 HTTPS Origin（如 https://xxx.trycloudflare.com），无公网时回退到请求 Origin */
  getPublicOrigin: () => string | null
  handlers: MuseMcpServerHandlers
}

interface OAuthClient {
  clientId: string
  clientName: string
  redirectUris: string[]
  createdAt: number
}

interface PendingAuthForm {
  nonce: string
  clientId: string
  redirectUri: string
  codeChallenge: string
  state: string
  scope: string
  expiresAt: number
}

interface AuthCodeRecord {
  code: string
  clientId: string
  redirectUri: string
  codeChallenge: string
  scope: string
  expiresAt: number
}

interface OAuthTokenRecord {
  accessToken: string
  refreshToken: string
  clientId: string
  scope: string
  accessExpiresAt: number
  refreshExpiresAt: number
}

function safeStrEqual(a: string, b: string): boolean {
  if (!a || !b) return false
  const ab = Buffer.from(a, 'utf8')
  const bb = Buffer.from(b, 'utf8')
  if (ab.length !== bb.length) {
    timingSafeEqual(bb, bb)
    return false
  }
  return timingSafeEqual(ab, bb)
}

function sha256Base64Url(input: string): string {
  return createHash('sha256').update(input, 'utf8').digest('base64url')
}

function escapeHtml(s: string): string {
  return s
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function isValidRedirectUri(raw: string): boolean {
  try {
    const u = new URL(raw)
    if (u.protocol === 'https:') return true
    if (u.protocol === 'http:' && (u.hostname === 'localhost' || u.hostname === '127.0.0.1' || u.hostname === '[::1]')) {
      return true
    }
    return false
  } catch {
    return false
  }
}

function baseCorsHeaders(): Record<string, string> {
  return {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'GET, POST, DELETE, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type, Authorization, X-API-Key, Mcp-Session-Id, MCP-Protocol-Version, Accept',
    'Access-Control-Expose-Headers': 'Mcp-Session-Id, MCP-Protocol-Version, WWW-Authenticate',
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
  }
}

function jsonResp(data: unknown, status = 200, extraHeaders: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      ...baseCorsHeaders(),
      ...extraHeaders,
    },
  })
}

function htmlResp(html: string, status = 200): Response {
  return new Response(html, {
    status,
    headers: {
      'Content-Type': 'text/html; charset=utf-8',
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
      'X-Frame-Options': 'DENY',
      'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'",
    },
  })
}

function rpcError(id: string | number | null, code: number, message: string) {
  return { jsonrpc: '2.0', id, error: { code, message } }
}

export class MuseMcpServer {
  private readonly mcpSessions = new Map<string, { createdAt: number; protocolVersion: string }>()
  private readonly oauthClients = new Map<string, OAuthClient>()
  private readonly pendingForms = new Map<string, PendingAuthForm>()
  private readonly authCodes = new Map<string, AuthCodeRecord>()
  private readonly oauthTokens = new Map<string, OAuthTokenRecord>()
  private readonly refreshIndex = new Map<string, string>() // refreshToken -> accessToken
  private readonly rateBuckets = new Map<string, { count: number; resetAt: number }>()
  private readonly recentCalls: MuseToolAuditEntry[] = []
  private readonly sseClosers = new Set<() => void>()

  constructor(private readonly opts: MuseMcpServerOptions) {}

  getStats() {
    this.pruneExpired()
    return {
      activeMcpSessions: this.mcpSessions.size,
      oauthClientCount: this.oauthTokens.size,
      recentCalls: this.recentCalls.slice(0, MAX_AUDIT_ENTRIES),
    }
  }

  /** 轮换密钥或解绑时立刻吊销全部已签发 OAuth Token 与 MCP 会话 */
  revokeAllSessions(): void {
    this.mcpSessions.clear()
    this.authCodes.clear()
    this.oauthTokens.clear()
    this.refreshIndex.clear()
    for (const close of [...this.sseClosers]) close()
    this.sseClosers.clear()
    this.emitStats()
  }

  close(): void {
    for (const close of [...this.sseClosers]) close()
    this.sseClosers.clear()
  }

  private emitStats(): void {
    this.opts.handlers.onStatsChange?.(this.getStats())
  }

  private pruneExpired(): void {
    const now = Date.now()
    for (const [k, f] of this.pendingForms) if (f.expiresAt <= now) this.pendingForms.delete(k)
    for (const [k, c] of this.authCodes) if (c.expiresAt <= now) this.authCodes.delete(k)
    for (const [tok, rec] of this.oauthTokens) {
      if (rec.refreshExpiresAt <= now) {
        this.oauthTokens.delete(tok)
        this.refreshIndex.delete(rec.refreshToken)
      }
    }
    for (const [ip, bucket] of this.rateBuckets) {
      if (bucket.resetAt <= now) this.rateBuckets.delete(ip)
    }
  }

  private checkRateLimit(key: string): boolean {
    const now = Date.now()
    const bucket = this.rateBuckets.get(key)
    if (!bucket || bucket.resetAt <= now) {
      this.rateBuckets.set(key, { count: 1, resetAt: now + RATE_WINDOW_MS })
      return true
    }
    bucket.count += 1
    return bucket.count <= RATE_MAX_REQ
  }

  private resolveOrigin(req: Request, url: URL): string {
    const configured = this.opts.getPublicOrigin()?.trim().replace(/\/+$/, '')
    if (configured) return configured
    const proto = req.headers.get('x-forwarded-proto')?.split(',')[0]?.trim() || url.protocol.replace(':', '')
    const host = req.headers.get('x-forwarded-host')?.split(',')[0]?.trim() || req.headers.get('host') || url.host
    return `${proto}://${host}`
  }

  private extractBearerOrApiKey(req: Request): string {
    const auth = req.headers.get('authorization') ?? ''
    const m = auth.match(/^Bearer\s+(.+)$/i)
    if (m?.[1]) return m[1].trim()
    const apiKey = req.headers.get('x-api-key')?.trim()
    if (apiKey) return apiKey
    return ''
  }

  private isAuthorized(req: Request): boolean {
    const presented = this.extractBearerOrApiKey(req)
    if (!presented) return false
    const staticToken = this.opts.getAccessToken().trim()
    if (staticToken && safeStrEqual(presented, staticToken)) return true

    const now = Date.now()
    for (const [expected, rec] of this.oauthTokens) {
      if (rec.accessExpiresAt > now && safeStrEqual(presented, expected)) {
        return true
      }
    }
    return false
  }

  private unauthorizedResponse(req: Request, url: URL): Response {
    const origin = this.resolveOrigin(req, url)
    return jsonResp(
      { error: 'unauthorized', error_description: 'Missing or invalid Bearer token / API key' },
      401,
      {
        'WWW-Authenticate': `Bearer resource_metadata="${origin}/.well-known/oauth-protected-resource"`,
      },
    )
  }

  async handleRequest(req: Request, remoteIp = 'unknown'): Promise<Response> {
    this.pruneExpired()
    const url = new URL(req.url)
    const pathname = url.pathname

    if (req.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: baseCorsHeaders() })
    }

    if (!this.checkRateLimit(remoteIp)) {
      return jsonResp({ error: 'too_many_requests' }, 429)
    }

    // 1. 健康探测
    if (pathname === '/health' && req.method === 'GET') {
      return jsonResp({ ok: true, service: 'mutark-muse-mcp', protocolVersion: DEFAULT_PROTOCOL_VERSION })
    }

    // 2. OAuth 2.1 Discovery (RFC 9728 + RFC 8414)
    if (
      (pathname === '/.well-known/oauth-protected-resource' ||
        pathname === '/.well-known/oauth-protected-resource/mcp') &&
      req.method === 'GET'
    ) {
      const origin = this.resolveOrigin(req, url)
      return jsonResp({
        resource: `${origin}/mcp`,
        authorization_servers: [origin],
        bearer_methods_supported: ['header'],
        scopes_supported: ['mcp:tools'],
      })
    }

    if (pathname === '/.well-known/oauth-authorization-server' && req.method === 'GET') {
      const origin = this.resolveOrigin(req, url)
      return jsonResp({
        issuer: origin,
        authorization_endpoint: `${origin}/oauth/authorize`,
        token_endpoint: `${origin}/oauth/token`,
        registration_endpoint: `${origin}/oauth/register`,
        response_types_supported: ['code'],
        grant_types_supported: ['authorization_code', 'refresh_token'],
        code_challenge_methods_supported: ['S256'],
        token_endpoint_auth_methods_supported: ['none', 'client_secret_post'],
        scopes_supported: ['mcp:tools'],
      })
    }

    // 3. OAuth 2.1 Dynamic Client Registration (RFC 7591)
    if (pathname === '/oauth/register' && req.method === 'POST') {
      return this.handleOAuthRegister(req)
    }

    // 4. OAuth 2.1 Authorization Endpoint (需要 Mutark 6 位一次性配对码)
    if (pathname === '/oauth/authorize' && req.method === 'GET') {
      return this.handleOAuthAuthorizeGet(url)
    }
    if (pathname === '/oauth/authorize' && req.method === 'POST') {
      return this.handleOAuthAuthorizePost(req)
    }

    // 5. OAuth 2.1 Token Endpoint (PKCE S256 & Refresh Token)
    if (pathname === '/oauth/token' && req.method === 'POST') {
      return this.handleOAuthToken(req)
    }

    // 6. MCP Streamable HTTP 端点 (/mcp 或 /)
    if (pathname === '/mcp' || pathname === '/') {
      if (!this.isAuthorized(req)) {
        return this.unauthorizedResponse(req, url)
      }
      if (req.method === 'POST') return this.handleMcpPost(req)
      if (req.method === 'GET') return this.handleMcpGet(req)
      if (req.method === 'DELETE') return this.handleMcpDelete(req)
      return jsonResp({ error: 'method_not_allowed' }, 405)
    }

    return jsonResp({ error: 'not_found' }, 404)
  }

  private async readLimitedText(req: Request, limit = MAX_BODY_BYTES): Promise<string> {
    const declared = Number(req.headers.get('content-length'))
    if (Number.isFinite(declared) && declared > limit) {
      throw new Error('Request payload too large')
    }
    const text = await req.text()
    if (Buffer.byteLength(text, 'utf8') > limit) {
      throw new Error('Request payload too large')
    }
    return text
  }

  private async handleOAuthRegister(req: Request): Promise<Response> {
    try {
      const raw = await this.readLimitedText(req, 32 * 1024)
      const body = (raw ? JSON.parse(raw) : {}) as Record<string, unknown>
      const urisRaw = Array.isArray(body.redirect_uris) ? body.redirect_uris : []
      const redirectUris = urisRaw.filter(
        (u): u is string => typeof u === 'string' && u.length <= 1024 && isValidRedirectUri(u),
      )
      if (redirectUris.length === 0) {
        return jsonResp({ error: 'invalid_redirect_uri', error_description: 'At least one valid HTTPS/localhost redirect_uri is required' }, 400)
      }
      while (this.oauthClients.size >= MAX_OAUTH_CLIENTS) {
        const oldest = this.oauthClients.keys().next().value
        if (!oldest) break
        this.oauthClients.delete(oldest)
      }
      const clientId = `muse_cli_${randomBytes(12).toString('base64url')}`
      const clientName =
        typeof body.client_name === 'string' && body.client_name.trim()
          ? body.client_name.trim().slice(0, 80)
          : 'Meta Muse'
      const client: OAuthClient = { clientId, clientName, redirectUris, createdAt: Date.now() }
      this.oauthClients.set(clientId, client)
      return jsonResp(
        {
          client_id: client.clientId,
          client_name: client.clientName,
          redirect_uris: client.redirectUris,
          grant_types: ['authorization_code', 'refresh_token'],
          response_types: ['code'],
          token_endpoint_auth_method: 'none',
        },
        201,
      )
    } catch {
      return jsonResp({ error: 'invalid_client_metadata' }, 400)
    }
  }

  private handleOAuthAuthorizeGet(url: URL, errorMessage?: string): Response {
    const clientId = url.searchParams.get('client_id') ?? ''
    const redirectUri = url.searchParams.get('redirect_uri') ?? ''
    const responseType = url.searchParams.get('response_type') ?? ''
    const codeChallenge = url.searchParams.get('code_challenge') ?? ''
    const challengeMethod = url.searchParams.get('code_challenge_method') ?? ''
    const state = url.searchParams.get('state') ?? ''
    const scope = url.searchParams.get('scope') ?? 'mcp:tools'

    const client = this.oauthClients.get(clientId)
    if (!client || !client.redirectUris.includes(redirectUri)) {
      return htmlResp(this.renderErrorPage('客户端未注册或回调地址不匹配。'), 400)
    }
    if (responseType !== 'code' || !codeChallenge || challengeMethod !== 'S256') {
      return htmlResp(this.renderErrorPage('仅支持授权码 + PKCE (S256) 授权流程。'), 400)
    }

    const nonce = randomBytes(18).toString('base64url')
    this.pendingForms.set(nonce, {
      nonce,
      clientId,
      redirectUri,
      codeChallenge,
      state,
      scope,
      expiresAt: Date.now() + AUTH_CODE_TTL_MS,
    })

    return htmlResp(this.renderAuthorizePage(client.clientName, nonce, errorMessage), 200)
  }

  private async handleOAuthAuthorizePost(req: Request): Promise<Response> {
    const raw = await this.readLimitedText(req, 16 * 1024)
    const params = new URLSearchParams(raw)
    const nonce = params.get('nonce') ?? ''
    const decision = params.get('decision') ?? 'approve'
    const pairingCode = (params.get('pairing_code') ?? '').trim()

    const form = this.pendingForms.get(nonce)
    if (!form || form.expiresAt <= Date.now()) {
      return htmlResp(this.renderErrorPage('授权会话已过期，请从 Meta Muse 重新发起连接。'), 400)
    }
    const client = this.oauthClients.get(form.clientId)
    if (!client) {
      this.pendingForms.delete(nonce)
      return htmlResp(this.renderErrorPage('客户端记录已失效，请重新发起连接。'), 400)
    }

    if (decision === 'deny') {
      this.pendingForms.delete(nonce)
      const redir = new URL(form.redirectUri)
      redir.searchParams.set('error', 'access_denied')
      if (form.state) redir.searchParams.set('state', form.state)
      return new Response(null, { status: 302, headers: { Location: redir.toString() } })
    }

    if (!pairingCode) {
      return htmlResp(this.renderAuthorizePage(client.clientName, nonce, '请输入 Mutark 桌面端显示的 6 位配对码。'), 400)
    }

    const verified = await this.opts.handlers.verifyPairingCode(pairingCode, client.clientName)
    if (!verified.ok) {
      const msg =
        verified.reason === 'expired'
          ? '配对码已过期，请在 Mutark 桌面端「设置 → IM 接入」重新生成。'
          : verified.reason === 'none'
            ? '桌面端当前没有生效的配对码，请先在「设置 → IM 接入」生成 6 位配对码。'
            : '配对码不正确，请核对后重试。'
      return htmlResp(this.renderAuthorizePage(client.clientName, nonce, msg), 400)
    }

    this.pendingForms.delete(nonce)
    const code = randomBytes(24).toString('base64url')
    this.authCodes.set(code, {
      code,
      clientId: form.clientId,
      redirectUri: form.redirectUri,
      codeChallenge: form.codeChallenge,
      scope: form.scope,
      expiresAt: Date.now() + AUTH_CODE_TTL_MS,
    })

    const redir = new URL(form.redirectUri)
    redir.searchParams.set('code', code)
    if (form.state) redir.searchParams.set('state', form.state)
    return new Response(null, { status: 302, headers: { Location: redir.toString() } })
  }

  private async handleOAuthToken(req: Request): Promise<Response> {
    try {
      const raw = await this.readLimitedText(req, 32 * 1024)
      const ct = (req.headers.get('content-type') ?? '').toLowerCase()
      const data: Record<string, string> = {}
      if (ct.includes('application/json')) {
        const parsed = JSON.parse(raw || '{}') as Record<string, unknown>
        for (const [k, v] of Object.entries(parsed)) {
          if (typeof v === 'string') data[k] = v
        }
      } else {
        const params = new URLSearchParams(raw)
        params.forEach((v, k) => {
          data[k] = v
        })
      }

      const grantType = data.grant_type ?? ''
      if (grantType === 'authorization_code') {
        const code = data.code ?? ''
        const clientId = data.client_id ?? ''
        const redirectUri = data.redirect_uri ?? ''
        const codeVerifier = data.code_verifier ?? ''
        const record = this.authCodes.get(code)
        this.authCodes.delete(code)
        if (
          !record ||
          record.expiresAt <= Date.now() ||
          record.clientId !== clientId ||
          record.redirectUri !== redirectUri ||
          !codeVerifier
        ) {
          return jsonResp({ error: 'invalid_grant' }, 400)
        }
        const computed = sha256Base64Url(codeVerifier)
        if (!safeStrEqual(computed, record.codeChallenge)) {
          return jsonResp({ error: 'invalid_grant', error_description: 'PKCE verification failed' }, 400)
        }

        const issued = this.issueOAuthTokens(record.clientId, record.scope)
        return jsonResp(issued, 200)
      }

      if (grantType === 'refresh_token') {
        const refreshToken = data.refresh_token ?? ''
        const oldAccess = this.refreshIndex.get(refreshToken)
        const existing = oldAccess ? this.oauthTokens.get(oldAccess) : undefined
        if (!existing || existing.refreshExpiresAt <= Date.now()) {
          return jsonResp({ error: 'invalid_grant' }, 400)
        }
        this.oauthTokens.delete(existing.accessToken)
        this.refreshIndex.delete(existing.refreshToken)
        const issued = this.issueOAuthTokens(existing.clientId, existing.scope)
        return jsonResp(issued, 200)
      }

      return jsonResp({ error: 'unsupported_grant_type' }, 400)
    } catch {
      return jsonResp({ error: 'invalid_request' }, 400)
    }
  }

  private issueOAuthTokens(clientId: string, scope: string) {
    const accessToken = `mutark_oa_${randomBytes(24).toString('base64url')}`
    const refreshToken = `mutark_or_${randomBytes(24).toString('base64url')}`
    const now = Date.now()
    this.oauthTokens.set(accessToken, {
      accessToken,
      refreshToken,
      clientId,
      scope,
      accessExpiresAt: now + ACCESS_TOKEN_TTL_MS,
      refreshExpiresAt: now + REFRESH_TOKEN_TTL_MS,
    })
    this.refreshIndex.set(refreshToken, accessToken)
    this.emitStats()
    return {
      access_token: accessToken,
      token_type: 'Bearer',
      expires_in: Math.floor(ACCESS_TOKEN_TTL_MS / 1000),
      refresh_token: refreshToken,
      scope,
    }
  }

  private handleMcpGet(req: Request): Response {
    const accept = (req.headers.get('accept') ?? '').toLowerCase()
    if (!accept.includes('text/event-stream')) {
      return jsonResp({
        name: 'mutark-muse-mcp',
        version: '0.1.0',
        protocolVersion: DEFAULT_PROTOCOL_VERSION,
        transport: 'streamable-http',
      })
    }

    let keepAlive: ReturnType<typeof setInterval> | null = null
    let closed = false
    const encoder = new TextEncoder()
    const stream = new ReadableStream<Uint8Array>({
      start: controller => {
        const closeNow = () => {
          if (closed) return
          closed = true
          if (keepAlive) clearInterval(keepAlive)
          keepAlive = null
          this.sseClosers.delete(closeNow)
          try {
            controller.close()
          } catch {
            /* ignore */
          }
        }
        this.sseClosers.add(closeNow)
        req.signal?.addEventListener('abort', closeNow, { once: true })
        controller.enqueue(encoder.encode(': mutark-muse-mcp connected\n\n'))
        keepAlive = setInterval(() => {
          if (closed) return
          try {
            controller.enqueue(encoder.encode(': ping\n\n'))
          } catch {
            closeNow()
          }
        }, 25_000)
      },
      cancel: () => {
        closed = true
        if (keepAlive) clearInterval(keepAlive)
        keepAlive = null
      },
    })

    return new Response(stream, {
      status: 200,
      headers: {
        'Content-Type': 'text/event-stream; charset=utf-8',
        'MCP-Protocol-Version': DEFAULT_PROTOCOL_VERSION,
        ...baseCorsHeaders(),
      },
    })
  }

  private handleMcpDelete(req: Request): Response {
    const sid = req.headers.get('mcp-session-id')?.trim()
    if (sid) {
      this.mcpSessions.delete(sid)
      this.emitStats()
    }
    return new Response(null, { status: 204, headers: baseCorsHeaders() })
  }

  private async handleMcpPost(req: Request): Promise<Response> {
    let raw: string
    try {
      raw = await this.readLimitedText(req)
    } catch (err) {
      return jsonResp(rpcError(null, -32600, (err as Error).message), 413)
    }

    let parsed: unknown
    try {
      parsed = JSON.parse(raw)
    } catch {
      return jsonResp(rpcError(null, -32700, 'Parse error'), 400)
    }

    const isBatch = Array.isArray(parsed)
    const messages: unknown[] = Array.isArray(parsed) ? (parsed as unknown[]) : [parsed]
    if (messages.length === 0) {
      return jsonResp(rpcError(null, -32600, 'Empty JSON-RPC batch'), 400)
    }

    const responseHeaders: Record<string, string> = {
      'MCP-Protocol-Version': DEFAULT_PROTOCOL_VERSION,
    }
    const responses: unknown[] = []

    for (const item of messages) {
      if (!item || typeof item !== 'object' || Array.isArray(item)) {
        responses.push(rpcError(null, -32600, 'Invalid JSON-RPC request'))
        continue
      }
      const msg = item as Record<string, unknown>
      const id =
        typeof msg.id === 'string' || typeof msg.id === 'number' || msg.id === null
          ? msg.id
          : undefined
      const method = typeof msg.method === 'string' ? msg.method : ''
      const params =
        msg.params && typeof msg.params === 'object' && !Array.isArray(msg.params)
          ? (msg.params as Record<string, unknown>)
          : {}

      if (!method) {
        if (id !== undefined) responses.push(rpcError(id, -32600, 'Missing method'))
        continue
      }

      // 通知类消息不返回 body
      if (method.startsWith('notifications/')) {
        continue
      }

      this.opts.handlers.onInbound?.()

      if (method === 'initialize') {
        const requested = typeof params.protocolVersion === 'string' ? params.protocolVersion : DEFAULT_PROTOCOL_VERSION
        const negotiated = SUPPORTED_PROTOCOL_VERSIONS.has(requested) ? requested : DEFAULT_PROTOCOL_VERSION
        const sid = randomUUID()
        while (this.mcpSessions.size >= MAX_MCP_SESSIONS) {
          const oldest = this.mcpSessions.keys().next().value
          if (!oldest) break
          this.mcpSessions.delete(oldest)
        }
        this.mcpSessions.set(sid, { createdAt: Date.now(), protocolVersion: negotiated })
        responseHeaders['Mcp-Session-Id'] = sid
        responseHeaders['MCP-Protocol-Version'] = negotiated
        this.emitStats()
        this.opts.handlers.onOutbound?.()
        responses.push({
          jsonrpc: '2.0',
          id: id ?? null,
          result: {
            protocolVersion: negotiated,
            capabilities: {
              tools: { listChanged: false },
            },
            serverInfo: {
              name: 'mutark-muse-mcp',
              version: '0.1.0',
            },
            instructions:
              'Mutark is the user’s local desktop coding & automation agent. Use mutark_get_status or mutark_list_sessions first to inspect allowed workspaces, then use mutark_send_message to run tasks and mutark_get_turn_progress to poll long-running operations.',
          },
        })
        continue
      }

      if (method === 'ping') {
        this.opts.handlers.onOutbound?.()
        responses.push({ jsonrpc: '2.0', id: id ?? null, result: {} })
        continue
      }

      if (method === 'tools/list') {
        this.opts.handlers.onOutbound?.()
        responses.push({
          jsonrpc: '2.0',
          id: id ?? null,
          result: {
            tools: this.opts.handlers.tools.map(t => ({
              name: t.name,
              description: t.description,
              inputSchema: t.inputSchema,
              annotations: t.annotations,
            })),
          },
        })
        continue
      }

      if (method === 'tools/call') {
        const toolName = typeof params.name === 'string' ? params.name : ''
        const toolArgs =
          params.arguments && typeof params.arguments === 'object' && !Array.isArray(params.arguments)
            ? (params.arguments as Record<string, unknown>)
            : {}
        const known = this.opts.handlers.tools.some(t => t.name === toolName)
        if (!known) {
          responses.push(rpcError(id ?? null, -32602, `Unknown tool: ${toolName}`))
          continue
        }

        const startedAt = Date.now()
        try {
          const result = await this.opts.handlers.callTool(toolName, toolArgs)
          this.pushAudit({
            id: randomUUID(),
            ts: Date.now(),
            tool: toolName,
            sessionId: result.sessionId,
            status: result.denied ? 'denied' : result.isError ? 'error' : 'ok',
            durationMs: Date.now() - startedAt,
            summary: result.summary ?? result.text.slice(0, 120),
          })
          this.opts.handlers.onOutbound?.()
          responses.push({
            jsonrpc: '2.0',
            id: id ?? null,
            result: {
              content: [{ type: 'text', text: result.text }],
              ...(result.structuredContent ? { structuredContent: result.structuredContent } : {}),
              ...(result.isError || result.denied ? { isError: true } : {}),
            },
          })
        } catch (err) {
          const errText = err instanceof Error ? err.message : String(err)
          this.pushAudit({
            id: randomUUID(),
            ts: Date.now(),
            tool: toolName,
            status: 'error',
            durationMs: Date.now() - startedAt,
            summary: errText.slice(0, 120),
          })
          this.opts.handlers.onOutbound?.()
          responses.push({
            jsonrpc: '2.0',
            id: id ?? null,
            result: {
              content: [{ type: 'text', text: `执行失败：${errText}` }],
              isError: true,
            },
          })
        }
        continue
      }

      if (id !== undefined) {
        responses.push(rpcError(id, -32601, `Method not found: ${method}`))
      }
    }

    if (responses.length === 0) {
      return new Response(null, { status: 202, headers: { ...baseCorsHeaders(), ...responseHeaders } })
    }
    return jsonResp(isBatch ? responses : responses[0], 200, responseHeaders)
  }

  private pushAudit(entry: MuseToolAuditEntry): void {
    this.recentCalls.unshift(entry)
    if (this.recentCalls.length > MAX_AUDIT_ENTRIES) {
      this.recentCalls.length = MAX_AUDIT_ENTRIES
    }
    this.emitStats()
  }

  private renderAuthorizePage(clientName: string, nonce: string, errorMessage?: string): string {
    return `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>授权连接本机 Mutark</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #0f1115; color: #eceef2; margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 20px; box-sizing: border-box; }
  .card { width: 100%; max-width: 420px; background: #171920; border: 1px solid #282c37; border-radius: 14px; padding: 24px; box-shadow: 0 20px 50px rgba(0,0,0,.45); }
  h1 { margin: 0 0 8px; font-size: 18px; }
  p { margin: 0 0 16px; font-size: 13px; color: #9ea4b0; line-height: 1.55; }
  .client { display: inline-block; padding: 2px 8px; border-radius: 6px; background: rgba(124,140,255,.15); color: #97a6ff; font-weight: 600; }
  label { display: block; font-size: 12px; color: #c4c8d4; margin-bottom: 6px; }
  input { width: 100%; box-sizing: border-box; height: 42px; padding: 0 12px; border-radius: 8px; border: 1px solid #323746; background: #0f1115; color: #fff; font-size: 18px; letter-spacing: 4px; text-transform: uppercase; font-family: ui-monospace, monospace; }
  .err { margin: 12px 0 0; padding: 8px 10px; border-radius: 8px; background: rgba(240,112,122,.14); color: #f0707a; font-size: 12px; }
  .actions { display: flex; gap: 10px; margin-top: 18px; }
  button { flex: 1; height: 38px; border-radius: 8px; border: 1px solid #323746; background: #222633; color: #eceef2; font-size: 13px; font-weight: 500; cursor: pointer; }
  button.primary { background: #5b6cf0; border-color: #5b6cf0; color: #fff; }
</style>
</head>
<body>
  <div class="card">
    <h1>授权连接到你的 Mutark</h1>
    <p><span class="client">${escapeHtml(clientName)}</span> 请求通过 MCP 访问你本机 Mutark 允许目录内的工作区与会话。请在下方输入桌面端「设置 → IM 接入」中的 6 位一次性配对码确认授权。</p>
    <form method="POST" action="/oauth/authorize">
      <input type="hidden" name="nonce" value="${escapeHtml(nonce)}" />
      <label for="pairing_code">6 位一次性配对码</label>
      <input id="pairing_code" name="pairing_code" autocomplete="one-time-code" maxlength="12" placeholder="XXXXXX" autofocus />
      ${errorMessage ? `<div class="err">${escapeHtml(errorMessage)}</div>` : ''}
      <div class="actions">
        <button type="submit" name="decision" value="deny">拒绝</button>
        <button type="submit" name="decision" value="approve" class="primary">确认授权</button>
      </div>
    </form>
  </div>
</body>
</html>`
  }

  private renderErrorPage(message: string): string {
    return `<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8" /><title>授权失败</title>
<style>body{font-family:sans-serif;background:#0f1115;color:#eceef2;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}.box{max-width:400px;background:#171920;border:1px solid #282c37;border-radius:12px;padding:22px}p{color:#f0707a;font-size:13px;margin:8px 0 0}</style>
</head><body><div class="box"><strong>无法完成授权</strong><p>${escapeHtml(message)}</p></div></body></html>`
  }
}
