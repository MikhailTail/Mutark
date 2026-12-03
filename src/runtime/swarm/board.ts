/**
 * SwarmBoard —— 共享留言板（对齐 Antigravity board.jsonl）
 *
 * 特点：
 *   - 板内单调 seq（从 1 开始），与事件日志 seq 完全独立
 *   - append-only jsonl 持久化；串行写链保证顺序
 *   - 频道（main + 命名频道），控制消息持久化成员变更
 *   - 帖子落盘后通知监听者（唤醒调度由 SwarmManager 负责）
 */

import { appendFile } from 'node:fs/promises'
import { readFileSync, existsSync } from 'node:fs'
import { dirname } from 'node:path'
import { mkdirSync } from 'node:fs'
import { parseMentions } from './mentions.js'
import type { BoardPostPayload } from '../shared/events.js'

export interface BoardControl {
  op: string
  channel?: string
  topic?: string
  member?: string
  members?: string[]
  prev?: unknown
  next?: unknown
}

export interface BoardRecord {
  seq: number
  agent: string
  text: string
  time: number
  kind?: 'message' | 'brief' | 'done' | 'system'
  channel?: string
  requestId?: string
  control?: BoardControl
  mentions?: string[]
  mentionsAll?: boolean
  mentionsChannels?: string[]
}

export interface ChannelState {
  name: string
  topic?: string
  archived: boolean
  subscribers: string[]
}

export interface BoardReadOptions {
  since?: number
  limit?: number
  channel?: string | '*'
  seqs?: number[]
  member?: string
  q?: string
  viewer?: { name: string; channels: string[]; role?: string }
}

export class SwarmBoard {
  private records: BoardRecord[] = []
  private nextSeq = 1
  private writeChain: Promise<void> = Promise.resolve()
  private listeners = new Set<(record: BoardRecord) => void>()
  private channelMap = new Map<string, ChannelState>()

  private constructor(private readonly file: string) {}

  static async open(file: string): Promise<SwarmBoard> {
    const board = new SwarmBoard(file)
    board.load()
    return board
  }

  private load(): void {
    this.channelMap.set('main', { name: 'main', archived: false, subscribers: [] })
    if (!existsSync(this.file)) return
    try {
      const raw = readFileSync(this.file, 'utf-8')
      for (const line of raw.split('\n')) {
        const trimmed = line.trim()
        if (!trimmed) continue
        try {
          const rec = JSON.parse(trimmed) as BoardRecord
          if (typeof rec.seq !== 'number' || typeof rec.text !== 'string') continue
          this.records.push(rec)
          this.nextSeq = Math.max(this.nextSeq, rec.seq + 1)
          if (rec.control) this.applyControl(rec)
        } catch {
          // 损坏行忽略（板是 append-only，单行损坏不应让整个板不可用）
        }
      }
    } catch {
      // 文件不可读时按空板处理
    }
  }

  get head(): number {
    return this.nextSeq - 1
  }

  get size(): number {
    return this.records.length
  }

  subscribe(fn: (record: BoardRecord) => void): () => void {
    this.listeners.add(fn)
    return () => this.listeners.delete(fn)
  }

  /** 追加一条帖子；返回落盘完成的记录（按 seq 串行） */
  async post(input: {
    agent: string
    text: string
    time?: number
    kind?: BoardRecord['kind']
    channel?: string
    requestId?: string
    control?: BoardControl
    mentions?: string[]
    mentionsAll?: boolean
    mentionsChannels?: string[]
  }): Promise<BoardRecord> {
    const parsed = parseMentions(input.text)
    const channel = input.channel && input.channel !== '' ? input.channel : 'main'
    const record: BoardRecord = {
      seq: this.nextSeq++,
      agent: input.agent,
      text: input.text,
      time: input.time ?? Date.now(),
      kind: input.kind,
      channel,
      requestId: input.requestId,
      control: input.control,
      mentions: input.mentions ?? parsed.names,
      mentionsAll: input.mentionsAll ?? parsed.mentionedAll,
      mentionsChannels: input.mentionsChannels ?? parsed.channels,
    }
    this.records.push(record)
    if (record.control) this.applyControl(record)
    const line = JSON.stringify(record) + '\n'
    this.writeChain = this.writeChain.then(async () => {
      mkdirSync(dirname(this.file), { recursive: true })
      await appendFile(this.file, line, 'utf-8')
    })
    await this.writeChain
    for (const fn of this.listeners) fn(record)
    return record
  }

  private applyControl(record: BoardRecord): void {
    const c = record.control
    if (!c) return
    const name = (c.channel ?? '').toLowerCase()
    if (!name) return
    if (c.op === 'create') {
      if (!this.channelMap.has(name)) {
        this.channelMap.set(name, { name, topic: c.topic, archived: false, subscribers: [] })
      } else {
        const ch = this.channelMap.get(name)!
        if (c.topic) ch.topic = c.topic
        ch.archived = false
      }
    } else if (c.op === 'archive') {
      const ch = this.channelMap.get(name)
      if (ch) ch.archived = true
    } else if (c.op === 'subscribe') {
      const ch = this.channelMap.get(name) ?? { name, archived: false, subscribers: [] }
      for (const m of c.members ?? (c.member ? [c.member] : [])) {
        if (!ch.subscribers.includes(m)) ch.subscribers.push(m)
      }
      this.channelMap.set(name, ch)
    } else if (c.op === 'unsubscribe') {
      const ch = this.channelMap.get(name)
      if (ch) {
        const remove = new Set(c.members ?? (c.member ? [c.member] : []))
        ch.subscribers = ch.subscribers.filter(m => !remove.has(m))
      }
    } else if (c.op === 'title' && c.next && typeof c.next === 'object' && 'title' in (c.next as object)) {
      // 标题由 roster 持有，这里只记录控制消息
    }
  }

  channels(): ChannelState[] {
    const list = [...this.channelMap.values()].filter(c => c.name !== 'main')
    list.sort((a, b) => a.name.localeCompare(b.name))
    const main = this.channelMap.get('main')
    return main ? [main, ...list] : list
  }

  channel(name: string): ChannelState | undefined {
    return this.channelMap.get(name.toLowerCase())
  }

  read(opts: BoardReadOptions = {}): BoardRecord[] {
    const limit = opts.limit && opts.limit > 0 ? opts.limit : 20
    let arr = this.records

    if (opts.seqs && opts.seqs.length > 0) {
      const wanted = new Set(opts.seqs)
      return arr.filter(r => wanted.has(r.seq)).sort((a, b) => a.seq - b.seq)
    }
    if (opts.member) arr = arr.filter(r => r.agent === opts.member)
    if (opts.channel && opts.channel !== '*') {
      const ch = opts.channel.toLowerCase()
      arr = arr.filter(r => (r.channel ?? 'main') === ch)
    } else if (opts.viewer && opts.channel !== '*') {
      arr = arr.filter(r => this.visibleTo(r, opts.viewer!))
    }
    if (opts.q && opts.q.trim()) {
      const q = opts.q.trim().toLowerCase()
      arr = arr.filter(r => r.text.toLowerCase().includes(q))
    }
    if (typeof opts.since === 'number') {
      const since = opts.since
      return arr.filter(r => r.seq > since).slice(0, limit)
    }
    return arr.slice(Math.max(0, arr.length - limit))
  }

  private visibleTo(
    record: BoardRecord,
    viewer: { name: string; channels: string[]; role?: string },
  ): boolean {
    const channel = record.channel ?? 'main'
    if (channel === 'main') return true
    if (viewer.role === 'coordinator' || viewer.role === 'narrator' || viewer.role === 'monitor') return true
    if (viewer.channels.includes(channel)) return true
    if (record.mentionsAll) return true
    if (record.mentions?.includes(viewer.name)) return true
    if (record.mentionsChannels?.some(c => viewer.channels.includes(c))) return true
    return false
  }

  readAll(): BoardRecord[] {
    return [...this.records]
  }

  /** 等待落盘链清空（dispose/测试用） */
  async flush(): Promise<void> {
    await this.writeChain
  }

  /** 短暂等待新帖（用于 swarm_wait 的 park 前窗口） */
  waitForPost(
    since: number,
    predicate: (r: BoardRecord) => boolean,
    timeoutMs: number,
    signal?: AbortSignal,
  ): Promise<BoardRecord | null> {
    const existing = this.records.find(r => r.seq > since && predicate(r))
    if (existing) return Promise.resolve(existing)
    return new Promise(resolve => {
      let done = false
      const finish = (v: BoardRecord | null) => {
        if (done) return
        done = true
        clearTimeout(timer)
        this.listeners.delete(listener)
        signal?.removeEventListener('abort', onAbort)
        resolve(v)
      }
      const listener = (r: BoardRecord) => {
        if (r.seq > since && predicate(r)) finish(r)
      }
      const onAbort = () => finish(null)
      const timer = setTimeout(() => finish(null), timeoutMs)
      this.listeners.add(listener)
      if (signal) {
        if (signal.aborted) return finish(null)
        signal.addEventListener('abort', onAbort, { once: true })
      }
    })
  }
}

/** BoardRecord → 事件 payload */
export function toBoardPostPayload(record: BoardRecord): BoardPostPayload {
  return {
    seq: record.seq,
    agent: record.agent,
    text: record.text,
    time: record.time,
    kind: record.kind,
    channel: record.channel,
    requestId: record.requestId,
    control: record.control
      ? {
          op: record.control.op,
          channel: record.control.channel,
          topic: record.control.topic,
          member: record.control.member,
          members: record.control.members,
          prev: record.control.prev,
          next: record.control.next,
        }
      : undefined,
    mentions: record.mentions,
    mentionsAll: record.mentionsAll,
    mentionsChannels: record.mentionsChannels,
  }
}
