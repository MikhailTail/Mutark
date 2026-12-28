/**
 * Slack 适配器（零第三方 SDK：原生 fetch + ws Socket Mode + 线程内 chat.update 流式编辑）
 */

import WebSocket from 'ws'
import { ImChatRuntime, type ChatPort, type ResponseStream } from '../common/chatRuntime.js'
import { splitMessage } from '../common/format.js'
import type { WorkerHealthReporter } from '../common/healthReporter.js'
import type { SlackAdapterConfig } from '../types.js'

const SLACK_API_BASE = 'https://slack.com/api/'
const SLACK_FILE_HOST = 'files.slack.com'
const SLACK_TEXT_LIMIT = 3_800
const RECONNECT_BASE_MS = 1_000
const RECONNECT_MAX_MS = 30_000

class SlackApiClient {
  constructor(private readonly botToken: string) {}

  async call<T extends { ok?: boolean; error?: string; [k: string]: unknown }>(
    method: string,
    body: Record<string, unknown>,
    token = this.botToken,
  ): Promise<T> {
    const res = await fetch(new URL(method, SLACK_API_BASE), {
      method: 'POST',
      headers: {
        authorization: `Bearer ${token}`,
        'content-type': 'application/json; charset=utf-8',
      },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(30_000),
    })
    const data = (await res.json().catch(() => null)) as T | null
    if (!data || data.ok !== true) {
      throw new Error(`Slack ${method} failed: ${data?.error ?? `http_${res.status}`}`)
    }
    return data
  }

  async get<T extends { ok?: boolean; error?: string; [k: string]: unknown }>(
    method: string,
    query: Record<string, string | number>,
  ): Promise<T> {
    const url = new URL(method, SLACK_API_BASE)
    for (const [k, v] of Object.entries(query)) url.searchParams.set(k, String(v))
    const res = await fetch(url, {
      method: 'GET',
      headers: { authorization: `Bearer ${this.botToken}` },
      signal: AbortSignal.timeout(30_000),
    })
    const data = (await res.json().catch(() => null)) as T | null
    if (!data || data.ok !== true) {
      throw new Error(`Slack ${method} failed: ${data?.error ?? `http_${res.status}`}`)
    }
    return data
  }

  async postMessage(channel: string, text: string, threadTs?: string): Promise<string> {
    const body: Record<string, unknown> = { channel, text }
    if (threadTs) body.thread_ts = threadTs
    const data = await this.call<{ ok?: boolean; ts?: string }>('chat.postMessage', body)
    return data.ts ?? ''
  }

  async updateMessage(channel: string, ts: string, text: string): Promise<void> {
    await this.call('chat.update', { channel, ts, text })
  }

  async authTest(): Promise<{ userId: string; user?: string; team?: string }> {
    const data = await this.call<{ ok?: boolean; user_id?: string; user?: string; team?: string }>(
      'auth.test',
      {},
    )
    return { userId: data.user_id ?? '', user: data.user, team: data.team }
  }

  async openSocketConnection(appToken: string): Promise<string> {
    const data = await this.call<{ ok?: boolean; url?: string }>('apps.connections.open', {}, appToken)
    if (!data.url || !data.url.startsWith('wss://')) {
      throw new Error('Slack apps.connections.open 未返回有效的 wss:// 地址')
    }
    return data.url
  }

  async downloadFile(urlPrivateDownload: string): Promise<Buffer> {
    const url = new URL(urlPrivateDownload)
    if (url.protocol !== 'https:' || url.hostname !== SLACK_FILE_HOST) {
      throw new Error('Slack 文件域名不在安全白名单内')
    }
    const res = await fetch(url, {
      headers: { authorization: `Bearer ${this.botToken}` },
      signal: AbortSignal.timeout(90_000),
    })
    if (!res.ok) throw new Error(`Slack 下载文件失败: HTTP ${res.status}`)
    return Buffer.from(await res.arrayBuffer())
  }

  async uploadFile(opts: {
    channel: string
    buffer: Buffer
    filename: string
    threadTs?: string
  }): Promise<void> {
    const reserved = await this.get<{ ok?: boolean; upload_url?: string; file_id?: string }>(
      'files.getUploadURLExternal',
      { filename: opts.filename, length: opts.buffer.length },
    )
    if (!reserved.upload_url || !reserved.file_id) return
    const up = await fetch(reserved.upload_url, {
      method: 'POST',
      body: new Uint8Array(opts.buffer),
      signal: AbortSignal.timeout(90_000),
    })
    if (!up.ok) return
    const complete: Record<string, unknown> = {
      files: [{ id: reserved.file_id, title: opts.filename }],
      channel_id: opts.channel,
    }
    if (opts.threadTs) complete.thread_ts = opts.threadTs
    await this.call('files.completeUploadExternal', complete)
  }
}

class SlackThreadResponse implements ResponseStream {
  private messageTs: string | null = null
  private text = ''
  private lastSent = ''
  private closed = false

  constructor(
    private readonly api: SlackApiClient,
    private readonly channel: string,
    private readonly threadTs?: string,
  ) {}

  async append(delta: string): Promise<void> {
    if (this.closed || !delta) return
    this.text += delta
    if (this.text.length > SLACK_TEXT_LIMIT) return
    await this.push()
  }

  async finish(): Promise<void> {
    if (this.closed) return
    this.closed = true
    const finalText = this.text.trim()
    if (!finalText) return
    const chunks = splitMessage(finalText, SLACK_TEXT_LIMIT)
    if (this.messageTs && chunks.length > 0) {
      if (chunks[0] !== this.lastSent) {
        await this.api.updateMessage(this.channel, this.messageTs, chunks[0]!).catch(() => {})
      }
      for (const extra of chunks.slice(1)) {
        await this.api.postMessage(this.channel, extra, this.threadTs)
      }
    } else {
      for (const chunk of chunks) {
        await this.api.postMessage(this.channel, chunk, this.threadTs)
      }
    }
  }

  private async push(): Promise<void> {
    const body = this.text.trim()
    if (!body || body === this.lastSent) return
    try {
      if (!this.messageTs) {
        this.messageTs = await this.api.postMessage(this.channel, body, this.threadTs)
      } else {
        await this.api.updateMessage(this.channel, this.messageTs, body)
      }
      this.lastSent = body
    } catch {
      /* ignore transient edit failure */
    }
  }
}

export async function runSlackAdapter(opts: {
  config: SlackAdapterConfig
  serverBaseUrl: string
  authToken?: string
  defaultWorkDir: string
  allowedProjectRoots: string[]
  health: WorkerHealthReporter
}): Promise<() => Promise<void>> {
  if (!opts.config.botToken || !opts.config.appToken) {
    process.exit(0)
  }

  const api = new SlackApiClient(opts.config.botToken)
  const identity = await api.authTest()
  const threadAnchors = new Map<string, string>()

  const port: ChatPort = {
    platform: 'slack',
    logPrefix: '[Slack]',
    streamThrottleMs: 1_200,
    async sendNotice(chatId, text) {
      const threadTs = threadAnchors.get(chatId)
      for (const chunk of splitMessage(text, SLACK_TEXT_LIMIT)) {
        await api.postMessage(chatId, chunk, threadTs)
      }
    },
    createResponse(chatId) {
      return new SlackThreadResponse(api, chatId, threadAnchors.get(chatId))
    },
    async sendImage(chatId, image) {
      await api.uploadFile({
        channel: chatId,
        buffer: image.buffer,
        filename: image.filename,
        threadTs: threadAnchors.get(chatId),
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

  let socket: WebSocket | null = null
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null
  let attempts = 0
  let stopped = false

  const connect = async () => {
    if (stopped) return
    let wsUrl: string
    try {
      wsUrl = await api.openSocketConnection(opts.config.appToken!)
    } catch (err) {
      opts.health.setReconnecting(err instanceof Error ? err.message : String(err))
      scheduleReconnect()
      return
    }
    if (stopped) return

    const ws = new WebSocket(wsUrl)
    socket = ws

    ws.on('open', () => {
      attempts = 0
      opts.health.setOnline(identity.team ? `${identity.user || 'bot'} @ ${identity.team}` : identity.userId)
    })

    ws.on('message', raw => {
      let env: any
      try {
        env = JSON.parse(String(raw))
      } catch {
        return
      }
      if (env.envelope_id && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ envelope_id: env.envelope_id }))
      }
      if (env.type === 'disconnect') {
        try { ws.close(1000, 'slack requested reconnect') } catch { /* ignore */ }
        return
      }
      if (env.type !== 'events_api') return
      const ev = env.payload?.event
      if (!ev || ev.type !== 'message') return
      if (ev.bot_id || ev.user === identity.userId) return
      if (ev.subtype && ev.subtype !== 'file_share') return
      if (ev.channel_type && ev.channel_type !== 'im') return

      const channel = String(ev.channel || '')
      const userId = String(ev.user || '')
      if (!channel || !userId) return

      const threadTs = String(ev.thread_ts || ev.ts || '')
      if (threadTs) threadAnchors.set(channel, threadTs)

      const files = Array.isArray(ev.files) ? ev.files : []
      const loadAttachments =
        files.length > 0
          ? async () => {
              const out: Array<{ buffer: Buffer; name: string; mimeType: string }> = []
              for (const f of files) {
                if (!f?.url_private_download) continue
                try {
                  const buffer = await api.downloadFile(f.url_private_download)
                  out.push({
                    buffer,
                    name: String(f.name || f.id || 'slack-file'),
                    mimeType: String(f.mimetype || 'application/octet-stream'),
                  })
                } catch {
                  /* skip failed download */
                }
              }
              return out
            }
          : undefined

      void runtime.handleInbound({
        dedupKey: `slack:${ev.client_msg_id || ev.ts || env.envelope_id}`,
        chatId: channel,
        senderId: userId,
        senderName: userId,
        text: String(ev.text || ''),
        loadAttachments,
      })
    })

    ws.on('close', () => {
      if (socket !== ws) return
      socket = null
      if (stopped) return
      opts.health.setReconnecting('Slack Socket Mode 连接断开，正在重连')
      scheduleReconnect()
    })

    ws.on('error', err => {
      opts.health.setReconnecting(err.message)
    })
  }

  const scheduleReconnect = () => {
    if (stopped || reconnectTimer) return
    attempts += 1
    const delay = Math.min(RECONNECT_BASE_MS * 2 ** (attempts - 1), RECONNECT_MAX_MS)
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null
      void connect()
    }, delay)
  }

  await connect()

  return async () => {
    stopped = true
    runtime.stop()
    if (reconnectTimer) clearTimeout(reconnectTimer)
    if (socket) {
      socket.removeAllListeners()
      socket.on('error', () => {})
      try { socket.close(1000, 'stopped') } catch { /* ignore */ }
    }
  }
}
