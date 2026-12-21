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

export class SessionSocket {
  private ws: WebSocket | null = null
  private lastSeq = 0
  private pingTimer: ReturnType<typeof setInterval> | null = null
  private pongTimer: ReturnType<typeof setTimeout> | null = null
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

  connect(): void {
    this.closedByUser = false
    const wsUrl =
      this.baseUrl.replace(/^http/, 'ws') +
      `/ws/${this.sessionId}?lastSeq=${this.lastSeq}` +
      (this.token ? `&token=${encodeURIComponent(this.token)}` : '')
    this.ws = new WebSocket(wsUrl)

    this.ws.onopen = () => {
      this.reconnectDelay = 1000
      this.startHeartbeat()
      // 发送离线队列
      for (const msg of this.queue) this.ws!.send(msg)
      this.queue = []
      // 注意：不要在这里再发 {type:'sync'}。
      // 连接 URL 已带 lastSeq，服务端 open() 会按它回放增量；
      // 再发一次 sync 会让同一段事件被回放两遍（子 agent 提示词/工具行重复的根因）。
    }

    this.ws.onmessage = ev => {
      let msg: WsIncoming
      try {
        msg = JSON.parse(String(ev.data))
      } catch {
        return
      }
      if (this.closedByUser || ev.target !== this.ws) return
      if (msg.kind === 'event' && msg.event && msg.event.seq > 0) {
        if (msg.event.seq <= this.lastSeq) return
        this.lastSeq = msg.event.seq
      }
      if (msg.kind === 'control' && msg.type === 'pong') {
        this.clearPongTimer()
      }
      this.onMessage(msg)
    }

    this.ws.onclose = () => {
      this.stopHeartbeat()
      if (!this.closedByUser) this.scheduleReconnect()
    }

    this.ws.onerror = () => {
      this.ws?.close()
    }
  }

  send(msg: unknown): void {
    const data = JSON.stringify(msg)
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(data)
    } else {
      this.queue.push(data)
    }
  }

  close(): void {
    this.closedByUser = true
    this.stopHeartbeat()
    this.ws?.close()
  }

  /** 从头重放全部事件（用于重新打开会话时重建 agents/tasks） */
  replayFromStart(): void {
    this.lastSeq = 0
    this.send({ type: 'sync', lastSeq: 0 })
  }

  private startHeartbeat(): void {
    this.stopHeartbeat()
    this.pingTimer = setInterval(() => {
      this.send({ type: 'ping' })
      // 10s 内没收到 pong 则重连
      this.pongTimer = setTimeout(() => {
        this.ws?.close()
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

  private scheduleReconnect(): void {
    const delay = Math.min(this.reconnectDelay, 30_000)
    this.reconnectDelay = Math.min(this.reconnectDelay * 2, 30_000)
    setTimeout(() => {
      if (!this.closedByUser) this.connect()
    }, delay)
  }
}
