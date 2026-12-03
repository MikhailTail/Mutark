/**
 * JSONL 事件日志 —— append-only 真相源
 *
 * 每个 session 一个 events.jsonl，每行一个 MutarkEvent。
 * 它的作用是：
 *   - 崩溃恢复：可以从头回放重建状态
 *   - WS 重连增量回放：客户端带 lastSeq，服务端读 seq > lastSeq 的行
 *
 * 约定：seq 单调递增，从 1 开始。写入时若发现 seq 不连续会记录告警但不阻塞。
 */

import { appendFile, mkdir, readFile } from 'node:fs/promises'
import { join } from 'node:path'
import type { MutarkEvent, Seq, SessionId } from '../shared/events.js'

export class EventLog {
  readonly path: string
  private sessionDir: string
  private sessionId: SessionId
  private lastSeq = 0
  /** 串行化写入链：保证 seq 顺序 == 文件落盘顺序（多个并发写者也不会错位） */
  private writeChain: Promise<unknown> = Promise.resolve()

  constructor(sessionDir: string, sessionId: SessionId) {
    this.path = join(sessionDir, 'events.jsonl')
    this.sessionDir = sessionDir
    this.sessionId = sessionId
  }

  /** 初始化：确保目录存在，并从已有日志恢复 lastSeq */
  async init(): Promise<void> {
    await mkdir(this.sessionDir, { recursive: true })
    const existing = await this.readAll()
    this.lastSeq = existing.length > 0 ? existing[existing.length - 1]!.seq : 0
  }

  /**
   * 分配 seq 并追加事件，返回完整事件。
   * 通过内部串行链写入：即使 runner 与编排器并发调用，也能保证
   * seq 顺序与文件落盘顺序一致（不会出现 seq 3 先于 seq 2 落盘）。
   */
  append(type: MutarkEvent['type'], payload: unknown): Promise<MutarkEvent> {
    const run = async (): Promise<MutarkEvent> => {
      const seq = ++this.lastSeq
      const event = {
        v: 1,
        sessionId: this.sessionId,
        seq,
        ts: Date.now(),
        type,
        payload,
      } as MutarkEvent
      await appendFile(this.path, JSON.stringify(event) + '\n', 'utf-8')
      return event
    }
    const next = this.writeChain.then(run, run)
    // 链上只关心完成与否，吞掉错误避免后续写入被阻塞；错误仍会通过 next 返回给调用方
    this.writeChain = next.catch(() => {})
    return next
  }

  /** 读取全部事件 */
  async readAll(): Promise<MutarkEvent[]> {
    try {
      const raw = await readFile(this.path, 'utf-8')
      return raw
        .split('\n')
        .filter(line => line.trim())
        .map(line => JSON.parse(line) as MutarkEvent)
    } catch (err: any) {
      if (err?.code === 'ENOENT') return []
      throw err
    }
  }

  /** 读取 seq > after 的事件（用于重连增量回放） */
  async readSince(after: Seq): Promise<MutarkEvent[]> {
    const all = await this.readAll()
    return all.filter(e => e.seq > after)
  }

  get currentSeq(): number {
    return this.lastSeq
  }
}
