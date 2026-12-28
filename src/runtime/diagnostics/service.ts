/**
 * Mutark 诊断服务（对齐 cc-haha src/server/services/diagnosticsService.ts）
 *
 * 能力：
 *   - 诊断事件持久化到 `~/.mutark/diagnostics/diagnostics.jsonl` + `runtime-errors.log`
 *   - 自动捕获服务端 `console.error` / `console.warn` 与 `uncaughtException` / `unhandledRejection`
 *   - 7 天 / 50 MB 自动保留清理，统计完整事件数、物理行数、损坏行数、24h 警告/错误数
 *   - 一键导出脱敏 `.tar.gz` 诊断包（纯内存 POSIX USTAR + gzipSync，无外部依赖）
 *   - 生成分享安全的 Markdown GitHub Issue 报告
 *   - 本地索引状态查询（`index.sqlite` / WAL 大小、发现源/已索引源/降级源）与安全重建（仅重投 JSONL 到 SQLite，绝不删源记录）
 *   - 系统文件管理器打开诊断目录（Windows 直接调用 explorer.exe，不传 windowsHide）
 */

import * as fs from 'node:fs/promises'
import { existsSync, readdirSync, statSync } from 'node:fs'
import * as os from 'node:os'
import * as path from 'node:path'
import { gzipSync } from 'node:zlib'
import { loadProviderCatalog } from '../persist/providerCatalog.js'
import { loadRuntimeSettings } from '../persist/runtimeSettings.js'
import type { SessionManager } from '../server/SessionManager.js'
import { isSensitiveDiagnosticKey, redactDiagnosticText } from './redaction.js'
import {
  buildDiagnosticsIssueReport,
  projectDiagnosticEventForSharing,
  projectProviderSummaryForSharing,
  type SharedDiagnosticEvent,
} from './share.js'

export type DiagnosticSeverity = 'debug' | 'info' | 'warn' | 'error'

export interface DiagnosticEventInput {
  type: string
  severity?: DiagnosticSeverity
  summary: string
  sessionId?: string
  details?: unknown
}

export interface DiagnosticEvent {
  id: string
  timestamp: string
  type: string
  severity: DiagnosticSeverity
  summary: string
  sessionId?: string
  details?: unknown
}

export interface DiagnosticsStatus {
  logDir: string
  diagnosticsPath: string
  runtimeErrorsPath: string
  exportDir: string
  retentionDays: number
  maxBytes: number
  totalBytes: number
  storageLimitExceeded: boolean
  eventCount: number
  physicalLineCount: number
  corruptLineCount: number
  recentErrorCount: number
  lastEventAt: string | null
}

export type LocalIndexMode = 'off' | 'shadow' | 'on'
export type LocalIndexState = 'off' | 'building' | 'ready' | 'degraded'

export interface LocalIndexStatus {
  mode: LocalIndexMode
  state: LocalIndexState
  discovered: number
  indexed: number
  degradedSources: number
  databaseBytes: number
  walBytes: number
  lastUpdatedAt: string | null
  lastErrorCode: string | null
}

export interface DiagnosticsExportResult {
  path: string
  fileName: string
  bytes: number
}

export type DiagnosticWriteResult =
  | { ok: true; event: DiagnosticEvent }
  | { ok: false; error: string }

const RETENTION_DAYS = 7
const MAX_BYTES = 50 * 1024 * 1024
const MAX_DIAGNOSTICS_BYTES = 20 * 1024 * 1024
const MAX_AUXILIARY_LOG_BYTES = 5 * 1024 * 1024
const MAX_EXPORT_DIR_BYTES = 14 * 1024 * 1024
const MAX_SHARED_EVENTS = 5_000
const MAX_ISSUE_REPORT_EVENTS = 100
const MAX_STRING_LENGTH = 4096
const MAX_ARRAY_ITEMS = 40
const MAX_OBJECT_KEYS = 80
const RETENTION_SWEEP_INTERVAL_MS = 60_000
const SENSITIVE_KEY_RE =
  /(api[_-]?key|auth[_-]?token|access[_-]?token|refresh[_-]?token|session[_-]?token|\btoken\b|secret|password|authorization|cookie|oauth)/i

export function getOpenLogDirCommand(platform: NodeJS.Platform, dir: string): string[] {
  if (platform === 'darwin') return ['open', dir]
  if (platform === 'win32') return ['explorer.exe', dir]
  return ['xdg-open', dir]
}

export class DiagnosticsService {
  private readonly homeDir: string
  private readonly appVersion: string
  private consoleCaptureInstalled = false
  private processCaptureInstalled = false
  private originalConsoleError: typeof console.error | null = null
  private originalConsoleWarn: typeof console.warn | null = null
  private lastRetentionSweepAt = 0
  private writeQueue: Promise<void> = Promise.resolve()
  private rebuildingLocalIndex = false
  private lastIndexErrorCode: string | null = null
  private lastIndexUpdatedAt: string | null = null

  constructor(options: { homeDir?: string; appVersion?: string } = {}) {
    this.homeDir = options.homeDir ?? os.homedir()
    this.appVersion = options.appVersion ?? '0.1.0'
  }

  getHomeDir(): string {
    return this.homeDir
  }

  getMutarkDir(): string {
    return path.join(this.homeDir, '.mutark')
  }

  getLogDir(): string {
    return path.join(this.getMutarkDir(), 'diagnostics')
  }

  getDiagnosticsPath(): string {
    return path.join(this.getLogDir(), 'diagnostics.jsonl')
  }

  getRuntimeErrorsPath(): string {
    return path.join(this.getLogDir(), 'runtime-errors.log')
  }

  getExportDir(): string {
    return path.join(this.getLogDir(), 'exports')
  }

  async recordEvent(input: DiagnosticEventInput): Promise<DiagnosticWriteResult> {
    const event: DiagnosticEvent = {
      id: crypto.randomUUID(),
      timestamp: new Date().toISOString(),
      type: input.type,
      severity: input.severity ?? 'info',
      summary: this.sanitizeString(input.summary),
      ...(input.sessionId ? { sessionId: this.sanitizeString(input.sessionId, 256) } : {}),
      ...(input.details !== undefined ? { details: this.sanitizeValue(input.details) } : {}),
    }

    const op = this.writeQueue.then(() => this.writeEvent(event))
    this.writeQueue = op.then(
      () => undefined,
      () => undefined,
    )
    return op
  }

  private async writeEvent(event: DiagnosticEvent): Promise<DiagnosticWriteResult> {
    try {
      await this.ensureLogDir()
      await fs.appendFile(this.getDiagnosticsPath(), `${JSON.stringify(event)}\n`, {
        encoding: 'utf-8',
        mode: 0o600,
      })
      if (event.severity === 'warn' || event.severity === 'error') {
        const line = `[${event.timestamp}] ${event.severity.toUpperCase()} ${event.type}${
          event.sessionId ? ` session=${event.sessionId}` : ''
        }: ${event.summary}\n`
        await fs.appendFile(this.getRuntimeErrorsPath(), line, { encoding: 'utf-8', mode: 0o600 })
      }
      await this.enforceRetention(false).catch(() => {})
      return { ok: true, event }
    } catch (err) {
      return { ok: false, error: err instanceof Error ? err.message : String(err) }
    }
  }

  installConsoleCapture(): void {
    if (this.consoleCaptureInstalled) return
    this.consoleCaptureInstalled = true
    this.originalConsoleError = console.error.bind(console)
    this.originalConsoleWarn = console.warn.bind(console)

    console.error = (...args: unknown[]) => {
      this.originalConsoleError?.(...args)
      void this.recordEvent({
        type: 'console_error',
        severity: 'error',
        summary: this.formatConsoleArgs(args),
      })
    }

    console.warn = (...args: unknown[]) => {
      this.originalConsoleWarn?.(...args)
      void this.recordEvent({
        type: 'console_warn',
        severity: 'warn',
        summary: this.formatConsoleArgs(args),
      })
    }
  }

  restoreConsoleCapture(): void {
    if (this.originalConsoleError) console.error = this.originalConsoleError
    if (this.originalConsoleWarn) console.warn = this.originalConsoleWarn
    this.consoleCaptureInstalled = false
    this.originalConsoleError = null
    this.originalConsoleWarn = null
  }

  installProcessCapture(): void {
    if (this.processCaptureInstalled) return
    this.processCaptureInstalled = true

    process.on('uncaughtException', error => {
      const msg = error instanceof Error ? error.message : String(error)
      void this.recordEvent({
        type: 'server_uncaught_exception',
        severity: 'error',
        summary: msg || 'Uncaught exception',
        details: { error },
      })
    })

    process.on('unhandledRejection', reason => {
      void this.recordEvent({
        type: 'server_unhandled_rejection',
        severity: 'error',
        summary: reason instanceof Error ? reason.message : String(reason),
        details: { reason },
      })
    })
  }

  async getStatus(): Promise<DiagnosticsStatus> {
    await this.ensureLogDir()
    await this.enforceRetention(true)
    const scan = await this.scanDiagnosticsFile()
    const totalBytes = await this.getDirectorySize(this.getLogDir())
    const cutoff = Date.now() - 24 * 60 * 60 * 1000
    return {
      logDir: this.getLogDir(),
      diagnosticsPath: this.getDiagnosticsPath(),
      runtimeErrorsPath: this.getRuntimeErrorsPath(),
      exportDir: this.getExportDir(),
      retentionDays: RETENTION_DAYS,
      maxBytes: MAX_BYTES,
      totalBytes,
      storageLimitExceeded: totalBytes > MAX_BYTES,
      eventCount: scan.events.length,
      physicalLineCount: scan.physicalLineCount,
      corruptLineCount: scan.corruptLineCount,
      recentErrorCount: scan.events.filter(
        ev => (ev.severity === 'error' || ev.severity === 'warn') && Date.parse(ev.timestamp) >= cutoff,
      ).length,
      lastEventAt: scan.events.at(-1)?.timestamp ?? null,
    }
  }

  async readRecentEvents(limit = 100): Promise<DiagnosticEvent[]> {
    const bounded = Math.max(1, Math.min(limit, 1000))
    const scan = await this.scanDiagnosticsFile()
    return scan.events.slice(-bounded).reverse()
  }

  /** 查询 ~/.mutark/index.sqlite 与 sessions/*.jsonl 的真实本地索引状态 */
  getLocalIndexStatus(manager?: SessionManager): LocalIndexStatus {
    const baseDir = this.getMutarkDir()
    const dbPath = path.join(baseDir, 'index.sqlite')
    const walPath = path.join(baseDir, 'index.sqlite-wal')
    const sessionsRoot = path.join(baseDir, 'sessions')

    const safeSize = (p: string): number => {
      try {
        return statSync(p).size
      } catch {
        return 0
      }
    }
    const safeMtime = (p: string): string | null => {
      try {
        return statSync(p).mtime.toISOString()
      } catch {
        return null
      }
    }

    const databaseBytes = safeSize(dbPath)
    const walBytes = safeSize(walPath)

    let discovered = 0
    let degradedSources = 0
    const discoveredIds = new Set<string>()
    try {
      if (existsSync(sessionsRoot)) {
        for (const entry of readdirSync(sessionsRoot, { withFileTypes: true })) {
          if (!entry.isDirectory()) continue
          const jsonlPath = path.join(sessionsRoot, entry.name, 'events.jsonl')
          if (!existsSync(jsonlPath)) continue
          discovered += 1
          discoveredIds.add(entry.name)
        }
      }
    } catch {
      degradedSources += 1
    }

    let indexed = 0
    if (manager) {
      try {
        const rows = manager.getIndexDb().listSessions()
        for (const r of rows) {
          if (discoveredIds.size === 0 || discoveredIds.has(r.id)) indexed += 1
        }
      } catch {
        this.lastIndexErrorCode = 'SQLITE_READ_ERROR'
      }
    }

    if (discovered > indexed) {
      degradedSources += discovered - indexed
    }

    const state: LocalIndexState = this.rebuildingLocalIndex
      ? 'building'
      : this.lastIndexErrorCode || degradedSources > 0
        ? 'degraded'
        : 'ready'

    return {
      mode: 'on',
      state,
      discovered,
      indexed,
      degradedSources,
      databaseBytes,
      walBytes,
      lastUpdatedAt: this.lastIndexUpdatedAt ?? safeMtime(dbPath),
      lastErrorCode: this.lastIndexErrorCode,
    }
  }

  /**
   * 重建本地派生索引（只读扫描 ~/.mutark/sessions/<id>/events.jsonl 并重新 upsert 到 index.sqlite；
   * 绝不删除/改写源 JSONL 对话记录与用户设置）。
   */
  async rebuildLocalIndex(manager: SessionManager): Promise<LocalIndexStatus> {
    if (this.rebuildingLocalIndex) {
      return this.getLocalIndexStatus(manager)
    }
    this.rebuildingLocalIndex = true
    this.lastIndexErrorCode = null
    try {
      const baseDir = this.getMutarkDir()
      const sessionsRoot = path.join(baseDir, 'sessions')
      const db = manager.getIndexDb()
      let degraded = 0

      if (existsSync(sessionsRoot)) {
        const entries = await fs.readdir(sessionsRoot, { withFileTypes: true })
        for (const entry of entries) {
          if (!entry.isDirectory()) continue
          const sessionId = entry.name
          const jsonlPath = path.join(sessionsRoot, sessionId, 'events.jsonl')
          if (!existsSync(jsonlPath)) continue
          try {
            const raw = await fs.readFile(jsonlPath, 'utf-8')
            const lines = raw.split(/\r?\n/).filter(l => l.trim().length > 0)
            let createdAt = Date.now()
            let updatedAt = createdAt
            let lastSeq = 0
            let messageCount = 0
            let firstUserTitle = ''
            let sawAnyValid = false

            for (const line of lines) {
              try {
                const ev = JSON.parse(line) as {
                  seq?: number
                  ts?: number
                  type?: string
                  payload?: Record<string, unknown>
                }
                if (!ev || typeof ev !== 'object') continue
                if (!sawAnyValid && typeof ev.ts === 'number' && Number.isFinite(ev.ts)) {
                  createdAt = ev.ts
                }
                sawAnyValid = true
                if (typeof ev.ts === 'number' && Number.isFinite(ev.ts)) {
                  updatedAt = Math.max(updatedAt, ev.ts)
                }
                if (typeof ev.seq === 'number' && ev.seq > lastSeq) {
                  lastSeq = ev.seq
                }
                if (ev.type === 'user_message') {
                  messageCount += 1
                  const text = typeof ev.payload?.text === 'string' ? ev.payload.text.trim() : ''
                  if (!firstUserTitle && text && ev.payload?.injected !== 'swarm') {
                    firstUserTitle = text.replace(/\s+/g, ' ').slice(0, 80)
                  }
                } else if (ev.type === 'assistant_message') {
                  messageCount += 1
                }
              } catch {
                degraded += 1
              }
            }

            const existing = db.getSession(sessionId)
            db.upsertSession({
              id: sessionId,
              cwd: existing?.cwd || this.homeDir,
              title: existing?.title || firstUserTitle || '未命名会话',
              createdAt: existing?.createdAt || createdAt,
              updatedAt: Math.max(existing?.updatedAt ?? 0, updatedAt),
              lastSeq: Math.max(existing?.lastSeq ?? 0, lastSeq),
              model: existing?.model ?? '',
              permissionMode: existing?.permissionMode ?? 'default',
              providerJson: existing?.providerJson ?? '',
              messageCount: Math.max(existing?.messageCount ?? 0, messageCount),
            })
          } catch {
            degraded += 1
          }
        }
      }

      this.lastIndexUpdatedAt = new Date().toISOString()
      if (degraded > 0) this.lastIndexErrorCode = `DEGRADED_LINES_${degraded}`

      await this.recordEvent({
        type: 'local_index_rebuilt',
        severity: 'info',
        summary: `Rebuilt local session index (degraded=${degraded})`,
        details: { degradedSources: degraded },
      })
    } catch (err) {
      this.lastIndexErrorCode = 'INDEX_REBUILD_FAILED'
      await this.recordEvent({
        type: 'local_index_rebuild_failed',
        severity: 'error',
        summary: err instanceof Error ? err.message : String(err),
        details: { error: err },
      })
      throw err
    } finally {
      this.rebuildingLocalIndex = false
    }

    return this.getLocalIndexStatus(manager)
  }

  async buildIssueReport(): Promise<string> {
    await this.ensureLogDir()
    await this.enforceRetention(true)
    const scan = await this.scanDiagnosticsFile()
    return buildDiagnosticsIssueReport({
      generatedAt: new Date().toISOString(),
      appInfo: this.buildAppInfo(),
      providersSummary: this.buildProvidersSummary(),
      events: scan.events.slice(-MAX_ISSUE_REPORT_EVENTS).reverse().map(projectDiagnosticEventForSharing),
      corruptLineCount: scan.corruptLineCount,
    })
  }

  async exportBundle(manager?: SessionManager): Promise<DiagnosticsExportResult> {
    await this.ensureLogDir()
    await this.enforceRetention(true)
    const timestamp = new Date().toISOString().replace(/[:.]/g, '-')
    const fileName = `mutark-diagnostics-${timestamp}.tar.gz`
    const outPath = path.join(this.getExportDir(), fileName)
    const scan = await this.scanDiagnosticsFile()
    const sharedEvents = scan.events.slice(-MAX_SHARED_EVENTS).reverse().map(projectDiagnosticEventForSharing)
    const files: Array<{ name: string; content: string }> = [
      {
        name: 'README.txt',
        content: [
          'Mutark Diagnostics Bundle',
          `Generated: ${new Date().toISOString()}`,
          '',
          '本诊断包已自动脱敏：移除聊天正文、文件内容、API Key、Token、Cookie 与本机隐私路径。',
          '分享前仍建议快速浏览内容，确认无业务敏感元数据。',
          '',
        ].join('\n'),
      },
      {
        name: 'app-info.json',
        content: JSON.stringify(this.buildAppInfo(), null, 2) + '\n',
      },
      {
        name: 'diagnostics.jsonl',
        content: sharedEvents.map(e => JSON.stringify(e)).join('\n') + (sharedEvents.length ? '\n' : ''),
      },
      {
        name: 'recent-errors.md',
        content: this.buildRecentErrorsMarkdown(sharedEvents),
      },
      {
        name: 'providers-summary.json',
        content: JSON.stringify(projectProviderSummaryForSharing(this.buildProvidersSummary()), null, 2) + '\n',
      },
      {
        name: 'local-index-summary.json',
        content: JSON.stringify(this.getLocalIndexStatus(manager), null, 2) + '\n',
      },
    ]

    const archive = createTarGz(files)
    await fs.writeFile(outPath, archive, { mode: 0o600 })
    await this.enforceExportRetention(Date.now() - RETENTION_DAYS * 24 * 60 * 60 * 1000)
    return { path: outPath, fileName, bytes: archive.byteLength }
  }

  async openLogDir(): Promise<void> {
    await this.ensureLogDir()
    const cmd = getOpenLogDirCommand(process.platform, this.getLogDir())
    // Windows 下绝不传 windowsHide，否则 explorer.exe 会以隐藏窗口方式启动
    Bun.spawn(cmd, { stdout: 'ignore', stderr: 'ignore' })
  }

  async clear(): Promise<void> {
    await this.writeQueue
    await fs.rm(this.getLogDir(), { recursive: true, force: true })
    await this.ensureLogDir()
  }

  sanitizeValue(value: unknown, depth = 0): unknown {
    if (depth > 6) return '[TRUNCATED_DEPTH]'
    if (value === null || value === undefined) return value
    if (typeof value === 'string') return this.sanitizeString(value)
    if (typeof value === 'number' || typeof value === 'boolean') return value
    if (typeof value === 'bigint') return value.toString()
    if (value instanceof Error) {
      return {
        name: value.name,
        message: this.sanitizeString(value.message),
        stack: value.stack ? this.sanitizeString(value.stack) : undefined,
      }
    }
    if (Array.isArray(value)) {
      return value.slice(0, MAX_ARRAY_ITEMS).map(entry => this.sanitizeValue(entry, depth + 1))
    }
    if (typeof value === 'object') {
      const result: Record<string, unknown> = {}
      let count = 0
      for (const [key, entry] of Object.entries(value as Record<string, unknown>)) {
        if (count >= MAX_OBJECT_KEYS) {
          result.__truncatedKeys = true
          break
        }
        count += 1
        result[key] =
          SENSITIVE_KEY_RE.test(key) || isSensitiveDiagnosticKey(key)
            ? '[REDACTED]'
            : this.sanitizeValue(entry, depth + 1)
      }
      return result
    }
    return String(value)
  }

  sanitizeString(value: string, maxLength = MAX_STRING_LENGTH): string {
    let sanitized = redactDiagnosticText(value)
      .replace(/([a-z][a-z0-9+.-]*:\/\/)([^/?#\s:@]+(?::[^/?#\s@]*)?@)/gi, '$1[REDACTED]@')
      .replace(/([?&](?:api[_-]?key|token|auth|access_token|refresh_token|key)=)[^&\s]+/gi, '$1[REDACTED]')

    if (this.homeDir && sanitized.includes(this.homeDir)) {
      sanitized = sanitized.split(this.homeDir).join('~')
    }

    if (sanitized.length > maxLength) {
      return `${sanitized.slice(0, maxLength)}...[TRUNCATED ${sanitized.length - maxLength} chars]`
    }
    return sanitized
  }

  private async ensureLogDir(): Promise<void> {
    await fs.mkdir(this.getLogDir(), { recursive: true, mode: 0o700 })
    await fs.mkdir(this.getExportDir(), { recursive: true, mode: 0o700 })
  }

  private async scanDiagnosticsFile(): Promise<{
    events: DiagnosticEvent[]
    physicalLineCount: number
    corruptLineCount: number
  }> {
    let raw = ''
    try {
      raw = await fs.readFile(this.getDiagnosticsPath(), 'utf-8')
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code === 'ENOENT') {
        return { events: [], physicalLineCount: 0, corruptLineCount: 0 }
      }
      throw err
    }
    const lines = raw.length === 0 ? [] : raw.split('\n')
    if (raw.endsWith('\n')) lines.pop()
    const events: DiagnosticEvent[] = []
    let corruptLineCount = 0
    for (const line of lines) {
      try {
        const parsed = JSON.parse(line) as Partial<DiagnosticEvent>
        if (
          !parsed ||
          typeof parsed.id !== 'string' ||
          typeof parsed.timestamp !== 'string' ||
          typeof parsed.type !== 'string' ||
          typeof parsed.summary !== 'string'
        ) {
          corruptLineCount += 1
          continue
        }
        events.push(parsed as DiagnosticEvent)
      } catch {
        corruptLineCount += 1
      }
    }
    return { events, physicalLineCount: lines.length, corruptLineCount }
  }

  private async enforceRetention(force: boolean): Promise<void> {
    const now = Date.now()
    if (!force && now - this.lastRetentionSweepAt < RETENTION_SWEEP_INTERVAL_MS) return
    this.lastRetentionSweepAt = now
    const cutoff = now - RETENTION_DAYS * 24 * 60 * 60 * 1000

    // 清理过期或超限的 diagnostics.jsonl
    const diagPath = this.getDiagnosticsPath()
    try {
      const st = await fs.stat(diagPath)
      if (st.size > MAX_DIAGNOSTICS_BYTES || force) {
        const scan = await this.scanDiagnosticsFile()
        const kept = scan.events.filter(e => {
          const ts = Date.parse(e.timestamp)
          return Number.isNaN(ts) || ts >= cutoff
        })
        let serialized = kept.map(e => JSON.stringify(e)).join('\n') + (kept.length ? '\n' : '')
        if (Buffer.byteLength(serialized, 'utf-8') > MAX_DIAGNOSTICS_BYTES) {
          const slice = kept.slice(-Math.max(100, Math.floor(kept.length * 0.6)))
          serialized = slice.map(e => JSON.stringify(e)).join('\n') + '\n'
        }
        if (kept.length !== scan.events.length || st.size > MAX_DIAGNOSTICS_BYTES) {
          await fs.writeFile(diagPath, serialized, { encoding: 'utf-8', mode: 0o600 })
        }
      }
    } catch {
      /* ignore missing */
    }

    // 截断超限的 runtime-errors.log
    const errPath = this.getRuntimeErrorsPath()
    try {
      const st = await fs.stat(errPath)
      if (st.size > MAX_AUXILIARY_LOG_BYTES) {
        const buf = await fs.readFile(errPath)
        const tail = buf.subarray(Math.max(0, buf.length - Math.floor(MAX_AUXILIARY_LOG_BYTES * 0.7)))
        await fs.writeFile(errPath, Buffer.concat([Buffer.from('[TRUNCATED OLDER CONTENT]\n'), tail]), {
          mode: 0o600,
        })
      }
    } catch {
      /* ignore */
    }

    await this.enforceExportRetention(cutoff)
  }

  private async enforceExportRetention(cutoffMs: number): Promise<void> {
    const dir = this.getExportDir()
    try {
      const entries = await fs.readdir(dir, { withFileTypes: true })
      const files: Array<{ full: string; mtimeMs: number; size: number }> = []
      for (const e of entries) {
        if (!e.isFile()) continue
        const full = path.join(dir, e.name)
        const st = await fs.stat(full).catch(() => null)
        if (!st) continue
        if (st.mtimeMs < cutoffMs) {
          await fs.rm(full, { force: true }).catch(() => {})
          continue
        }
        files.push({ full, mtimeMs: st.mtimeMs, size: st.size })
      }
      files.sort((a, b) => a.mtimeMs - b.mtimeMs)
      let total = files.reduce((sum, f) => sum + f.size, 0)
      while (total > MAX_EXPORT_DIR_BYTES && files.length > 1) {
        const oldest = files.shift()!
        await fs.rm(oldest.full, { force: true }).catch(() => {})
        total -= oldest.size
      }
    } catch {
      /* ignore */
    }
  }

  private async getDirectorySize(dir: string): Promise<number> {
    let total = 0
    try {
      const entries = await fs.readdir(dir, { withFileTypes: true })
      for (const e of entries) {
        const full = path.join(dir, e.name)
        if (e.isDirectory()) total += await this.getDirectorySize(full)
        else if (e.isFile()) {
          const st = await fs.stat(full).catch(() => null)
          if (st) total += st.size
        }
      }
    } catch {
      /* ignore */
    }
    return total
  }

  private buildAppInfo(): Record<string, unknown> {
    const runtimeSettings = loadRuntimeSettings(this.homeDir)
    return {
      appVersion: this.appVersion,
      platform: process.platform,
      arch: process.arch,
      bun: typeof Bun !== 'undefined' ? Bun.version : 'unknown',
      node: process.version,
      proxyMode: runtimeSettings.proxyMode,
      requestTimeoutSec: runtimeSettings.requestTimeoutSec,
    }
  }

  private buildProvidersSummary(): Record<string, unknown> {
    const catalog = loadProviderCatalog(this.homeDir)
    return {
      activeId: catalog.defaultId,
      providers: catalog.providers.map(p => {
        let hostname: string | null = null
        if (p.baseURL) {
          try {
            hostname = new URL(p.baseURL).hostname
          } catch {
            hostname = null
          }
        }
        return {
          id: p.id,
          name: p.name,
          providerId: p.providerId,
          apiFormat: p.apiFormat,
          baseUrl: hostname ? { hostname } : null,
          models: {
            default: p.defaultModel,
          },
        }
      }),
    }
  }

  private buildRecentErrorsMarkdown(events: SharedDiagnosticEvent[]): string {
    const errs = events.filter(e => e.severity === 'error' || e.severity === 'warn').slice(0, 100)
    if (errs.length === 0) return '# Recent Errors\n\nNo recent warnings or errors recorded.\n'
    return (
      '# Recent Errors (Sanitized)\n\n' +
      errs
        .map(e => `- \`${e.timestamp}\` **[${e.severity.toUpperCase()}]** \`${e.type}\` (${e.id})`)
        .join('\n') +
      '\n'
    )
  }

  private formatConsoleArgs(args: unknown[]): string {
    return this.sanitizeString(
      args
        .map(arg => {
          if (arg instanceof Error) return `${arg.name}: ${arg.message}\n${arg.stack ?? ''}`
          if (typeof arg === 'string') return arg
          try {
            return JSON.stringify(this.sanitizeValue(arg))
          } catch {
            return String(arg)
          }
        })
        .join(' '),
    )
  }
}

/** 轻量 POSIX USTAR tar.gz 打包（零外部二进制依赖，跨平台稳定） */
export function createTarGz(files: Array<{ name: string; content: string | Buffer }>): Buffer {
  const chunks: Buffer[] = []
  for (const file of files) {
    const data = typeof file.content === 'string' ? Buffer.from(file.content, 'utf-8') : file.content
    const header = Buffer.alloc(512, 0)
    header.write(file.name.slice(0, 100), 0, 'utf-8')
    header.write('0000600\0', 100, 'ascii')
    header.write('0000000\0', 108, 'ascii')
    header.write('0000000\0', 116, 'ascii')
    header.write(`${data.length.toString(8).padStart(11, '0')}\0`, 124, 'ascii')
    header.write(`${Math.floor(Date.now() / 1000).toString(8).padStart(11, '0')}\0`, 136, 'ascii')
    header.fill(0x20, 148, 156) // checksum 占位空格
    header.write('0', 156, 'ascii')
    header.write('ustar\0', 257, 'ascii')
    header.write('00', 263, 'ascii')
    let sum = 0
    for (let i = 0; i < 512; i++) sum += header[i]!
    header.write(`${sum.toString(8).padStart(6, '0')}\0 `, 148, 'ascii')

    chunks.push(header)
    chunks.push(data)
    const pad = (512 - (data.length % 512)) % 512
    if (pad > 0) chunks.push(Buffer.alloc(pad, 0))
  }
  chunks.push(Buffer.alloc(1024, 0)) // EOF 双空块
  return Buffer.from(gzipSync(Buffer.concat(chunks)))
}
