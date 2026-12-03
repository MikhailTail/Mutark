/**
 * Mailbox —— 多 Agent 消息箱
 *
 * 简化自 cc-haha src/utils/teammateMailbox.ts（1532 行文件锁实现）：
 *   - cc-haha 用文件锁 + inbox.json 实现跨进程安全的未读队列
 *   - Mutark 是单进程，改用内存 Map + 消息身份原子认领（消费即删）
 *   - 保留"按 identity 原子 claim"的语义：并发消费者不会拿到同一条消息
 *
 * 消息类型沿用 cc-haha 的枚举（message / broadcast / shutdown_request / plan_approval_request / ...）
 * 作为可视化通信流的数据源。
 */

import { randomUUID } from 'node:crypto'
import type { AgentId, MailboxMessageType } from '../shared/events.js'

export interface MailboxMessage {
  id: string
  from: AgentId
  to: AgentId | '*'
  type: MailboxMessageType
  summary: string
  body: unknown
  createdAt: number
  read: boolean
}

export type MailboxEventListener = (msg: MailboxMessage) => void

export class Mailbox {
  /** agentId -> 该 agent 的收件箱（未读+已读） */
  private inboxes = new Map<AgentId, MailboxMessage[]>()
  /** 全部消息的历史（append-only，供通信流回放） */
  private history: MailboxMessage[] = []
  private listeners = new Set<MailboxEventListener>()

  subscribe(fn: MailboxEventListener): () => void {
    this.listeners.add(fn)
    return () => this.listeners.delete(fn)
  }

  /** 发送消息。广播时写入所有 agent 的收件箱。 */
  send(params: {
    from: AgentId
    to: AgentId | '*'
    type?: MailboxMessageType
    summary: string
    body?: unknown
    /** 广播时的全体收件人（除发送者） */
    broadcastTargets?: AgentId[]
  }): MailboxMessage {
    const msg: MailboxMessage = {
      id: randomUUID(),
      from: params.from,
      to: params.to,
      type: params.type ?? (params.to === '*' ? 'broadcast' : 'message'),
      summary: params.summary,
      body: params.body,
      createdAt: Date.now(),
      read: false,
    }

    this.history.push(msg)

    const targets = msg.to === '*' ? (params.broadcastTargets ?? []) : [msg.to]
    for (const t of targets) {
      if (t === msg.from) continue // 广播不投给自己
      const box = this.inboxes.get(t) ?? []
      // 每个收件箱放独立副本：否则 claimUnread 就地标记已读会串号（广播只有第一人能读）
      box.push({ ...msg, read: false })
      // 软上限：收件箱超过 50 条时只保留最近 20 条（防止无人消费的 main 箱无限增长）
      if (box.length > 50) box.splice(0, box.length - 20)
      this.inboxes.set(t, box)
    }

    for (const fn of this.listeners) fn(msg)
    return msg
  }

  /** 读取某 agent 的全部消息（含已读），供探测/调试 */
  getAll(agentId: AgentId): MailboxMessage[] {
    return this.inboxes.get(agentId) ?? []
  }

  /**
   * 原子认领某 agent 的未读消息：读取并标记为已读，返回本次认领到的消息。
   * 语义与 cc-haha claimMailboxMessages 对齐——同一消息不会被两次认领。
   */
  claimUnread(agentId: AgentId): MailboxMessage[] {
    const box = this.inboxes.get(agentId)
    if (!box) return []
    const claimed: MailboxMessage[] = []
    for (const m of box) {
      if (!m.read) {
        m.read = true
        claimed.push(m)
      }
    }
    return claimed
  }

  /** 只读探测未读数量，不认领 */
  countUnread(agentId: AgentId): number {
    return (this.inboxes.get(agentId) ?? []).filter(m => !m.read).length
  }

  /** 获取全局通信历史（用于可视化通信流回放） */
  getHistory(): MailboxMessage[] {
    return this.history
  }
}
