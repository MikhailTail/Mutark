/**
 * 飞书 / Lark 扫码一键创建机器人（RFC 8628 设备授权流）
 *
 * 参考 cc-haha adapters/feishu/registration.ts：
 *   1. POST https://accounts.feishu.cn/oauth/v1/app/registration (action=begin)
 *   2. 构造预填权限/事件/卡片回调的确认链接，生成二维码供用户扫码确认
 *   3. 轮询 action=poll，自动处理国际版 Lark 域名切换、slow_down 与成功返回 appId/appSecret
 */

import * as crypto from 'node:crypto'
import { gzipSync } from 'node:zlib'

const FEISHU_ACCOUNTS_DOMAIN = 'accounts.feishu.cn'
const LARK_ACCOUNTS_DOMAIN = 'accounts.larksuite.com'
const REGISTRATION_PATH = '/oauth/v1/app/registration'
const REQUEST_TIMEOUT_MS = 15_000
const SESSION_TTL_MS = 30 * 60_000

const ALLOWED_VERIFICATION_HOSTS = new Set([
  'accounts.feishu.cn',
  'open.feishu.cn',
  'accounts.larksuite.com',
  'open.larksuite.com',
])

export const FEISHU_REQUIRED_SCOPES = [
  'im:message.p2p_msg:readonly',
  'im:message:readonly',
  'im:message:send_as_bot',
  'im:resource',
  'cardkit:card:write',
] as const

export const FEISHU_REQUIRED_EVENTS = ['im.message.receive_v1'] as const
export const FEISHU_REQUIRED_CALLBACKS = ['card.action.trigger'] as const

export type FeishuRegistrationBegin = {
  sessionKey: string
  verificationUri: string
  expiresInSeconds: number
  intervalSeconds: number
  message: string
}

export type FeishuRegistrationPoll =
  | { status: 'success'; appId: string; appSecret: string; domain: 'feishu' | 'lark'; openId?: string }
  | { status: 'waiting'; intervalSeconds: number; message: string }
  | { status: 'expired' | 'denied' | 'failed' | 'not_started'; message: string }

type RegistrationSession = {
  sessionKey: string
  deviceCode: string
  accountsDomain: string
  domain: 'feishu' | 'lark'
  intervalSeconds: number
  domainSwitched: boolean
  startedAt: number
  expiresAt: number
}

type RegistrationResponse = {
  device_code?: string
  verification_uri_complete?: string
  expires_in?: number
  interval?: number
  client_id?: string
  client_secret?: string
  user_info?: { open_id?: string; tenant_brand?: string }
  error?: string
  error_description?: string
}

const sessions = new Map<string, RegistrationSession>()

export function encodeFeishuAddons(addons: Record<string, unknown>): string {
  return gzipSync(Buffer.from(JSON.stringify(addons), 'utf8'))
    .toString('base64')
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/, '')
}

function defaultAddons(): Record<string, unknown> {
  return {
    preset: false,
    scopes: { tenant: [...FEISHU_REQUIRED_SCOPES] },
    events: { items: { tenant: [...FEISHU_REQUIRED_EVENTS] } },
    callbacks: { items: { tenant: [...FEISHU_REQUIRED_CALLBACKS] } },
  }
}

export function assertFeishuVerificationUrl(value: string | undefined): URL {
  if (!value) throw new Error('飞书注册接口未返回验证链接')
  let url: URL
  try {
    url = new URL(value)
  } catch {
    throw new Error('飞书注册接口返回了无效的验证链接')
  }
  const safePort = !url.port || url.port === '443'
  if (
    url.protocol !== 'https:' ||
    !ALLOWED_VERIFICATION_HOSTS.has(url.hostname) ||
    !safePort ||
    url.username ||
    url.password
  ) {
    throw new Error('飞书验证链接域名不在安全白名单内')
  }
  return url
}

async function requestRegistration(
  accountsDomain: string,
  params: Record<string, string>,
  fetchImpl: typeof fetch,
): Promise<RegistrationResponse> {
  const response = await fetchImpl(`https://${accountsDomain}${REGISTRATION_PATH}`, {
    method: 'POST',
    headers: { 'content-type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams(params).toString(),
    signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
  })
  const data = (await response.json().catch(() => null)) as RegistrationResponse | null
  if (!data) {
    throw new Error(`飞书注册接口返回 HTTP ${response.status}`)
  }
  return data
}

function purgeExpiredSessions(): void {
  const now = Date.now()
  for (const [key, session] of sessions) {
    if (now - session.startedAt > SESSION_TTL_MS || now > session.expiresAt) {
      sessions.delete(key)
    }
  }
}

export async function beginFeishuRegistration(
  options: {
    sessionKey?: string
    source?: string
    appName?: string
    appDescription?: string
    domain?: 'feishu' | 'lark'
    fetchImpl?: typeof fetch
  } = {},
): Promise<FeishuRegistrationBegin> {
  purgeExpiredSessions()
  const fetchImpl = options.fetchImpl ?? fetch
  const domain = options.domain === 'lark' ? 'lark' : 'feishu'
  const accountsDomain = domain === 'lark' ? LARK_ACCOUNTS_DOMAIN : FEISHU_ACCOUNTS_DOMAIN

  const begun = await requestRegistration(
    accountsDomain,
    {
      action: 'begin',
      archetype: 'PersonalAgent',
      auth_method: 'client_secret',
      request_user_info: 'open_id',
    },
    fetchImpl,
  )
  if (begun.error) {
    throw new Error(`飞书初始化注册失败：${begun.error_description || begun.error}`)
  }

  const deviceCode = begun.device_code?.trim()
  if (!deviceCode) throw new Error('飞书注册接口未返回 device_code')

  const verificationUrl = assertFeishuVerificationUrl(begun.verification_uri_complete)
  verificationUrl.searchParams.set('from', 'sdk')
  verificationUrl.searchParams.set('source', options.source || 'mutark')
  verificationUrl.searchParams.set('tp', 'sdk')
  verificationUrl.searchParams.set('createOnly', 'true')
  if (options.appName) verificationUrl.searchParams.set('name', options.appName)
  if (options.appDescription) verificationUrl.searchParams.set('desc', options.appDescription)
  verificationUrl.searchParams.set('addons', encodeFeishuAddons(defaultAddons()))

  const expiresInSeconds =
    Number.isFinite(Number(begun.expires_in)) && Number(begun.expires_in) > 0
      ? Number(begun.expires_in)
      : 600
  const intervalSeconds =
    Number.isFinite(Number(begun.interval)) && Number(begun.interval) > 0
      ? Number(begun.interval)
      : 5

  const sessionKey = options.sessionKey || crypto.randomUUID()
  const startedAt = Date.now()
  sessions.set(sessionKey, {
    sessionKey,
    deviceCode,
    accountsDomain,
    domain,
    intervalSeconds,
    domainSwitched: false,
    startedAt,
    expiresAt: startedAt + expiresInSeconds * 1000,
  })

  return {
    sessionKey,
    verificationUri: verificationUrl.toString(),
    expiresInSeconds,
    intervalSeconds,
    message: '使用飞书扫描二维码，确认后将自动创建并绑定机器人。',
  }
}

export async function pollFeishuRegistration(options: {
  sessionKey: string
  fetchImpl?: typeof fetch
}): Promise<FeishuRegistrationPoll> {
  purgeExpiredSessions()
  const session = sessions.get(options.sessionKey)
  if (!session) {
    return {
      status: 'not_started',
      message: '当前没有进行中的飞书扫码会话，请重新生成二维码。',
    }
  }

  const fetchImpl = options.fetchImpl ?? fetch
  let data = await requestRegistration(
    session.accountsDomain,
    { action: 'poll', device_code: session.deviceCode },
    fetchImpl,
  )

  if (data.user_info?.tenant_brand === 'lark' && !session.domainSwitched) {
    session.domainSwitched = true
    session.domain = 'lark'
    session.accountsDomain = LARK_ACCOUNTS_DOMAIN
    data = await requestRegistration(
      session.accountsDomain,
      { action: 'poll', device_code: session.deviceCode },
      fetchImpl,
    )
  }

  if (data.client_id && data.client_secret) {
    sessions.delete(options.sessionKey)
    return {
      status: 'success',
      appId: data.client_id,
      appSecret: data.client_secret,
      domain: session.domain,
      openId: data.user_info?.open_id,
    }
  }

  switch (data.error) {
    case undefined:
    case 'authorization_pending':
      return {
        status: 'waiting',
        intervalSeconds: session.intervalSeconds,
        message: '等待飞书扫码并确认创建机器人...',
      }
    case 'slow_down':
      session.intervalSeconds = Math.min(session.intervalSeconds + 5, 30)
      return {
        status: 'waiting',
        intervalSeconds: session.intervalSeconds,
        message: '等待飞书扫码确认...',
      }
    case 'expired_token':
      sessions.delete(options.sessionKey)
      return {
        status: 'expired',
        message: '飞书二维码已过期，请重新生成。',
      }
    case 'access_denied':
      sessions.delete(options.sessionKey)
      return {
        status: 'denied',
        message: '已取消飞书机器人创建授权。',
      }
    default:
      sessions.delete(options.sessionKey)
      return {
        status: 'failed',
        message: data.error_description || data.error || '飞书注册失败，请重试。',
      }
  }
}

export function cancelFeishuRegistration(sessionKey: string): void {
  sessions.delete(sessionKey)
}

export function resetFeishuRegistrationsForTest(): void {
  sessions.clear()
}
