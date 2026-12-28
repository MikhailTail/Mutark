/**
 * 微信（iLink）适配器 —— 35s HTTP 长轮询 + 输入中状态 + 认证过期精确识别
 */

import { ImChatRuntime, type ChatPort, type ResponseStream } from '../common/chatRuntime.js'
import { convertMarkdownTablesToBullets, splitMessage } from '../common/format.js'
import type { WorkerHealthReporter } from '../common/healthReporter.js'
import {
  extractWechatText,
  getWechatConfig,
  getWechatUpdates,
  isWechatAuthenticationError,
  sendWechatText,
  sendWechatTyping,
  WECHAT_DEFAULT_BASE_URL,
} from '../qrAuth/wechat.js'
import type { WechatAdapterConfig } from '../types.js'

const WECHAT_TEXT_LIMIT = 1_500

export async function runWechatAdapter(opts: {
  config: WechatAdapterConfig
  serverBaseUrl: string
  authToken?: string
  defaultWorkDir: string
  allowedProjectRoots: string[]
  health: WorkerHealthReporter
}): Promise<() => Promise<void>> {
  if (!opts.config.accountId || !opts.config.botToken) {
    process.exit(0)
  }

  const baseUrl = opts.config.baseUrl || WECHAT_DEFAULT_BASE_URL
  const token = opts.config.botToken
  const contextTokens = new Map<string, string>()
  const typingTickets = new Map<string, string>()

  async function sendFormattedText(chatId: string, text: string): Promise<void> {
    const clean = convertMarkdownTablesToBullets(text)
    const ctxToken = contextTokens.get(chatId)
    for (const chunk of splitMessage(clean, WECHAT_TEXT_LIMIT)) {
      await sendWechatText({
        baseUrl,
        token,
        to: chatId,
        text: chunk,
        contextToken: ctxToken,
      })
    }
  }

  class WechatResponse implements ResponseStream {
    private text = ''

    constructor(private readonly chatId: string) {}

    async append(delta: string): Promise<void> {
      this.text += delta
    }

    async finish(): Promise<void> {
      const finalText = this.text.trim()
      this.text = ''
      if (finalText) {
        await sendFormattedText(this.chatId, finalText)
      }
    }
  }

  const port: ChatPort = {
    platform: 'wechat',
    logPrefix: '[WeChat]',
    streamThrottleMs: 1_000,
    sendNotice: sendFormattedText,
    createResponse(chatId) {
      return new WechatResponse(chatId)
    },
    async setTyping(chatId, active) {
      try {
        let ticket = typingTickets.get(chatId)
        if (!ticket) {
          const cfg = await getWechatConfig({
            baseUrl,
            token,
            ilinkUserId: chatId,
            contextToken: contextTokens.get(chatId),
          })
          if (cfg.typing_ticket) {
            ticket = cfg.typing_ticket
            typingTickets.set(chatId, ticket)
          }
        }
        if (ticket) {
          await sendWechatTyping({
            baseUrl,
            token,
            ilinkUserId: chatId,
            typingTicket: ticket,
            status: active ? 'typing' : 'cancel',
          })
        }
      } catch {
        /* typing is best-effort */
      }
    },
  }

  const runtime = new ImChatRuntime(port, {
    serverBaseUrl: opts.serverBaseUrl,
    authToken: opts.authToken,
    defaultWorkDir: opts.defaultWorkDir,
    allowedProjectRoots: opts.allowedProjectRoots,
    health: opts.health,
  })

  let stopped = false
  let cursor = ''
  const ac = new AbortController()

  const pollLoop = async () => {
    let consecutiveErrs = 0
    while (!stopped) {
      try {
        const resp = await getWechatUpdates({
          baseUrl,
          token,
          getUpdatesBuf: cursor,
          signal: ac.signal,
        })
        consecutiveErrs = 0
        opts.health.setOnline(opts.config.accountId)
        if (resp.get_updates_buf) cursor = resp.get_updates_buf

        for (const msg of resp.msgs ?? []) {
          const senderId = (msg.from_user_id || '').trim()
          if (!senderId) continue
          if (msg.context_token) {
            contextTokens.set(senderId, msg.context_token)
          }
          const text = extractWechatText(msg.item_list).trim()
          if (!text) continue
          const dedupId = msg.message_id ?? msg.seq ?? msg.client_id ?? `${senderId}:${msg.create_time_ms}`
          void runtime.handleInbound({
            dedupKey: `wechat:${dedupId}`,
            chatId: senderId,
            senderId,
            senderName: senderId,
            text,
          })
        }
      } catch (err) {
        if (stopped) break
        if (isWechatAuthenticationError(err)) {
          opts.health.setAuthExpired('微信登录凭证已过期，请重新扫码绑定')
          await opts.health.push()
          process.exit(42)
        }
        consecutiveErrs += 1
        opts.health.setReconnecting(err instanceof Error ? err.message : String(err))
        const backoff = Math.min(2_000 * 2 ** Math.min(consecutiveErrs - 1, 5), 30_000)
        await new Promise(r => setTimeout(r, backoff))
      }
    }
  }

  void pollLoop()

  return async () => {
    stopped = true
    ac.abort()
    runtime.stop()
  }
}
