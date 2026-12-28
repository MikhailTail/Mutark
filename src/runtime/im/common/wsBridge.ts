/**
 * IM Adapter ↔ Mutark Runtime WebSocket 桥接器（WsBridge）
 *
 * 为每个 chatId 维护一条独立的 `/ws/:sessionId` 连接：
 *   - 严格适配 Mutark 协议包络：`{ kind: 'event', event }` 与 `{ kind: 'control', type, ... }`；
 *   - 支持 `lastSeq` 断线增量回放，不丢流式输出；
 *   - 30 秒心跳保活、指数退避重连（最多 10 次）；
 *   - 30 分钟空闲且无运行中轮次、无待审批请求时自动释放 WS，下次发消息无感恢复。
 */

import WebSocket from 'ws'
import type {
  AskUserRequestPayload,
  AskUserResponsePayload,
  ClientMessage,
  MutarkEvent,
  PermissionRequestPayload,
  PermissionResponsePayload,
} from '../../shared/events.js'

const HEARTBEAT_MS = 30_000
const RECONNECT_BASE_MS = 1_500
const RECONNECT_MAX_MS = 30_000
const MAX_RECONNECT_ATTEMPTS = 10
const IDLE_RELEASE_MS = 30 * 60_000

export type IncomingWsMessage =
  | { kind: 'event'; event: MutarkEvent }
  | { kind: 'control'; type: 'pong' }
  | { kind: 'control'; type: 'replay_done'; lastSeq: number }
  | { kind: 'control'; type: 'permission_snapshot'; requests: PermissionRequestPayload[] }
  | { kind: 'control'; type: 'ask_user_snapshot'; questions: AskUserRequestPayload[] }
  | { kind: 'control'; type: 'plan_approval_snapshot'; plans: Array<{ requestId: string; plan: string }> }
  | { kind: 'error'; message: string }

type ChatConnection = {
  chatId: string
  sessionId: string
  ws: WebSocket | null
  lastSeq: number
  /** 恢复已有会话时，在收到首轮 replay_done 之前抑制历史事件回放，并记录真实 lastSeq */
  suppressingInitialReplay: boolean
  onMessage: (msg: IncomingWsMessage) => Promise<void> | void
  chain: Promise<void>
  heartbeatTimer: ReturnType<typeof setInterval> | null
  reconnectTimer: ReturnType<typeof setTimeout> | null
  idleTimer: ReturnType<typeof setTimeout> | null
  reconnectAttempts: number
  closed: boolean
  turnActive: boolean
  pendingCount: number
}

export class ImWsBridge {
  private readonly connections = new Map<string, ChatConnection>()
  private readonly wsBaseUrl: string

  constructor(
    serverBaseUrl: string,
    private readonly authToken?: string,
  ) {
    this.wsBaseUrl = serverBaseUrl
      .replace(/^http:/i, 'ws:')
      .replace(/^https:/i, 'wss:')
      .replace(/\/$/, '')
  }

  /** 建立或复用指定 chatId 到 sessionId 的 WS 连接 */
  async connect(
    chatId: string,
    sessionId: string,
    onMessage: (msg: IncomingWsMessage) => Promise<void> | void,
    options?: { startFromLatest?: boolean },
  ): Promise<void> {
    const existing = this.connections.get(chatId)
    if (existing && existing.sessionId === sessionId && !existing.closed) {
      existing.onMessage = onMessage
      if (existing.ws && existing.ws.readyState === WebSocket.OPEN) {
        this.touchIdle(existing)
        return
      }
    } else if (existing) {
      this.disconnect(chatId)
    }

    const conn: ChatConnection = {
      chatId,
      sessionId,
      ws: null,
      lastSeq: 0,
      suppressingInitialReplay: Boolean(options?.startFromLatest),
      onMessage,
      chain: Promise.resolve(),
      heartbeatTimer: null,
      reconnectTimer: null,
      idleTimer: null,
      reconnectAttempts: 0,
      closed: false,
      turnActive: false,
      pendingCount: 0,
    }
    this.connections.set(chatId, conn)
    await this.openSocket(conn)
  }

  disconnect(chatId: string): void {
    const conn = this.connections.get(chatId)
    if (!conn) return
    conn.closed = true
    this.clearTimers(conn)
    this.connections.delete(chatId)
    const ws = conn.ws
    conn.ws = null
    if (ws) {
      ws.removeAllListeners()
      ws.on('error', () => {})
      try { ws.close(1000, 'im disconnect') } catch { /* ignore */ }
    }
  }

  closeAll(): void {
    for (const chatId of [...this.connections.keys()]) {
      this.disconnect(chatId)
    }
  }

  getSessionId(chatId: string): string | null {
    return this.connections.get(chatId)?.sessionId ?? null
  }

  isConnected(chatId: string): boolean {
    const ws = this.connections.get(chatId)?.ws
    return Boolean(ws && ws.readyState === WebSocket.OPEN)
  }

  markActivity(chatId: string, turnActive: boolean, pendingCount: number): void {
    const conn = this.connections.get(chatId)
    if (!conn) return
    conn.turnActive = turnActive
    conn.pendingCount = pendingCount
    this.touchIdle(conn)
  }

  send(chatId: string, msg: ClientMessage): boolean {
    const conn = this.connections.get(chatId)
    if (!conn?.ws || conn.ws.readyState !== WebSocket.OPEN) return false
    try {
      conn.ws.send(JSON.stringify(msg))
      this.touchIdle(conn)
      return true
    } catch {
      return false
    }
  }

  sendUserMessage(
    chatId: string,
    text: string,
    attachments?: ClientMessage extends infer _ ? import('../../shared/events.js').UserAttachment[] : never,
  ): boolean {
    return this.send(chatId, { type: 'user_message', text, attachments })
  }

  sendPermissionResponse(chatId: string, payload: PermissionResponsePayload): boolean {
    return this.send(chatId, { type: 'permission_response', payload })
  }

  sendAskUserResponse(chatId: string, payload: AskUserResponsePayload): boolean {
    return this.send(chatId, { type: 'ask_user_response', payload })
  }

  sendPlanApprovalResponse(
    chatId: string,
    payload: { requestId: string; approved: boolean; feedback?: string },
  ): boolean {
    return this.send(chatId, { type: 'plan_approval_response', payload })
  }

  sendInterrupt(chatId: string): boolean {
    return this.send(chatId, { type: 'interrupt' })
  }

  sendSetModel(chatId: string, model: string, providerCardId?: string): boolean {
    return this.send(chatId, { type: 'set_model', model, providerCardId })
  }

  sendSetPermissionMode(chatId: string, mode: string): boolean {
    return this.send(chatId, { type: 'set_permission_mode', mode })
  }

  private openSocket(conn: ChatConnection): Promise<void> {
    return new Promise((resolveOpen, rejectOpen) => {
      if (conn.closed) return resolveOpen()
      const url = new URL(`/ws/${encodeURIComponent(conn.sessionId)}`, `${this.wsBaseUrl}/`)
      if (conn.lastSeq > 0) {
        url.searchParams.set('lastSeq', String(conn.lastSeq))
      }
      if (this.authToken) {
        url.searchParams.set('token', this.authToken)
      }

      const ws = new WebSocket(url.toString())
      conn.ws = ws
      let settled = false

      const finishResolve = () => {
        if (settled) return
        settled = true
        resolveOpen()
      }
      const finishReject = (err: Error) => {
        if (settled) return
        settled = true
        rejectOpen(err)
      }

      ws.on('open', () => {
        if (conn.closed || conn.ws !== ws) return
        conn.reconnectAttempts = 0
        this.startHeartbeat(conn)
        this.touchIdle(conn)
        // 若无需等待跳过历史回放，握手成功即可放行；若需跳过历史回放则等 replay_done 后再放行，防止首条消息与 replayBuffer 竞态
        if (!conn.suppressingInitialReplay) {
          finishResolve()
        }
      })

      ws.on('message', raw => {
        if (conn.closed || conn.ws !== ws) return
        let parsed: IncomingWsMessage
        try {
          parsed = JSON.parse(String(raw)) as IncomingWsMessage
        } catch {
          return
        }
        if (parsed.kind === 'event' && typeof parsed.event?.seq === 'number' && parsed.event.seq > 0) {
          conn.lastSeq = Math.max(conn.lastSeq, parsed.event.seq)
        }
        if (parsed.kind === 'control' && parsed.type === 'replay_done' && typeof parsed.lastSeq === 'number') {
          conn.lastSeq = Math.max(conn.lastSeq, parsed.lastSeq)
          if (conn.suppressingInitialReplay) {
            conn.suppressingInitialReplay = false
            finishResolve()
          }
        }
        // 首次接入旧会话时仅记录历史事件的 seq，不把历史对话刷屏发到 IM（仍放行未决审批/提问快照）
        if (conn.suppressingInitialReplay && parsed.kind === 'event') {
          return
        }
        this.touchIdle(conn)
        conn.chain = conn.chain
          .catch(() => {})
          .then(() => conn.onMessage(parsed))
          .catch(err => {
            console.warn('[ImWsBridge] message handler error:', err instanceof Error ? err.message : err)
          })
      })

      ws.on('error', err => {
        if (!settled) finishReject(err instanceof Error ? err : new Error(String(err)))
      })

      ws.on('close', () => {
        if (conn.ws !== ws) return
        conn.ws = null
        if (conn.heartbeatTimer) {
          clearInterval(conn.heartbeatTimer)
          conn.heartbeatTimer = null
        }
        if (conn.closed) return
        if (!settled) finishReject(new Error('WS connection closed before open'))
        this.scheduleReconnect(conn)
      })
    })
  }

  private startHeartbeat(conn: ChatConnection): void {
    if (conn.heartbeatTimer) clearInterval(conn.heartbeatTimer)
    conn.heartbeatTimer = setInterval(() => {
      if (conn.closed || !conn.ws || conn.ws.readyState !== WebSocket.OPEN) return
      try {
        conn.ws.send(JSON.stringify({ type: 'ping' }))
      } catch {
        /* close handler will reconnect */
      }
    }, HEARTBEAT_MS)
  }

  private touchIdle(conn: ChatConnection): void {
    if (conn.idleTimer) clearTimeout(conn.idleTimer)
    conn.idleTimer = setTimeout(() => {
      conn.idleTimer = null
      if (conn.closed) return
      if (conn.turnActive || conn.pendingCount > 0) {
        this.touchIdle(conn)
        return
      }
      this.disconnect(conn.chatId)
    }, IDLE_RELEASE_MS)
  }

  private scheduleReconnect(conn: ChatConnection): void {
    if (conn.closed || conn.reconnectTimer) return
    if (conn.reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
      this.disconnect(conn.chatId)
      return
    }
    conn.reconnectAttempts += 1
    const delay = Math.min(RECONNECT_BASE_MS * 2 ** (conn.reconnectAttempts - 1), RECONNECT_MAX_MS)
    conn.reconnectTimer = setTimeout(() => {
      conn.reconnectTimer = null
      if (conn.closed) return
      void this.openSocket(conn).catch(() => {
        /* close/error triggers next attempt */
      })
    }, delay)
  }

  private clearTimers(conn: ChatConnection): void {
    if (conn.heartbeatTimer) {
      clearInterval(conn.heartbeatTimer)
      conn.heartbeatTimer = null
    }
    if (conn.reconnectTimer) {
      clearTimeout(conn.reconnectTimer)
      conn.reconnectTimer = null
    }
    if (conn.idleTimer) {
      clearTimeout(conn.idleTimer)
      conn.idleTimer = null
    }
  }
}
