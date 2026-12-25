/**
 * 定时任务持久化存储与后台调度器
 *
 * 存储路径（默认 ~/.mutark/）：
 *   - scheduled_tasks.json      任务定义与状态
 *   - scheduled_tasks_log.json  最近 200 条执行记录
 */

import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { randomUUID } from 'node:crypto'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { computeNextRunAt, isValidCron } from './cron.js'
import { decryptSecret, encryptSecret } from '../persist/secret.js'
import type { PermissionMode } from '../permissions/mode.js'
import type { ProviderConfig } from '../proxy/provider.js'
import type { SessionManager } from '../server/SessionManager.js'

export interface ScheduledTask {
  id: string
  name: string
  prompt: string
  cron: string
  cwd: string
  permissionMode: PermissionMode
  model?: string
  provider?: ProviderConfig
  enabled: boolean
  createdAt: number
  updatedAt: number
  lastRunAt?: number
  lastStatus?: 'running' | 'success' | 'failed'
  lastError?: string
  lastSessionId?: string
  nextRunAt?: number | null
}

export interface ScheduledTaskLog {
  id: string
  taskId: string
  taskName: string
  trigger: 'schedule' | 'manual'
  startedAt: number
  finishedAt?: number
  durationMs?: number
  status: 'running' | 'success' | 'failed'
  sessionId?: string
  error?: string
}

interface TasksFile {
  schemaVersion: 1
  tasks: ScheduledTask[]
}

interface LogsFile {
  schemaVersion: 1
  logs: ScheduledTaskLog[]
}

const MAX_LOGS = 200
const TICK_INTERVAL_MS = 30_000

function baseDir(homeDir?: string): string {
  return join(homeDir ?? homedir(), '.mutark')
}

function tasksPath(homeDir?: string): string {
  return join(baseDir(homeDir), 'scheduled_tasks.json')
}

function logsPath(homeDir?: string): string {
  return join(baseDir(homeDir), 'scheduled_tasks_log.json')
}

function writeJsonAtomic(target: string, data: unknown, mode?: number): void {
  const dir = join(target, '..')
  if (!existsSync(dir)) mkdirSync(dir, { recursive: true })
  const tmp = `${target}.${randomUUID()}.tmp`
  try {
    writeFileSync(tmp, JSON.stringify(data, null, 2) + '\n', { encoding: 'utf-8', ...(mode ? { mode } : {}) })
    renameSync(tmp, target)
  } finally {
    try { rmSync(tmp, { force: true }) } catch { /* ignore */ }
  }
}

export function loadTasks(homeDir?: string): ScheduledTask[] {
  try {
    const raw = readFileSync(tasksPath(homeDir), 'utf-8')
    const parsed = JSON.parse(raw) as Partial<TasksFile>
    if (!Array.isArray(parsed.tasks)) return []
    const secDir = baseDir(homeDir)
    return parsed.tasks.map(t => {
      if (!t?.provider?.apiKey) return t
      try {
        return { ...t, provider: { ...t.provider, apiKey: decryptSecret(t.provider.apiKey, secDir) } }
      } catch {
        return { ...t, provider: { ...t.provider, apiKey: '' } }
      }
    })
  } catch {
    return []
  }
}

export function saveTasks(tasks: ScheduledTask[], homeDir?: string): void {
  const secDir = baseDir(homeDir)
  const encrypted = tasks.map(t =>
    t.provider?.apiKey
      ? { ...t, provider: { ...t.provider, apiKey: encryptSecret(t.provider.apiKey, secDir) } }
      : t,
  )
  writeJsonAtomic(tasksPath(homeDir), { schemaVersion: 1, tasks: encrypted } satisfies TasksFile, 0o600)
}

export function loadTaskLogs(homeDir?: string): ScheduledTaskLog[] {
  try {
    const raw = readFileSync(logsPath(homeDir), 'utf-8')
    const parsed = JSON.parse(raw) as Partial<LogsFile>
    return Array.isArray(parsed.logs) ? parsed.logs : []
  } catch {
    return []
  }
}

export function saveTaskLogs(logs: ScheduledTaskLog[], homeDir?: string): void {
  writeJsonAtomic(logsPath(homeDir), { schemaVersion: 1, logs: logs.slice(0, MAX_LOGS) } satisfies LogsFile)
}

/** 剥离 apiKey 避免向前端返回敏感凭证 */
export function sanitizeTaskForClient(task: ScheduledTask): Omit<ScheduledTask, 'provider'> & { hasProvider: boolean; providerId?: string } {
  const { provider, ...rest } = task
  return {
    ...rest,
    hasProvider: !!provider?.apiKey,
    ...(provider?.providerId ? { providerId: provider.providerId } : {}),
  }
}

export interface CreateScheduledTaskInput {
  name: string
  prompt: string
  cron: string
  cwd: string
  permissionMode?: PermissionMode
  model?: string
  provider?: ProviderConfig
  enabled?: boolean
}

export interface UpdateScheduledTaskInput {
  name?: string
  prompt?: string
  cron?: string
  cwd?: string
  permissionMode?: PermissionMode
  model?: string
  provider?: ProviderConfig
  enabled?: boolean
}

export class ScheduledTaskService {
  private timer: ReturnType<typeof setInterval> | null = null
  private runningTaskIds = new Set<string>()

  constructor(
    private readonly manager: SessionManager,
    private readonly homeDir?: string,
  ) {}

  start(): void {
    if (this.timer) return
    // 启动时校准所有已启用任务的 nextRunAt
    this.recomputeNextRuns()
    this.timer = setInterval(() => {
      void this.tick()
    }, TICK_INTERVAL_MS)
  }

  stop(): void {
    if (this.timer) {
      clearInterval(this.timer)
      this.timer = null
    }
  }

  private recomputeNextRuns(): void {
    const tasks = loadTasks(this.homeDir)
    const now = Date.now()
    let changed = false
    for (const t of tasks) {
      if (t.enabled) {
        if (!t.nextRunAt || t.nextRunAt <= now - 5 * 60_000) {
          t.nextRunAt = computeNextRunAt(t.cron, now)
          changed = true
        }
      } else if (t.nextRunAt != null) {
        t.nextRunAt = null
        changed = true
      }
      if (t.lastStatus === 'running' && !this.runningTaskIds.has(t.id)) {
        t.lastStatus = 'failed'
        t.lastError = t.lastError || '应用重启导致上次执行中断'
        changed = true
      }
    }
    if (changed) saveTasks(tasks, this.homeDir)

    // 同步修复重启前日志表中遗留的 running 记录，避免历史记录永久显示“运行中”
    const logs = loadTaskLogs(this.homeDir)
    let logsChanged = false
    for (const l of logs) {
      if (l.status === 'running' && !this.runningTaskIds.has(l.taskId)) {
        l.status = 'failed'
        l.error = l.error || '应用重启导致上次执行中断'
        l.finishedAt = now
        l.durationMs = Math.max(0, now - l.startedAt)
        logsChanged = true
      }
    }
    if (logsChanged) saveTaskLogs(logs, this.homeDir)
  }

  list() {
    const tasks = loadTasks(this.homeDir).map(sanitizeTaskForClient)
    const logs = loadTaskLogs(this.homeDir)
    return { tasks, logs }
  }

  create(input: CreateScheduledTaskInput) {
    const name = input.name?.trim()
    const prompt = input.prompt?.trim()
    const cron = input.cron?.trim()
    const cwd = input.cwd?.trim() || process.cwd()
    if (!name) throw new Error('任务名称不能为空')
    if (!prompt) throw new Error('任务提示词不能为空')
    if (!cron || !isValidCron(cron)) throw new Error('无效的 Cron 表达式（需要 5 个字段）')

    const now = Date.now()
    const enabled = input.enabled !== false
    const task: ScheduledTask = {
      id: randomUUID(),
      name,
      prompt,
      cron,
      cwd,
      permissionMode: input.permissionMode ?? 'acceptEdits',
      ...(input.model?.trim() ? { model: input.model.trim() } : {}),
      ...(input.provider?.apiKey ? { provider: input.provider } : {}),
      enabled,
      createdAt: now,
      updatedAt: now,
      nextRunAt: enabled ? computeNextRunAt(cron, now) : null,
    }
    const tasks = loadTasks(this.homeDir)
    tasks.unshift(task)
    saveTasks(tasks, this.homeDir)
    return sanitizeTaskForClient(task)
  }

  update(id: string, patch: UpdateScheduledTaskInput) {
    const tasks = loadTasks(this.homeDir)
    const idx = tasks.findIndex(t => t.id === id)
    if (idx === -1) return null
    const cur = tasks[idx]!

    const nextCron = patch.cron !== undefined ? patch.cron.trim() : cur.cron
    if (!nextCron || !isValidCron(nextCron)) throw new Error('无效的 Cron 表达式（需要 5 个字段）')
    const nextEnabled = patch.enabled !== undefined ? !!patch.enabled : cur.enabled
    const now = Date.now()

    const updated: ScheduledTask = {
      ...cur,
      ...(patch.name !== undefined ? { name: patch.name.trim() || cur.name } : {}),
      ...(patch.prompt !== undefined ? { prompt: patch.prompt.trim() || cur.prompt } : {}),
      cron: nextCron,
      ...(patch.cwd !== undefined ? { cwd: patch.cwd.trim() || cur.cwd } : {}),
      ...(patch.permissionMode !== undefined ? { permissionMode: patch.permissionMode } : {}),
      ...(patch.model !== undefined ? { model: patch.model.trim() || undefined } : {}),
      ...(patch.provider?.apiKey ? { provider: patch.provider } : {}),
      enabled: nextEnabled,
      updatedAt: now,
      nextRunAt: nextEnabled ? computeNextRunAt(nextCron, now) : null,
    }
    tasks[idx] = updated
    saveTasks(tasks, this.homeDir)
    return sanitizeTaskForClient(updated)
  }

  delete(id: string): boolean {
    const tasks = loadTasks(this.homeDir)
    const next = tasks.filter(t => t.id !== id)
    if (next.length === tasks.length) return false
    saveTasks(next, this.homeDir)
    const logs = loadTaskLogs(this.homeDir).filter(l => l.taskId !== id)
    saveTaskLogs(logs, this.homeDir)
    return true
  }

  private async tick(): Promise<void> {
    const now = Date.now()
    const tasks = loadTasks(this.homeDir)
    const due: ScheduledTask[] = []
    let changed = false

    for (const t of tasks) {
      if (!t.enabled) continue
      if (!t.nextRunAt) {
        t.nextRunAt = computeNextRunAt(t.cron, now)
        changed = true
        continue
      }
      if (t.nextRunAt <= now && !this.runningTaskIds.has(t.id)) {
        // 先推进下次执行时间，防止重复触发
        t.nextRunAt = computeNextRunAt(t.cron, now)
        changed = true
        due.push({ ...t })
      }
    }
    if (changed) saveTasks(tasks, this.homeDir)

    for (const task of due) {
      void this.executeTask(task.id, 'schedule')
    }
  }

  private patchTaskRuntime(id: string, patch: Partial<ScheduledTask>): void {
    const tasks = loadTasks(this.homeDir)
    const target = tasks.find(t => t.id === id)
    if (!target) return
    Object.assign(target, patch)
    saveTasks(tasks, this.homeDir)
  }

  private appendOrUpdateLog(entry: ScheduledTaskLog): void {
    const logs = loadTaskLogs(this.homeDir)
    const idx = logs.findIndex(l => l.id === entry.id)
    if (idx >= 0) logs[idx] = entry
    else logs.unshift(entry)
    saveTaskLogs(logs, this.homeDir)
  }

  async runNow(id: string, overrideProvider?: ProviderConfig): Promise<{ ok: boolean; log?: ScheduledTaskLog; error?: string }> {
    const task = loadTasks(this.homeDir).find(t => t.id === id)
    if (!task) return { ok: false, error: '定时任务不存在' }
    if (this.runningTaskIds.has(id)) return { ok: false, error: '该任务正在执行中，请稍候' }
    const log = await this.executeTask(id, 'manual', overrideProvider)
    return { ok: log.status !== 'failed', log, ...(log.error ? { error: log.error } : {}) }
  }

  private async executeTask(id: string, trigger: 'schedule' | 'manual', overrideProvider?: ProviderConfig): Promise<ScheduledTaskLog> {
    const task = loadTasks(this.homeDir).find(t => t.id === id)
    const startedAt = Date.now()
    const log: ScheduledTaskLog = {
      id: randomUUID(),
      taskId: id,
      taskName: task?.name ?? id,
      trigger,
      startedAt,
      status: 'running',
    }
    if (!task) {
      log.status = 'failed'
      log.error = '任务已被删除'
      log.finishedAt = Date.now()
      log.durationMs = log.finishedAt - startedAt
      return log
    }

    this.runningTaskIds.add(id)
    this.appendOrUpdateLog(log)
    this.patchTaskRuntime(id, { lastRunAt: startedAt, lastStatus: 'running', lastError: undefined })

    try {
      const provider = overrideProvider?.apiKey ? overrideProvider : task.provider
      if (!provider?.apiKey) {
        throw new Error('该任务未保存可用的模型供应商配置，请编辑任务或在已配置模型的界面中重新保存一次。')
      }
      const effectiveProvider: ProviderConfig = task.model ? { ...provider, defaultModel: task.model } : provider

      const sid = await this.manager.createSession({
        cwd: task.cwd || process.cwd(),
        provider: effectiveProvider,
        permissionMode: task.permissionMode,
        headlessScheduled: true,
      })
      this.manager.getIndexDb().updateSessionMeta(sid, { title: `[定时] ${task.name}`.slice(0, 40) })

      log.sessionId = sid
      this.appendOrUpdateLog(log)
      this.patchTaskRuntime(id, { lastSessionId: sid })

      // 同步等待本轮完成并读取真实 AgentTurnOutcome（区分 done / failed / interrupted，不再恒报 success）
      const outcome = await this.manager.runScheduledTurn(sid, task.prompt)
      if (outcome.kind !== 'done') {
        throw new Error(outcome.detail || (outcome.kind === 'interrupted' ? '任务执行被中断' : '任务执行失败'))
      }

      const finishedAt = Date.now()
      log.status = 'success'
      log.finishedAt = finishedAt
      log.durationMs = finishedAt - startedAt
      this.appendOrUpdateLog(log)
      this.patchTaskRuntime(id, { lastStatus: 'success', lastError: undefined, lastSessionId: sid })
    } catch (err) {
      const finishedAt = Date.now()
      const msg = (err as Error).message || '执行失败'
      log.status = 'failed'
      log.error = msg
      log.finishedAt = finishedAt
      log.durationMs = finishedAt - startedAt
      this.appendOrUpdateLog(log)
      this.patchTaskRuntime(id, { lastStatus: 'failed', lastError: msg })
    } finally {
      this.runningTaskIds.delete(id)
    }

    return log
  }
}
