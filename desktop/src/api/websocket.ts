/**
 * WebSocket 客户端管理器 —— 参考 cc-haha desktop/src/api/websocket.ts 的范式
 *
 * 特性：
 *   - 按 sessionId 管理连接
 *   - 心跳：30s ping，10s 无 pong 主动重连
 *   - 指数退避重连（1s 起，封顶 30s）
 *   - 重连带 lastSeq，服务端回放增量
 *   - 离线期间的消息进入队列，重连后发送
 */

export type WsKind = 'event' | 'control' | 'error'

export interface WsIncoming {
  kind: WsKind
  event?: { seq: number; ts?: number; type: string; payload: unknown }
  type?: string
  message?: string
  lastSeq?: number
  /** control 快照载荷（permission_snapshot / ask_user_snapshot） */
  requests?: unknown[]
  questions?: Array<{ requestId: string; questions: unknown[] }>
}

export type EventHandler = (msg: WsIncoming) => void

const MAX_OFFLINE_QUEUE = 100

export class SessionSocket {
  private ws: WebSocket | null = null
  private lastSeq = 0
  private pingTimer: ReturnType<typeof setInterval> | null = null
  private pongTimer: ReturnType<typeof setTimeout> | null = null
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private reconnectDelay = 1000
  private closedByUser = false
  private queue: string[] = []

  constructor(
    private baseUrl: string,
    private sessionId: string,
    private onMessage: EventHandler,
    /** runtime 鉴权 token（Electron 启动时生成）；空字符串表示未鉴权的开发模式 */
    private token = '',
  ) {}

  /** 主进程重启 runtime 换用新随机端口时，原地切换基址并立即重连 */
  updateBaseUrl(newBaseUrl: string): void {
    const normalized = newBaseUrl.replace(/\/+$/, '')
    if (!normalized || normalized === this.baseUrl) return
    this.baseUrl = normalized
    if (this.closedByUser) return
    this.reconnectDelay = 1000
    this.connect()
  }

  connect(): void {
    this.closedByUser = false
    this.clearReconnectTimer()
    this.stopHeartbeat()
    // 关闭先前可能仍在连接中的旧 socket，并置空引用以拦截其迟到的 onclose/onerror
    const prev = this.ws
    this.ws = null
    if (prev) {
      try {
        prev.close()
      } catch {
        /* ignore */
      }
    }

    const wsUrl =
      this.baseUrl.replace(/^http/, 'ws') +
      `/ws/${this.sessionId}?lastSeq=${this.lastSeq}` +
      (this.token ? `&token=${encodeURIComponent(this.token)}` : '')
    const ws = new WebSocket(wsUrl)
    this.ws = ws

    ws.onopen = () => {
      if (this.closedByUser || ws !== this.ws) {
        try { ws.close() } catch { /* ignore */ }
        return
      }
      this.reconnectDelay = 1000
      this.startHeartbeat()
      // 逐条 shift 发送离线队列，避免中途断连抛错时下次重连重复提交已发出的消息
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

    ws.onmessage = ev => {
      if (this.closedByUser || ws !== this.ws) return
      let msg: WsIncoming
      try {
        msg = JSON.parse(String(ev.data))
      } catch {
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

    ws.onclose = () => {
      // 忽略已淘汰旧连接的迟到 close，避免杀掉新连接心跳或触发多连接风暴
      if (ws !== this.ws) return
      this.ws = null
      this.stopHeartbeat()
      if (!this.closedByUser) this.scheduleReconnect()
    }

    ws.onerror = () => {
      if (ws !== this.ws) return
      try {
        ws.close()
      } catch {
        /* ignore */
      }
    }
  }

  send(msg: unknown): void {
    if (this.closedByUser) return
    const data = JSON.stringify(msg)
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      try {
        this.ws.send(data)
        return
      } catch {
        /* 发送失败降级入离线队列 */
      }
    }
    if (this.queue.length >= MAX_OFFLINE_QUEUE) {
      this.queue.shift()
    }
    this.queue.push(data)
  }

  close(): void {
    this.closedByUser = true
    this.clearReconnectTimer()
    this.stopHeartbeat()
    this.queue = []
    const cur = this.ws
    this.ws = null
    try {
      cur?.close()
    } catch {
      /* ignore */
    }
  }

  /** 从头重放全部事件（用于重新打开会话时重建 agents/tasks） */
  replayFromStart(): void {
    this.lastSeq = 0
    this.send({ type: 'sync', lastSeq: 0 })
  }

  private startHeartbeat(): void {
    this.stopHeartbeat()
    this.pingTimer = setInterval(() => {
      const ws = this.ws
      if (!ws || ws.readyState !== WebSocket.OPEN) return
      // 心跳直发，绝不压入离线队列
      try {
        ws.send(JSON.stringify({ type: 'ping' }))
      } catch {
        return
      }
      this.clearPongTimer()
      // 10s 内没收到 pong 则重连
      this.pongTimer = setTimeout(() => {
        if (this.ws === ws) {
          try { ws.close() } catch { /* ignore */ }
        }
      }, 10_000)
    }, 30_000)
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
