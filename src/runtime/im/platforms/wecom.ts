/**
 * 企业微信智能机器人适配器（官方 @wecom/aibot-node-sdk WS 长连接 + streamId 流式气泡）
 */

import * as crypto from 'node:crypto'
import { WSClient } from '@wecom/aibot-node-sdk'
import { ImChatRuntime, type ChatPort, type ResponseStream } from '../common/chatRuntime.js'
import { splitMessageByBytes, utf8Length } from '../common/format.js'
import type { WorkerHealthReporter } from '../common/healthReporter.js'
import type { WecomAdapterConfig } from '../types.js'

const WECOM_STREAM_BYTE_LIMIT = 19_000
const WECOM_TEXT_BYTE_LIMIT = 4_000

type ReplyFrame = { headers: { req_id: string; [key: string]: unknown } }

export async function runWecomAdapter(opts: {
  config: WecomAdapterConfig
  serverBaseUrl: string
  authToken?: string
  defaultWorkDir: string
  allowedProjectRoots: string[]
  health: WorkerHealthReporter
}): Promise<() => Promise<void>> {
  if (!opts.config.botId || !opts.config.secret) {
    process.exit(0)
  }

  const client = new WSClient({
    botId: opts.config.botId,
    secret: opts.config.secret,
    logger: {
      debug: () => {},
      info: () => {},
      warn: (message: string, ...args: unknown[]) => console.warn('[WeCom][sdk]', message, ...args),
      error: (message: string, ...args: unknown[]) => console.error('[WeCom][sdk]', message, ...args),
    },
  })

  const replyFrames = new Map<string, ReplyFrame>()

  async function sendMarkdown(chatId: string, text: string): Promise<void> {
    for (const chunk of splitMessageByBytes(text, WECOM_TEXT_BYTE_LIMIT)) {
      await client.sendMessage(chatId, { msgtype: 'markdown', markdown: { content: chunk } })
    }
  }

  class WecomResponse implements ResponseStream {
    private readonly streamId = crypto.randomUUID().replace(/-/g, '')
    private readonly frame: ReplyFrame | undefined
    private streamed = ''
    private overflow = ''
    private streamStarted = false
    private streamClosed = false

    constructor(private readonly chatId: string) {
      this.frame = replyFrames.get(chatId)
    }

    async append(delta: string): Promise<void> {
      if (!delta) return
      if (this.streamClosed) {
        this.overflow += delta
        return
      }
      const next = this.streamed + delta
      if (utf8Length(next) > WECOM_STREAM_BYTE_LIMIT) {
        await this.flushStream(true)
        this.streamClosed = true
        this.overflow += delta
        return
      }
      this.streamed = next
      if (this.frame && (client as any).hasPendingReplyAck?.(this.frame)) return
      await this.flushStream(false)
    }

    async finish(): Promise<void> {
      if (!this.streamClosed) {
        await this.flushStream(true)
        this.streamClosed = true
      }
      const tail = this.overflow.trim()
      this.overflow = ''
      if (tail) await sendMarkdown(this.chatId, tail)
    }

    private async flushStream(finished: boolean): Promise<void> {
      if (!this.streamStarted && !this.streamed.trim()) return
      if (!this.frame) {
        if (finished && this.streamed.trim()) await sendMarkdown(this.chatId, this.streamed)
        return
      }
      try {
        await client.replyStream(this.frame, this.streamId, this.streamed, finished)
        this.streamStarted = true
      } catch {
        if (finished && this.streamed.trim()) {
          await sendMarkdown(this.chatId, this.streamed).catch(() => {})
        }
      }
    }
  }

  const port: ChatPort = {
    platform: 'wecom',
    logPrefix: '[WeCom]',
    streamThrottleMs: 350,
    sendNotice: sendMarkdown,
    createResponse(chatId) {
      return new WecomResponse(chatId)
    },
  }

  const runtime = new ImChatRuntime(port, {
    serverBaseUrl: opts.serverBaseUrl,
    authToken: opts.authToken,
    defaultWorkDir: opts.defaultWorkDir,
    allowedProjectRoots: opts.allowedProjectRoots,
    health: opts.health,
  })

  ;(client as any).on('authenticated', () => {
    opts.health.setOnline(opts.config.botId)
  })
  ;(client as any).on('disconnected', (reason?: string) => {
    opts.health.setReconnecting(reason || '企业微信长连接已断开，正在重连')
  })
  ;(client as any).on('message', (frame: any) => {
    const body = frame?.body
    if (!body) return
    const senderId = String(body?.from?.userid || body?.from?.user_id || '').trim()
    const chatId = String(body?.chatid || senderId).trim()
    const msgId = String(body?.msgid || frame?.headers?.req_id || Date.now())
    if (!senderId || !chatId) return
    if (frame?.headers?.req_id) {
      replyFrames.set(chatId, frame as ReplyFrame)
    }

    const msgType = String(body?.msgtype || 'text')
    let text = ''
    if (msgType === 'text') text = String(body?.text?.content ?? '')
    else if (msgType === 'voice') text = String(body?.voice?.content ?? '')
    else if (msgType === 'mixed' && Array.isArray(body?.mixed?.msg_item)) {
      text = body.mixed.msg_item
        .filter((it: any) => it?.msgtype === 'text')
        .map((it: any) => String(it?.text?.content ?? ''))
        .join('\n')
    }

    const mediaItems: Array<{ url: string; aesKey?: string; name: string; mimeType: string }> = []
    if (msgType === 'image' && body?.image?.url) {
      mediaItems.push({ url: body.image.url, aesKey: body.image.aeskey, name: `wecom-${msgId}.png`, mimeType: 'image/png' })
    } else if (msgType === 'file' && body?.file?.url) {
      mediaItems.push({ url: body.file.url, aesKey: body.file.aeskey, name: body.file.name || `wecom-${msgId}`, mimeType: 'application/octet-stream' })
    }

    const loadAttachments =
      mediaItems.length > 0
        ? async () => {
            const out: Array<{ buffer: Buffer; name: string; mimeType: string }> = []
            for (const item of mediaItems) {
              try {
                const downloaded = (await (client as any).downloadFile(item.url, item.aesKey)) as { buffer?: Buffer } | Buffer
                const buffer = Buffer.isBuffer(downloaded) ? downloaded : downloaded?.buffer
                if (buffer) out.push({ buffer, name: item.name, mimeType: item.mimeType })
              } catch {
                /* skip failed file */
              }
            }
            return out
          }
        : undefined

    void runtime.handleInbound({
      dedupKey: `wecom:${msgId}`,
      chatId,
      senderId,
      senderName: senderId,
      text,
      loadAttachments,
    })
  })

  await client.connect()
  opts.health.setOnline(opts.config.botId)

  return async () => {
    runtime.stop()
    try {
      client.disconnect()
    } catch {
      /* ignore */
    }
  }
}
