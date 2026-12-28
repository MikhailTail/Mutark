/**
 * QQ 机器人适配器（@tencent-connect/qqbot-nodejs WS 网关 + 私聊 stream_messages 流式输出）
 */

import { MediaFileType, QQBot, type ReplyTarget, type StreamSession } from '@tencent-connect/qqbot-nodejs'
import { ImChatRuntime, type ChatPort, type ResponseStream } from '../common/chatRuntime.js'
import { splitMessage } from '../common/format.js'
import type { WorkerHealthReporter } from '../common/healthReporter.js'
import type { QqAdapterConfig } from '../types.js'

const QQ_TEXT_LIMIT = 1_500
const QQ_STREAM_THROTTLE_MS = 600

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
      } as any)
    },
    async setTyping(chatId, active) {
      if (!active) return
      const target = targetFor(chatId)
      if (target.scope === 'c2c' && target.msgId) {
        await (bot as any).sendTyping?.(target, 30).catch(() => {})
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

  ;(bot as any).on('ready', () => {
    opts.health.setOnline(opts.config.appId)
  })
  ;(bot as any).on('error', (err: unknown) => {
    opts.health.setReconnecting(err instanceof Error ? err.message : String(err))
  })
  ;(bot as any).on('message', (msg: any) => {
    const senderId = String(msg?.sender?.id || msg?.author?.user_openid || msg?.author?.id || '').trim()
    const chatId = String(msg?.replyTarget?.targetId || senderId).trim()
    const msgId = String(msg?.id || msg?.replyTarget?.msgId || Date.now())
    if (!senderId || !chatId) return

    if (msg?.replyTarget) {
      replyTargets.set(chatId, msg.replyTarget as ReplyTarget)
    } else {
      replyTargets.set(chatId, { scope: 'c2c', targetId: chatId, msgId })
    }

    const text = String(msg?.content ?? '').trim()
    const rawAtts = Array.isArray(msg?.attachments) ? msg.attachments : []
    const loadAttachments =
      rawAtts.length > 0
        ? async () => {
            const out: Array<{ buffer: Buffer; name: string; mimeType: string }> = []
            for (const att of rawAtts) {
              const url = String(att?.url || '')
              if (!url.startsWith('https://')) continue
              try {
                const res = await fetch(url, { signal: AbortSignal.timeout(60_000) })
                if (!res.ok) continue
                out.push({
                  buffer: Buffer.from(await res.arrayBuffer()),
                  name: String(att.filename || `qq-${msgId}`),
                  mimeType: String(att.content_type || 'application/octet-stream'),
                })
              } catch {
                /* skip */
              }
            }
            return out
          }
        : undefined

    void runtime.handleInbound({
      dedupKey: `qq:${msgId}`,
      chatId,
      senderId,
      senderName: String(msg?.sender?.name || senderId),
      text,
      loadAttachments,
    })
  })

  await bot.start()
  opts.health.setOnline(opts.config.appId)

  return async () => {
    runtime.stop()
    try {
      await bot.stop()
    } catch {
      /* ignore */
    }
  }
}
