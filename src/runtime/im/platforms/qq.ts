/**
 * QQ 机器人适配器（@tencent-connect/qqbot-nodejs WS 网关 + 私聊 stream_messages 流式输出）
 */

import {
  MediaFileType,
  QQBot,
  type QQBotInboundMessage,
  type ReplyTarget,
  type StreamSession,
} from '@tencent-connect/qqbot-nodejs'
import { ImChatRuntime, type ChatPort, type ResponseStream } from '../common/chatRuntime.js'
import { splitMessage } from '../common/format.js'
import type { WorkerHealthReporter } from '../common/healthReporter.js'
import type { QqAdapterConfig } from '../types.js'

const QQ_TEXT_LIMIT = 1_500
const QQ_STREAM_THROTTLE_MS = 600
const TYPING_SECONDS = 30

export type QqNormalizedAttachment = {
  content_type?: string
  url?: string
  filename?: string
  size?: number
  asr_refer_text?: string
}

export type QqNormalizedPayload = {
  chatId: string
  userId: string
  displayName: string
  text: string
  dedupKey: string
  messageId?: string
  attachments: QqNormalizedAttachment[]
}

/**
 * 将 @tencent-connect/qqbot-nodejs 的 InboundMessage 归一化为统一入站结构：
 *   - 仅路由私聊（kind === 'c2c'），忽略机器人自身消息；
 *   - 兼容新版 author.{id,name,isBot} 与旧版 senderId/senderName/senderIsBot；
 *   - 自动提取 QQ 语音消息内置 ASR 转写文本（asr_refer_text）。
 */
export function extractQqPayload(
  message: Pick<
    QQBotInboundMessage,
    'kind' | 'senderId' | 'senderName' | 'senderIsBot' | 'author' | 'content' | 'messageId' | 'timestamp' | 'attachments'
  > | null | undefined,
): QqNormalizedPayload | null {
  if (!message) return null
  if (message.kind !== 'c2c') return null
  if (message.senderIsBot || message.author?.isBot) return null

  const userId = (message.author?.id || message.senderId || '').trim()
  if (!userId) return null

  const displayName = (message.author?.name || message.senderName || 'QQ User').trim() || 'QQ User'
  const rawAtts = (message.attachments ?? []).filter(item => Boolean(item?.url))
  const transcripts = rawAtts
    .map(item => item.asr_refer_text?.trim())
    .filter((v): v is string => Boolean(v))

  const text = [message.content?.trim(), ...transcripts].filter(Boolean).join('\n').trim()
  const messageId = message.messageId?.trim() || undefined
  const dedupKey = `qq:${messageId || `${userId}:${message.timestamp ?? ''}:${text.slice(0, 32)}`}`

  return {
    chatId: userId,
    userId,
    displayName,
    text,
    dedupKey,
    messageId,
    // 已有语音转写文本的附件不再重复下载音频
    attachments: rawAtts.filter(item => !item.asr_refer_text),
  }
}

export async function runQqAdapter(opts: {
  config: QqAdapterConfig
  serverBaseUrl: string
  authToken?: string
  defaultWorkDir: string
  allowedProjectRoots: string[]
  health: WorkerHealthReporter
}): Promise<() => Promise<void>> {
  if (!opts.config.appId || !opts.config.appSecret) {
    process.exit(0)
  }

  const bot = new QQBot({
    appId: opts.config.appId,
    appSecret: opts.config.appSecret,
    accountId: opts.config.appId,
    transport: 'websocket',
    tokenPrefetch: 'sync',
    logger: {
      debug: () => {},
      info: () => {},
      warn: (...args: unknown[]) => console.warn('[QQ][sdk]', ...args),
      error: (...args: unknown[]) => console.error('[QQ][sdk]', ...args),
    },
  })

  const replyTargets = new Map<string, ReplyTarget>()

  function targetFor(chatId: string): ReplyTarget {
    return replyTargets.get(chatId) ?? { scope: 'c2c', targetId: chatId }
  }

  async function sendPlainText(chatId: string, text: string): Promise<void> {
    const target = targetFor(chatId)
    for (const chunk of splitMessage(text, QQ_TEXT_LIMIT)) {
      await bot.sendText(target, chunk)
    }
  }

  class QqResponse implements ResponseStream {
    private session: StreamSession | null = null
    private accumulated = ''
    private streamed = 0
    private failed = false

    constructor(private readonly chatId: string) {
      const target = targetFor(chatId)
      if (target.scope !== 'c2c' || !target.msgId) return
      try {
        this.session = bot.openStream({ target, throttleMs: QQ_STREAM_THROTTLE_MS })
      } catch {
        this.session = null
      }
    }

    async append(delta: string): Promise<void> {
      if (!delta) return
      this.accumulated += delta
      if (!this.session || this.failed) return
      try {
        await this.session.update(this.accumulated)
        this.streamed = this.accumulated.length
      } catch {
        this.failed = true
      }
    }

    async finish(): Promise<void> {
      const session = this.session
      this.session = null
      if (session && !this.failed) {
        try {
          await session.complete()
          this.accumulated = ''
          return
        } catch {
          /* fall through to send remainder */
        }
      }
      session?.cancel()
      const remainder = this.accumulated.slice(this.streamed).trim()
      this.accumulated = ''
      if (remainder) await sendPlainText(this.chatId, remainder)
    }
  }

  const port: ChatPort = {
    platform: 'qq',
    logPrefix: '[QQ]',
    streamThrottleMs: QQ_STREAM_THROTTLE_MS,
    sendNotice: sendPlainText,
    createResponse(chatId) {
      return new QqResponse(chatId)
    },
    async sendImage(chatId, image) {
      await bot.sendMedia({
        target: targetFor(chatId),
        fileType: MediaFileType.IMAGE,
        buffer: image.buffer,
        fileName: image.filename,
      })
    },
    async setTyping(chatId, active) {
      if (!active) return
      const target = targetFor(chatId)
      if (target.scope !== 'c2c') return
      await bot.sendTyping(target, TYPING_SECONDS).catch(() => {})
    },
  }

  const runtime = new ImChatRuntime(port, {
    serverBaseUrl: opts.serverBaseUrl,
    authToken: opts.authToken,
    defaultWorkDir: opts.defaultWorkDir,
    allowedProjectRoots: opts.allowedProjectRoots,
    health: opts.health,
  })

  // 严格按 QQBotEventMap 强类型签名监听（message 回调为 (ctx, msg) 双参数！）
  bot.on('ready', () => {
    console.log(`[QQ] Gateway ready (appId=${opts.config.appId})`)
    opts.health.setOnline(opts.config.appId)
  })
  bot.on('resumed', () => {
    console.log('[QQ] Gateway session resumed')
    opts.health.setOnline(opts.config.appId)
  })
  bot.on('disconnected', ev => {
    console.warn('[QQ] Gateway disconnected:', ev?.reason || ev?.code || 'unknown')
    opts.health.setReconnecting(ev?.reason || 'QQ 网关连接断开，正在重连')
  })
  bot.on('error', err => {
    console.error('[QQ] Gateway error:', err.message)
    opts.health.setReconnecting(err.message)
  })
  bot.on('message', async (_ctx, msg) => {
    const payload = extractQqPayload(msg)
    if (!payload) return

    replyTargets.set(payload.chatId, {
      scope: 'c2c',
      targetId: payload.chatId,
      msgId: payload.messageId,
    })

    const loadAttachments =
      payload.attachments.length > 0
        ? async () => {
            const out: Array<{ buffer: Buffer; name: string; mimeType: string }> = []
            for (const att of payload.attachments) {
              const url = String(att.url || '')
              if (!url.startsWith('https://')) continue
              try {
                const res = await fetch(url, { signal: AbortSignal.timeout(60_000) })
                if (!res.ok) continue
                out.push({
                  buffer: Buffer.from(await res.arrayBuffer()),
                  name: String(att.filename || `qq-${payload.messageId || Date.now()}`),
                  mimeType: String(att.content_type || 'application/octet-stream'),
                })
              } catch {
                /* skip failed attachment */
              }
            }
            return out
          }
        : undefined

    await runtime.handleInbound({
      dedupKey: payload.dedupKey,
      chatId: payload.chatId,
      senderId: payload.userId,
      senderName: payload.displayName,
      text: payload.text,
      loadAttachments,
    })
  })

  // QQBot.start() 会一直 pending 直到调用 stop() 或发生不可恢复错误，必须在后台启动
  let stopping = false
  void bot.start().catch(err => {
    if (stopping) return
    const message = err instanceof Error ? err.message : String(err)
    console.error('[QQ] Failed to start:', message)
    opts.health.setError(message)
    void opts.health.push().finally(() => process.exit(1))
  })

  return async () => {
    stopping = true
    runtime.stop()
    try {
      bot.stop()
    } catch {
      /* ignore */
    }
  }
}
