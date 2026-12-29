/**
 * IM 接入控制面 HTTP API（/api/adapters/*）
 *
 * 安全边界：
 *   - 除内部 Worker 心跳/配对接口外，全部控制面接口仅允许 local-desktop 访问，
 *     严禁局域网/公网手机端读取或篡改 IM 机器人配置；
 *   - 全部凭据经 ImConfigStore 加密落盘，响应一律脱敏；
 *   - 配置更新、扫码绑定成功或解绑后自动触发 ImAdapterSupervisor 热同步。
 */

import QRCode from 'qrcode'
import { generateMuseAccessToken, ImConfigStore } from '../im/configStore.js'
import { ImAdapterSupervisor } from '../im/supervisor.js'
import {
  IM_PLATFORMS,
  isImPlatform,
  type AdapterHealthState,
  type AdapterRuntimeMeta,
  type ImAdapterFileConfig,
  type ImPlatform,
  type PairedUser,
} from '../im/types.js'
import {
  beginFeishuRegistration,
  cancelFeishuRegistration,
  pollFeishuRegistration,
} from '../im/qrAuth/feishu.js'
import {
  beginDingtalkRegistration,
  pollDingtalkRegistration,
} from '../im/qrAuth/dingtalk.js'
import {
  cancelWecomQrLogin,
  pollWecomQrLogin,
  startWecomQrLogin,
} from '../im/qrAuth/wecom.js'
import {
  cancelQqQrLogin,
  pollQqQrLogin,
  startQqQrLogin,
} from '../im/qrAuth/qq.js'
import {
  cancelWechatLogin,
  pollWechatLoginWithQr,
  startWechatLoginWithQr,
  WECHAT_DEFAULT_BASE_URL,
} from '../im/qrAuth/wechat.js'
import {
  buildSlackCreateAppUrl,
  buildSlackManifestJson,
} from '../im/qrAuth/slackManifest.js'

const MAX_TEXT = 16_384
const MAX_PATH = 4_096
const MAX_LIST = 1_000
const ALLOWED_TOP_KEYS = new Set([
  'serverUrl',
  'defaultProjectDir',
  'allowedProjectRoots',
  'pairing',
  ...IM_PLATFORMS,
])
const VALID_HEALTH_STATES = new Set<AdapterHealthState>([
  'stopped',
  'starting',
  'online',
  'reconnecting',
  'auth_expired',
  'error',
])

const FEISHU_APP_NAME = 'Mutark'
const FEISHU_APP_DESC = '把飞书私聊接入本机的 Mutark 智能体工作区。'

function jsonRes(data: unknown, status: number, corsHeaders: Record<string, string>): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'content-type': 'application/json', ...corsHeaders },
  })
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v)
}

function assertKeys(obj: Record<string, unknown>, allowed: readonly string[], label: string): void {
  const set = new Set(allowed)
  for (const k of Object.keys(obj)) {
    if (!set.has(k)) throw new Error(`未知字段 ${label}.${k}`)
  }
}

function readStr(v: unknown, label: string, maxLen = MAX_TEXT): string {
  if (typeof v !== 'string') throw new Error(`${label} 必须是字符串`)
  if (v.length > maxLen) throw new Error(`${label} 长度超出限制`)
  return v
}

function readStrList(v: unknown, label: string): string[] {
  if (!Array.isArray(v) || v.length > MAX_LIST) throw new Error(`${label} 必须是数组`)
  return v.map((item, i) => {
    const s = readStr(item, `${label}[${i}]`, 1_024).trim()
    if (!s) throw new Error(`${label}[${i}] 不能为空`)
    return s
  })
}

function readTgUsers(v: unknown): number[] {
  if (!Array.isArray(v) || v.length > MAX_LIST) throw new Error('telegram.allowedUsers 必须是数组')
  return v.map((item, i) => {
    if (!Number.isSafeInteger(item) || Number(item) <= 0) {
      throw new Error(`telegram.allowedUsers[${i}] 必须是正整数`)
    }
    return Number(item)
  })
}

function readPairedUsers(v: unknown, label: string): PairedUser[] {
  if (!Array.isArray(v) || v.length > MAX_LIST) throw new Error(`${label} 必须是数组`)
  return v.map((item, i) => {
    if (!isRecord(item)) throw new Error(`${label}[${i}] 必须是对象`)
    assertKeys(item, ['userId', 'displayName', 'pairedAt'], `${label}[${i}]`)
    const uid = item.userId
    if (
      !(typeof uid === 'string' && uid.length > 0 && uid.length <= 1_024) &&
      !Number.isSafeInteger(uid)
    ) {
      throw new Error(`${label}[${i}].userId 无效`)
    }
    const displayName = readStr(item.displayName, `${label}[${i}].displayName`, 1_024)
    if (typeof item.pairedAt !== 'number' || !Number.isFinite(item.pairedAt) || item.pairedAt < 0) {
      throw new Error(`${label}[${i}].pairedAt 无效`)
    }
    return { userId: uid as string | number, displayName, pairedAt: item.pairedAt }
  })
}

function parsePatch(body: unknown): { patch: Partial<ImAdapterFileConfig>; touchedPlatforms: ImPlatform[] } {
  if (!isRecord(body)) throw new Error('请求体必须是 JSON 对象')
  for (const key of Object.keys(body)) {
    if (!ALLOWED_TOP_KEYS.has(key)) throw new Error(`未知配置项: ${key}`)
  }

  const patch: Partial<ImAdapterFileConfig> = {}
  const touchedPlatforms: ImPlatform[] = []

  if ('serverUrl' in body) patch.serverUrl = readStr(body.serverUrl, 'serverUrl', 2_048)
  if ('defaultProjectDir' in body) patch.defaultProjectDir = readStr(body.defaultProjectDir, 'defaultProjectDir', MAX_PATH)
  if ('allowedProjectRoots' in body) patch.allowedProjectRoots = readStrList(body.allowedProjectRoots, 'allowedProjectRoots')

  if ('pairing' in body) {
    if (!isRecord(body.pairing)) throw new Error('pairing 必须是对象')
    assertKeys(body.pairing, ['code', 'expiresAt', 'createdAt'], 'pairing')
    patch.pairing = {
      code:
        body.pairing.code === null || body.pairing.code === undefined
          ? null
          : readStr(body.pairing.code, 'pairing.code', 64),
      expiresAt:
        typeof body.pairing.expiresAt === 'number' && Number.isFinite(body.pairing.expiresAt)
          ? body.pairing.expiresAt
          : null,
      createdAt:
        typeof body.pairing.createdAt === 'number' && Number.isFinite(body.pairing.createdAt)
          ? body.pairing.createdAt
          : null,
    }
  }

  const readCommonPlatform = (
    src: Record<string, unknown>,
    dst: Record<string, unknown>,
    platform: ImPlatform,
    tgNumbers = false,
  ) => {
    if ('allowedUsers' in src) {
      dst.allowedUsers = tgNumbers
        ? readTgUsers(src.allowedUsers)
        : readStrList(src.allowedUsers, `${platform}.allowedUsers`)
    }
    if ('pairedUsers' in src) {
      dst.pairedUsers = readPairedUsers(src.pairedUsers, `${platform}.pairedUsers`)
    }
    if ('defaultWorkDir' in src) {
      dst.defaultWorkDir = readStr(src.defaultWorkDir, `${platform}.defaultWorkDir`, MAX_PATH)
    }
    if ('allowedProjectRoots' in src) {
      dst.allowedProjectRoots = readStrList(src.allowedProjectRoots, `${platform}.allowedProjectRoots`)
    }
    if ('enabled' in src) {
      if (typeof src.enabled !== 'boolean') throw new Error(`${platform}.enabled 必须是布尔值`)
      dst.enabled = src.enabled
    }
  }

  if ('feishu' in body) {
    if (!isRecord(body.feishu)) throw new Error('feishu 必须是对象')
    assertKeys(
      body.feishu,
      ['appId', 'appSecret', 'encryptKey', 'verificationToken', 'domain', 'streamingCard', 'allowedUsers', 'pairedUsers', 'defaultWorkDir', 'allowedProjectRoots', 'enabled'],
      'feishu',
    )
    const dst: Record<string, unknown> = {}
    for (const k of ['appId', 'appSecret', 'encryptKey', 'verificationToken'] as const) {
      if (k in body.feishu) dst[k] = readStr(body.feishu[k], `feishu.${k}`)
    }
    if ('domain' in body.feishu) {
      if (body.feishu.domain !== 'feishu' && body.feishu.domain !== 'lark') {
        throw new Error("feishu.domain 必须是 'feishu' 或 'lark'")
      }
      dst.domain = body.feishu.domain
    }
    if ('streamingCard' in body.feishu) {
      if (typeof body.feishu.streamingCard !== 'boolean') throw new Error('feishu.streamingCard 必须是布尔值')
      dst.streamingCard = body.feishu.streamingCard
    }
    readCommonPlatform(body.feishu, dst, 'feishu')
    patch.feishu = dst
    touchedPlatforms.push('feishu')
  }

  if ('dingtalk' in body) {
    if (!isRecord(body.dingtalk)) throw new Error('dingtalk 必须是对象')
    assertKeys(
      body.dingtalk,
      ['clientId', 'clientSecret', 'endpoint', 'permissionCardTemplateId', 'allowedUsers', 'pairedUsers', 'defaultWorkDir', 'allowedProjectRoots', 'enabled'],
      'dingtalk',
    )
    const dst: Record<string, unknown> = {}
    for (const k of ['clientId', 'clientSecret', 'endpoint', 'permissionCardTemplateId'] as const) {
      if (k in body.dingtalk) dst[k] = readStr(body.dingtalk[k], `dingtalk.${k}`)
    }
    readCommonPlatform(body.dingtalk, dst, 'dingtalk')
    patch.dingtalk = dst
    touchedPlatforms.push('dingtalk')
  }

  if ('wecom' in body) {
    if (!isRecord(body.wecom)) throw new Error('wecom 必须是对象')
    assertKeys(
      body.wecom,
      ['botId', 'secret', 'allowedUsers', 'pairedUsers', 'defaultWorkDir', 'allowedProjectRoots', 'enabled'],
      'wecom',
    )
    const dst: Record<string, unknown> = {}
    for (const k of ['botId', 'secret'] as const) {
      if (k in body.wecom) dst[k] = readStr(body.wecom[k], `wecom.${k}`)
    }
    readCommonPlatform(body.wecom, dst, 'wecom')
    patch.wecom = dst
    touchedPlatforms.push('wecom')
  }

  if ('wechat' in body) {
    if (!isRecord(body.wechat)) throw new Error('wechat 必须是对象')
    assertKeys(
      body.wechat,
      ['allowedUsers', 'pairedUsers', 'defaultWorkDir', 'allowedProjectRoots', 'enabled'],
      'wechat',
    )
    const dst: Record<string, unknown> = {}
    readCommonPlatform(body.wechat, dst, 'wechat')
    patch.wechat = dst
    touchedPlatforms.push('wechat')
  }

  if ('telegram' in body) {
    if (!isRecord(body.telegram)) throw new Error('telegram 必须是对象')
    assertKeys(
      body.telegram,
      ['botToken', 'allowedUsers', 'pairedUsers', 'defaultWorkDir', 'allowedProjectRoots', 'enabled'],
      'telegram',
    )
    const dst: Record<string, unknown> = {}
    if ('botToken' in body.telegram) dst.botToken = readStr(body.telegram.botToken, 'telegram.botToken')
    readCommonPlatform(body.telegram, dst, 'telegram', true)
    patch.telegram = dst
    touchedPlatforms.push('telegram')
  }

  if ('slack' in body) {
    if (!isRecord(body.slack)) throw new Error('slack 必须是对象')
    assertKeys(
      body.slack,
      ['botToken', 'appToken', 'allowedUsers', 'pairedUsers', 'defaultWorkDir', 'allowedProjectRoots', 'enabled'],
      'slack',
    )
    const dst: Record<string, unknown> = {}
    for (const k of ['botToken', 'appToken'] as const) {
      if (k in body.slack) dst[k] = readStr(body.slack[k], `slack.${k}`)
    }
    readCommonPlatform(body.slack, dst, 'slack')
    patch.slack = dst
    touchedPlatforms.push('slack')
  }

  if ('qq' in body) {
    if (!isRecord(body.qq)) throw new Error('qq 必须是对象')
    assertKeys(
      body.qq,
      ['appId', 'appSecret', 'allowedUsers', 'pairedUsers', 'defaultWorkDir', 'allowedProjectRoots', 'enabled'],
      'qq',
    )
    const dst: Record<string, unknown> = {}
    for (const k of ['appId', 'appSecret'] as const) {
      if (k in body.qq) dst[k] = readStr(body.qq[k], `qq.${k}`)
    }
    readCommonPlatform(body.qq, dst, 'qq')
    patch.qq = dst
    touchedPlatforms.push('qq')
  }

  if ('muse' in body) {
    if (!isRecord(body.muse)) throw new Error('muse 必须是对象')
    assertKeys(
      body.muse,
      [
        'accessToken',
        'tunnelMode',
        'localPort',
        'tunnelToken',
        'publicUrl',
        'allowRemoteApproval',
        'syncWaitSec',
        'allowedUsers',
        'pairedUsers',
        'defaultWorkDir',
        'allowedProjectRoots',
        'enabled',
      ],
      'muse',
    )
    const dst: Record<string, unknown> = {}
    for (const k of ['accessToken', 'tunnelToken', 'publicUrl'] as const) {
      if (k in body.muse) dst[k] = readStr(body.muse[k], `muse.${k}`)
    }
    if ('tunnelMode' in body.muse) {
      if (body.muse.tunnelMode !== 'quick' && body.muse.tunnelMode !== 'named' && body.muse.tunnelMode !== 'custom') {
        throw new Error("muse.tunnelMode 必须是 'quick'、'named' 或 'custom'")
      }
      dst.tunnelMode = body.muse.tunnelMode
    }
    if ('localPort' in body.muse) {
      const p = body.muse.localPort
      if (!Number.isInteger(p) || Number(p) < 1024 || Number(p) > 65535) {
        throw new Error('muse.localPort 必须是 1024–65535 之间的整数')
      }
      dst.localPort = Number(p)
    }
    if ('allowRemoteApproval' in body.muse) {
      if (typeof body.muse.allowRemoteApproval !== 'boolean') {
        throw new Error('muse.allowRemoteApproval 必须是布尔值')
      }
      dst.allowRemoteApproval = body.muse.allowRemoteApproval
    }
    if ('syncWaitSec' in body.muse) {
      const s = body.muse.syncWaitSec
      if (typeof s !== 'number' || !Number.isFinite(s) || s < 5 || s > 120) {
        throw new Error('muse.syncWaitSec 必须在 5–120 秒之间')
      }
      dst.syncWaitSec = Math.round(s)
    }
    readCommonPlatform(body.muse, dst, 'muse')
    patch.muse = dst
    touchedPlatforms.push('muse')
  }

  return { patch, touchedPlatforms }
}

async function makeQrDataUrl(text: string): Promise<string | undefined> {
  try {
    return await QRCode.toDataURL(text, { margin: 1, width: 220 })
  } catch {
    return undefined
  }
}

async function readSessionKey(req: Request): Promise<string> {
  const body = await req.json().catch(() => null)
  if (!isRecord(body) || typeof body.sessionKey !== 'string' || !body.sessionKey.trim() || body.sessionKey.length > 256) {
    throw new Error('缺少或无效的 sessionKey')
  }
  return body.sessionKey.trim()
}

export async function handleImAdaptersHttp(
  req: Request,
  url: URL,
  corsHeaders: Record<string, string>,
  store: ImConfigStore,
  supervisor: ImAdapterSupervisor,
  accessKind: 'local-desktop' | 'lan-h5' | 'remote-gateway',
): Promise<Response | null> {
  if (!url.pathname.startsWith('/api/adapters')) return null

  if (accessKind !== 'local-desktop') {
    return jsonRes({ error: '仅限本机桌面端管理 IM 接入配置' }, 403, corsHeaders)
  }

  const parts = url.pathname.split('/').filter(Boolean)
  // parts[0] === 'api', parts[1] === 'adapters'
  const tail = parts.slice(2)

  try {
    // --- 单次往返聚合接口：合并脱敏配置 + 全平台运行态（减少前端打开设置页 RTT） ---
    if (tail[0] === 'bootstrap' && tail.length === 1 && req.method === 'GET') {
      const config = await store.getMaskedConfig()
      return jsonRes(
        { config, platforms: supervisor.getStatuses(), serverTime: Date.now() },
        200,
        corsHeaders,
      )
    }

    // --- 内部 Worker 接口（运行态上报、鉴权查询、消费配对码） ---
    if (tail[0] === 'runtime') {
      if (tail[1] === 'status' && req.method === 'GET') {
        return jsonRes({ platforms: supervisor.getStatuses(), serverTime: Date.now() }, 200, corsHeaders)
      }
      if (tail[1] === 'report' && req.method === 'POST') {
        const body = await req.json().catch(() => null)
        if (!isRecord(body) || !isImPlatform(body.platform) || typeof body.leaseId !== 'string') {
          return jsonRes({ error: '无效的健康态上报载荷' }, 400, corsHeaders)
        }
        if (typeof body.state !== 'string' || !VALID_HEALTH_STATES.has(body.state as AdapterHealthState)) {
          return jsonRes({ error: '无效的 state' }, 400, corsHeaders)
        }
        const accepted = supervisor.acceptReport({
          platform: body.platform,
          leaseId: body.leaseId,
          state: body.state as AdapterHealthState,
          connectedAt: typeof body.connectedAt === 'number' ? body.connectedAt : undefined,
          lastInboundAt: typeof body.lastInboundAt === 'number' ? body.lastInboundAt : undefined,
          lastOutboundAt: typeof body.lastOutboundAt === 'number' ? body.lastOutboundAt : undefined,
          lastError:
            body.lastError === null || typeof body.lastError === 'string'
              ? body.lastError
              : undefined,
          errorCode:
            body.errorCode === null || typeof body.errorCode === 'string'
              ? body.errorCode
              : undefined,
          accountLabel:
            body.accountLabel === null || typeof body.accountLabel === 'string'
              ? body.accountLabel
              : undefined,
          meta:
            body.meta === null || isRecord(body.meta)
              ? (body.meta as AdapterRuntimeMeta | null)
              : undefined,
        })
        if (!accepted) {
          return jsonRes({ ok: false, error: 'RUNTIME_LEASE_EXPIRED' }, 409, corsHeaders)
        }
        return jsonRes({ ok: true }, 200, corsHeaders)
      }
      if (tail[1] === 'restart' && req.method === 'POST') {
        const body = await req.json().catch(() => ({}))
        const target = isRecord(body) && body.target !== undefined ? body.target : undefined
        if (target !== undefined && !isImPlatform(target)) {
          return jsonRes({ error: '无效的平台名称' }, 400, corsHeaders)
        }
        const result = supervisor.restart(target)
        return jsonRes({ ok: true, managed: true, restarted: result.restarted, platforms: supervisor.getStatuses() }, 200, corsHeaders)
      }
    }

    // --- 配对码管理 & Worker 消费配对码 ---
    if (tail[0] === 'pairing') {
      if (tail[1] === 'code' && req.method === 'POST') {
        const result = await store.rotatePairingCode()
        return jsonRes(result, 200, corsHeaders)
      }
      if (tail[1] === 'consume' && req.method === 'POST') {
        const body = await req.json().catch(() => null)
        if (
          !isRecord(body) ||
          !isImPlatform(body.platform) ||
          typeof body.code !== 'string' ||
          (typeof body.userId !== 'string' && typeof body.userId !== 'number')
        ) {
          return jsonRes({ ok: false, error: '无效的配对请求' }, 400, corsHeaders)
        }
        const outcome = await store.consumePairingCode(body.platform, body.code, {
          userId: body.userId,
          displayName: typeof body.displayName === 'string' ? body.displayName : String(body.userId),
          pairedAt: Date.now(),
        })
        return jsonRes(outcome, 200, corsHeaders)
      }
      if (tail[1] === 'allowed' && req.method === 'GET') {
        const platform = url.searchParams.get('platform')
        if (!isImPlatform(platform)) return jsonRes({ error: '无效的 platform' }, 400, corsHeaders)
        const cfg = store.readDecryptedSync()
        const sec = cfg[platform]
        return jsonRes(
          {
            allowedUsers: sec?.allowedUsers ?? [],
            pairedUsers: sec?.pairedUsers ?? [],
            defaultProjectDir: cfg.defaultProjectDir ?? '',
            allowedProjectRoots: cfg.allowedProjectRoots ?? [],
            platformDefaultWorkDir: sec?.defaultWorkDir ?? '',
            platformAllowedProjectRoots: sec?.allowedProjectRoots ?? [],
          },
          200,
          corsHeaders,
        )
      }
      if (tail[1] === 'users' && req.method === 'DELETE') {
        const platform = url.searchParams.get('platform')
        const userId = url.searchParams.get('userId')
        if (!isImPlatform(platform) || !userId) {
          return jsonRes({ error: 'platform 和 userId 必填' }, 400, corsHeaders)
        }
        const config = await store.removePairedUser(platform, userId)
        return jsonRes({ ok: true, config }, 200, corsHeaders)
      }
    }

    // --- 飞书扫码建机器人 / 解绑 ---
    if (tail[0] === 'feishu') {
      if (req.method === 'POST' && tail[1] === 'registration' && tail[2] === 'begin') {
        const body = await req.json().catch(() => ({}))
        const domain = isRecord(body) && body.domain === 'lark' ? 'lark' : 'feishu'
        const begun = await beginFeishuRegistration({
          appName: FEISHU_APP_NAME,
          appDescription: FEISHU_APP_DESC,
          domain,
        })
        return jsonRes(
          { ...begun, qrDataUrl: await makeQrDataUrl(begun.verificationUri) },
          200,
          corsHeaders,
        )
      }
      if (req.method === 'POST' && tail[1] === 'registration' && tail[2] === 'poll') {
        const sessionKey = await readSessionKey(req)
        const result = await pollFeishuRegistration({ sessionKey })
        if (result.status === 'success') {
          await store.updateConfig({
            feishu: {
              appId: result.appId,
              appSecret: result.appSecret,
              domain: result.domain,
              encryptKey: '',
              verificationToken: '',
              streamingCard: true,
              enabled: true,
              pairedUsers: [],
              allowedUsers: [],
            },
          })
          supervisor.syncWithConfig('feishu')
          return jsonRes({ status: 'success', config: await store.getMaskedConfig() }, 200, corsHeaders)
        }
        return jsonRes(result, 200, corsHeaders)
      }
      if (req.method === 'POST' && tail[1] === 'registration' && tail[2] === 'cancel') {
        cancelFeishuRegistration(await readSessionKey(req))
        return jsonRes({ status: 'cancelled' }, 200, corsHeaders)
      }
      if (req.method === 'POST' && tail[1] === 'unbind') {
        await store.updateConfig({
          feishu: {
            appId: undefined,
            appSecret: undefined,
            encryptKey: undefined,
            verificationToken: undefined,
            domain: undefined,
            allowedUsers: [],
            pairedUsers: [],
          },
        })
        supervisor.syncWithConfig('feishu')
        return jsonRes(await store.getMaskedConfig(), 200, corsHeaders)
      }
    }

    // --- 钉钉扫码建机器人 / 解绑 ---
    if (tail[0] === 'dingtalk') {
      if (req.method === 'POST' && tail[1] === 'registration' && tail[2] === 'begin') {
        const begun = await beginDingtalkRegistration()
        return jsonRes(
          { ...begun, qrDataUrl: await makeQrDataUrl(begun.verificationUriComplete) },
          200,
          corsHeaders,
        )
      }
      if (req.method === 'POST' && tail[1] === 'registration' && tail[2] === 'poll') {
        const body = await req.json().catch(() => null)
        const deviceCode = isRecord(body) && typeof body.deviceCode === 'string' ? body.deviceCode.trim() : ''
        if (!deviceCode || deviceCode.length > 256) {
          return jsonRes({ error: 'deviceCode 必填' }, 400, corsHeaders)
        }
        const polled = await pollDingtalkRegistration(deviceCode)
        if (polled.status === 'SUCCESS' && 'clientId' in polled) {
          await store.updateConfig({
            dingtalk: {
              clientId: polled.clientId,
              clientSecret: polled.clientSecret,
              enabled: true,
            },
          })
          supervisor.syncWithConfig('dingtalk')
          return jsonRes({ status: 'SUCCESS', config: await store.getMaskedConfig() }, 200, corsHeaders)
        }
        return jsonRes(polled, 200, corsHeaders)
      }
      if (req.method === 'POST' && tail[1] === 'unbind') {
        await store.updateConfig({
          dingtalk: {
            clientId: undefined,
            clientSecret: undefined,
            allowedUsers: [],
            pairedUsers: [],
            permissionCardTemplateId: undefined,
          },
        })
        supervisor.syncWithConfig('dingtalk')
        return jsonRes(await store.getMaskedConfig(), 200, corsHeaders)
      }
    }

    // --- 企业微信扫码建机器人 / 解绑 ---
    if (tail[0] === 'wecom') {
      if (req.method === 'POST' && tail[1] === 'login' && tail[2] === 'start') {
        const started = await startWecomQrLogin({ force: true })
        return jsonRes(
          { ...started, qrDataUrl: await makeQrDataUrl(started.verificationUrl) },
          200,
          corsHeaders,
        )
      }
      if (req.method === 'POST' && tail[1] === 'login' && tail[2] === 'poll') {
        const sessionKey = await readSessionKey(req)
        const result = await pollWecomQrLogin({ sessionKey })
        if (result.connected) {
          await store.updateConfig({
            wecom: {
              botId: result.botId,
              secret: result.secret,
              enabled: true,
              pairedUsers: [],
            },
          })
          supervisor.syncWithConfig('wecom')
          return jsonRes({ connected: true, config: await store.getMaskedConfig() }, 200, corsHeaders)
        }
        return jsonRes(result, 200, corsHeaders)
      }
      if (req.method === 'POST' && tail[1] === 'login' && tail[2] === 'cancel') {
        cancelWecomQrLogin(await readSessionKey(req))
        return jsonRes({ status: 'cancelled' }, 200, corsHeaders)
      }
      if (req.method === 'POST' && tail[1] === 'unbind') {
        await store.updateConfig({
          wecom: {
            botId: undefined,
            secret: undefined,
            allowedUsers: [],
            pairedUsers: [],
          },
        })
        supervisor.syncWithConfig('wecom')
        return jsonRes(await store.getMaskedConfig(), 200, corsHeaders)
      }
    }

    // --- QQ 开放平台扫码建机器人 / 解绑 ---
    if (tail[0] === 'qq') {
      if (req.method === 'POST' && tail[1] === 'login' && tail[2] === 'start') {
        const started = await startQqQrLogin({})
        return jsonRes(
          { ...started, qrDataUrl: await makeQrDataUrl(started.verificationUrl) },
          200,
          corsHeaders,
        )
      }
      if (req.method === 'POST' && tail[1] === 'login' && tail[2] === 'poll') {
        const sessionKey = await readSessionKey(req)
        const result = pollQqQrLogin({ sessionKey })
        if (result.connected) {
          await store.updateConfig({
            qq: {
              appId: result.appId,
              appSecret: result.appSecret,
              enabled: true,
              pairedUsers: [],
              allowedUsers: [],
            },
          })
          supervisor.syncWithConfig('qq')
          return jsonRes({ connected: true, config: await store.getMaskedConfig() }, 200, corsHeaders)
        }
        return jsonRes(
          {
            ...result,
            qrDataUrl: result.verificationUrl ? await makeQrDataUrl(result.verificationUrl) : undefined,
          },
          200,
          corsHeaders,
        )
      }
      if (req.method === 'POST' && tail[1] === 'login' && tail[2] === 'cancel') {
        cancelQqQrLogin(await readSessionKey(req))
        return jsonRes({ status: 'cancelled' }, 200, corsHeaders)
      }
      if (req.method === 'POST' && tail[1] === 'unbind') {
        await store.updateConfig({
          qq: {
            appId: undefined,
            appSecret: undefined,
            allowedUsers: [],
            pairedUsers: [],
          },
        })
        supervisor.syncWithConfig('qq')
        return jsonRes(await store.getMaskedConfig(), 200, corsHeaders)
      }
    }

    // --- 微信（iLink）扫码登录 / 解绑 ---
    if (tail[0] === 'wechat') {
      if (req.method === 'POST' && tail[1] === 'login' && tail[2] === 'start') {
        const result = await startWechatLoginWithQr({ force: true })
        return jsonRes(
          { ...result, qrDataUrl: await makeQrDataUrl(result.qrcodeUrl) },
          200,
          corsHeaders,
        )
      }
      if (req.method === 'POST' && tail[1] === 'login' && tail[2] === 'poll') {
        const sessionKey = await readSessionKey(req)
        const result = await pollWechatLoginWithQr({ sessionKey })
        if (result.connected) {
          await store.updateConfig({
            wechat: {
              accountId: result.accountId,
              botToken: result.botToken,
              baseUrl: result.baseUrl || WECHAT_DEFAULT_BASE_URL,
              userId: result.userId,
              enabled: true,
              pairedUsers: [],
            },
          })
          supervisor.syncWithConfig('wechat')
          return jsonRes({ connected: true, config: await store.getMaskedConfig() }, 200, corsHeaders)
        }
        return jsonRes(result, 200, corsHeaders)
      }
      if (req.method === 'POST' && tail[1] === 'login' && tail[2] === 'cancel') {
        cancelWechatLogin(await readSessionKey(req))
        return jsonRes({ status: 'cancelled' }, 200, corsHeaders)
      }
      if (req.method === 'POST' && tail[1] === 'unbind') {
        await store.updateConfig({
          wechat: {
            accountId: undefined,
            botToken: undefined,
            baseUrl: WECHAT_DEFAULT_BASE_URL,
            userId: undefined,
            allowedUsers: [],
            pairedUsers: [],
          },
        })
        supervisor.syncWithConfig('wechat')
        return jsonRes(await store.getMaskedConfig(), 200, corsHeaders)
      }
    }

    // --- Slack Manifest / 解绑 ---
    if (tail[0] === 'slack') {
      if (req.method === 'GET' && tail[1] === 'manifest') {
        return jsonRes(
          {
            manifest: buildSlackManifestJson('Mutark'),
            createAppUrl: buildSlackCreateAppUrl('Mutark'),
          },
          200,
          corsHeaders,
        )
      }
      if (req.method === 'POST' && tail[1] === 'unbind') {
        await store.updateConfig({
          slack: {
            botToken: undefined,
            appToken: undefined,
            allowedUsers: [],
            pairedUsers: [],
          },
        })
        supervisor.syncWithConfig('slack')
        return jsonRes(await store.getMaskedConfig(), 200, corsHeaders)
      }
    }

    // --- Telegram 解绑 ---
    if (tail[0] === 'telegram' && req.method === 'POST' && tail[1] === 'unbind') {
      await store.updateConfig({
        telegram: {
          botToken: undefined,
          allowedUsers: [],
          pairedUsers: [],
        },
      })
      supervisor.syncWithConfig('telegram')
      return jsonRes(await store.getMaskedConfig(), 200, corsHeaders)
    }

    // --- Meta Muse (Remote Streamable HTTP MCP) 一键开启 / 密钥轮换 / 显式复制 / 解绑 ---
    if (tail[0] === 'muse') {
      if (req.method === 'POST' && tail[1] === 'setup') {
        const body = await req.json().catch(() => ({}))
        const current = store.readDecryptedSync().muse ?? {}
        const token = current.accessToken?.trim() || generateMuseAccessToken()
        const tunnelMode =
          isRecord(body) && (body.tunnelMode === 'quick' || body.tunnelMode === 'named' || body.tunnelMode === 'custom')
            ? body.tunnelMode
            : current.tunnelMode ?? 'quick'
        const publicUrl =
          isRecord(body) && typeof body.publicUrl === 'string'
            ? body.publicUrl.trim()
            : current.publicUrl ?? ''
        const tunnelToken =
          isRecord(body) && typeof body.tunnelToken === 'string' && body.tunnelToken.trim()
            ? body.tunnelToken.trim()
            : current.tunnelToken
        await store.updateConfig({
          muse: {
            accessToken: token,
            tunnelMode,
            localPort: current.localPort ?? 17464,
            ...(tunnelToken ? { tunnelToken } : {}),
            publicUrl,
            allowRemoteApproval: current.allowRemoteApproval ?? false,
            syncWaitSec: current.syncWaitSec ?? 45,
            enabled: true,
          },
        })
        supervisor.syncWithConfig('muse')
        return jsonRes(
          {
            config: await store.getMaskedConfig(),
            platforms: supervisor.getStatuses(),
            accessToken: token,
          },
          200,
          { 'cache-control': 'no-store', ...corsHeaders },
        )
      }
      if (req.method === 'POST' && tail[1] === 'rotate-token') {
        const token = generateMuseAccessToken()
        await store.updateConfig({
          muse: {
            accessToken: token,
            enabled: true,
          },
        })
        supervisor.syncWithConfig('muse')
        return jsonRes(
          {
            config: await store.getMaskedConfig(),
            platforms: supervisor.getStatuses(),
            accessToken: token,
          },
          200,
          { 'cache-control': 'no-store', ...corsHeaders },
        )
      }
      if (req.method === 'POST' && tail[1] === 'reveal-token') {
        const token = store.readDecryptedSync().muse?.accessToken?.trim() ?? ''
        if (!token) return jsonRes({ error: '尚未生成 Muse Access Token' }, 404, corsHeaders)
        return jsonRes({ accessToken: token }, 200, { 'cache-control': 'no-store', ...corsHeaders })
      }
      if (req.method === 'POST' && tail[1] === 'unbind') {
        await store.updateConfig({
          muse: {
            accessToken: undefined,
            tunnelToken: undefined,
            publicUrl: undefined,
            allowedUsers: [],
            pairedUsers: [],
            enabled: false,
          },
        })
        supervisor.syncWithConfig('muse')
        return jsonRes(await store.getMaskedConfig(), 200, corsHeaders)
      }
    }

    // --- 通用配置读写 GET/PUT /api/adapters ---
    if (tail.length === 0 && req.method === 'GET') {
      return jsonRes(await store.getMaskedConfig(), 200, corsHeaders)
    }
    if (tail.length === 0 && req.method === 'PUT') {
      const body = await req.json().catch(() => null)
      const { patch, touchedPlatforms } = parsePatch(body)
      await store.updateConfig(patch)
      if (touchedPlatforms.length > 0) {
        for (const p of touchedPlatforms) supervisor.syncWithConfig(p)
      } else if ('defaultProjectDir' in patch || 'allowedProjectRoots' in patch || 'serverUrl' in patch) {
        supervisor.syncWithConfig()
      }
      return jsonRes(await store.getMaskedConfig(), 200, corsHeaders)
    }

    return jsonRes({ error: `未找到 IM 接口: ${req.method} ${url.pathname}` }, 404, corsHeaders)
  } catch (err) {
    return jsonRes({ error: err instanceof Error ? err.message : String(err) }, 400, corsHeaders)
  }
}
