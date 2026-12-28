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

import { appendFile, mkdir, readFile, rename, writeFile } from 'node:fs/promises'
import { randomBytes } from 'node:crypto'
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
      const seq = this.lastSeq + 1
      const event = {
        v: 1,
        sessionId: this.sessionId,
        seq,
        ts: Date.now(),
        type,
        payload,
      } as MutarkEvent
      const serialized = JSON.stringify(event) + '\n'
      await appendFile(this.path, serialized, 'utf-8')
      this.lastSeq = seq
      return event
    }
    const next = this.writeChain.then(run, run)
    // 链上只关心完成与否，吞掉错误避免后续写入被阻塞；错误仍会通过 next 返回给调用方
    this.writeChain = next.catch(() => {})
    return next
  }

  /** 读取全部事件（逐行容错：单行截断/损坏时记录告警并跳过，避免整条历史会话永久无法打开） */
  async readAll(): Promise<MutarkEvent[]> {
    try {
      const raw = await readFile(this.path, 'utf-8')
      const out: MutarkEvent[] = []
      const lines = raw.split('\n')
      let skipped = 0
      for (const line of lines) {
        const trimmed = line.trim()
        if (!trimmed) continue
        try {
          const parsed = JSON.parse(trimmed) as MutarkEvent
          if (parsed && typeof parsed === 'object' && typeof parsed.seq === 'number') {
            out.push(parsed)
          } else {
            skipped++
          }
        } catch {
          skipped++
        }
      }
      if (skipped > 0) {
        console.warn(`[mutark] EventLog(${this.sessionId}) 跳过 ${skipped} 行损坏/截断事件记录`)
      }
      return out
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

  /** 原子重写整个事件日志（用于「撤销到此处」按轮次截断），重新分配连续 seq 1..N */
  rewrite(events: MutarkEvent[]): Promise<number> {
    const run = async (): Promise<number> => {
      await mkdir(this.sessionDir, { recursive: true })
      const lines: string[] = []
      let seq = 0
      for (const e of events) {
        seq += 1
        lines.push(JSON.stringify({ ...e, seq }))
      }
      const content = lines.length > 0 ? lines.join('\n') + '\n' : ''
      const tmp = `${this.path}.${randomBytes(6).toString('hex')}.tmp`
      await writeFile(tmp, content, 'utf-8')
      await rename(tmp, this.path)
      this.lastSeq = seq
      return seq
    }
    const next = this.writeChain.then(run, run)
    this.writeChain = next.catch(() => {})
    return next
  }

  get currentSeq(): number {
    return this.lastSeq
  }
}
