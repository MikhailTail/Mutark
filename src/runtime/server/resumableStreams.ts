/**
 * 可续传 WebSocket 流包装层 —— 移植自 cc-haha src/server/ws/resumableStreams.ts
 *
 * 解决手机锁屏、切后台、Wi-Fi ↔ 5G 切换导致 WebSocket 断开的体验断层：
 *   - 桌面端不带 `?stream=` 时零开销原样透传；
 *   - 手机端带 `?stream=<22位id>&ack=<seq>&epoch=<epoch>` 时建立虚拟连接：
 *     1) 下发 JSON 帧自动添加顶层 `"seq":<n>` 并缓存（最多 180s / 4000 帧 / 4MB）；
 *     2) 重连若在窗口内且无断层，下发 `stream_attached{ resumed: true }` 并只补发漏帧，不重拉全量历史；
 *     3) 手机发送的命令带 `"cseq":<n>` 前缀，服务端回 `command_ack` 并按 `cseq <= clientSeq` 幂等去重；
 *     4) 远端设备撤销/过期时通过 `terminateIdentity(deviceId)` 立即终结全部在途与离线流。
 */

import { randomUUID } from 'node:crypto'

export const RESUME_WINDOW_MS = 180_000
export const RESUME_LIMITS = {
  frames: 4000,
  bytes: 4 * 1024 * 1024,
  detachedPerIdentity: 16,
  streams: 256,
}

export const STREAM_SUPERSEDED_CLOSE_CODE = 4000
export const STREAM_NOT_RESUMABLE_CLOSE_CODE = 4001

export interface ResumeRequest {
  streamId: string
  ack: number
  epoch?: string
}

export interface ResumableSocketData {
  sessionId: string
  resume?: ResumeRequest
  /** 关闭前置位，表示终态关闭（设备撤销、关闭入口、origin 变更），不再保留离线流 */
  terminal?: boolean
  remoteDeviceId?: string
  [key: string]: unknown
}

export interface SocketLike<TData extends ResumableSocketData = ResumableSocketData> {
  data: TData
  send(payload: string | Buffer): number
  close(code?: number, reason?: string): void
}

export interface InnerWsHandler<TData extends ResumableSocketData = ResumableSocketData> {
  open?(ws: SocketLike<TData>): void
  message(ws: SocketLike<TData>, message: string | Buffer): void | Promise<void>
  close?(ws: SocketLike<TData>, code: number, reason: string): void
  drain?(ws: SocketLike<TData>): void
}

export interface StreamAttachedControl {
  kind: 'control'
  type: 'stream_attached'
  v: 1
  stream: string
  epoch: string
  resumed: boolean
  reason?: 'new' | 'expired' | 'gap' | 'epoch'
  cack: number
  next: number
  last: number
}

interface BufferedFrame {
  seq: number
  text: string
}

const STREAM_ID_RE = /^[A-Za-z0-9_-]{22}$/
const EPOCH_RE = /^[A-Za-z0-9_-]{1,64}$/
const CLIENT_SEQ_RE = /^\{"cseq":(\d{1,15}),/

/** 从查询参数解析 stream / ack / epoch；畸形则按非续传连接处理 */
export function parseResumeRequest(params: URLSearchParams): ResumeRequest | undefined {
  const streamId = params.get('stream')
  if (!streamId || !STREAM_ID_RE.test(streamId)) return undefined
  const rawAck = params.get('ack') ?? '0'
  const epoch = params.get('epoch') ?? undefined
  if (!/^\d{1,15}$/.test(rawAck) || (epoch !== undefined && !EPOCH_RE.test(epoch))) return undefined
  return { streamId, ack: Number(rawAck), ...(epoch ? { epoch } : {}) }
}

class VirtualStream<TData extends ResumableSocketData> {
  frames: BufferedFrame[] = []
  bytes = 0
  seq = 0
  clientSeq = 0
  physical?: SocketLike<TData>
  detachedAt?: number
  expiry?: ReturnType<typeof setTimeout>
  ended = false
  readonly virtual: SocketLike<TData>

  constructor(
    readonly key: string,
    readonly identity: string,
    readonly id: string,
    data: TData,
    send: (stream: VirtualStream<TData>, text: string) => number,
    close: (stream: VirtualStream<TData>, code?: number, reason?: string) => void,
  ) {
    const { resume: _resume, terminal: _terminal, ...rest } = data
    const self = this
    this.virtual = {
      data: rest as TData,
      send: payload => send(self, typeof payload === 'string' ? payload : payload.toString()),
      close: (code, reason) => close(self, code, reason),
    }
  }
}

export function createResumableSocketHandler<TData extends ResumableSocketData>(
  inner: InnerWsHandler<TData>,
  options: {
    epoch?: string
    limits?: Partial<typeof RESUME_LIMITS>
    windowMs?: number
    setTimer?: (callback: () => void, ms: number) => ReturnType<typeof setTimeout>
    clearTimer?: (timer: ReturnType<typeof setTimeout>) => void
  } = {},
) {
  const epoch = options.epoch ?? randomUUID().replace(/-/g, '')
  const limits = { ...RESUME_LIMITS, ...options.limits }
  const windowMs = options.windowMs ?? RESUME_WINDOW_MS
  const setTimer = options.setTimer ?? ((cb, ms) => setTimeout(cb, ms))
  const clearTimer = options.clearTimer ?? (timer => clearTimeout(timer))
  const streams = new Map<string, VirtualStream<TData>>()
  const byPhysical = new WeakMap<object, VirtualStream<TData>>()

  const identityOf = (data: TData) => (data.remoteDeviceId ? `device:${data.remoteDeviceId}` : 'lan-or-main')
  const write = (physical: SocketLike<TData> | undefined, text: string): number => {
    if (!physical) return 0
    try {
      return physical.send(text)
    } catch {
      return 0
    }
  }
  const control = (physical: SocketLike<TData>, frame: Record<string, unknown>) =>
    write(physical, JSON.stringify(frame))

  const end = (stream: VirtualStream<TData>, code: number, reason: string) => {
    if (stream.ended) return
    stream.ended = true
    if (stream.expiry) clearTimer(stream.expiry)
    streams.delete(stream.key)
    stream.frames = []
    stream.bytes = 0
    const physical = stream.physical
    stream.physical = undefined
    if (physical) {
      byPhysical.delete(physical)
      try { physical.close(code, reason) } catch { /* already closed */ }
    }
    inner.close?.(stream.virtual, code, reason)
  }

  const send = (stream: VirtualStream<TData>, text: string): number => {
    if (stream.ended) return 0
    stream.seq++
    const numbered =
      text === '{}'
        ? `{"seq":${stream.seq}}`
        : text.startsWith('{')
          ? `{"seq":${stream.seq},${text.slice(1)}`
          : text
    stream.frames.push({ seq: stream.seq, text: numbered })
    stream.bytes += numbered.length
    while (stream.frames.length > 1 && (stream.frames.length > limits.frames || stream.bytes > limits.bytes)) {
      stream.bytes -= stream.frames.shift()!.text.length
      if (!stream.physical) {
        queueMicrotask(() => end(stream, 1001, 'Resume buffer overflow'))
        return 0
      }
    }
    return write(stream.physical, numbered)
  }

  const close = (stream: VirtualStream<TData>, code?: number, reason?: string) => {
    if (stream.ended) return
    const physical = stream.physical
    stream.physical = undefined
    if (physical) {
      byPhysical.delete(physical)
      try { physical.close(code, reason) } catch { /* already closed */ }
    }
    queueMicrotask(() => end(stream, code ?? 1000, reason ?? ''))
  }

  const trim = (stream: VirtualStream<TData>, ack: number) => {
    while (stream.frames.length > 0 && stream.frames[0]!.seq <= ack) {
      stream.bytes -= stream.frames.shift()!.text.length
    }
  }

  const detach = (stream: VirtualStream<TData>, now = Date.now()) => {
    stream.physical = undefined
    stream.detachedAt = now
    stream.expiry = setTimer(() => end(stream, 1001, 'Resume window expired'), windowMs)
    const detached = [...streams.values()]
      .filter(item => item.identity === stream.identity && !item.physical && !item.ended)
      .sort((a, b) => (a.detachedAt ?? 0) - (b.detachedAt ?? 0))
    while (detached.length > limits.detachedPerIdentity) {
      end(detached.shift()!, 1001, 'Too many detached streams')
    }
  }

  const create = (physical: SocketLike<TData>, request: ResumeRequest) => {
    const identity = identityOf(physical.data)
    const key = `${identity}|${physical.data.sessionId}|${request.streamId}`
    while (streams.size >= limits.streams) {
      const oldest = [...streams.values()].sort(
        (a, b) => (a.physical ? 1 : 0) - (b.physical ? 1 : 0) || (a.detachedAt ?? 0) - (b.detachedAt ?? 0),
      )[0]!
      end(oldest, 1001, 'Too many resumable streams')
    }
    const stream = new VirtualStream<TData>(key, identity, request.streamId, physical.data, send, close)
    stream.physical = physical
    streams.set(key, stream)
    byPhysical.set(physical, stream)
    const attached: StreamAttachedControl = {
      kind: 'control',
      type: 'stream_attached',
      v: 1,
      stream: request.streamId,
      epoch,
      resumed: false,
      reason: 'new',
      cack: 0,
      next: 1,
      last: 0,
    }
    control(physical, attached as unknown as Record<string, unknown>)
    inner.open?.(stream.virtual)
  }

  return {
    open(physical: SocketLike<TData>) {
      const request = physical.data.resume
      if (!request) {
        inner.open?.(physical)
        return
      }
      const key = `${identityOf(physical.data)}|${physical.data.sessionId}|${request.streamId}`
      const existing = streams.get(key)
      if (request.epoch === undefined) {
        if (existing) end(existing, STREAM_SUPERSEDED_CLOSE_CODE, 'Stream restarted')
        create(physical, request)
        return
      }
      const reason =
        request.epoch !== epoch
          ? 'epoch'
          : !existing
            ? 'expired'
            : request.ack > existing.seq ||
                (existing.frames.length > 0 ? request.ack < existing.frames[0]!.seq - 1 : request.ack < existing.seq)
              ? 'gap'
              : undefined
      if (reason || !existing) {
        if (existing) end(existing, STREAM_NOT_RESUMABLE_CLOSE_CODE, 'Stream not resumable')
        const refused: StreamAttachedControl = {
          kind: 'control',
          type: 'stream_attached',
          v: 1,
          stream: request.streamId,
          epoch,
          resumed: false,
          reason: reason ?? 'expired',
          cack: 0,
          next: 1,
          last: 0,
        }
        control(physical, refused as unknown as Record<string, unknown>)
        try { physical.close(STREAM_NOT_RESUMABLE_CLOSE_CODE, 'Stream not resumable') } catch { /* already closed */ }
        return
      }
      if (existing.expiry) clearTimer(existing.expiry)
      existing.expiry = undefined
      existing.detachedAt = undefined
      const previous = existing.physical
      if (previous) {
        byPhysical.delete(previous)
        try { previous.close(STREAM_SUPERSEDED_CLOSE_CODE, 'Stream superseded') } catch { /* already closed */ }
      }
      existing.physical = physical
      byPhysical.set(physical, existing)
      trim(existing, request.ack)
      const resumed: StreamAttachedControl = {
        kind: 'control',
        type: 'stream_attached',
        v: 1,
        stream: request.streamId,
        epoch,
        resumed: true,
        cack: existing.clientSeq,
        next: request.ack + 1,
        last: existing.seq,
      }
      control(physical, resumed as unknown as Record<string, unknown>)
      for (const frame of existing.frames) write(physical, frame.text)
    },

    message(physical: SocketLike<TData>, message: string | Buffer) {
      const stream = byPhysical.get(physical)
      if (!stream) {
        if (!physical.data.resume) return inner.message(physical, message)
        return
      }
      if (stream.ended) return
      const text = typeof message === 'string' ? message : message.toString()
      if (text.length <= 256) {
        let parsed: { type?: unknown; ack?: unknown } | undefined
        try { parsed = JSON.parse(text) } catch { /* ignore */ }
        const ack = typeof parsed?.ack === 'number' && Number.isSafeInteger(parsed.ack) ? parsed.ack : undefined
        if (parsed?.type === 'ping') {
          if (ack !== undefined) trim(stream, ack)
          control(physical, { kind: 'control', type: 'pong' })
          return
        }
        if (parsed?.type === 'stream_ack') {
          if (ack !== undefined) trim(stream, ack)
          return
        }
        if (parsed?.type === 'stream_end') {
          stream.physical = undefined
          byPhysical.delete(physical)
          end(stream, 1000, 'Client ended stream')
          try { physical.close(1000, 'Stream ended') } catch { /* already closed */ }
          return
        }
      }
      const seqMatch = CLIENT_SEQ_RE.exec(text.slice(0, 32))
      if (!seqMatch) return inner.message(stream.virtual, message)
      const cseq = Number(seqMatch[1])
      control(physical, { kind: 'control', type: 'command_ack', cseq })
      if (cseq <= stream.clientSeq) return
      stream.clientSeq = cseq
      return inner.message(stream.virtual, `{${text.slice(seqMatch[0].length)}`)
    },

    close(physical: SocketLike<TData>, code: number, reason: string) {
      const stream = byPhysical.get(physical)
      if (!stream) {
        if (!physical.data.resume) inner.close?.(physical, code, reason)
        return
      }
      byPhysical.delete(physical)
      if (stream.physical !== physical) return
      if (physical.data.terminal) {
        stream.physical = undefined
        end(stream, code, reason)
        return
      }
      detach(stream)
    },

    drain(physical: SocketLike<TData>) {
      const stream = byPhysical.get(physical)
      inner.drain?.(stream ? stream.virtual : physical)
    },

    /** 终结某远端设备的全部在途与离线流（撤销授权 / 过期时调用） */
    terminateIdentity(deviceId: string) {
      for (const stream of [...streams.values()]) {
        if (stream.identity === `device:${deviceId}`) {
          end(stream, 1008, 'Remote access revoked')
        }
      }
    },

    get epoch() {
      return epoch
    },

    get streamCount() {
      return streams.size
    },
  }
}
