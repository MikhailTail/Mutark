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
  /** 公网外出模式：建连前通过同源 fetch 换取 30 秒一次性 WS 票据，解决无痕浏览 WS 丢 Cookie 问题 */
  resolveWsTicket?: () => Promise<string | null>
}

const MAX_OFFLINE_QUEUE = 100
const STREAM_ACK_EVERY = 500
const MAX_COMMAND_RESENDS = 2
/** 手机切回前台通过 Cloudflare 隧道探活的宽容超时（避免高延迟蜂窝网络误杀健康连接） */
const RESUME_PROBE_TIMEOUT_MS = 8_000
/** 仅在距上次收到任意服务端帧超过该时长时才在切回前台发起主动探活 */
const PROBE_FRESH_WINDOW_MS = 4_000
/** WS 建连 + 等待 stream_attached 的握手超时，防止移动网络半开僵死 */
const HANDSHAKE_TIMEOUT_MS = 12_000
const MOBILE_HEARTBEAT_INTERVAL_MS = 20_000
const MOBILE_PONG_TIMEOUT_MS = 15_000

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
  private handshakeTimer: ReturnType<typeof setTimeout> | null = null
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private reconnectDelay = 1000
  private closedByUser = false
  private queue: string[] = []
  private connectionState: WsConnectionState = 'offline'
  private failures = 0
  private lastMessageAt = 0
  private pendingFreshRestart = false
  private connectEpoch = 0
  private openingTicket = false
  private readonly resumable: boolean
  private readonly onConnectionChange?: (state: WsConnectionState, failures: number) => void
  private readonly resolveWsTicket?: () => Promise<string | null>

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
    this.resolveWsTicket = options.resolveWsTicket
    if (this.resumable) this.streamId = generateStreamId()
  }

  getState(): WsConnectionState {
    return this.connectionState
  }

  getFailures(): number {
    return this.failures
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

  /** 手机回到前台时温和探活：不打断正在握手/换票中的连接；刚收到数据时直接跳过；否则发 ping 等待 8s */
  probeOrResume(): void {
    if (this.closedByUser || this.connectionState === 'pairing_required') return
    const ws = this.ws
    if (this.openingTicket || (ws && ws.readyState === WebSocket.CONNECTING)) {
      // 正在换取票据或 Cloudflare 握手途中，绝不粗暴打断重来（由 handshakeTimer 兜底防僵死）
      return
    }
    if (ws && ws.readyState === WebSocket.OPEN) {
      if (this.connectionState === 'ready' && Date.now() - this.lastMessageAt < PROBE_FRESH_WINDOW_MS) {
        return
      }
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
    this.pendingFreshRestart = false
    const epoch = ++this.connectEpoch
    this.openingTicket = false
    this.clearReconnectTimer()
    this.clearHandshakeTimer()
    this.stopHeartbeat()
    const prev = this.ws
    this.ws = null
    if (prev) {
      try { prev.close() } catch { /* ignore */ }
    }

    const isResumeAttempt = this.resumable && Boolean(this.streamEpoch)
    this.setState(isResumeAttempt ? 'resuming' : this.failures > 0 ? 'reconnecting' : 'connecting')

    if (this.resolveWsTicket) {
      void this.openWithTicket(epoch)
      return
    }
    this.openWebSocket(epoch)
  }

  private async openWithTicket(epoch: number): Promise<void> {
    this.openingTicket = true
    try {
      const ticket = await this.resolveWsTicket!()
      if (this.closedByUser || epoch !== this.connectEpoch) return
      this.openingTicket = false
      this.openWebSocket(epoch, ticket ?? undefined)
    } catch (err) {
      if (this.closedByUser || epoch !== this.connectEpoch) return
      this.openingTicket = false
      const status = (err as { status?: number } | null)?.status
      if (status === 401) {
        this.setState('pairing_required')
        return
      }
      this.failures++
      this.setState('reconnecting')
      this.onConnectionChange?.('reconnecting', this.failures)
      this.scheduleReconnect()
    }
  }

  private openWebSocket(epoch: number, wsTicket?: string): void {
    if (this.closedByUser || epoch !== this.connectEpoch) return
    const wsUrl = buildWsUrl(this.baseUrl, this.sessionId, {
      lastSeq: this.lastSeq,
      token: this.token || undefined,
      wsTicket: wsTicket || undefined,
      ...(this.resumable
        ? {
            stream: this.streamId,
            ...(this.streamEpoch ? { ack: this.streamLastFrameSeq, epoch: this.streamEpoch } : {}),
          }
        : {}),
    })
    const ws = new WebSocket(wsUrl)
    this.ws = ws

    // 防止移动端弱网 / Cloudflare 半开连接长期卡在 CONNECTING 或迟迟不发 stream_attached
    this.handshakeTimer = setTimeout(() => {
      if (this.ws === ws && this.connectionState !== 'ready') {
        try { ws.close() } catch { /* ignore */ }
      }
    }, HANDSHAKE_TIMEOUT_MS)

    let readyReached = false
    ws.onopen = () => {
      if (this.closedByUser || ws !== this.ws) {
        try { ws.close() } catch { /* ignore */ }
        return
      }
      this.lastMessageAt = Date.now()
      this.startHeartbeat()
      if (!this.resumable) {
        readyReached = true
        this.clearHandshakeTimer()
        this.failures = 0
        this.reconnectDelay = 1000
        this.setState('ready')
        this.flushPlainQueue(ws)
      }
    }

    ws.onmessage = ev => {
      if (this.closedByUser || ws !== this.ws) return
      // 收到任意服务端帧即证明链路存活，立即清除待超时的 pongTimer（避免流式输出期间误杀）
      this.lastMessageAt = Date.now()
      this.clearPongTimer()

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
        this.clearHandshakeTimer()
        if (msg.resumed) {
          readyReached = true
          this.failures = 0
          this.reconnectDelay = 1000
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
          readyReached = true
          this.failures = 0
          this.reconnectDelay = 1000
          this.streamEpoch = msg.epoch
          this.setState('ready')
          // 新流就绪时补发握手期间入队的未发送指令（例如新建任务首条消息）
          for (const item of [...this.outbox]) {
            if (item.resends > 0) continue
            item.resends++
            try {
              ws.send(JSON.stringify({ cseq: item.cseq, ...item.payload }))
            } catch {
              break
            }
          }
          this.flushPlainQueue(ws)
        } else {
          // 续传窗口过期/重启换 epoch/断层：不依赖 Cloudflare 是否透传 4001 close code，立即重置并以新流冷同步重连
          this.streamId = generateStreamId()
          this.streamEpoch = undefined
          this.streamLastFrameSeq = 0
          this.streamAckedSeq = 0
          this.outbox = []
          this.pendingFreshRestart = true
          this.reconnectDelay = 150
          try { ws.close(1000, 'restart fresh stream') } catch { /* ignore */ }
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
      this.onMessage(msg)
    }

    ws.onclose = ev => {
      if (ws !== this.ws) return
      this.ws = null
      this.clearHandshakeTimer()
      this.stopHeartbeat()
      if (this.closedByUser) return
      const closeCode = ev?.code ?? 1006
      const closeReason = ev?.reason || ''
      // 仅对真正的授权撤销/令牌无效/Origin 拒绝停止重连，绝不把并发连接数或限流误判为“授权撤销”
      if (closeCode === 1008 && /revoked|token|unauthorized|origin/i.test(closeReason)) {
        this.setState('pairing_required')
        return
      }
      // 4001 或已收到 stream_attached 拒绝：无缝用新流快速重连，不计入失败退避
      if (this.pendingFreshRestart || (closeCode === 4001 && this.resumable)) {
        this.pendingFreshRestart = false
        this.streamId = generateStreamId()
        this.streamEpoch = undefined
        this.streamLastFrameSeq = 0
        this.streamAckedSeq = 0
        this.reconnectDelay = 200
        this.setState('connecting')
        this.scheduleReconnect()
        return
      }
      if (!readyReached) this.failures++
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
        if (this.ws && this.ws.readyState === WebSocket.OPEN && this.connectionState === 'ready') {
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
    this.connectEpoch++
    this.openingTicket = false
    this.clearReconnectTimer()
    this.clearHandshakeTimer()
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
    const intervalMs = this.resumable ? MOBILE_HEARTBEAT_INTERVAL_MS : 30_000
    const pongTimeoutMs = this.resumable ? MOBILE_PONG_TIMEOUT_MS : 10_000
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
      }, pongTimeoutMs)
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

  private clearHandshakeTimer(): void {
    if (this.handshakeTimer) clearTimeout(this.handshakeTimer)
    this.handshakeTimer = null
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
