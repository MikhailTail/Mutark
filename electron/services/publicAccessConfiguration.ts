/**
 * Cloudflare 外出连接共享配置类型与校验工具（Electron 主进程与桌面渲染层共用）
 * 移植自 cc-haha desktop/src/lib/desktopHost/publicAccessConfiguration.ts
 */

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

export function normalizePublicAccessOrigin(value: unknown): string | null {
  if (typeof value !== 'string' || value.length > 2048) return null
  const input = value.trim()
  if (!/^https:\/\//i.test(input) || /[\s\\?#@]/.test(input)) return null
  try {
    const url = new URL(input)
    if (url.protocol !== 'https:' || url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
      return null
    }
    return url.origin
  } catch {
    return null
  }
}

function isLocalPort(value: unknown): value is number {
  return Number.isInteger(value) && (value as number) >= 1024 && (value as number) <= 65535
}

export function isCloudflareTunnelToken(value: unknown): value is string | undefined {
  return (
    value === undefined ||
    value === '' ||
    (typeof value === 'string' && value.length >= 32 && value.length <= 8192 && /^[A-Za-z0-9_+/=-]+$/.test(value))
  )
}

const STANDARD_BASE64 = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/
const TUNNEL_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const BASE64_RUN = /[A-Za-z0-9+/]{32,}={0,2}/g

export function readCloudflareTunnelToken(value: string): { tunnelId: string } | null {
  if (!value || value.length > 8192 || !STANDARD_BASE64.test(value)) return null
  try {
    const decoded =
      typeof Buffer !== 'undefined'
        ? Buffer.from(value, 'base64').toString('utf8')
        : atob(value)
    const credential: unknown = JSON.parse(decoded)
    if (!credential || typeof credential !== 'object' || Array.isArray(credential)) return null
    const { a, t, s } = credential as Record<string, unknown>
    if (typeof a !== 'string' || !a || typeof t !== 'string' || !TUNNEL_ID.test(t)) return null
    if (typeof s !== 'string' || !s || !STANDARD_BASE64.test(s)) return null
    return { tunnelId: t.toLowerCase() }
  } catch {
    return null
  }
}

export type CloudflareTunnelTokenInput =
  | { status: 'found'; token: string; tunnelId: string }
  | { status: 'missing' | 'ambiguous' }

/** 从 Cloudflare 安装命令或纯 Token 文本中自动提取唯一合法的 Tunnel Token 与 Tunnel ID */
export function findCloudflareTunnelToken(text: string): CloudflareTunnelTokenInput {
  const tokens = new Map<string, string>()
  for (const [candidate] of text.matchAll(BASE64_RUN)) {
    const credential = readCloudflareTunnelToken(candidate)
    if (credential) tokens.set(candidate, credential.tunnelId)
  }
  const [found, ...others] = tokens
  if (!found) return { status: 'missing' }
  if (others.length) return { status: 'ambiguous' }
  return { status: 'found', token: found[0], tunnelId: found[1] }
}

export function isPublicAccessConfiguration(value: unknown): value is DesktopPublicAccessConfiguration {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const config = value as Record<string, unknown>
  if (Object.keys(config).some(k => !['mode', 'customUrl', 'localPort', 'tunnelToken'].includes(k))) return false
  if (!['quick', 'named'].includes(String(config.mode)) || !isLocalPort(config.localPort) || !isCloudflareTunnelToken(config.tunnelToken)) {
    return false
  }
  return (
    typeof config.customUrl === 'string' &&
    (config.mode === 'quick'
      ? config.customUrl === ''
      : config.customUrl === '' || normalizePublicAccessOrigin(config.customUrl) !== null)
  )
}
