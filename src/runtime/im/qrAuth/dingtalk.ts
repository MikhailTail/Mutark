/**
 * 钉钉扫码一键注册机器人（DING_DWS_CLAW 注册协议）
 */

const DINGTALK_REGISTRATION_BASE_URL =
  process.env.DINGTALK_REGISTRATION_BASE_URL?.trim() || 'https://oapi.dingtalk.com'
const DINGTALK_REGISTRATION_SOURCE =
  process.env.DINGTALK_REGISTRATION_SOURCE?.trim() || 'DING_DWS_CLAW'
const REQUEST_TIMEOUT_MS = 15_000

type RegistrationApiResponse<T extends Record<string, unknown>> = T & {
  errcode: number
  errmsg?: string
}

export type DingtalkRegistrationBegin = {
  deviceCode: string
  userCode?: string
  verificationUri?: string
  verificationUriComplete: string
  expiresInSeconds: number
  intervalSeconds: number
  message: string
}

export type DingtalkRegistrationPoll =
  | { status: 'SUCCESS'; clientId: string; clientSecret: string }
  | { status: Exclude<string, 'SUCCESS'>; failReason?: string }

async function postDingtalkRegistration<T extends Record<string, unknown>>(
  pathname: string,
  body: Record<string, unknown>,
  action: string,
  fetchImpl: typeof fetch = fetch,
): Promise<RegistrationApiResponse<T>> {
  const res = await fetchImpl(`${DINGTALK_REGISTRATION_BASE_URL}${pathname}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
  })
  const data = (await res.json().catch(() => null)) as RegistrationApiResponse<T> | null
  if (!res.ok || !data || data.errcode !== 0) {
    throw new Error(`[DingTalk ${action}] ${data?.errmsg || res.statusText || 'unknown error'}`)
  }
  return data
}

export async function beginDingtalkRegistration(
  fetchImpl: typeof fetch = fetch,
): Promise<DingtalkRegistrationBegin> {
  const initData = await postDingtalkRegistration<{ nonce?: string }>(
    '/app/registration/init',
    { source: DINGTALK_REGISTRATION_SOURCE },
    'init',
    fetchImpl,
  )
  const nonce = String(initData.nonce ?? '').trim()
  if (!nonce) throw new Error('[DingTalk init] 缺少 nonce')

  const beginData = await postDingtalkRegistration<{
    device_code?: string
    user_code?: string
    verification_uri?: string
    verification_uri_complete?: string
    expires_in?: number
    interval?: number
  }>('/app/registration/begin', { nonce }, 'begin', fetchImpl)

  const deviceCode = String(beginData.device_code ?? '').trim()
  const verificationUriComplete = String(beginData.verification_uri_complete ?? '').trim()
  if (!deviceCode) throw new Error('[DingTalk begin] 缺少 device_code')
  if (!verificationUriComplete) throw new Error('[DingTalk begin] 缺少 verification_uri_complete')

  const expiresInSeconds = Number(beginData.expires_in ?? 7200)
  const intervalSeconds = Number(beginData.interval ?? 3)

  return {
    deviceCode,
    userCode: String(beginData.user_code ?? '').trim() || undefined,
    verificationUri: String(beginData.verification_uri ?? '').trim() || undefined,
    verificationUriComplete,
    expiresInSeconds: Number.isFinite(expiresInSeconds) && expiresInSeconds > 0 ? expiresInSeconds : 7200,
    intervalSeconds: Number.isFinite(intervalSeconds) && intervalSeconds > 0 ? intervalSeconds : 3,
    message: '使用钉钉扫描二维码，确认后将自动创建并绑定机器人。',
  }
}

export async function pollDingtalkRegistration(
  deviceCode: string,
  fetchImpl: typeof fetch = fetch,
): Promise<DingtalkRegistrationPoll> {
  const pollData = await postDingtalkRegistration<{
    status?: string
    client_id?: string
    client_secret?: string
    fail_reason?: string
  }>('/app/registration/poll', { device_code: deviceCode }, 'poll', fetchImpl)

  const status = String(pollData.status ?? '').trim().toUpperCase()
  if (status === 'SUCCESS') {
    const clientId = String(pollData.client_id ?? '').trim()
    const clientSecret = String(pollData.client_secret ?? '').trim()
    if (!clientId || !clientSecret) {
      throw new Error('钉钉授权成功但未返回完整的机器人凭据')
    }
    return { status: 'SUCCESS', clientId, clientSecret }
  }

  return {
    status: status || 'UNKNOWN',
    failReason: String(pollData.fail_reason ?? '').trim() || undefined,
  }
}
