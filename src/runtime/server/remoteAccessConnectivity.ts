/**
 * 外出连接代理查询与公网入口自检 —— 参考 cc-haha src/server/services/remoteAccessConnectivity.ts
 *
 * - resolveRemoteAccessProxy：复用 Mutark 全局运行时代理设置（直连 / Windows 系统代理 / 手动代理）；
 * - verifyRemoteAccessGateway：经同一代理访问 `https://<origin>/health`，严格核对 `status === 'ok'`
 *   及随机 `gatewayId` 与本机网关一致，确认公网入口确实落在本机当前网关上才展示二维码。
 */

import { applyProxyEnv, getActiveProxyUrl, loadRuntimeSettings } from '../persist/runtimeSettings.js'

export async function resolveRemoteAccessProxy(): Promise<{ proxyUrl: string | null }> {
  const settings = loadRuntimeSettings()
  applyProxyEnv(settings)
  if (settings.proxyMode === 'direct') return { proxyUrl: null }
  const proxyUrl = getActiveProxyUrl('https:') ?? getActiveProxyUrl('http:') ?? null
  return { proxyUrl }
}

export interface GatewayVerifyResult {
  ok: boolean
  /** true 表示本次探测因超时/代理波动/边缘 5xx 无法下结论，不应据此销毁正在工作的隧道 */
  inconclusive: boolean
}

export async function verifyRemoteAccessGatewayDetailed(
  origin: string,
  gatewayId: string,
  deps: {
    fetch?: typeof fetch
    resolveProxy?: () => Promise<{ proxyUrl: string | null }>
    timeoutMs?: number
  } = {},
): Promise<GatewayVerifyResult> {
  if (!gatewayId) return { ok: false, inconclusive: false }
  let target: URL
  try {
    target = new URL('/health', origin)
  } catch {
    return { ok: false, inconclusive: false }
  }
  if (target.protocol !== 'https:' || target.origin !== origin) {
    return { ok: false, inconclusive: false }
  }

  try {
    const { proxyUrl } = await (deps.resolveProxy ?? resolveRemoteAccessProxy)()
    const fetchImpl = deps.fetch ?? fetch
    const init: RequestInit & { proxy?: string } = {
      method: 'GET',
      redirect: 'manual',
      cache: 'no-store',
      signal: AbortSignal.timeout(deps.timeoutMs ?? 12_000),
      headers: { Accept: 'application/json' },
      ...(proxyUrl ? { proxy: proxyUrl } : {}),
    }
    const response = await fetchImpl(target, init)
    if (!response.ok) {
      await response.body?.cancel().catch(() => {})
      // Cloudflare 530 / 404 / 410 明确表示隧道或路由已不存在；其余 5xx/429 视为瞬态波动
      const definitive = response.status === 530 || response.status === 404 || response.status === 410
      return { ok: false, inconclusive: !definitive }
    }
    if (!(response.headers.get('content-type') ?? '').toLowerCase().includes('application/json')) {
      await response.body?.cancel().catch(() => {})
      return { ok: false, inconclusive: false }
    }
    const declaredLen = Number(response.headers.get('content-length') ?? 0)
    if (Number.isFinite(declaredLen) && declaredLen > 4096) {
      await response.body?.cancel().catch(() => {})
      return { ok: false, inconclusive: false }
    }
    const reader = response.body?.getReader()
    if (!reader) return { ok: false, inconclusive: true }
    let body = ''
    const decoder = new TextDecoder()
    try {
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        body += decoder.decode(value, { stream: true })
        if (body.length > 4096) {
          await reader.cancel().catch(() => {})
          return { ok: false, inconclusive: false }
        }
      }
      body += decoder.decode()
    } finally {
      reader.releaseLock()
    }
    let parsed: unknown
    try {
      parsed = JSON.parse(body)
    } catch {
      return { ok: false, inconclusive: false }
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { ok: false, inconclusive: false }
    }
    const rec = parsed as Record<string, unknown>
    return {
      ok: rec.status === 'ok' && rec.gatewayId === gatewayId,
      inconclusive: false,
    }
  } catch {
    // 电脑自身外发探测超时、DNS 抖动或本地代理瞬断，绝不等同于隧道已死
    return { ok: false, inconclusive: true }
  }
}

export async function verifyRemoteAccessGateway(
  origin: string,
  gatewayId: string,
  deps: {
    fetch?: typeof fetch
    resolveProxy?: () => Promise<{ proxyUrl: string | null }>
    timeoutMs?: number
  } = {},
): Promise<boolean> {
  const res = await verifyRemoteAccessGatewayDetailed(origin, gatewayId, deps)
  return res.ok
}
