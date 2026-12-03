/**
 * TaskBoard —— 共享任务列表（含依赖）
 *
 * 参考 cc-haha 的共享任务列表模型：
 *   - 任务状态：blocked / ready / in_progress / done / failed
 *   - 依赖：blockedBy 中的任务全部完成后，任务自动从 blocked → ready
 *   - 认领：agent 可 claim 一个 ready 的任务，ownerId 记录归属
 *
 * 单进程内存实现；Server 通过事件把变更同步到 SQLite 与 UI。
 */

import { randomUUID } from 'node:crypto'
import type { AgentId, TaskStatus } from '../shared/events.js'

export interface BoardTask {
  taskId: string
  subject: string
  description?: string
  status: TaskStatus
  ownerId?: AgentId
  blockedBy: string[]
  createdAt: number
  updatedAt: number
}

export type TaskChangeListener = (task: BoardTask) => void

export class TaskBoard {
  private tasks = new Map<string, BoardTask>()
  private listeners = new Set<TaskChangeListener>()

  subscribe(fn: TaskChangeListener): () => void {
    this.listeners.add(fn)
    return () => this.listeners.delete(fn)
  }

  private notify(task: BoardTask): void {
    for (const fn of this.listeners) fn(task)
  }

  create(params: { subject: string; description?: string; blockedBy?: string[] }): BoardTask {
    const now = Date.now()
    const blockedBy = params.blockedBy ?? []
    const status: TaskStatus = blockedBy.length > 0 ? 'blocked' : 'ready'
    const task: BoardTask = {
      taskId: randomUUID(),
      subject: params.subject,
      description: params.description,
      status,
      blockedBy,
      createdAt: now,
      updatedAt: now,
    }
    this.tasks.set(task.taskId, task)
    this.notify(task)
    return task
  }

  get(taskId: string): BoardTask | undefined {
    return this.tasks.get(taskId)
  }

  list(): BoardTask[] {
    return [...this.tasks.values()].sort((a, b) => a.createdAt - b.createdAt)
  }

  /** agent 认领一个 ready 任务 */
  claim(taskId: string, ownerId: AgentId): BoardTask | null {
    const task = this.tasks.get(taskId)
    if (!task || task.status !== 'ready') return null
    task.status = 'in_progress'
    task.ownerId = ownerId
    task.updatedAt = Date.now()
    this.notify(task)
    return task
  }

  /** 更新状态；done 时自动解锁依赖它的任务 */
  setStatus(taskId: string, status: TaskStatus): BoardTask | null {
    const task = this.tasks.get(taskId)
    if (!task) return null
    task.status = status
    task.updatedAt = Date.now()
    this.notify(task)

    if (status === 'done') {
      this.unblockDependents(taskId)
    }
    return task
  }

  /** 依赖 taskId 的任务若所有依赖都完成，则 blocked → ready */
  private unblockDependents(completedId: string): void {
    for (const t of this.tasks.values()) {
      if (t.status !== 'blocked') continue
      if (!t.blockedBy.includes(completedId)) continue
      const allDone = t.blockedBy.every(dep => this.tasks.get(dep)?.status === 'done')
      if (allDone) {
        t.status = 'ready'
        t.updatedAt = Date.now()
        this.notify(t)
      }
    }
  }
}
