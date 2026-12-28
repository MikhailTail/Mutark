/**
 * 飞书 / Lark 适配器
 *
 * - 官方 WSClient 长连接（免公网地址），支持 feishu / lark 域名；
 * - CardKit 2.0 5 步流式卡片（含思考链尾部摘要 + 工具执行轨迹 + 限流 230020 / 表格超限 230099 自动降级 patch）；
 * - 交互式审批卡片（允许 / 本会话永久允许 / 拒绝 按钮回调 `card.action.trigger`）；
 * - 支持私聊文本、富文本、图片/文件入站与本地图片出站。
 */

import * as Lark from '@larksuiteoapi/node-sdk'
import type { PermissionRequestPayload } from '../../shared/events.js'
import { ImChatRuntime, type ChatPort, type ResponseStream } from '../common/chatRuntime.js'
import { formatPermissionRequestText, splitMessage } from '../common/format.js'
import type { WorkerHealthReporter } from '../common/healthReporter.js'
import { parsePermitCallbackData } from '../common/permission.js'
import type { FeishuAdapterConfig } from '../types.js'

const STREAMING_ELEMENT_ID = 'streaming_content'
const MAX_THINKING_TAIL = 600

function buildStreamingCardJson(initialMarkdown: string, streaming: boolean): Record<string, unknown> {
  return {
    schema: '2.0',
    config: {
      wide_screen_mode: true,
      streaming_mode: streaming,
      summary: { content: 'Mutark 回复中...' },
    },
    body: {
      elements: [
        {
          tag: 'markdown',
          element_id: STREAMING_ELEMENT_ID,
          content: initialMarkdown || '⏳ 思考中...',
        },
      ],
    },
  }
}

function buildPermissionCardJson(req: PermissionRequestPayload): Record<string, unknown> {
  const body = formatPermissionRequestText(req, false)
  return {
    schema: '2.0',
    config: { wide_screen_mode: true },
    header: {
      title: { tag: 'plain_text', content: '🔐 Mutark 工具权限审批' },
      template: 'orange',
    },
    body: {
      elements: [
        { tag: 'markdown', content: body },
        {
          tag: 'column_set',
          flex_mode: 'none',
          columns: [
            {
              tag: 'column',
              width: 'auto',
              elements: [
                {
                  tag: 'button',
                  text: { tag: 'plain_text', content: '允许本次' },
                  type: 'primary',
                  value: { action: `permit:${req.requestId}:yes` },
                },
              ],
            },
            {
              tag: 'column',
              width: 'auto',
              elements: [
                {
                  tag: 'button',
                  text: { tag: 'plain_text', content: '本会话永久允许' },
                  type: 'default',
                  value: { action: `permit:${req.requestId}:always` },
                },
              ],
            },
            {
              tag: 'column',
              width: 'auto',
              elements: [
                {
                  tag: 'button',
                  text: { tag: 'plain_text', content: '拒绝' },
                  type: 'danger',
                  value: { action: `permit:${req.requestId}:no` },
                },
              ],
            },
          ],
        },
      ],
    },
  }
}

class FeishuStreamingResponse implements ResponseStream {
  private cardId: string | null = null
  private messageId: string | null = null
  private sequence = 0
  private text = ''
  private thinking = ''
  private tools: string[] = []
  private degraded = false
  private consecutiveErrors = 0
  private closed = false

  constructor(
    private readonly client: Lark.Client,
    private readonly chatId: string,
    private readonly useStreamingCard: boolean,
  ) {}

  async append(delta: string): Promise<void> {
    if (this.closed || !delta) return
    this.text += delta
    await this.pushUpdate()
  }

  async appendThinking(delta: string): Promise<void> {
    if (this.closed || !delta) return
    this.thinking = (this.thinking + delta).slice(-MAX_THINKING_TAIL)
    if (!this.text) await this.pushUpdate()
  }

  async appendToolStatus(line: string): Promise<void> {
    if (this.closed || !line) return
    this.tools.push(line)
    if (this.tools.length > 6) this.tools.shift()
    await this.pushUpdate()
  }

  async finish(): Promise<void> {
    if (this.closed) return
    this.closed = true
    const finalMd = this.composeMarkdown(true)
    if (!finalMd.trim()) return

    if (!this.useStreamingCard || this.degraded || !this.cardId) {
      if (this.messageId) {
        await this.patchCardMessage(finalMd)
      } else {
        await sendFeishuText(this.client, this.chatId, finalMd)
      }
      return
    }

    try {
      this.sequence += 1
      await (this.client.cardkit.v1.card.settings as any)({
        path: { card_id: this.cardId },
        data: {
          settings: JSON.stringify({ streaming_mode: false }),
          sequence: this.sequence,
        },
      })
      this.sequence += 1
      await (this.client.cardkit.v1.card.update as any)({
        path: { card_id: this.cardId },
        data: {
          card: {
            type: 'card_json',
            data: JSON.stringify(buildStreamingCardJson(finalMd, false)),
          },
          sequence: this.sequence,
        },
      })
    } catch {
      if (this.messageId) {
        await this.patchCardMessage(finalMd)
      } else {
        await sendFeishuText(this.client, this.chatId, finalMd)
      }
    }
  }

  async abort(reason?: string): Promise<void> {
    if (reason) this.text += `\n\n> ⏹ ${reason}`
    await this.finish()
  }

  private composeMarkdown(final: boolean): string {
    const parts: string[] = []
    if (!final && this.thinking && !this.text) {
      parts.push(`> 💭 思考中...\n> ${this.thinking.replace(/\n/g, '\n> ')}`)
    }
    if (this.tools.length > 0 && !final) {
      parts.push(this.tools.map(t => `> ${t}`).join('\n'))
    }
    if (this.text) {
      parts.push(this.text)
    }
    return parts.join('\n\n')
  }

  private async ensureCard(initialMd: string): Promise<boolean> {
    if (this.cardId) return true
    if (!this.useStreamingCard || this.degraded) return false
    try {
      const resp = (await this.client.cardkit.v1.card.create({
        data: {
          type: 'card_json',
          data: JSON.stringify(buildStreamingCardJson(initialMd, true)),
        },
      })) as any
      const cardId = resp?.data?.card_id ?? resp?.card_id
      if (!cardId) throw new Error('missing card_id')
      this.cardId = cardId
      const msgResp = (await this.client.im.v1.message.create({
        params: { receive_id_type: 'chat_id' },
        data: {
          receive_id: this.chatId,
          msg_type: 'interactive',
          content: JSON.stringify({ type: 'card', data: { card_id: cardId } }),
        },
      })) as any
      this.messageId = msgResp?.data?.message_id ?? null
      return true
    } catch (err) {
      console.warn('[Feishu] CardKit create failed, falling back to plain text:', err instanceof Error ? err.message : err)
      this.degraded = true
      return false
    }
  }

  private async pushUpdate(): Promise<void> {
    if (!this.useStreamingCard || this.degraded) return
    const md = this.composeMarkdown(false)
    if (!md.trim()) return
    const ok = await this.ensureCard(md)
    if (!ok || !this.cardId) return

    try {
      this.sequence += 1
      const resp = (await (this.client.cardkit.v1.cardElement.content as any)({
        path: { card_id: this.cardId, element_id: STREAMING_ELEMENT_ID },
        data: { content: md, sequence: this.sequence },
      })) as any
      if (resp?.code && resp.code !== 0) {
        if (resp.code === 230020) return // 速率限制：跳过本帧
        if (resp.code === 230099) {
          this.degraded = true
          return
        }
        throw new Error(`code=${resp.code} ${resp.msg ?? ''}`)
      }
      this.consecutiveErrors = 0
    } catch {
      this.consecutiveErrors += 1
      if (this.consecutiveErrors >= 3) {
        this.degraded = true
      }
    }
  }

  private async patchCardMessage(md: string): Promise<void> {
    if (!this.messageId) return
    try {
      await this.client.im.v1.message.patch({
        path: { message_id: this.messageId },
        data: {
          content: JSON.stringify(buildStreamingCardJson(md.slice(0, 28_000), false)),
        },
      })
    } catch {
      await sendFeishuText(this.client, this.chatId, md)
    }
  }
}

async function sendFeishuText(client: Lark.Client, chatId: string, text: string): Promise<void> {
  for (const chunk of splitMessage(text, 3_800)) {
    await client.im.v1.message.create({
      params: { receive_id_type: 'chat_id' },
      data: {
        receive_id: chatId,
        msg_type: 'text',
        content: JSON.stringify({ text: chunk }),
      },
    })
  }
}

function extractFeishuText(msgType: string, rawContent: string): string {
  try {
    const parsed = JSON.parse(rawContent)
    if (msgType === 'text') return String(parsed?.text ?? '')
    if (msgType === 'post') {
      const blocks: string[] = []
      const body = parsed?.zh_cn ?? parsed?.en_us ?? parsed
      if (body?.title) blocks.push(String(body.title))
      if (Array.isArray(body?.content)) {
        for (const row of body.content) {
          if (!Array.isArray(row)) continue
          const line = row
            .map((el: any) => (el?.tag === 'text' || el?.tag === 'a' ? String(el.text ?? '') : ''))
            .join('')
          if (line.trim()) blocks.push(line)
        }
      }
      return blocks.join('\n')
    }
  } catch {
    /* ignore */
  }
  return ''
}

export async function runFeishuAdapter(opts: {
  config: FeishuAdapterConfig
  serverBaseUrl: string
  authToken?: string
  defaultWorkDir: string
  allowedProjectRoots: string[]
  health: WorkerHealthReporter
}): Promise<() => Promise<void>> {
  if (!opts.config.appId || !opts.config.appSecret) {
    process.exit(0)
  }

  const domain = opts.config.domain === 'lark' ? Lark.Domain.Lark : Lark.Domain.Feishu
  const client = new Lark.Client({
    appId: opts.config.appId,
    appSecret: opts.config.appSecret,
    appType: Lark.AppType.SelfBuild,
    domain,
  })

  const useStreamingCard = opts.config.streamingCard !== false

  const port: ChatPort = {
    platform: 'feishu',
    logPrefix: '[Feishu]',
    streamThrottleMs: 350,
    async sendNotice(chatId, text) {
      await sendFeishuText(client, chatId, text)
    },
    createResponse(chatId) {
      return new FeishuStreamingResponse(client, chatId, useStreamingCard)
    },
    async sendPermissionPrompt(chatId, req) {
      try {
        await client.im.v1.message.create({
          params: { receive_id_type: 'chat_id' },
          data: {
            receive_id: chatId,
            msg_type: 'interactive',
            content: JSON.stringify(buildPermissionCardJson(req)),
          },
        })
      } catch {
        await sendFeishuText(client, chatId, formatPermissionRequestText(req, true))
      }
    },
    async sendImage(chatId, image) {
      const resp = (await client.im.v1.image.create({
        data: {
          image_type: 'message',
          image: image.buffer,
        },
      })) as any
      const imageKey = resp?.data?.image_key ?? resp?.image_key
      if (!imageKey) return
      await client.im.v1.message.create({
        params: { receive_id_type: 'chat_id' },
        data: {
          receive_id: chatId,
          msg_type: 'image',
          content: JSON.stringify({ image_key: imageKey }),
        },
      })
    },
  }

  const runtime = new ImChatRuntime(port, {
    serverBaseUrl: opts.serverBaseUrl,
    authToken: opts.authToken,
    defaultWorkDir: opts.defaultWorkDir,
    allowedProjectRoots: opts.allowedProjectRoots,
    health: opts.health,
  })

  const dispatcher = new Lark.EventDispatcher({
    encryptKey: opts.config.encryptKey || undefined,
    verificationToken: opts.config.verificationToken || undefined,
  }).register({
    'im.message.receive_v1': async (data: any) => {
      const message = data?.message
      const sender = data?.sender
      if (!message?.chat_id || !message?.message_id) return
      if (sender?.sender_type === 'app') return
      const senderId = sender?.sender_id?.open_id || sender?.sender_id?.user_id || ''
      if (!senderId) return

      const msgType = String(message.message_type ?? 'text')
      const rawContent = String(message.content ?? '')
      const text = extractFeishuText(msgType, rawContent)

      const loadAttachments =
        msgType === 'image' || msgType === 'file'
          ? async () => {
              try {
                const parsed = JSON.parse(rawContent)
                const fileKey = msgType === 'image' ? parsed?.image_key : parsed?.file_key
                if (!fileKey) return []
                const res = (await client.im.v1.messageResource.get({
                  path: { message_id: message.message_id, file_key: fileKey },
                  params: { type: msgType === 'image' ? 'image' : 'file' },
                })) as any
                const stream = res?.getReadableStream?.()
                if (!stream) return []
                const chunks: Buffer[] = []
                for await (const chunk of stream) {
                  chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk))
                }
                const buffer = Buffer.concat(chunks)
                return [
                  {
                    buffer,
                    name: parsed?.file_name || (msgType === 'image' ? `feishu-${fileKey}.png` : `feishu-${fileKey}`),
                    mimeType: msgType === 'image' ? 'image/png' : 'application/octet-stream',
                  },
                ]
              } catch {
                return []
              }
            }
          : undefined

      void runtime.handleInbound({
        dedupKey: `feishu:${message.message_id}`,
        chatId: String(message.chat_id),
        senderId,
        senderName: senderId,
        text,
        loadAttachments,
      })
    },
    'card.action.trigger': async (data: any) => {
      const actionVal = data?.action?.value?.action
      const chatId = data?.context?.open_chat_id
      const openId = data?.operator?.open_id
      if (typeof actionVal === 'string' && chatId && openId) {
        const decision = parsePermitCallbackData(actionVal)
        if (decision) {
          void runtime.handlePermissionCallback(String(chatId), String(openId), decision)
          return {
            toast: {
              type: decision.allowed ? 'success' : 'info',
              content: decision.allowed ? '已提交允许决策' : '已拒绝该调用',
            },
          }
        }
      }
      return {}
    },
  } as any)

  const wsClient = new Lark.WSClient({
    appId: opts.config.appId,
    appSecret: opts.config.appSecret,
    domain,
    loggerLevel: Lark.LoggerLevel.warn,
  })

  await wsClient.start({ eventDispatcher: dispatcher })
  opts.health.setOnline(opts.config.appId)

  return async () => {
    runtime.stop()
    try {
      ;(wsClient as any).close?.()
    } catch {
      /* ignore */
    }
  }
}
