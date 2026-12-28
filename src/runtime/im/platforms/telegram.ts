/**
 * Telegram 适配器（grammY Long Polling + 原地编辑流式更新 + InlineKeyboard 审批 + 官方命令菜单）
 */

import { Bot, InlineKeyboard, InputFile } from 'grammy'
import type { PermissionRequestPayload } from '../../shared/events.js'
import { ImChatRuntime, type ChatPort, type ResponseStream } from '../common/chatRuntime.js'
import { formatPermissionRequestText, splitMessage } from '../common/format.js'
import type { WorkerHealthReporter } from '../common/healthReporter.js'
import { parsePermitCallbackData } from '../common/permission.js'
import type { TelegramAdapterConfig } from '../types.js'

const TG_TEXT_LIMIT = 4_000
const TG_EDIT_LIMIT = 3_900

class TelegramEditResponse implements ResponseStream {
  private messageId: number | null = null
  private text = ''
  private lastSentText = ''
  private closed = false

  constructor(
    private readonly bot: Bot,
    private readonly chatId: number,
  ) {}

  async append(delta: string): Promise<void> {
    if (this.closed || !delta) return
    this.text += delta
    // 超出单条编辑上限时等待 finish 分段发送，避免 editMessageText 400
    if (this.text.length > TG_EDIT_LIMIT) return
    await this.pushEdit()
  }

  async finish(): Promise<void> {
    if (this.closed) return
    this.closed = true
    const finalText = this.text.trim()
    if (!finalText) return

    const chunks = splitMessage(finalText, TG_TEXT_LIMIT)
    if (this.messageId && chunks.length > 0) {
      if (chunks[0] !== this.lastSentText) {
        await this.bot.api
          .editMessageText(this.chatId, this.messageId, chunks[0]!)
          .catch(() => {})
      }
      for (const extra of chunks.slice(1)) {
        await this.bot.api.sendMessage(this.chatId, extra)
      }
    } else {
      for (const chunk of chunks) {
        await this.bot.api.sendMessage(this.chatId, chunk)
      }
    }
  }

  private async pushEdit(): Promise<void> {
    const body = this.text.trim()
    if (!body || body === this.lastSentText) return
    try {
      if (!this.messageId) {
        const sent = await this.bot.api.sendMessage(this.chatId, body)
        this.messageId = sent.message_id
      } else {
        await this.bot.api.editMessageText(this.chatId, this.messageId, body)
      }
      this.lastSentText = body
    } catch {
      /* ignore transient Telegram 429 / message not modified */
    }
  }
}

export async function runTelegramAdapter(opts: {
  config: TelegramAdapterConfig
  serverBaseUrl: string
  authToken?: string
  defaultWorkDir: string
  allowedProjectRoots: string[]
  health: WorkerHealthReporter
}): Promise<() => Promise<void>> {
  if (!opts.config.botToken) {
    process.exit(0)
  }

  const bot = new Bot(opts.config.botToken)

  async function sendText(chatId: string, text: string): Promise<void> {
    const id = Number(chatId)
    for (const chunk of splitMessage(text, TG_TEXT_LIMIT)) {
      await bot.api.sendMessage(id, chunk)
    }
  }

  const port: ChatPort = {
    platform: 'telegram',
    logPrefix: '[Telegram]',
    streamThrottleMs: 800,
    sendNotice: sendText,
    createResponse(chatId) {
      return new TelegramEditResponse(bot, Number(chatId))
    },
    async sendPermissionPrompt(chatId, req: PermissionRequestPayload) {
      const keyboard = new InlineKeyboard()
        .text('✅ 允许', `permit:${req.requestId}:yes`)
        .text('🔓 本会话永久允许', `permit:${req.requestId}:always`)
        .row()
        .text('❌ 拒绝', `permit:${req.requestId}:no`)
      await bot.api.sendMessage(Number(chatId), formatPermissionRequestText(req, false), {
        reply_markup: keyboard,
      })
    },
    async sendImage(chatId, image) {
      await bot.api.sendPhoto(Number(chatId), new InputFile(image.buffer, image.filename))
    },
    async setTyping(chatId, active) {
      if (!active) return
      await bot.api.sendChatAction(Number(chatId), 'typing').catch(() => {})
    },
  }

  const runtime = new ImChatRuntime(port, {
    serverBaseUrl: opts.serverBaseUrl,
    authToken: opts.authToken,
    defaultWorkDir: opts.defaultWorkDir,
    allowedProjectRoots: opts.allowedProjectRoots,
    health: opts.health,
  })

  bot.on('callback_query:data', async ctx => {
    const data = ctx.callbackQuery.data
    const chatId = ctx.chat?.id ?? ctx.callbackQuery.message?.chat.id
    const fromId = ctx.from?.id
    if (!chatId || !fromId) return
    const decision = parsePermitCallbackData(data)
    if (!decision) return
    await ctx.answerCallbackQuery({ text: decision.allowed ? '已批准' : '已拒绝' }).catch(() => {})
    void runtime.handlePermissionCallback(String(chatId), fromId, decision)
  })

  bot.on('message', async ctx => {
    if (ctx.chat.type !== 'private') return
    if (!ctx.from) return
    const text = (ctx.message.text ?? ctx.message.caption ?? '').trim()
    const photo = ctx.message.photo?.at(-1)
    const doc = ctx.message.document

    const loadAttachments =
      photo || doc
        ? async () => {
            const fileId = photo ? photo.file_id : doc!.file_id
            const fileName = doc?.file_name || `telegram-${ctx.message.message_id}.jpg`
            const mimeType = doc?.mime_type || 'image/jpeg'
            try {
              const info = await bot.api.getFile(fileId)
              if (!info.file_path) return []
              const url = `https://api.telegram.org/file/bot${opts.config.botToken}/${info.file_path}`
              const res = await fetch(url, { signal: AbortSignal.timeout(60_000) })
              if (!res.ok) return []
              const buffer = Buffer.from(await res.arrayBuffer())
              return [{ buffer, name: fileName, mimeType }]
            } catch {
              return []
            }
          }
        : undefined

    if (!text && !loadAttachments) return

    void runtime.handleInbound({
      dedupKey: `telegram:${ctx.chat.id}:${ctx.message.message_id}`,
      chatId: String(ctx.chat.id),
      senderId: ctx.from.id,
      senderName: ctx.from.username || ctx.from.first_name || String(ctx.from.id),
      text,
      loadAttachments,
    })
  })

  bot.catch(err => {
    console.error('[Telegram] bot error:', err.error)
    opts.health.setReconnecting(err.message)
  })

  const me = await bot.api.getMe()
  await bot.api
    .setMyCommands([
      { command: 'help', description: '查看 Mutark 指令帮助' },
      { command: 'status', description: '查看当前会话与模型状态' },
      { command: 'projects', description: '浏览并切换允许的项目目录' },
      { command: 'new', description: '创建新会话' },
      { command: 'sessions', description: '查看并恢复历史会话' },
      { command: 'model', description: '查看或热切换模型' },
      { command: 'mode', description: '切换权限模式 (default/auto-edit/plan)' },
      { command: 'stop', description: '中断当前执行任务' },
      { command: 'cancel', description: '取消当前选择菜单' },
    ])
    .catch(() => {})

  opts.health.setOnline(`@${me.username || me.id}`)
  void bot.start({ drop_pending_updates: true })

  return async () => {
    runtime.stop()
    await bot.stop()
  }
}
