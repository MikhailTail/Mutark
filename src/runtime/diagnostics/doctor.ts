/**
 * Mutark Doctor 健康巡检服务（对齐 cc-haha src/server/services/doctorService.ts）
 *
 * 严格只读巡检受保护的用户与项目状态文件/目录，永不修改聊天历史、模型配置、Skills、MCP、IM 或密钥：
 *   - 校验关键 JSON 配置文件语法与结构（runtime-settings / provider-catalog / storage-paths / terminal-config / im-adapters / h5-access / mcp / scheduled-tasks）
 *   - 校验关键目录可读性（skills / plugins / sessions / bin）
 *   - 逐行扫描 sessions/<id>/events.jsonl，发现损坏 JSONL 行
 *   - 若提供当前项目目录 cwd，一并巡检项目级 `.mutark/skills` 与 `.mutark/settings.json`
 *   - 路径统一脱敏为 `~/.mutark/...`、`<project>/...`、`~`
 */

import * as fs from 'node:fs/promises'
import type { Dirent } from 'node:fs'
import * as os from 'node:os'
import * as path from 'node:path'
import { loadStoragePaths } from '../persist/storagePaths.js'

export type DoctorItemKind = 'json' | 'jsonl' | 'directory'
export type DoctorItemStatus =
  | 'ok'
  | 'not_configured'
  | 'missing'
  | 'invalid_json'
  | 'invalid_jsonl'
  | 'invalid_schema'
  | 'unreadable'

export interface DoctorReportItem {
  id: string
  label: string
  kind: DoctorItemKind
  scope: 'user' | 'project'
  path: string
  protected: boolean
  exists: boolean
  status: DoctorItemStatus
  bytes: number
  entryCount?: number
  lineCount?: number
  invalidLineCount?: number
  error?: string
}

export interface DoctorReport {
  generatedAt: string
  items: DoctorReportItem[]
  protectedSkips: Array<{ id: string; path: string; reason: 'protected' }>
  summary: {
    total: number
    protectedCount: number
    neutralCount: number
    missingCount: number
    invalidCount: number
  }
}

export interface DoctorRepairResult {
  dryRun: true
  mutated: false
  operations: Array<{ id: string; path: string; action: 'would_repair' }>
  skips: Array<{ id: string; path: string; reason: 'protected' }>
  summary: {
    operationCount: number
    skipCount: number
  }
}

interface DoctorTarget {
  id: string
  label: string
  kind: DoctorItemKind
  scope: 'user' | 'project'
  filePath: string
  protected: true
  required: boolean
}

export class DoctorService {
  private readonly homeDir: string
  private readonly configDir: string
  private readonly projectRoot?: string

  constructor(options: { homeDir?: string; projectRoot?: string } = {}) {
    this.homeDir = options.homeDir ?? os.homedir()
    this.configDir = path.join(this.homeDir, '.mutark')
    this.projectRoot = options.projectRoot?.trim() || undefined
  }

  async getReport(): Promise<DoctorReport> {
    const targets = await this.buildTargets()
    const items = await Promise.all(targets.map(t => this.inspectTarget(t)))
    const protectedSkips = items
      .filter(i => i.protected)
      .map(i => ({ id: i.id, path: i.path, reason: 'protected' as const }))

    return {
      generatedAt: new Date().toISOString(),
      items,
      protectedSkips,
      summary: {
        total: items.length,
        protectedCount: protectedSkips.length,
        neutralCount: items.filter(i => i.status === 'not_configured').length,
        missingCount: items.filter(i => i.status === 'missing').length,
        invalidCount: items.filter(
          i =>
            i.status === 'invalid_json' ||
            i.status === 'invalid_jsonl' ||
            i.status === 'invalid_schema' ||
            i.status === 'unreadable',
        ).length,
      },
    }
  }

  async repair(targetIds?: string[]): Promise<DoctorRepairResult> {
    const report = await this.getReport()
    const selected = targetIds?.length ? new Set(targetIds) : null
    const items = selected ? report.items.filter(i => selected.has(i.id)) : report.items
    const skips = items.map(i => ({ id: i.id, path: i.path, reason: 'protected' as const }))
    return {
      dryRun: true,
      mutated: false,
      operations: [],
      skips,
      summary: {
        operationCount: 0,
        skipCount: skips.length,
      },
    }
  }

  private async buildTargets(): Promise<DoctorTarget[]> {
    const storage = loadStoragePaths(this.homeDir)
    const targets: DoctorTarget[] = [
      this.jsonTarget('runtime-settings', '运行时设置', 'user', path.join(this.configDir, 'runtime-settings.json')),
      this.jsonTarget('provider-catalog', '供应商目录', 'user', path.join(this.configDir, 'provider-catalog.json')),
      this.jsonTarget('storage-paths', '存储路径配置', 'user', path.join(this.configDir, 'storage-paths.json')),
      this.jsonTarget('terminal-config', '终端配置', 'user', path.join(this.configDir, 'terminal-config.json')),
      this.jsonTarget('im-adapters', 'IM 接入配置', 'user', path.join(this.configDir, 'im-adapters.json')),
      this.jsonTarget('h5-access', '手机局域网配置', 'user', path.join(this.configDir, 'h5-access.json')),
      this.jsonTarget('user-mcp', 'MCP 配置', 'user', storage.mcpConfigPath),
      this.jsonTarget('scheduled-tasks', '定时任务配置', 'user', path.join(this.configDir, 'scheduled-tasks.json')),
      this.dirTarget('user-skills', '用户技能目录', 'user', storage.skillsDir),
      this.dirTarget('user-plugins', '插件目录', 'user', storage.pluginsDir),
      this.dirTarget('cli-bin', 'CLI 命令目录', 'user', path.join(this.configDir, 'bin')),
      this.dirTarget('sessions-dir', '会话数据目录', 'user', path.join(this.configDir, 'sessions')),
    ]

    if (this.projectRoot) {
      targets.push(
        this.dirTarget('project-skills', '项目技能目录', 'project', path.join(this.projectRoot, '.mutark', 'skills')),
        this.jsonTarget('project-settings', '项目配置', 'project', path.join(this.projectRoot, '.mutark', 'settings.json')),
      )
    }

    const sessionJsonls = await this.listSessionJsonls(path.join(this.configDir, 'sessions'))
    for (const filePath of sessionJsonls) {
      const rel = toPosix(path.relative(this.configDir, filePath))
      targets.push(this.jsonlTarget(`session-jsonl:${rel}`, '会话事件日志', 'user', filePath))
    }

    return targets
  }

  private async inspectTarget(target: DoctorTarget): Promise<DoctorReportItem> {
    if (target.kind === 'json') return this.inspectJson(target)
    if (target.kind === 'jsonl') return this.inspectJsonl(target)
    return this.inspectDir(target)
  }

  private async inspectJson(target: DoctorTarget): Promise<DoctorReportItem> {
    if (!(await pathExists(target.filePath))) {
      return this.makeMissing(target)
    }
    let raw: string
    try {
      raw = await fs.readFile(target.filePath, 'utf-8')
    } catch (err) {
      return this.makeUnreadable(target, err)
    }
    const bytes = Buffer.byteLength(raw, 'utf-8')
    if (!raw.trim()) {
      return { ...this.baseItem(target), exists: true, status: 'invalid_json', bytes, error: 'JSON 文件为空' }
    }
    try {
      const parsed = JSON.parse(raw) as unknown
      if (target.id === 'provider-catalog') {
        const rec = parsed as Record<string, unknown>
        if (!rec || typeof rec !== 'object' || !Array.isArray(rec.providers)) {
          return {
            ...this.baseItem(target),
            exists: true,
            status: 'invalid_schema',
            bytes,
            error: 'provider-catalog.json 缺少有效的 providers 数组',
          }
        }
      }
      const entryCount = Array.isArray(parsed)
        ? parsed.length
        : parsed && typeof parsed === 'object'
          ? Object.keys(parsed).length
          : 1
      return { ...this.baseItem(target), exists: true, status: 'ok', bytes, entryCount }
    } catch (err) {
      return {
        ...this.baseItem(target),
        exists: true,
        status: 'invalid_json',
        bytes,
        error: this.sanitizePathText(err instanceof Error ? err.message : String(err)),
      }
    }
  }

  private async inspectJsonl(target: DoctorTarget): Promise<DoctorReportItem> {
    if (!(await pathExists(target.filePath))) return this.makeMissing(target)
    let raw: string
    try {
      raw = await fs.readFile(target.filePath, 'utf-8')
    } catch (err) {
      return this.makeUnreadable(target, err)
    }
    const lines = raw.split(/\r?\n/).filter(l => l.trim().length > 0)
    let invalidLineCount = 0
    for (const line of lines) {
      try {
        JSON.parse(line)
      } catch {
        invalidLineCount += 1
      }
    }
    return {
      ...this.baseItem(target),
      exists: true,
      status: invalidLineCount > 0 ? 'invalid_jsonl' : 'ok',
      bytes: Buffer.byteLength(raw, 'utf-8'),
      lineCount: lines.length,
      invalidLineCount,
      ...(invalidLineCount > 0 ? { error: `检测到 ${invalidLineCount} 行无法解析的 JSONL 记录` } : {}),
    }
  }

  private async inspectDir(target: DoctorTarget): Promise<DoctorReportItem> {
    if (!(await pathExists(target.filePath))) return this.makeMissing(target)
    let entries: Dirent[]
    try {
      entries = await fs.readdir(target.filePath, { withFileTypes: true })
    } catch (err) {
      return this.makeUnreadable(target, err)
    }
    const entryCount = entries.filter(e => e.name !== '.DS_Store').length
    return { ...this.baseItem(target), exists: true, status: 'ok', bytes: 0, entryCount }
  }

  private makeMissing(target: DoctorTarget): DoctorReportItem {
    return {
      ...this.baseItem(target),
      exists: false,
      status: target.required ? 'missing' : 'not_configured',
      bytes: 0,
    }
  }

  private makeUnreadable(target: DoctorTarget, err: unknown): DoctorReportItem {
    return {
      ...this.baseItem(target),
      exists: true,
      status: 'unreadable',
      bytes: 0,
      error: this.sanitizePathText(err instanceof Error ? err.message : String(err)),
    }
  }

  private baseItem(target: DoctorTarget): Omit<DoctorReportItem, 'exists' | 'status' | 'bytes'> {
    return {
      id: target.id,
      label: target.label,
      kind: target.kind,
      scope: target.scope,
      path: this.sanitizePath(target.filePath),
      protected: target.protected,
    }
  }

  private sanitizePath(filePath: string): string {
    if (this.projectRoot && isWithinRoot(filePath, this.projectRoot)) {
      return withAlias('<project>', filePath, this.projectRoot)
    }
    if (isWithinRoot(filePath, this.configDir)) {
      return withAlias('~/.mutark', filePath, this.configDir)
    }
    if (isWithinRoot(filePath, this.homeDir)) {
      return withAlias('~', filePath, this.homeDir)
    }
    return this.sanitizePathText(filePath)
  }

  private sanitizePathText(text: string): string {
    let out = text
    for (const [from, to] of [
      [this.projectRoot, '<project>'],
      [this.configDir, '~/.mutark'],
      [this.homeDir, '~'],
    ] as Array<[string | undefined, string]>) {
      if (from) out = out.split(from).join(to)
    }
    return out
  }

  private async listSessionJsonls(sessionsDir: string): Promise<string[]> {
    if (!(await pathExists(sessionsDir))) return []
    const out: string[] = []
    try {
      const entries = await fs.readdir(sessionsDir, { withFileTypes: true })
      for (const entry of entries) {
        if (!entry.isDirectory()) continue
        const candidate = path.join(sessionsDir, entry.name, 'events.jsonl')
        if (await pathExists(candidate)) out.push(candidate)
      }
    } catch {
      /* ignore */
    }
    out.sort((a, b) => a.localeCompare(b))
    return out
  }

  private jsonTarget(id: string, label: string, scope: 'user' | 'project', filePath: string): DoctorTarget {
    return { id, label, kind: 'json', scope, filePath, protected: true, required: false }
  }

  private jsonlTarget(id: string, label: string, scope: 'user' | 'project', filePath: string): DoctorTarget {
    return { id, label, kind: 'jsonl', scope, filePath, protected: true, required: false }
  }

  private dirTarget(id: string, label: string, scope: 'user' | 'project', filePath: string): DoctorTarget {
    return { id, label, kind: 'directory', scope, filePath, protected: true, required: false }
  }
}

async function pathExists(p: string): Promise<boolean> {
  try {
    await fs.access(p)
    return true
  } catch {
    return false
  }
}

function isWithinRoot(filePath: string, root: string): boolean {
  const rel = path.relative(root, filePath)
  return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel))
}

function withAlias(alias: string, filePath: string, root: string): string {
  const rel = path.relative(root, filePath)
  return rel ? `${alias}/${toPosix(rel)}` : alias
}

function toPosix(p: string): string {
  return p.split(path.sep).join('/')
}
