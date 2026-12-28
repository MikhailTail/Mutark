/**
 * WebSocket 客户端管理器 —— 融合 cc-haha 可续传流（resumableStream）与 Mutark 增量回放
 *
 * 特性：
 *   - 桌面端默认模式（resumable=false）：与原逻辑 100% 兼容；
 *   - 手机端可续传模式（resumable=true）：
 *     1) 连接附带 `?stream=<22位id>&ack=<seq>&epoch=<epoch>`，锁屏/切网重连仅补发漏帧，不重拉全量历史；
 *     2) 发送指令自动附加递增 `cseq`，收到 `command_ack` 释放，续传接回后仅重发未确认指令（最多 2 次）防重复执行；
 *     3) 支持回到前台 `probeOrResume()` 2.5s 快速探活，无需等待 30s 心跳周期；
 *     4) 暴露连接状态（connecting / resuming / ready / reconnecting / offline / pairing_required）及连续失败计数。
 */

export type WsKind = 'event' | 'control' | 'error'

export type WsConnectionState =
  | 'connecting'
  | 'resuming'
  | 'ready'
  | 'reconnecting'
  | 'offline'
  | 'pairing_required'

export interface WsIncoming {
  kind: WsKind
  seq?: number
  event?: { seq: number; ts?: number; type: string; payload: unknown }
  type?: string
  message?: string
  lastSeq?: number
  /** control 快照载荷 */
  requests?: unknown[]
  questions?: Array<{ requestId: string; questions: unknown[] }>
  plans?: Array<{ requestId: string; plan: string }>
  /** 可续传控制帧载荷 */
  stream?: string
  epoch?: string
  resumed?: boolean
  reason?: string
  cack?: number
  cseq?: number
  next?: number
  last?: number
}

export type EventHandler = (msg: WsIncoming) => void

export interface SessionSocketOptions {
  resumable?: boolean
  onConnectionChange?: (state: WsConnectionState, failures: number) => void
}

const MAX_OFFLINE_QUEUE = 100
const STREAM_ACK_EVERY = 500
const MAX_COMMAND_RESENDS = 2
const RESUME_PROBE_TIMEOUT_MS = 2500

function generateStreamId(): string {
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
  let bits = 0
  let value = 0
  let id = ''
  for (const b of bytes) {
    value = (value << 8) | b
    bits += 8
    while (bits >= 6) {
      bits -= 6
      id += alphabet[(value >> bits) & 63]
    }
  }
  if (bits) id += alphabet[(value << (6 - bits)) & 63]
  return id
}

function buildWsUrl(
  baseUrl: string,
  sessionId: string,
  params: Record<string, string | number | undefined>,
): string {
  const url = new URL(baseUrl)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  url.pathname = `/ws/${encodeURIComponent(sessionId)}`
  url.search = ''
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== '') url.searchParams.set(k, String(v))
  }
  return url.toString()
}

export class SessionSocket {
  private ws: WebSocket | null = null
  private lastSeq = 0
  private pingTimer: ReturnType<typeof setInterval> | null = null
  private pongTimer: ReturnType<typeof setTimeout> | null = null
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private reconnectDelay = 1000
  private closedByUser = false
  private queue: string[] = []
  private connectionState: WsConnectionState = 'offline'
  private failures = 0
  private readonly resumable: boolean
  private readonly onConnectionChange?: (state: WsConnectionState, failures: number) => void

  // 可续传状态
  private streamId = ''
  private streamEpoch: string | undefined
  private streamLastFrameSeq = 0
  private streamAckedSeq = 0
  private nextCseq = 0
  private outbox: Array<{ cseq: number; payload: Record<string, unknown>; resends: number }> = []

  constructor(
    private baseUrl: string,
    private sessionId: string,
    private onMessage: EventHandler,
    private token = '',
    options: SessionSocketOptions = {},
  ) {
    this.resumable = options.resumable === true
    this.onConnectionChange = options.onConnectionChange
    if (this.resumable) this.streamId = generateStreamId()
  }

  private setState(next: WsConnectionState): void {
    if (this.connectionState === next) return
    this.connectionState = next
    this.onConnectionChange?.(next, this.failures)
  }

  /** 主进程重启 runtime 换用新随机端口时，原地切换基址并立即重连 */
  updateBaseUrl(newBaseUrl: string): void {
    const normalized = newBaseUrl.replace(/\/+$/, '')
    if (!normalized || normalized === this.baseUrl) return
    this.baseUrl = normalized
    if (this.closedByUser) return
    this.reconnectDelay = 1000
    this.connect()
  }

  /** 手机回到前台时立即探活：若连接仍通 2.5s 内收到 pong 继续用，否则立刻重连续传 */
  probeOrResume(): void {
    if (this.closedByUser || this.connectionState === 'pairing_required') return
    const ws = this.ws
    if (ws && ws.readyState === WebSocket.OPEN) {
      try {
        ws.send(JSON.stringify(this.resumable ? { type: 'ping', ack: this.streamLastFrameSeq } : { type: 'ping' }))
        this.clearPongTimer()
        this.pongTimer = setTimeout(() => {
          if (this.ws === ws) {
            try { ws.close() } catch { /* ignore */ }
          }
        }, RESUME_PROBE_TIMEOUT_MS)
        return
      } catch {
        /* 立即走重连 */
      }
    }
    this.reconnectDelay = 1000
    this.connect()
  }

  /** 用户手动点击「重试 / 重新同步」：开新流并重置退避 */
  forceReconnect(): void {
    if (this.closedByUser) return
    if (this.resumable) {
      this.streamId = generateStreamId()
      this.streamEpoch = undefined
      this.streamLastFrameSeq = 0
      this.streamAckedSeq = 0
    }
    this.failures = 0
    this.reconnectDelay = 1000
    this.connect()
  }

  connect(): void {
    this.closedByUser = false
    this.clearReconnectTimer()
    this.stopHeartbeat()
    const prev = this.ws
    this.ws = null
    if (prev) {
      try { prev.close() } catch { /* ignore */ }
    }

    const isResumeAttempt = this.resumable && Boolean(this.streamEpoch)
    this.setState(isResumeAttempt ? 'resuming' : this.failures > 0 ? 'reconnecting' : 'connecting')

    const wsUrl = buildWsUrl(this.baseUrl, this.sessionId, {
      lastSeq: this.lastSeq,
      token: this.token || undefined,
      ...(this.resumable
        ? {
            stream: this.streamId,
            ...(this.streamEpoch ? { ack: this.streamLastFrameSeq, epoch: this.streamEpoch } : {}),
          }
        : {}),
    })
    const ws = new WebSocket(wsUrl)
    this.ws = ws

    let opened = false
    ws.onopen = () => {
      if (this.closedByUser || ws !== this.ws) {
        try { ws.close() } catch { /* ignore */ }
        return
      }
      opened = true
      this.failures = 0
      this.reconnectDelay = 1000
      this.startHeartbeat()
      if (!this.resumable) {
        this.setState('ready')
        this.flushPlainQueue(ws)
      }
    }

    ws.onmessage = ev => {
      if (this.closedByUser || ws !== this.ws) return
      let msg: WsIncoming
      try {
        msg = JSON.parse(String(ev.data)) as WsIncoming
      } catch {
        return
      }

      // 可续传帧序号记账与定期 ACK
      if (this.resumable && typeof msg.seq === 'number' && msg.seq > this.streamLastFrameSeq) {
        this.streamLastFrameSeq = msg.seq
        if (this.streamLastFrameSeq - this.streamAckedSeq >= STREAM_ACK_EVERY) {
          this.streamAckedSeq = this.streamLastFrameSeq
          try {
            ws.send(JSON.stringify({ type: 'stream_ack', ack: this.streamAckedSeq }))
          } catch { /* ignore */ }
        }
      }

      // 可续传握手与命令确认控制帧（不透传到业务层）
      if (msg.kind === 'control' && msg.type === 'stream_attached') {
        if (msg.resumed) {
          this.streamEpoch = msg.epoch
          this.setState('ready')
          const cack = typeof msg.cack === 'number' ? msg.cack : 0
          this.outbox = this.outbox.filter(item => item.cseq > cack)
          // 重发服务端尚未应用的指令（同一 cseq 服务端幂等去重）
          for (const item of [...this.outbox]) {
            if (item.resends >= MAX_COMMAND_RESENDS) {
              this.outbox = this.outbox.filter(x => x.cseq !== item.cseq)
              continue
            }
            item.resends++
            try {
              ws.send(JSON.stringify({ cseq: item.cseq, ...item.payload }))
            } catch {
              break
            }
          }
          this.flushPlainQueue(ws)
        } else if (msg.reason === 'new') {
          this.streamEpoch = msg.epoch
          this.setState('ready')
          this.flushPlainQueue(ws)
        } else {
          // 续传窗口过期/重启换 epoch/断层：马上开启新流冷同步
          this.streamId = generateStreamId()
          this.streamEpoch = undefined
          this.streamLastFrameSeq = 0
          this.streamAckedSeq = 0
          this.outbox = []
        }
        return
      }
      if (msg.kind === 'control' && msg.type === 'command_ack' && typeof msg.cseq === 'number') {
        this.outbox = this.outbox.filter(item => item.cseq > msg.cseq!)
        return
      }

      if (msg.kind === 'event' && msg.event && msg.event.seq > 0) {
        if (msg.event.seq <= this.lastSeq) return
        this.lastSeq = msg.event.seq
      }
      if (msg.kind === 'control' && msg.type === 'pong') {
        this.clearPongTimer()
      }
      this.onMessage(msg)
    }

    ws.onclose = ev => {
      if (ws !== this.ws) return
      this.ws = null
      this.stopHeartbeat()
      if (this.closedByUser) return
      // 1008（撤销授权 / Token 失效）：不再无脑重连，立即切 pairing_required 提醒用户
      if (ev.code === 1008 && /revoked|token|unauthorized|limit/i.test(ev.reason || '')) {
        this.setState('pairing_required')
        return
      }
      // 4001（流不可续传）：立即用新流重连，不计入失败退避
      if (ev.code === 4001 && this.resumable) {
        this.streamId = generateStreamId()
        this.streamEpoch = undefined
        this.streamLastFrameSeq = 0
        this.streamAckedSeq = 0
        this.reconnectDelay = 300
        this.setState('reconnecting')
        this.scheduleReconnect()
        return
      }
      if (!opened) this.failures++
      this.setState('reconnecting')
      this.onConnectionChange?.('reconnecting', this.failures)
      this.scheduleReconnect()
    }

    ws.onerror = () => {
      if (ws !== this.ws) return
      try { ws.close() } catch { /* ignore */ }
    }
  }

  private flushPlainQueue(ws: WebSocket): void {
    while (this.queue.length > 0 && ws === this.ws && ws.readyState === WebSocket.OPEN) {
      const msg = this.queue.shift()!
      try {
        ws.send(msg)
      } catch {
        this.queue.unshift(msg)
        break
      }
    }
  }

  send(msg: unknown): void {
    if (this.closedByUser) return
    if (this.resumable && msg && typeof msg === 'object' && !Array.isArray(msg)) {
      const payload = msg as Record<string, unknown>
      const type = payload.type
      if (type !== 'ping' && type !== 'sync' && type !== 'stream_ack' && type !== 'stream_end') {
        const cseq = ++this.nextCseq
        const wire = JSON.stringify({ cseq, ...payload })
        this.outbox.push({ cseq, payload, resends: 0 })
        if (this.outbox.length > MAX_OFFLINE_QUEUE) this.outbox.shift()
        if (this.ws && this.ws.readyState === WebSocket.OPEN) {
          try {
            this.ws.send(wire)
            return
          } catch {
            /* 留在 outbox，续传重连时自动重发并服务端去重 */
          }
        }
        return
      }
    }
    const data = JSON.stringify(msg)
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      try {
        this.ws.send(data)
        return
      } catch {
        /* 降级入离线队列 */
      }
    }
    if (this.queue.length >= MAX_OFFLINE_QUEUE) this.queue.shift()
    this.queue.push(data)
  }

  close(): void {
    this.closedByUser = true
    this.clearReconnectTimer()
    this.stopHeartbeat()
    this.queue = []
    this.outbox = []
    const cur = this.ws
    this.ws = null
    if (cur && this.resumable && cur.readyState === WebSocket.OPEN) {
      try { cur.send(JSON.stringify({ type: 'stream_end' })) } catch { /* ignore */ }
    }
    try { cur?.close() } catch { /* ignore */ }
    this.setState('offline')
  }

  replayFromStart(): void {
    this.lastSeq = 0
    this.send({ type: 'sync', lastSeq: 0 })
  }

  private startHeartbeat(): void {
    this.stopHeartbeat()
    const intervalMs = this.resumable ? 15_000 : 30_000
    this.pingTimer = setInterval(() => {
      const ws = this.ws
      if (!ws || ws.readyState !== WebSocket.OPEN) return
      try {
        if (this.resumable) {
          this.streamAckedSeq = this.streamLastFrameSeq
          ws.send(JSON.stringify({ type: 'ping', ack: this.streamAckedSeq }))
        } else {
          ws.send(JSON.stringify({ type: 'ping' }))
        }
      } catch {
        return
      }
      this.clearPongTimer()
      this.pongTimer = setTimeout(() => {
        if (this.ws === ws) {
          try { ws.close() } catch { /* ignore */ }
        }
      }, 10_000)
    }, intervalMs)
  }

  private stopHeartbeat(): void {
    if (this.pingTimer) clearInterval(this.pingTimer)
    this.clearPongTimer()
    this.pingTimer = null
  }

  private clearPongTimer(): void {
    if (this.pongTimer) clearTimeout(this.pongTimer)
    this.pongTimer = null
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer)
    this.reconnectTimer = null
  }

  private scheduleReconnect(): void {
    if (this.reconnectTimer || this.closedByUser) return
    const delay = Math.min(this.reconnectDelay, 30_000)
    this.reconnectDelay = Math.min(this.reconnectDelay * 2, 30_000)
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null
      if (!this.closedByUser) this.connect()
    }, delay)
  }
}
