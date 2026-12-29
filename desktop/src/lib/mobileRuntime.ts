/**
 * 手机浏览器 / H5 连接运行时 —— 移植自 cc-haha desktop/src/lib/desktopRuntime.ts + publicAccessRuntime.ts
 *
 * 区分 3 种运行形态：
 *   1. Electron 桌面端：`window.mutarkHost` 存在，完全走原有本地流程；
 *   2. 公网外出访问：浏览器打开 `/remote`（由 RemoteAccessGate 校验并持有 __Host-mutark-remote Cookie）；
 *   3. 局域网 H5 访问：浏览器打开 `http://<LAN_IP>:<port>/?serverUrl=...&h5Token=...` 或直接打开已配对书签。
 *
 * 关键保护：
 *   - 首次扫码验证通过后，自动落盘并立刻 `history.replaceState` 擦除地址栏中的 `h5Token`；
 *   - 短暂断网绝不清除已保存的凭据，仅明确收到 401 无效令牌时才清理并引导重连；
 *   - 支持老设备扫到旧二维码不覆盖有效配对、旧令牌被重置后自动尝试新二维码令牌。
 */

import { setRuntimeBaseUrl, setRuntimeToken } from '../api/client'

export const H5_SERVER_URL_KEY = 'mutark.h5.serverUrl'
export const H5_TOKEN_KEY = 'mutark.h5.token'

const REMOTE_HEALTH_MAX_ATTEMPTS = 3
const REMOTE_HEALTH_RETRY_MS = 500
const REMOTE_HEALTH_ATTEMPT_TIMEOUT_MS = 5_000
const REMOTE_HEALTH_TOTAL_BUDGET_MS = 8_000

export type H5ConnectionFailureReason = 'missing-token' | 'invalid-token' | 'verify-failed' | 'unreachable'

export class H5ConnectionRequiredError extends Error {
  constructor(
    message: string,
    public readonly serverUrl: string,
    public readonly reason: H5ConnectionFailureReason,
  ) {
    super(message)
    this.name = 'H5ConnectionRequiredError'
  }
}

export function isElectronDesktop(): boolean {
  return typeof window !== 'undefined' && Boolean(window.mutarkHost)
}

export function isPublicAccessPath(): boolean {
  if (typeof window === 'undefined' || isElectronDesktop()) return false
  return window.location.pathname === '/remote' || window.location.pathname.startsWith('/remote/')
}

export function isLoopbackHostname(hostname: string): boolean {
  const h = hostname.trim().replace(/^\[|\]$/g, '').toLowerCase()
  if (h === 'localhost' || h === '::1') return true
  const parts = h.split('.')
  return parts.length === 4 && parts[0] === '127' && parts.every(p => /^\d+$/.test(p) && Number(p) <= 255)
}

function normalizeUrl(raw: string | null | undefined): string | null {
  const trimmed = raw?.trim()
  if (!trimmed) return null
  try {
    const u = new URL(trimmed)
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return null
    return u.toString().replace(/\/+$/, '')
  } catch {
    return null
  }
}

function normalizeToken(raw: string | null | undefined): string | null {
  const trimmed = raw?.trim()
  return trimmed ? trimmed : null
}

/** 无痕浏览禁用 localStorage 时的内存兜底凭据 */
let memoryH5Connection: { serverUrl: string | null; token: string | null } = { serverUrl: null, token: null }

export function readStoredH5Connection(): { serverUrl: string | null; token: string | null } {
  if (typeof window === 'undefined') return { serverUrl: null, token: null }
  try {
    const lsUrl = normalizeUrl(window.localStorage.getItem(H5_SERVER_URL_KEY))
    const lsTok = normalizeToken(window.localStorage.getItem(H5_TOKEN_KEY))
    if (lsUrl && lsTok) return { serverUrl: lsUrl, token: lsTok }
  } catch {
    /* 无痕模式可能禁用 localStorage */
  }
  try {
    const ssUrl = normalizeUrl(window.sessionStorage.getItem(H5_SERVER_URL_KEY))
    const ssTok = normalizeToken(window.sessionStorage.getItem(H5_TOKEN_KEY))
    if (ssUrl && ssTok) return { serverUrl: ssUrl, token: ssTok }
  } catch {
    /* ignore */
  }
  if (memoryH5Connection.serverUrl && memoryH5Connection.token) {
    return { ...memoryH5Connection }
  }
  return { serverUrl: null, token: null }
}

export function clearStoredH5Connection(): void {
  memoryH5Connection = { serverUrl: null, token: null }
  if (typeof window !== 'undefined') {
    try {
      window.localStorage.removeItem(H5_SERVER_URL_KEY)
      window.localStorage.removeItem(H5_TOKEN_KEY)
    } catch {
      /* ignore */
    }
    try {
      window.sessionStorage.removeItem(H5_SERVER_URL_KEY)
      window.sessionStorage.removeItem(H5_TOKEN_KEY)
    } catch {
      /* ignore */
    }
  }
  setRuntimeToken('')
}

export function rememberVerifiedH5Connection(serverUrl: string, token: string): void {
  if (typeof window === 'undefined') return
  const normUrl = normalizeUrl(serverUrl) ?? serverUrl.replace(/\/+$/, '')
  const normToken = normalizeToken(token)
  if (!normToken) return
  memoryH5Connection = { serverUrl: normUrl, token: normToken }
  try {
    if (normalizeUrl(window.localStorage.getItem(H5_SERVER_URL_KEY)) !== normUrl) {
      window.localStorage.removeItem(H5_TOKEN_KEY)
    }
    window.localStorage.setItem(H5_SERVER_URL_KEY, normUrl)
    window.localStorage.setItem(H5_TOKEN_KEY, normToken)
  } catch {
    /* 私密模式允许回退 sessionStorage / 内存继续使用 */
  }
  try {
    window.sessionStorage.setItem(H5_SERVER_URL_KEY, normUrl)
    window.sessionStorage.setItem(H5_TOKEN_KEY, normToken)
  } catch {
    /* ignore */
  }
  setRuntimeBaseUrl(normUrl)
  setRuntimeToken(normToken)
}

export function isLanPairingPath(): boolean {
  if (typeof window === 'undefined' || isElectronDesktop() || isPublicAccessPath()) return false
  const hashPair = new URLSearchParams(window.location.hash.slice(1)).get('lanPair')
  const queryPair = new URLSearchParams(window.location.search).get('lanPair')
  if (hashPair || queryPair) return true
  if (window.location.protocol !== 'http:' && window.location.protocol !== 'https:') return false
  return !isLoopbackHostname(window.location.hostname)
}

function forgetRejectedToken(serverUrl: string, token: string): void {
  if (memoryH5Connection.serverUrl === serverUrl && memoryH5Connection.token === token) {
    memoryH5Connection = { serverUrl: null, token: null }
  }
  const stored = readStoredH5Connection()
  if (stored.serverUrl === serverUrl && stored.token === token) {
    try { window.localStorage.removeItem(H5_TOKEN_KEY) } catch { /* ignore */ }
    try { window.sessionStorage.removeItem(H5_TOKEN_KEY) } catch { /* ignore */ }
  }
  setRuntimeToken('')
}

async function waitForHealth(serverUrl: string): Promise<void> {
  const startedAt = Date.now()
  let lastMsg = ''
  for (let attempt = 0; attempt < REMOTE_HEALTH_MAX_ATTEMPTS; attempt++) {
    const remaining = REMOTE_HEALTH_TOTAL_BUDGET_MS - (Date.now() - startedAt)
    if (attempt > 0 && remaining <= 0) break
    const timeoutMs = Math.max(500, Math.min(REMOTE_HEALTH_ATTEMPT_TIMEOUT_MS, remaining))
    const ac = new AbortController()
    let timedOut = false
    const timer = setTimeout(() => { timedOut = true; ac.abort() }, timeoutMs)
    try {
      const res = await fetch(`${serverUrl}/health`, {
        cache: 'no-store',
        credentials: 'same-origin',
        signal: ac.signal,
      })
      if (res.ok) {
        const ct = (res.headers.get('content-type') ?? '').toLowerCase()
        if (ct.includes('application/json')) {
          const body = (await res.json().catch(() => null)) as { ok?: boolean; status?: string } | null
          if (body && (body.ok === true || body.status === 'ok')) return
        }
        lastMsg = '服务返回了非预期响应'
        break
      }
      lastMsg = `服务状态码 ${res.status}`
    } catch (err) {
      if (timedOut) {
        lastMsg = `连接 ${serverUrl} 超时`
        break
      }
      lastMsg = (err as Error).message || '网络不可达'
    } finally {
      clearTimeout(timer)
    }
    if (attempt + 1 < REMOTE_HEALTH_MAX_ATTEMPTS) {
      await new Promise(r => setTimeout(r, REMOTE_HEALTH_RETRY_MS))
    }
  }
  throw new H5ConnectionRequiredError(
    `无法连接到 ${serverUrl}（${lastMsg || '请检查 Wi-Fi 或电脑是否在线'}）`,
    serverUrl,
    'unreachable',
  )
}

async function verifyLanToken(serverUrl: string, token: string): Promise<void> {
  let res: Response
  try {
    res = await fetch(`${serverUrl}/api/h5-access/verify`, {
      method: 'POST',
      cache: 'no-store',
      headers: { Authorization: `Bearer ${token}` },
      signal: AbortSignal.timeout(8_000),
    })
  } catch {
    throw new H5ConnectionRequiredError(`验证连接失败，请检查电脑是否仍在运行。`, serverUrl, 'verify-failed')
  }
  if (res.status === 401 || res.status === 403) {
    throw new H5ConnectionRequiredError('访问令牌已失效或被电脑重新生成，请重新扫码或输入新令牌。', serverUrl, 'invalid-token')
  }
  if (!res.ok) {
    throw new H5ConnectionRequiredError(`验证连接失败（HTTP ${res.status}）`, serverUrl, 'verify-failed')
  }
}

export async function saveAndVerifyH5Connection(serverUrl: string, token: string): Promise<{ baseUrl: string; token: string }> {
  const normUrl = normalizeUrl(serverUrl)
  const normToken = normalizeToken(token)
  if (!normUrl) throw new H5ConnectionRequiredError('请输入有效的 http:// 或 https:// 服务器地址。', serverUrl, 'unreachable')
  if (!normToken) throw new H5ConnectionRequiredError('请输入电脑「设置 → 手机连接」中的访问令牌。', normUrl, 'missing-token')

  await waitForHealth(normUrl)
  try {
    await verifyLanToken(normUrl, normToken)
  } catch (err) {
    if (err instanceof H5ConnectionRequiredError && err.reason === 'invalid-token') {
      forgetRejectedToken(normUrl, normToken)
    }
    throw err
  }
  rememberVerifiedH5Connection(normUrl, normToken)
  setRuntimeBaseUrl(normUrl)
  setRuntimeToken(normToken)
  return { baseUrl: normUrl, token: normToken }
}

export interface BrowserBootstrapResult {
  mode: 'remote-public' | 'lan-h5' | 'local-dev'
  baseUrl: string
  token: string
}

/** 浏览器端启动引导（公网 /remote 与局域网 H5 统一入口） */
export async function bootstrapBrowserConnection(): Promise<BrowserBootstrapResult> {
  if (isPublicAccessPath()) {
    const origin = window.location.origin
    setRuntimeBaseUrl(origin)
    setRuntimeToken('')
    await waitForHealth(origin)
    return { mode: 'remote-public', baseUrl: origin, token: '' }
  }

  const query = new URLSearchParams(window.location.search)
  const queryUrl = normalizeUrl(query.get('serverUrl'))
  const queryToken = normalizeToken(query.get('h5Token') ?? query.get('token'))
  const stored = readStoredH5Connection()
  const sameOrigin =
    window.location.protocol === 'http:' || window.location.protocol === 'https:'
      ? normalizeUrl(window.location.origin)
      : null
  const envUrl = normalizeUrl((window as unknown as { __MUTARK_RUNTIME_URL__?: string }).__MUTARK_RUNTIME_URL__)
  const targetUrl = queryUrl ?? envUrl ?? sameOrigin ?? stored.serverUrl ?? 'http://127.0.0.1:39999'

  // 回环地址开发态（未携带显式 h5Token）免 H5 令牌直接连 runtime
  const targetHost = new URL(targetUrl).hostname
  if (isLoopbackHostname(targetHost) && !queryToken) {
    setRuntimeBaseUrl(targetUrl)
    setRuntimeToken('')
    return { mode: 'local-dev', baseUrl: targetUrl, token: '' }
  }

  await waitForHealth(targetUrl)

  let token = (stored.serverUrl === targetUrl ? stored.token : null) ?? queryToken
  if (!token) {
    throw new H5ConnectionRequiredError('请输入局域网访问令牌，或使用手机相机重新扫描桌面二维码。', targetUrl, 'missing-token')
  }

  try {
    try {
      await verifyLanToken(targetUrl, token)
    } catch (err) {
      // 若已保存旧令牌被电脑重置（401），但本次扫码带了新令牌，自动用新令牌验证
      if (
        err instanceof H5ConnectionRequiredError &&
        err.reason === 'invalid-token' &&
        queryToken &&
        queryToken !== token
      ) {
        forgetRejectedToken(targetUrl, token)
        token = queryToken
        await verifyLanToken(targetUrl, token)
      } else {
        throw err
      }
    }
  } catch (err) {
    if (err instanceof H5ConnectionRequiredError && err.reason === 'invalid-token') {
      forgetRejectedToken(targetUrl, token)
    }
    throw err
  }

  rememberVerifiedH5Connection(targetUrl, token)
  // 立即从地址栏擦除敏感 h5Token，防止进入历史记录或截屏泄露
  if (query.has('h5Token') || query.has('token')) {
    const clean = new URL(window.location.href)
    clean.searchParams.delete('h5Token')
    clean.searchParams.delete('token')
    window.history.replaceState(window.history.state, '', clean.pathname + clean.search + clean.hash)
  }

  setRuntimeBaseUrl(targetUrl)
  setRuntimeToken(token)
  return { mode: 'lan-h5', baseUrl: targetUrl, token }
}
