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

export async function verifyRemoteAccessGateway(
  origin: string,
  gatewayId: string,
  deps: {
    fetch?: typeof fetch
    resolveProxy?: () => Promise<{ proxyUrl: string | null }>
    timeoutMs?: number
  } = {},
): Promise<boolean> {
  if (!gatewayId) return false
  let target: URL
  try {
    target = new URL('/health', origin)
  } catch {
    return false
  }
  if (target.protocol !== 'https:' || target.origin !== origin) return false

  try {
    const { proxyUrl } = await (deps.resolveProxy ?? resolveRemoteAccessProxy)()
    const fetchImpl = deps.fetch ?? fetch
    const init: RequestInit & { proxy?: string } = {
      method: 'GET',
      redirect: 'manual',
      cache: 'no-store',
      signal: AbortSignal.timeout(deps.timeoutMs ?? 6000),
      headers: { Accept: 'application/json' },
      ...(proxyUrl ? { proxy: proxyUrl } : {}),
    }
    const response = await fetchImpl(target, init)
    if (!response.ok) return false
    if (!(response.headers.get('content-type') ?? '').toLowerCase().includes('application/json')) return false
    const declaredLen = Number(response.headers.get('content-length') ?? 0)
    if (Number.isFinite(declaredLen) && declaredLen > 4096) {
      await response.body?.cancel().catch(() => {})
      return false
    }
    const reader = response.body?.getReader()
    if (!reader) return false
    let body = ''
    const decoder = new TextDecoder()
    try {
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        body += decoder.decode(value, { stream: true })
        if (body.length > 4096) {
          await reader.cancel().catch(() => {})
          return false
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
      return false
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return false
    const rec = parsed as Record<string, unknown>
    return rec.status === 'ok' && rec.gatewayId === gatewayId
  } catch {
    return false
  }
}
