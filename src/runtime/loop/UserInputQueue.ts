import { randomUUID } from 'node:crypto'
import { mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { dirname } from 'node:path'
import type { UserAttachment } from '../shared/events.js'

export interface QueuedUserInput {
  id: string
  text: string
  attachments?: UserAttachment[]
  skill?: { name: string }
  displayText?: string
}

interface QueueState {
  items: QueuedUserInput[]
  paused: boolean
  // 只记已消费或删除的 ID，防止重连补发时重新入队。
  retired: string[]
}

function validId(id: unknown): id is string {
  return typeof id === 'string' && id.trim().length > 0
}

function validInput(item: QueuedUserInput): boolean {
  return validId(item?.id) && typeof item.text === 'string'
    && (item.displayText === undefined || typeof item.displayText === 'string')
    && (item.skill === undefined || validId(item.skill?.name))
    && (item.attachments === undefined || (Array.isArray(item.attachments)
      && item.attachments.every(a => (typeof a?.dataUrl === 'string' && a.dataUrl.length > 0) || (typeof a?.path === 'string' && a.path.length > 0))))
    && (item.text.trim().length > 0 || !!item.attachments?.length)
}

const MAX_RETIRED_IDS = 1000

/** 每个会话独占一个可选的 JSON 文件。仅接受用户待发消息，不处理内部唤醒。 */
export class UserInputQueue {
  private state: QueueState = { items: [], paused: false, retired: [] }
  private readonly seen = new Set<string>()

  constructor(private readonly filePath?: string) {
    if (!filePath) return
    let raw: string
    try {
      raw = readFileSync(filePath, 'utf8')
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') return
      throw error
    }
    // 损坏时保留原文件并上报，避免下一次写入用空队列覆盖待发消息。
    const state: QueueState = JSON.parse(raw)
    if (typeof state?.paused !== 'boolean' || !Array.isArray(state.items) || !state.items.every(validInput)
      || !Array.isArray(state.retired) || !state.retired.every(validId)) {
      throw new Error(`无效的用户输入队列：${filePath}`)
    }
    for (const id of state.retired) this.seen.add(id)
    for (const item of state.items) this.seen.add(item.id)
    if (this.seen.size !== state.items.length + state.retired.length) {
      throw new Error(`用户输入队列存在重复 ID：${filePath}`)
    }
    this.state = state
  }

  get paused(): boolean {
    return this.state.paused
  }

  set paused(value: boolean) {
    if (value !== this.paused) this.commit({ ...this.state, paused: value })
  }

  get size(): number {
    return this.state.items.length
  }

  /** 返回独立的展示数据，避免为队列刷新复制附件正文或已展开的技能。 */
  preview() {
    return this.state.items.map(({ id, text, displayText, attachments, skill }) => ({
      id,
      text: displayText ?? text,
      ...(attachments && { attachments: attachments.map(({ name }) => ({ name })) }),
      ...(skill && { skill: { name: skill.name } }),
    }))
  }

  snapshot(): QueuedUserInput[] {
    return structuredClone(this.state.items)
  }

  /** 重复 ID 或无效内容返回 false，不覆盖此前的编辑。 */
  add(input: QueuedUserInput): boolean {
    if (!validInput(input) || this.seen.has(input.id)) return false
    this.commit({ ...this.state, items: [...this.state.items, structuredClone(input)] })
    this.seen.add(input.id)
    return true
  }

  /** 编辑已展开的技能时，调用方可同时传入新的模型正文和显示命令。 */
  update(id: string, text: string, displayText?: string): boolean {
    const items = this.state.items.slice()
    const index = items.findIndex(item => item.id === id)
    const current = items[index]
    if (!current) return false
    const next = { ...current, text }
    if (displayText !== undefined || current.displayText !== undefined) next.displayText = displayText ?? text
    if (!validInput(next)) return false
    items[index] = next
    this.commit({ ...this.state, items })
    return true
  }

  remove(id: string): boolean {
    return !!this.extract(this.state.items.findIndex(item => item.id === id))
  }

  take(): QueuedUserInput | undefined {
    return this.paused ? undefined : this.extract(0)
  }

  takeById(id: string): QueuedUserInput | undefined {
    return this.paused ? undefined : this.extract(this.state.items.findIndex(item => item.id === id))
  }

  /** 空闲直消消息：登记去重 ID（仅在已有队列文件或非空时按需落盘），避免每次普通对话都做两次同步 fsync */
  consumeDirect(input: QueuedUserInput): boolean {
    if (!validInput(input) || this.seen.has(input.id)) return false
    const retired = this.appendRetired(this.state.retired, input.id)
    this.seen.add(input.id)
    this.state = { ...this.state, retired }
    return true
  }

  get retiredCount(): number {
    return this.state.retired.length
  }

  private appendRetired(prev: string[], id: string): string[] {
    const next = [...prev, id]
    while (next.length > MAX_RETIRED_IDS) {
      const evicted = next.shift()
      if (evicted) this.seen.delete(evicted)
    }
    return next
  }

  private extract(index: number): QueuedUserInput | undefined {
    const item = this.state.items[index]
    if (!item) return undefined
    const items = this.state.items.slice()
    items.splice(index, 1)
    const retired = this.appendRetired(this.state.retired, item.id)
    this.commit({ ...this.state, items, retired })
    return item
  }

  // 同目录原子替换成功后才切换内存状态，写入失败时调用方可重试。
  private commit(next: QueueState): void {
    if (this.filePath) {
      mkdirSync(dirname(this.filePath), { recursive: true })
      const temp = `${this.filePath}.${randomUUID()}.tmp`
      try {
        writeFileSync(temp, JSON.stringify(next), { flag: 'wx', mode: 0o600, flush: true })
        renameSync(temp, this.filePath)
      } finally {
        rmSync(temp, { force: true })
      }
    }
    this.state = next
  }
}
