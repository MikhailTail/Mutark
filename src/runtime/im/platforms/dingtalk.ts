/**
 * 钉钉适配器（Stream 长连接 + AI Card 流式卡片 + 文本回退）
 */

import { DWClient, TOPIC_CARD, TOPIC_ROBOT } from 'dingtalk-stream'
import { ImChatRuntime, type ChatPort, type ResponseStream } from '../common/chatRuntime.js'
import { splitMessage } from '../common/format.js'
import type { WorkerHealthReporter } from '../common/healthReporter.js'
import { parsePermitCallbackData } from '../common/permission.js'
import type { DingtalkAdapterConfig } from '../types.js'

const DINGTALK_API = 'https://api.dingtalk.com'
const AI_CARD_TEMPLATE_ID = '02fcf2f4-5e02-4a85-b672-46d1f715543e.schema'

type DingTalkCardTarget =
  | { type: 'user'; userId: string }
  | { type: 'group'; openConversationId: string }

class DingTalkTokenCache {
  private cached: { token: string; expiresAt: number } | null = null

  constructor(
    private readonly clientId: string,
    private readonly clientSecret: string,
  ) {}

  async getToken(): Promise<string> {
    const now = Date.now()
    if (this.cached && this.cached.expiresAt > now + 60_000) {
      return this.cached.token
    }
    const res = await fetch(`${DINGTALK_API}/v1.0/oauth2/accessToken`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ appKey: this.clientId, appSecret: this.clientSecret }),
      signal: AbortSignal.timeout(15_000),
    })
    const data = (await res.json().catch(() => null)) as {
      accessToken?: string
      expireIn?: number
      message?: string
    } | null
    if (!res.ok || !data?.accessToken) {
      throw new Error(data?.message || `获取钉钉 accessToken 失败 (HTTP ${res.status})`)
    }
    this.cached = {
      token: data.accessToken,
      expiresAt: now + Number(data.expireIn ?? 7200) * 1000,
    }
    return data.accessToken
  }
}

async function dingtalkCardRequest(
  method: 'POST' | 'PUT',
  pathname: string,
  token: string,
  body: Record<string, unknown>,
): Promise<void> {
  const res = await fetch(`${DINGTALK_API}${pathname}`, {
    method,
    headers: {
      'content-type': 'application/json',
      'x-acs-dingtalk-access-token': token,
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(15_000),
  })
  if (!res.ok) {
    const txt = await res.text().catch(() => '')
    throw new Error(`DingTalk ${pathname} HTTP ${res.status}: ${txt.slice(0, 160)}`)
  }
}

class DingTalkAiCardResponse implements ResponseStream {
  private cardInstanceId: string | null = null
  private inputingStarted = false
  private failed = false
  private text = ''
  private closed = false

  constructor(
    private readonly tokens: DingTalkTokenCache,
    private readonly robotCode: string,
    private readonly target: DingTalkCardTarget | undefined,
    private readonly fallbackSend: (text: string) => Promise<void>,
  ) {}

  async append(delta: string): Promise<void> {
    if (this.closed || !delta) return
    this.text += delta
    if (this.failed || !this.target) return
    try {
      const token = await this.tokens.getToken()
      if (!this.cardInstanceId) {
        const outTrackId = `mutark_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`
        await dingtalkCardRequest('POST', '/v1.0/card/instances', token, {
          cardTemplateId: AI_CARD_TEMPLATE_ID,
          outTrackId,
          cardData: { cardParamMap: { config: JSON.stringify({ autoLayout: true }) } },
          callbackType: 'STREAM',
          imGroupOpenSpaceModel: { supportForward: true },
          imRobotOpenSpaceModel: { supportForward: true },
        })
        const deliverBody =
          this.target.type === 'group'
            ? {
                outTrackId,
                userIdType: 1,
                openSpaceId: `dtv1.card//IM_GROUP.${this.target.openConversationId}`,
                imGroupOpenDeliverModel: { robotCode: this.robotCode },
              }
            : {
                outTrackId,
                userIdType: 1,
                openSpaceId: `dtv1.card//IM_ROBOT.${this.target.userId}`,
                imRobotOpenDeliverModel: { spaceType: 'IM_ROBOT', robotCode: this.robotCode },
              }
        await dingtalkCardRequest('POST', '/v1.0/card/instances/deliver', token, deliverBody)
        this.cardInstanceId = outTrackId
      }

      if (!this.inputingStarted) {
        await dingtalkCardRequest('PUT', '/v1.0/card/instances', token, {
          outTrackId: this.cardInstanceId,
          cardData: {
            cardParamMap: {
              flowStatus: '2',
              msgContent: this.text,
              staticMsgContent: '',
              sys_full_json_obj: JSON.stringify({ order: ['msgContent'] }),
              config: JSON.stringify({ autoLayout: true }),
            },
          },
        })
        this.inputingStarted = true
      }

      await dingtalkCardRequest('PUT', '/v1.0/card/streaming', token, {
        outTrackId: this.cardInstanceId,
        guid: `${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
        key: 'msgContent',
        content: this.text,
        isFull: true,
        isFinalize: false,
        isError: false,
      })
    } catch {
      this.failed = true
    }
  }

  async finish(): Promise<void> {
    if (this.closed) return
    this.closed = true
    const finalText = this.text.trim()
    if (!finalText) return

    if (this.cardInstanceId && !this.failed) {
      try {
        const token = await this.tokens.getToken()
        await dingtalkCardRequest('PUT', '/v1.0/card/streaming', token, {
          outTrackId: this.cardInstanceId,
          guid: `${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
          key: 'msgContent',
          content: finalText,
          isFull: true,
          isFinalize: true,
          isError: false,
        })
        await dingtalkCardRequest('PUT', '/v1.0/card/instances', token, {
          outTrackId: this.cardInstanceId,
          cardUpdateOptions: { updateCardDataByKey: true },
          cardData: {
            cardParamMap: {
              flowStatus: '3',
              msgContent: finalText,
              staticMsgContent: '',
              sys_full_json_obj: JSON.stringify({ order: ['msgContent'] }),
              config: JSON.stringify({ autoLayout: true }),
            },
          },
        })
        return
      } catch {
        /* fallback to markdown below */
      }
    }
    await this.fallbackSend(finalText)
  }
}

export async function runDingtalkAdapter(opts: {
  config: DingtalkAdapterConfig
  serverBaseUrl: string
  authToken?: string
  defaultWorkDir: string
  allowedProjectRoots: string[]
  health: WorkerHealthReporter
}): Promise<() => Promise<void>> {
  if (!opts.config.clientId || !opts.config.clientSecret) {
    process.exit(0)
  }

  const tokens = new DingTalkTokenCache(opts.config.clientId, opts.config.clientSecret)
  const sessionWebhooks = new Map<string, string>()
  const cardTargets = new Map<string, DingTalkCardTarget>()

  async function sendMarkdown(chatId: string, text: string): Promise<void> {
    const webhook = sessionWebhooks.get(chatId)
    if (!webhook) return
    const token = await tokens.getToken()
    for (const chunk of splitMessage(text, 3_500)) {
      await fetch(webhook, {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          'x-acs-dingtalk-access-token': token,
        },
        body: JSON.stringify({
          msgtype: 'markdown',
          markdown: { title: 'Mutark', text: chunk },
        }),
        signal: AbortSignal.timeout(15_000),
      })
    }
  }

  const port: ChatPort = {
    platform: 'dingtalk',
    logPrefix: '[DingTalk]',
    streamThrottleMs: 450,
    sendNotice: sendMarkdown,
    createResponse(chatId) {
      return new DingTalkAiCardResponse(
        tokens,
        opts.config.clientId!,
        cardTargets.get(chatId),
        txt => sendMarkdown(chatId, txt),
      )
    },
  }

  const runtime = new ImChatRuntime(port, {
    serverBaseUrl: opts.serverBaseUrl,
    authToken: opts.authToken,
    defaultWorkDir: opts.defaultWorkDir,
    allowedProjectRoots: opts.allowedProjectRoots,
    health: opts.health,
  })

  const client = new DWClient({
    clientId: opts.config.clientId,
    clientSecret: opts.config.clientSecret,
    ...(opts.config.endpoint ? { endpoint: opts.config.endpoint } : {}),
    autoReconnect: true,
    keepAlive: true,
    debug: false,
  } as any)

  client.registerCallbackListener(TOPIC_ROBOT, (res: any) => {
    try {
      client.socketCallBackResponse(res.headers.messageId, { status: 'SUCCESS' })
    } catch {
      /* ignore */
    }
    let payload: any
    try {
      payload = typeof res.data === 'string' ? JSON.parse(res.data) : res.data
    } catch {
      return
    }
    const senderId = String(payload?.senderStaffId || payload?.senderId || '').trim()
    const isDirect = payload?.conversationType === '1'
    if (!isDirect) return
    const chatId = senderId
    if (!senderId) return

    if (payload?.sessionWebhook) {
      sessionWebhooks.set(chatId, String(payload.sessionWebhook))
    }
    cardTargets.set(chatId, { type: 'user', userId: senderId })

    let text = String(payload?.text?.content ?? payload?.markdown?.text ?? '').trim()
    if (!text && payload?.content) {
      const c = typeof payload.content === 'string'
        ? (() => { try { return JSON.parse(payload.content) } catch { return null } })()
        : payload.content
      if (typeof c?.text === 'string') text = c.text.trim()
      else if (Array.isArray(c?.richText)) {
        text = c.richText.map((it: any) => (typeof it?.text === 'string' ? it.text : '')).join('').trim()
      }
    }
    const msgId = String(payload?.msgId || res.headers?.messageId || Date.now())

    void runtime.handleInbound({
      dedupKey: `dingtalk:${msgId}`,
      chatId,
      senderId,
      senderName: String(payload?.senderNick || senderId),
      text,
    })
  })

  client.registerCallbackListener(TOPIC_CARD, (res: any) => {
    try {
      client.socketCallBackResponse(res.headers.messageId, { status: 'SUCCESS' })
    } catch {
      /* ignore */
    }
    let payload: any
    try {
      payload = typeof res.data === 'string' ? JSON.parse(res.data) : res.data
    } catch {
      return
    }
    const content = typeof payload?.content === 'string' ? JSON.parse(payload.content) : payload?.content
    const action = content?.cardPrivateData?.params?.action
    const senderId = String(payload?.userId || '').trim()
    const chatId = String(payload?.openSpaceId || senderId).replace(/^dtv1\.card\/\/IM_(?:ROBOT|GROUP)\./, '')
    if (typeof action === 'string' && senderId && chatId) {
      const decision = parsePermitCallbackData(action)
      if (decision) {
        void runtime.handlePermissionCallback(chatId, senderId, decision)
      }
    }
  })

  await client.connect()
  opts.health.setOnline(opts.config.clientId)

  return async () => {
    runtime.stop()
    try {
      client.disconnect()
    } catch {
      /* ignore */
    }
  }
}
