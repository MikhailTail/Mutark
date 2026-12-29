/**
 * 手机连接（局域网 H5 + Cloudflare 外出连接 + 脱敏供应商目录 + 会话活性 + 只读目录浏览）API 客户端
 */

import { authFetch, authJson } from './client'

export const DEFAULT_PUBLIC_ACCESS_PORT = 17463
export const PUBLIC_ACCESS_CONSENT_VERSION = 1

export type DesktopPublicAccessState =
  | 'unconfigured'
  | 'disabled'
  | 'connecting'
  | 'online'
  | 'reconnecting'
  | 'failed'

export type DesktopPublicAccessPhase = 'preparing' | 'connecting' | 'routing' | 'checking' | null

export type DesktopPublicAccessError =
  | 'network'
  | 'configuration'
  | 'stop'
  | 'runtime'
  | 'proxy'
  | 'token'
  | 'route'
  | null

export interface DesktopPublicAccessConfiguration {
  mode: 'quick' | 'named'
  customUrl: string
  localPort: number
  tunnelToken?: string
}

export interface DesktopPublicAccessStatus {
  state: DesktopPublicAccessState
  mode: 'quick' | 'named'
  customUrl: string
  localPort: number
  publicUrl: string | null
  error: DesktopPublicAccessError
  phase: DesktopPublicAccessPhase
  autoStart: boolean
  keepAwake: boolean
  consentVersion: number
  tokenSet: boolean
  tunnelId: string | null
}

export interface H5AccessSettings {
  enabled: boolean
  token: string | null
  tokenPreview: string | null
  allowedOrigins: string[]
  publicBaseUrl: string | null
  fixedPort: number | null
  disconnectGraceSeconds: number | null
}

export interface H5AccessDiagnostics {
  storedHostStaleness: 'ok' | 'unreachable' | 'proxy' | 'unset'
  storedPublicBaseUrl: string | null
  effectivePublicBaseUrl: string | null
  suggestedHost: string | null
  localInterfaceHosts: string[]
  activePort: number | null
  lanListening: boolean
}

export interface H5AccessSnapshot {
  settings: H5AccessSettings
  diagnostics: H5AccessDiagnostics
  token?: string
  pending?: Array<{ id: string; name: string; createdAt: number; ip?: string | null; os?: string | null }>
  devices?: PublicAccessDevice[]
  manualSession?: {
    online: boolean
    activeConnections: number
    lastSeenAt: number | null
    ip?: string | null
    os?: string | null
  }
}

export interface PublicAccessDevice {
  id: string
  name: string
  createdAt: number
  expiresAt: number
  ip?: string | null
  os?: string | null
  online?: boolean
  activeConnections?: number
  lastSeenAt?: number | null
}

export interface PublicAccessServerStatus {
  enabled: boolean
  port: number | null
  publicUrl: string | null
  pending: Array<{ id: string; name: string; ip?: string | null; os?: string | null }>
  devices: PublicAccessDevice[]
}

export interface SessionActivityItem {
  sessionId: string
  status: 'waiting' | 'running' | 'idle'
  waitingKind?: 'permission' | 'question' | 'plan'
  pendingCount: number
  runningSince: number | null
  activeSubagents: number
  swarmActive: boolean
}

export interface PublicProviderCard {
  id: string
  name: string
  providerId: string
  apiFormat: 'anthropic' | 'openai-compat'
  apiKey: ''
  hasApiKey: boolean
  baseURL?: string
  defaultModel: string
  models?: string[]
  contextWindow?: number
}

export interface BrowseDirResponse {
  path: string
  parent: string | null
  entries: Array<{ name: string; path: string }>
  roots: string[]
}

// ---------------------------------------------------------------------------
// 端口与 Tunnel Token 客户端解析工具（与主进程校验保持一致）
// ---------------------------------------------------------------------------

const UNSAFE_BROWSER_PORTS = new Set([
  1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6697, 10080,
])

export function isBrowserSafePort(port: number): boolean {
  return Number.isInteger(port) && port >= 1024 && port <= 65535 && !UNSAFE_BROWSER_PORTS.has(port)
}

const STANDARD_BASE64 = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/
const TUNNEL_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const BASE64_RUN_RE = /[A-Za-z0-9+/]{32,}={0,2}/g

export function readCloudflareTunnelToken(value: string): { tunnelId: string } | null {
  if (!value || value.length > 8192 || !STANDARD_BASE64.test(value)) return null
  try {
    const credential = JSON.parse(atob(value)) as Record<string, unknown> | null
    if (!credential || typeof credential !== 'object' || Array.isArray(credential)) return null
    const { a, t, s } = credential
    if (typeof a !== 'string' || !a || typeof t !== 'string' || !TUNNEL_ID_RE.test(t)) return null
    if (typeof s !== 'string' || !s || !STANDARD_BASE64.test(s)) return null
    return { tunnelId: t.toLowerCase() }
  } catch {
    return null
  }
}

export type CloudflareTunnelTokenInput =
  | { status: 'found'; token: string; tunnelId: string }
  | { status: 'missing' | 'ambiguous' }

export function findCloudflareTunnelToken(text: string): CloudflareTunnelTokenInput {
  const tokens = new Map<string, string>()
  for (const [candidate] of text.matchAll(BASE64_RUN_RE)) {
    const credential = readCloudflareTunnelToken(candidate)
    if (credential) tokens.set(candidate, credential.tunnelId)
  }
  const [found, ...others] = tokens
  if (!found) return { status: 'missing' }
  if (others.length) return { status: 'ambiguous' }
  return { status: 'found', token: found[0], tunnelId: found[1] }
}

// ---------------------------------------------------------------------------
// 局域网 H5 控制面 API（桌面端使用）
// ---------------------------------------------------------------------------

export const h5AccessApi = {
  get: (baseUrl: string) => authJson<H5AccessSnapshot>(`${baseUrl}/api/h5-access`, {}, '获取局域网连接配置失败'),
  update: (
    baseUrl: string,
    patch: {
      publicBaseUrl?: string | null
      allowedOrigins?: string[]
      fixedPort?: number | null
      disconnectGraceSeconds?: number | null
    },
  ) =>
    authJson<H5AccessSnapshot>(
      `${baseUrl}/api/h5-access`,
      {
        method: 'PUT',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(patch),
      },
      '保存局域网连接配置失败',
    ),
  enable: (baseUrl: string) =>
    authJson<H5AccessSnapshot>(`${baseUrl}/api/h5-access/enable`, { method: 'POST' }, '开启局域网连接失败'),
  disable: (baseUrl: string) =>
    authJson<H5AccessSnapshot>(`${baseUrl}/api/h5-access/disable`, { method: 'POST' }, '关闭局域网连接失败'),
  regenerate: (baseUrl: string) =>
    authJson<H5AccessSnapshot>(`${baseUrl}/api/h5-access/regenerate`, { method: 'POST' }, '重新生成令牌失败'),
  pairing: (baseUrl: string) =>
    authJson<{ secret: string; expiresAt: number }>(
      `${baseUrl}/api/h5-access/pairing`,
      { method: 'POST' },
      '生成局域网配对码失败',
    ),
  approve: (baseUrl: string, id: string) =>
    authJson<H5AccessSnapshot>(
      `${baseUrl}/api/h5-access/approve`,
      { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ id }) },
      '批准局域网设备失败',
    ),
  reject: (baseUrl: string, id: string) =>
    authJson<H5AccessSnapshot>(
      `${baseUrl}/api/h5-access/reject`,
      { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ id }) },
      '拒绝局域网设备失败',
    ),
  revoke: (baseUrl: string, id: string) =>
    authJson<H5AccessSnapshot>(
      `${baseUrl}/api/h5-access/revoke`,
      { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ id }) },
      '撤销局域网设备失败',
    ),
}

// ---------------------------------------------------------------------------
// 手机浏览器局域网配对 API（在局域网 H5 页面上调用，不依赖主控 token）
// ---------------------------------------------------------------------------

async function lanPairRequest<T>(baseUrl: string, subPath: string, opts: { body?: unknown; token?: string | null } = {}): Promise<T> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 15_000)
  try {
    const headers: Record<string, string> = {}
    if (opts.body !== undefined) headers['content-type'] = 'application/json'
    if (opts.token) headers.authorization = `Bearer ${opts.token}`
    const res = await fetch(`${baseUrl.replace(/\/+$/, '')}/api/h5-access/${subPath}`, {
      signal: controller.signal,
      method: opts.body === undefined ? 'GET' : 'POST',
      cache: 'no-store',
      headers,
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
    })
    if (!res.ok) {
      const errBody = (await res.json().catch(() => null)) as { error?: string } | null
      throw new RemoteApiError(res.status, errBody?.error || '局域网配对请求失败')
    }
    return (await res.json()) as T
  } finally {
    clearTimeout(timer)
  }
}

/** 检测当前浏览器客户端操作系统提示（精准区分 iPadOS 桌面模式 Safari 与 macOS） */
export function detectClientOsHint(): string | undefined {
  if (typeof navigator === 'undefined') return undefined
  const ua = navigator.userAgent || ''
  const maxTouch = navigator.maxTouchPoints || 0
  if (/iPad/i.test(ua) || (/Macintosh/i.test(ua) && maxTouch > 1)) {
    const m = /OS\s+(\d+)[._](\d+)/i.exec(ua)
    return m ? `iPadOS ${m[1]}.${m[2]}` : 'iPadOS'
  }
  if (/iPhone|iPod/i.test(ua)) {
    const m = /OS\s+(\d+)[._](\d+)/i.exec(ua)
    return m ? `iOS ${m[1]}.${m[2]}` : 'iOS'
  }
  const harmony = /(?:HarmonyOS|OpenHarmony)[\s/]?(\d+(?:\.\d+)*)?/i.exec(ua)
  if (harmony) return harmony[1] ? `HarmonyOS ${harmony[1]}` : 'HarmonyOS'
  const android = /Android\s+(\d+(?:\.\d+)*)/i.exec(ua)
  if (android) return `Android ${android[1]}`
  if (/Android/i.test(ua)) return 'Android'
  if (/Windows NT 10\.0/i.test(ua)) return 'Windows 10/11'
  if (/Windows/i.test(ua)) return 'Windows'
  if (/Macintosh|Mac OS/i.test(ua)) return 'macOS'
  if (/Linux/i.test(ua)) return 'Linux'
  return undefined
}

export const lanPairApi = {
  session: (baseUrl: string, token?: string | null) =>
    lanPairRequest<{ authenticated: boolean; kind?: 'device' | 'master'; deviceId?: string; deviceName?: string; expiresAt?: number }>(
      baseUrl,
      'session',
      { token },
    ),
  pair: (baseUrl: string, secret: string, name: string, os?: string) =>
    lanPairRequest<{ id: string; claimSecret: string }>(baseUrl, 'pair', {
      body: { secret, name, ...(os ? { os } : {}) },
    }),
  claim: (baseUrl: string, id: string, claimSecret: string, os?: string) =>
    lanPairRequest<
      | { status: 'pending' | 'rejected' }
      | { status: 'approved'; token: string; deviceId: string; deviceName: string; expiresAt: number }
    >(baseUrl, 'claim', { body: { id, claimSecret, ...(os ? { os } : {}) } }),
}

// ---------------------------------------------------------------------------
// 外出连接控制面 API（桌面端使用）
// ---------------------------------------------------------------------------

export const publicAccessApi = {
  get: (baseUrl: string) =>
    authJson<PublicAccessServerStatus>(`${baseUrl}/api/public-access`, {}, '获取外出连接状态失败'),
  pairing: (baseUrl: string) =>
    authJson<{ secret: string; expiresAt: number }>(
      `${baseUrl}/api/public-access/pairing`,
      { method: 'POST' },
      '生成配对码失败',
    ),
  approve: (baseUrl: string, id: string) =>
    authJson<PublicAccessServerStatus>(
      `${baseUrl}/api/public-access/approve`,
      { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ id }) },
      '批准配对失败',
    ),
  reject: (baseUrl: string, id: string) =>
    authJson<PublicAccessServerStatus>(
      `${baseUrl}/api/public-access/reject`,
      { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ id }) },
      '拒绝配对失败',
    ),
  revoke: (baseUrl: string, id: string) =>
    authJson<PublicAccessServerStatus>(
      `${baseUrl}/api/public-access/revoke`,
      { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ id }) },
      '撤销设备失败',
    ),
}

// ---------------------------------------------------------------------------
// 手机浏览器公网配对 API（在 /remote 页面上调用，强制 same-origin，绝不携带局域网 token）
// ---------------------------------------------------------------------------

export class RemoteApiError extends Error {
  constructor(public readonly status: number, message: string) {
    super(message)
    this.name = 'RemoteApiError'
  }
}

async function remoteRequest<T>(subPath: string, body?: unknown, timeoutMs = 15_000): Promise<T> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    const res = await fetch(`/api/public-access/${subPath}`, {
      signal: controller.signal,
      method: body === undefined ? 'GET' : 'POST',
      credentials: 'same-origin',
      cache: 'no-store',
      headers: body === undefined ? undefined : { 'content-type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    if (!res.ok) {
      const errBody = (await res.json().catch(() => null)) as { error?: string } | null
      throw new RemoteApiError(res.status, errBody?.error || 'Remote access request failed')
    }
    return (await res.json()) as T
  } finally {
    clearTimeout(timer)
  }
}

export const remoteAccessApi = {
  session: () => remoteRequest<{ authenticated: boolean; expiresAt?: number; deviceName?: string }>('session'),
  pair: (secret: string, name: string, os?: string) =>
    remoteRequest<{ id: string; claimSecret: string }>('pair', {
      secret,
      name,
      clientType: 'browser',
      ...(os ? { os } : {}),
    }),
  claim: (id: string, claimSecret: string, os?: string) =>
    remoteRequest<{ status: 'pending' | 'approved' | 'rejected'; expiresAt?: number }>('claim', {
      id,
      claimSecret,
      ...(os ? { os } : {}),
    }),
  /** 换取 30 秒一次性 WS 票据，绕过 iOS Safari / 手机无痕浏览 WebSocket 丢 Cookie 缺陷 */
  wsTicket: (sessionId?: string) =>
    remoteRequest<{ ticket: string; expiresAt: number }>('ws-ticket', sessionId ? { sessionId } : {}, 8_000),
}

// ---------------------------------------------------------------------------
// 供应商脱敏目录 / 会话实时活性 / 只读目录浏览
// ---------------------------------------------------------------------------

export async function syncProvidersCatalogApi(
  baseUrl: string,
  payload: { providers: unknown[]; defaultId: string | null },
): Promise<void> {
  await authFetch(`${baseUrl}/api/providers/sync`, {
    method: 'PUT',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(payload),
  }).catch(() => {})
}

export async function fetchPublicProvidersApi(
  baseUrl: string,
): Promise<{ providers: PublicProviderCard[]; defaultId: string | null }> {
  return authJson<{ providers: PublicProviderCard[]; defaultId: string | null }>(
    `${baseUrl}/api/providers`,
    {},
    '获取模型供应商列表失败',
  )
}

export async function fetchSessionsActivityApi(
  baseUrl: string,
): Promise<{ items: SessionActivityItem[]; serverTime: number }> {
  return authJson<{ items: SessionActivityItem[]; serverTime: number }>(
    `${baseUrl}/api/sessions/activity`,
    {},
    '获取会话状态失败',
  )
}

export async function browseDirectoryApi(baseUrl: string, dirPath?: string): Promise<BrowseDirResponse> {
  const qs = dirPath ? `?path=${encodeURIComponent(dirPath)}` : ''
  return authJson<BrowseDirResponse>(`${baseUrl}/api/fs/browse${qs}`, {}, '浏览目录失败')
}
