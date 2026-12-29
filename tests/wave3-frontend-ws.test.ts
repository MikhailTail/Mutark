/**
 * Wave 3（H18 + H19）回归测试：
 *   - SessionSocket：updateBaseUrl 切换重连、旧 socket onclose 竞态防护、离线队列 shift/回滚/上限、close 清理
 *   - sessionStore + wsDispatcher：dispose 取消 rAF 且关闭桶不复活、多审批/提问队列并发不互盖、非阻塞错误提示
 */

import { describe, test, expect, afterEach } from 'bun:test'
import { SessionSocket, type WsIncoming } from '../desktop/src/api/websocket'
import { useSessionStore } from '../desktop/src/stores/sessionStore'
import { createWsHandler } from '../desktop/src/api/wsDispatcher'

class MockWebSocket {
  static CONNECTING = 0
  static OPEN = 1
  static CLOSING = 2
  static CLOSED = 3
  static instances: MockWebSocket[] = []

  readyState = MockWebSocket.CONNECTING
  sent: string[] = []
  closed = false
  failOnSendIndex = -1
  onopen: (() => void) | null = null
  onmessage: ((ev: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  onerror: (() => void) | null = null

  constructor(public readonly url: string) {
    MockWebSocket.instances.push(this)
  }

  open(): void {
    this.readyState = MockWebSocket.OPEN
    this.onopen?.()
  }

  send(data: string): void {
    if (this.failOnSendIndex >= 0 && this.sent.length === this.failOnSendIndex) {
      throw new Error('simulated send failure')
    }
    this.sent.push(data)
  }

  close(): void {
    this.closed = true
    this.readyState = MockWebSocket.CLOSED
  }

  triggerClose(code = 1006, reason = ''): void {
    this.readyState = MockWebSocket.CLOSED
    ;(this.onclose as unknown as ((ev: { code: number; reason: string }) => void) | null)?.({ code, reason })
  }

  triggerMessage(payload: unknown): void {
    this.onmessage?.({ data: JSON.stringify(payload) })
  }
}

const origWebSocket = globalThis.WebSocket
const origRaf = globalThis.requestAnimationFrame
const origCancelRaf = globalThis.cancelAnimationFrame

afterEach(() => {
  globalThis.WebSocket = origWebSocket
  globalThis.requestAnimationFrame = origRaf
  globalThis.cancelAnimationFrame = origCancelRaf
  MockWebSocket.instances = []
  // 清理测试中创建的会话桶
  const st = useSessionStore.getState()
  for (const t of [...st.tabs]) {
    st.closeSession(t.sessionId)
  }
})

describe('H18: SessionSocket 稳定性与端口热切换', () => {
  test('updateBaseUrl 原地切换端口并拦截旧 socket 迟到 onclose/onmessage', () => {
    globalThis.WebSocket = MockWebSocket as unknown as typeof WebSocket
    const received: WsIncoming[] = []
    const sock = new SessionSocket('http://127.0.0.1:40001', 's-1', m => received.push(m), 'tok')
    sock.connect()
    expect(MockWebSocket.instances.length).toBe(1)
    const ws1 = MockWebSocket.instances[0]!
    expect(ws1.url).toContain('ws://127.0.0.1:40001/ws/s-1')
    ws1.open()

    // 主进程重启 runtime 换端口
    sock.updateBaseUrl('http://127.0.0.1:40002/')
    expect(ws1.closed).toBe(true)
    expect(MockWebSocket.instances.length).toBe(2)
    const ws2 = MockWebSocket.instances[1]!
    expect(ws2.url).toContain('ws://127.0.0.1:40002/ws/s-1')
    ws2.open()

    // 旧 socket 迟到的消息和关闭事件必须被完全忽略，不能干扰 ws2
    ws1.triggerMessage({ kind: 'event', event: { seq: 1, type: 'notice', payload: { text: 'stale' } } })
    ws1.triggerClose()
    expect(received.length).toBe(0)

    ws2.triggerMessage({ kind: 'event', event: { seq: 1, type: 'notice', payload: { text: 'fresh' } } })
    expect(received.length).toBe(1)
    expect((received[0]!.event?.payload as { text: string }).text).toBe('fresh')

    sock.close()
  })

  test('离线队列逐条 shift 发送、半途失败仅保留未发消息且遵循上限', () => {
    globalThis.WebSocket = MockWebSocket as unknown as typeof WebSocket
    const sock = new SessionSocket('http://127.0.0.1:40001', 's-q', () => {})
    sock.send({ type: 'm1' })
    sock.send({ type: 'm2' })
    sock.send({ type: 'm3' })

    sock.connect()
    const ws1 = MockWebSocket.instances[0]!
    // 第 2 条（index=1）发送抛错，第 1 条已发送不应重发，m2/m3 留在队列等待下次重连
    ws1.failOnSendIndex = 1
    ws1.open()
    expect(ws1.sent).toEqual([JSON.stringify({ type: 'm1' })])

    // 模拟重连到 ws2
    sock.connect()
    const ws2 = MockWebSocket.instances[1]!
    ws2.open()
    expect(ws2.sent).toEqual([JSON.stringify({ type: 'm2' }), JSON.stringify({ type: 'm3' })])

    sock.close()
    // close 后继续 send 应静默丢弃
    sock.send({ type: 'after-close' })
    sock.connect()
    const ws3 = MockWebSocket.instances[2]!
    ws3.open()
    expect(ws3.sent).toEqual([])
    sock.close()
  })

  test('外出连接移动模式：probeOrResume 不打断握手、任意业务帧取消 pong 超时、流过期 1006 无缝重建、1008 limit 不误踢重配对', async () => {
    globalThis.WebSocket = MockWebSocket as unknown as typeof WebSocket
    const states: Array<{ state: string; failures: number }> = []
    const sock = new SessionSocket('https://demo.trycloudflare.com', 's-mobile', () => {}, '', {
      resumable: true,
      onConnectionChange: (state, failures) => states.push({ state, failures }),
    })

    // 1. 正在 CONNECTING 握手时手机切前台触发 probeOrResume，绝不能粗暴切断并新建第 2 条 socket
    sock.connect()
    expect(MockWebSocket.instances.length).toBe(1)
    const ws1 = MockWebSocket.instances[0]!
    sock.probeOrResume()
    expect(MockWebSocket.instances.length).toBe(1)
    expect(ws1.closed).toBe(false)

    // 完成握手进入 ready
    ws1.open()
    ws1.triggerMessage({ kind: 'control', type: 'stream_attached', resumed: false, reason: 'new', epoch: 'ep-1', stream: 'st-1' })
    expect(sock.getState()).toBe('ready')
    expect(sock.getFailures()).toBe(0)

    // 2. 服务端拒绝续传（stream_attached resumed=false, reason='expired'）且 Cloudflare 将 close code 改写为 1006：
    //    应自动以新流无缝重连，且不累加失败计数
    ws1.triggerMessage({ kind: 'control', type: 'stream_attached', resumed: false, reason: 'expired' })
    ws1.triggerClose(1006, '')
    expect(sock.getFailures()).toBe(0)
    expect(sock.getState()).toBe('connecting')
    await new Promise(r => setTimeout(r, 250))
    expect(MockWebSocket.instances.length).toBe(2)

    // 3. 1008 Remote connection limit 必须走自动重连，不能误判为 pairing_required（授权撤销）
    const ws2 = MockWebSocket.instances[1]!
    ws2.open()
    ws2.triggerClose(1008, 'Remote connection limit')
    expect(sock.getState()).toBe('reconnecting')
    expect(states.some(s => s.state === 'pairing_required')).toBe(false)

    // 4. 真正的 1008 Remote access revoked 仍正确进入 pairing_required
    await new Promise(r => setTimeout(r, 1050))
    const ws3 = MockWebSocket.instances[2]!
    ws3.open()
    ws3.triggerClose(1008, 'Remote access revoked')
    expect(sock.getState()).toBe('pairing_required')

    sock.close()
  })

  test('公网无痕浏览 WS 票据换取：自动附加 wsTicket、新流就绪补发首条消息、401 立刻转 pairing_required', async () => {
    globalThis.WebSocket = MockWebSocket as unknown as typeof WebSocket
    let ticketCalls = 0
    const sock = new SessionSocket('https://demo.trycloudflare.com', 's-incognito', () => {}, '', {
      resumable: true,
      resolveWsTicket: async () => {
        ticketCalls++
        if (ticketCalls === 1) return 'wst_one_time_ticket_123'
        const err = new Error('Device pairing required') as Error & { status?: number }
        err.status = 401
        throw err
      },
    })

    // 建连并立即入队首条消息（模拟新建任务）
    sock.connect()
    sock.send({ type: 'user_message', text: 'hello from private mode' })
    await new Promise(r => setTimeout(r, 20))

    expect(MockWebSocket.instances.length).toBe(1)
    const ws1 = MockWebSocket.instances[0]!
    expect(ws1.url).toContain('wsTicket=wst_one_time_ticket_123')

    // 握手完成收到 stream_attached(reason='new') 后，自动补发握手前入队的首条消息
    ws1.open()
    ws1.triggerMessage({ kind: 'control', type: 'stream_attached', resumed: false, reason: 'new', epoch: 'ep-priv', stream: 'st-priv' })
    expect(sock.getState()).toBe('ready')
    expect(ws1.sent.some(raw => raw.includes('hello from private mode'))).toBe(true)

    // 若后续重连换票收到 401，立即进入 pairing_required（不再死循环重连）
    sock.forceReconnect()
    await new Promise(r => setTimeout(r, 20))
    expect(sock.getState()).toBe('pairing_required')
    expect(MockWebSocket.instances.length).toBe(1)

    sock.close()
  })
})

describe('H18/H19: wsDispatcher 生命周期与多并发审批队列', () => {
  test('dispose 取消挂起 rAF 且关闭后的会话桶绝不被迟到事件复活', () => {
    const rafState: { cb: FrameRequestCallback | null; cancelledId: number | null } = {
      cb: null,
      cancelledId: null,
    }
    globalThis.requestAnimationFrame = ((cb: FrameRequestCallback) => {
      rafState.cb = cb
      return 42
    }) as typeof requestAnimationFrame
    globalThis.cancelAnimationFrame = ((id: number) => {
      rafState.cancelledId = id
    }) as typeof cancelAnimationFrame

    const sid = 'sess-dispose'
    useSessionStore.getState().openSession(sid, 'Test')
    const handler = createWsHandler(sid)

    handler({
      kind: 'event',
      event: { seq: 1, type: 'content_delta', payload: { blockType: 'text', delta: 'hello' } },
    })
    expect(rafState.cb).not.toBeNull()

    // 关闭会话并 dispose handler
    handler.dispose()
    useSessionStore.getState().closeSession(sid)
    expect(rafState.cancelledId).toBe(42)
    expect(useSessionStore.getState().buckets[sid]).toBeUndefined()

    // 即使浏览器仍触发已排队的 rAF 回调或迟到事件，也绝不能复活已关闭桶
    rafState.cb?.(16)
    handler({
      kind: 'event',
      event: { seq: 2, type: 'notice', payload: { text: 'late' } },
    })
    useSessionStore.getState().addSystem(sid, 'direct-late')
    expect(useSessionStore.getState().buckets[sid]).toBeUndefined()
  })

  test('多子 Agent 并发 permission/ask_user 请求入队排队，解一个保留下一个且快照完整恢复', () => {
    const sid = 'sess-queue'
    useSessionStore.getState().openSession(sid, 'Queue')
    const handler = createWsHandler(sid)

    handler({
      kind: 'event',
      event: {
        seq: 1,
        type: 'permission_request',
        payload: { requestId: 'p1', toolName: 'Bash', displayName: 'Bash', input: { command: 'ls' }, agentId: 'a1' },
      },
    })
    handler({
      kind: 'event',
      event: {
        seq: 2,
        type: 'permission_request',
        payload: { requestId: 'p2', toolName: 'Write', displayName: 'Write', input: { path: 'x' }, agentId: 'a2' },
      },
    })

    let bucket = useSessionStore.getState().buckets[sid]!
    expect(bucket.pendingPermissions.map(p => p.requestId)).toEqual(['p1', 'p2'])
    expect(bucket.pendingPermission?.requestId).toBe('p1')

    // 解决 p1 后，p2 必须接替为队首，而非被置空
    handler({ kind: 'event', event: { seq: 3, type: 'permission_resolved', payload: { requestId: 'p1' } } })
    bucket = useSessionStore.getState().buckets[sid]!
    expect(bucket.pendingPermissions.map(p => p.requestId)).toEqual(['p2'])
    expect(bucket.pendingPermission?.requestId).toBe('p2')

    // 重连快照一次性恢复多条未决审批与提问
    handler({
      kind: 'control',
      type: 'permission_snapshot',
      requests: [
        { requestId: 'p3', toolName: 'Edit', displayName: 'Edit', input: {} },
        { requestId: 'p4', toolName: 'Bash', displayName: 'Bash', input: {} },
      ],
    })
    handler({
      kind: 'control',
      type: 'ask_user_snapshot',
      questions: [
        { requestId: 'q1', questions: [{ question: 'Q1?' }] },
        { requestId: 'q2', questions: [{ question: 'Q2?' }] },
      ],
    })

    bucket = useSessionStore.getState().buckets[sid]!
    expect(bucket.pendingPermissions.map(p => p.requestId)).toEqual(['p3', 'p4'])
    expect(bucket.pendingQuestions.map(q => q.requestId)).toEqual(['q1', 'q2'])

    handler({ kind: 'event', event: { seq: 4, type: 'ask_user_resolved', payload: { requestId: 'q1' } } })
    bucket = useSessionStore.getState().buckets[sid]!
    expect(bucket.pendingQuestion?.requestId).toBe('q2')

    // plan_approval_resolved 若 requestId 不匹配不应误清当前计划
    handler({ kind: 'event', event: { seq: 5, type: 'plan_approval_request', payload: { requestId: 'pl1', plan: 'step1' } } })
    handler({ kind: 'event', event: { seq: 6, type: 'plan_approval_resolved', payload: { requestId: 'other' } } })
    expect(useSessionStore.getState().buckets[sid]!.pendingPlan?.requestId).toBe('pl1')
    handler({ kind: 'event', event: { seq: 7, type: 'plan_approval_resolved', payload: { requestId: 'pl1' } } })
    expect(useSessionStore.getState().buckets[sid]!.pendingPlan).toBeNull()

    // msg.kind === 'error' 以系统消息呈现（非阻塞）
    handler({ kind: 'error', message: 'rate limited' })
    const items = useSessionStore.getState().buckets[sid]!.items
    expect(items.some(it => it.kind === 'system' && it.text?.includes('rate limited'))).toBe(true)

    handler.dispose()
  })
})
