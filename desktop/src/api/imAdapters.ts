/**
 * 桌面端 IM 接入控制面 API 客户端（/api/adapters/*）
 */

import { authFetch, authJson } from './client'

export const IM_PLATFORMS = [
  'feishu',
  'dingtalk',
  'wecom',
  'wechat',
  'telegram',
  'slack',
  'qq',
  'muse',
] as const

export type ImPlatform = (typeof IM_PLATFORMS)[number]

export type MuseTunnelMode = 'quick' | 'named' | 'custom'

export interface MuseToolAuditEntry {
  id: string
  ts: number
  tool: string
  sessionId?: string
  status: 'ok' | 'denied' | 'error'
  durationMs: number
  summary?: string
}

export interface AdapterRuntimeMeta {
  endpointUrl?: string | null
  localUrl?: string | null
  tunnelMode?: MuseTunnelMode
  tunnelPhase?: 'starting' | 'registering' | 'ready' | 'local' | 'error'
  oauthClientCount?: number
  activeMcpSessions?: number
  recentCalls?: MuseToolAuditEntry[]
}

export interface PairedUser {
  userId: string | number
  displayName: string
  pairedAt: number
}

export interface PairingState {
  code: string | null
  expiresAt: number | null
  createdAt: number | null
}

export interface ImAdapterConfig {
  serverUrl?: string
  defaultProjectDir?: string
  allowedProjectRoots?: string[]
  pairing?: PairingState
  feishu?: {
    appId?: string
    appSecret?: string
    encryptKey?: string
    verificationToken?: string
    domain?: 'feishu' | 'lark'
    streamingCard?: boolean
    allowedUsers?: string[]
    pairedUsers?: PairedUser[]
    defaultWorkDir?: string
    allowedProjectRoots?: string[]
    enabled?: boolean
  }
  dingtalk?: {
    clientId?: string
    clientSecret?: string
    endpoint?: string
    permissionCardTemplateId?: string
    allowedUsers?: string[]
    pairedUsers?: PairedUser[]
    defaultWorkDir?: string
    allowedProjectRoots?: string[]
    enabled?: boolean
  }
  wecom?: {
    botId?: string
    secret?: string
    allowedUsers?: string[]
    pairedUsers?: PairedUser[]
    defaultWorkDir?: string
    allowedProjectRoots?: string[]
    enabled?: boolean
  }
  wechat?: {
    accountId?: string
    botToken?: string
    baseUrl?: string
    userId?: string
    allowedUsers?: string[]
    pairedUsers?: PairedUser[]
    defaultWorkDir?: string
    allowedProjectRoots?: string[]
    enabled?: boolean
  }
  telegram?: {
    botToken?: string
    allowedUsers?: number[]
    pairedUsers?: PairedUser[]
    defaultWorkDir?: string
    allowedProjectRoots?: string[]
    enabled?: boolean
  }
  slack?: {
    botToken?: string
    appToken?: string
    allowedUsers?: string[]
    pairedUsers?: PairedUser[]
    defaultWorkDir?: string
    allowedProjectRoots?: string[]
    enabled?: boolean
  }
  qq?: {
    appId?: string
    appSecret?: string
    allowedUsers?: string[]
    pairedUsers?: PairedUser[]
    defaultWorkDir?: string
    allowedProjectRoots?: string[]
    enabled?: boolean
  }
  muse?: {
    accessToken?: string
    tunnelMode?: MuseTunnelMode
    localPort?: number
    tunnelToken?: string
    publicUrl?: string
    allowRemoteApproval?: boolean
    syncWaitSec?: number
    allowedUsers?: string[]
    pairedUsers?: PairedUser[]
    defaultWorkDir?: string
    allowedProjectRoots?: string[]
    enabled?: boolean
  }
}

export type AdapterHealthState =
  | 'stopped'
  | 'starting'
  | 'online'
  | 'reconnecting'
  | 'auth_expired'
  | 'error'

export interface AdapterRuntimeStatus {
  platform: ImPlatform
  configured: boolean
  enabled: boolean
  state: AdapterHealthState
  pid: number | null
  startedAt: number | null
  connectedAt: number | null
  lastHeartbeatAt: number | null
  lastInboundAt: number | null
  lastOutboundAt: number | null
  lastError: string | null
  errorCode: string | null
  consecutiveFailures: number
  accountLabel: string | null
  meta?: AdapterRuntimeMeta | null
}

const DEFAULT_TIMEOUT_MS = 8_000

async function reqJson<T>(baseUrl: string, path: string, init?: RequestInit, timeoutMs = DEFAULT_TIMEOUT_MS): Promise<T> {
  const signal = init?.signal ?? (typeof AbortSignal !== 'undefined' && 'timeout' in AbortSignal ? AbortSignal.timeout(timeoutMs) : undefined)
  const res = await authFetch(`${baseUrl}${path}`, { ...init, ...(signal ? { signal } : {}) })
  const data = await res.json().catch(() => null)
  if (!res.ok) {
    throw new Error((data as { error?: string } | null)?.error || `请求失败 (HTTP ${res.status})`)
  }
  return data as T
}

export const imAdaptersApi = {
  bootstrap(baseUrl: string): Promise<{ config: ImAdapterConfig; platforms: AdapterRuntimeStatus[]; serverTime: number }> {
    return reqJson(baseUrl, '/api/adapters/bootstrap', undefined, 6_000)
  },

  getConfig(baseUrl: string): Promise<ImAdapterConfig> {
    return reqJson<ImAdapterConfig>(baseUrl, '/api/adapters', undefined, 6_000)
  },

  updateConfig(baseUrl: string, patch: Partial<ImAdapterConfig>): Promise<ImAdapterConfig> {
    return reqJson<ImAdapterConfig>(baseUrl, '/api/adapters', {
      method: 'PUT',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(patch),
    }, 15_000)
  },

  getRuntimeStatus(baseUrl: string): Promise<{ platforms: AdapterRuntimeStatus[]; serverTime: number }> {
    return reqJson<{ platforms: AdapterRuntimeStatus[]; serverTime: number }>(
      baseUrl,
      '/api/adapters/runtime/status',
      undefined,
      6_000,
    )
  },

  restartRuntime(
    baseUrl: string,
    target?: ImPlatform,
  ): Promise<{ ok: boolean; restarted: ImPlatform[]; platforms: AdapterRuntimeStatus[] }> {
    return reqJson(baseUrl, '/api/adapters/runtime/restart', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(target ? { target } : {}),
    })
  },

  generatePairingCode(baseUrl: string): Promise<{ pairing: PairingState; config: ImAdapterConfig }> {
    return reqJson(baseUrl, '/api/adapters/pairing/code', { method: 'POST' })
  },

  removePairedUser(
    baseUrl: string,
    platform: ImPlatform,
    userId: string | number,
  ): Promise<{ ok: boolean; config: ImAdapterConfig }> {
    return reqJson(
      baseUrl,
      `/api/adapters/pairing/users?platform=${encodeURIComponent(platform)}&userId=${encodeURIComponent(String(userId))}`,
      { method: 'DELETE' },
    )
  },

  unbindPlatform(baseUrl: string, platform: ImPlatform): Promise<ImAdapterConfig> {
    return reqJson(baseUrl, `/api/adapters/${platform}/unbind`, { method: 'POST' })
  },

  // --- 飞书扫码建应用 ---
  beginFeishuRegistration(baseUrl: string, domain: 'feishu' | 'lark' = 'feishu'): Promise<{
    sessionKey: string
    verificationUri: string
    expiresInSeconds: number
    intervalSeconds: number
    message: string
    qrDataUrl?: string
  }> {
    return reqJson(baseUrl, '/api/adapters/feishu/registration/begin', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ domain }),
    }, 20_000)
  },

  pollFeishuRegistration(baseUrl: string, sessionKey: string): Promise<{
    status: 'success' | 'waiting' | 'expired' | 'denied' | 'failed' | 'not_started'
    intervalSeconds?: number
    message?: string
    config?: ImAdapterConfig
  }> {
    return reqJson(baseUrl, '/api/adapters/feishu/registration/poll', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sessionKey }),
    })
  },

  cancelFeishuRegistration(baseUrl: string, sessionKey: string): Promise<void> {
    return reqJson<void>(baseUrl, '/api/adapters/feishu/registration/cancel', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sessionKey }),
    }).catch(() => {})
  },

  // --- 钉钉扫码建机器人 ---
  beginDingtalkRegistration(baseUrl: string): Promise<{
    deviceCode: string
    userCode?: string
    verificationUri?: string
    verificationUriComplete: string
    expiresInSeconds: number
    intervalSeconds: number
    message: string
    qrDataUrl?: string
  }> {
    return reqJson(baseUrl, '/api/adapters/dingtalk/registration/begin', { method: 'POST' }, 20_000)
  },

  pollDingtalkRegistration(baseUrl: string, deviceCode: string): Promise<{
    status: string
    failReason?: string
    config?: ImAdapterConfig
  }> {
    return reqJson(baseUrl, '/api/adapters/dingtalk/registration/poll', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ deviceCode }),
    })
  },

  // --- 企业微信扫码建机器人 ---
  startWecomLogin(baseUrl: string): Promise<{
    sessionKey: string
    verificationUrl: string
    expiresAt: number
    pollIntervalMs: number
    message: string
    qrDataUrl?: string
  }> {
    return reqJson(baseUrl, '/api/adapters/wecom/login/start', { method: 'POST' })
  },

  pollWecomLogin(baseUrl: string, sessionKey: string): Promise<{
    connected?: boolean
    status?: string
    message?: string
    config?: ImAdapterConfig
  }> {
    return reqJson(baseUrl, '/api/adapters/wecom/login/poll', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sessionKey }),
    })
  },

  cancelWecomLogin(baseUrl: string, sessionKey: string): Promise<void> {
    return reqJson<void>(baseUrl, '/api/adapters/wecom/login/cancel', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sessionKey }),
    }).catch(() => {})
  },

  // --- QQ 扫码建机器人 ---
  startQqLogin(baseUrl: string): Promise<{
    sessionKey: string
    verificationUrl: string
    pollIntervalMs: number
    message: string
    qrDataUrl?: string
  }> {
    return reqJson(baseUrl, '/api/adapters/qq/login/start', { method: 'POST' }, 25_000)
  },

  pollQqLogin(baseUrl: string, sessionKey: string): Promise<{
    connected?: boolean
    status?: string
    message?: string
    verificationUrl?: string
    qrDataUrl?: string
    config?: ImAdapterConfig
  }> {
    return reqJson(baseUrl, '/api/adapters/qq/login/poll', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sessionKey }),
    })
  },

  cancelQqLogin(baseUrl: string, sessionKey: string): Promise<void> {
    return reqJson<void>(baseUrl, '/api/adapters/qq/login/cancel', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sessionKey }),
    }).catch(() => {})
  },

  // --- 微信（iLink）扫码登录 ---
  startWechatLogin(baseUrl: string): Promise<{
    sessionKey: string
    qrcodeUrl: string
    message: string
    qrDataUrl?: string
  }> {
    return reqJson(baseUrl, '/api/adapters/wechat/login/start', { method: 'POST' }, 20_000)
  },

  pollWechatLogin(baseUrl: string, sessionKey: string): Promise<{
    connected?: boolean
    status?: string
    message?: string
    config?: ImAdapterConfig
  }> {
    // 微信 iLink get_qrcode_status 是 35s 长轮询，超时需大于 35s
    return reqJson(baseUrl, '/api/adapters/wechat/login/poll', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sessionKey }),
    }, 45_000)
  },

  cancelWechatLogin(baseUrl: string, sessionKey: string): Promise<void> {
    return reqJson<void>(baseUrl, '/api/adapters/wechat/login/cancel', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sessionKey }),
    }).catch(() => {})
  },

  // --- Slack Manifest ---
  getSlackManifest(baseUrl: string): Promise<{ manifest: string; createAppUrl: string }> {
    return authJson<{ manifest: string; createAppUrl: string }>(`${baseUrl}/api/adapters/slack/manifest`)
  },

  // --- Meta Muse (Remote Streamable HTTP MCP) ---
  setupMuse(
    baseUrl: string,
    opts?: { tunnelMode?: MuseTunnelMode; publicUrl?: string; tunnelToken?: string },
  ): Promise<{ config: ImAdapterConfig; platforms: AdapterRuntimeStatus[]; accessToken: string }> {
    return reqJson(
      baseUrl,
      '/api/adapters/muse/setup',
      {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(opts ?? {}),
      },
      15_000,
    )
  },

  rotateMuseToken(
    baseUrl: string,
  ): Promise<{ config: ImAdapterConfig; platforms: AdapterRuntimeStatus[]; accessToken: string }> {
    return reqJson(baseUrl, '/api/adapters/muse/rotate-token', { method: 'POST' }, 15_000)
  },

  revealMuseToken(baseUrl: string): Promise<{ accessToken: string }> {
    return reqJson(baseUrl, '/api/adapters/muse/reveal-token', { method: 'POST' }, 8_000)
  },
}
