/**
 * CLI 会话桥接层 —— 复用桌面端 SessionManager（共享 ~/.mutark/sessions 与 index.sqlite）
 *
 * 支持：
 *   - 新建会话
 *   - `--continue` / `-c`：恢复当前目录最近会话（含桌面端创建的会话）
 *   - `--resume <id|关键词>`：按 ID/前缀/标题恢复
 *   - `--fork-session`：基于历史会话分支出新会话，不覆盖原记录
 *   - `--no-session-persistence`：会话结束时清理临时会话，不污染桌面端侧栏
 */

import { existsSync, mkdirSync, readFileSync, statSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { homedir } from 'node:os'
import { SessionManager } from '../runtime/server/SessionManager.js'
import type { SessionRow } from '../runtime/persist/sqlite.js'
import type { PermissionMode } from '../runtime/permissions/mode.js'
import type { ResolvedCliProvider } from './providerResolver.js'

export function normalizeCwdKey(dir: string): string {
  const abs = resolve(dir).replace(/[\\/]+$/, '')
  return process.platform === 'win32' ? abs.toLowerCase() : abs
}

export function resolveWorkingDir(rawCwd?: string): string {
  const target = rawCwd?.trim() ? resolve(rawCwd.trim()) : process.cwd()
  if (!existsSync(target) || !statSync(target).isDirectory()) {
    throw new Error(`工作目录不存在或不是目录：${target}`)
  }
  return target
}

export function findMatchingSessions(
  manager: SessionManager,
  options: { cwd?: string; query?: string } = {},
): SessionRow[] {
  let rows = manager.listVisibleSessions()
  if (options.cwd) {
    const want = normalizeCwdKey(options.cwd)
    rows = rows.filter(r => normalizeCwdKey(r.cwd) === want)
  }
  if (options.query) {
    const q = options.query.trim().toLowerCase()
    const exact = rows.filter(r => r.id.toLowerCase() === q)
    if (exact.length > 0) return exact
    const prefix = rows.filter(r => r.id.toLowerCase().startsWith(q))
    if (prefix.length > 0) return prefix
    rows = rows.filter(r => (r.title ?? '').toLowerCase().includes(q) || r.cwd.toLowerCase().includes(q))
  }
  return rows
}

export interface OpenCliSessionOptions {
  manager: SessionManager
  cwd: string
  resolvedProvider: ResolvedCliProvider
  permissionMode: PermissionMode
  continueSession?: boolean
  resume?: string | boolean
  forkSession?: boolean
  systemPrompt?: string
  appendSystemPrompt?: string
  headless?: boolean
  /** 当 `--resume` 省略值时由调用方展示交互选择器返回选中的 sessionId */
  pickSession?: (candidates: SessionRow[]) => Promise<string | null>
}

export interface OpenedCliSession {
  sessionId: string
  cwd: string
  resumed: boolean
  forkedFrom?: string
  title?: string
}

export async function openCliSession(opts: OpenCliSessionOptions): Promise<OpenedCliSession> {
  const { manager, resolvedProvider, permissionMode } = opts
  let targetSessionId: string | null = null
  let targetRow: SessionRow | undefined

  if (opts.resume) {
    const query = typeof opts.resume === 'string' ? opts.resume.trim() : ''
    if (query) {
      const hits = findMatchingSessions(manager, { query })
      if (hits.length === 0) {
        throw new Error(`未找到匹配 "${query}" 的历史会话（运行 mutark sessions list 查看全部会话）`)
      }
      targetRow = hits[0]!
      targetSessionId = targetRow.id
    } else {
      const sameCwd = findMatchingSessions(manager, { cwd: opts.cwd })
      const all = sameCwd.length > 0 ? sameCwd : manager.listVisibleSessions()
      if (all.length === 0) {
        throw new Error('当前没有可恢复的历史会话')
      }
      if (opts.pickSession) {
        targetSessionId = await opts.pickSession(all.slice(0, 15))
        if (!targetSessionId) throw new Error('已取消恢复会话')
        targetRow = all.find(r => r.id === targetSessionId)
      } else {
        targetRow = all[0]!
        targetSessionId = targetRow.id
      }
    }
  } else if (opts.continueSession) {
    const sameCwd = findMatchingSessions(manager, { cwd: opts.cwd })
    if (sameCwd.length === 0) {
      throw new Error(`当前目录 (${opts.cwd}) 没有可续接的历史会话`)
    }
    targetRow = sameCwd[0]!
    targetSessionId = targetRow.id
  }

  // Fork 模式：读取原会话历史摘要作为上下文创建全新会话，不改动原会话文件
  if (targetSessionId && opts.forkSession) {
    const events = await manager.replaySince(targetSessionId, 0)
    const transcript: string[] = []
    for (const ev of events) {
      const p = ev.payload as Record<string, unknown> | null
      if (ev.type === 'user_message' && typeof p?.text === 'string' && p.text.trim()) {
        transcript.push(`用户：${p.text.trim()}`)
      } else if (ev.type === 'assistant_message') {
        const msg = p?.message as { content?: Array<{ type?: string; text?: string }> } | undefined
        const text = (msg?.content ?? [])
          .filter(b => b?.type === 'text' && typeof b.text === 'string')
          .map(b => b.text!)
          .join('\n')
          .trim()
        if (text) transcript.push(`助手：${text}`)
      }
    }
    const forkContext = transcript.length > 0
      ? `以下是从历史会话 ${targetSessionId.slice(0, 8)} 分支继承的对话记录（请在此基础上继续）：\n\n${transcript.slice(-24).join('\n\n')}`
      : undefined
    const mergedSystem = [opts.systemPrompt, opts.appendSystemPrompt, forkContext].filter(Boolean).join('\n\n') || undefined
    const newId = await manager.createSession({
      cwd: targetRow?.cwd || opts.cwd,
      provider: resolvedProvider.provider,
      model: resolvedProvider.model,
      permissionMode,
      systemPrompt: mergedSystem,
      headlessScheduled: opts.headless && permissionMode !== 'bypassPermissions',
    })
    return {
      sessionId: newId,
      cwd: targetRow?.cwd || opts.cwd,
      resumed: false,
      forkedFrom: targetSessionId,
      title: targetRow?.title ? `${targetRow.title} (分支)` : undefined,
    }
  }

  // 恢复已有会话
  if (targetSessionId) {
    const ok = await manager.restoreSession(targetSessionId)
    if (!ok) {
      throw new Error(`恢复会话 ${targetSessionId} 失败（会话记录可能已被移除）`)
    }
    manager.setPermissionMode(targetSessionId, permissionMode)
    // 若用户通过 CLI 参数/环境变量切换了模型或供应商，热应用到恢复的会话
    manager.setModel(targetSessionId, resolvedProvider.model, resolvedProvider.provider)
    return {
      sessionId: targetSessionId,
      cwd: manager.getSessionCwd(targetSessionId) ?? targetRow?.cwd ?? opts.cwd,
      resumed: true,
      title: targetRow?.title ?? undefined,
    }
  }

  // 创建新会话
  const mergedSystem = [opts.systemPrompt, opts.appendSystemPrompt].filter(Boolean).join('\n\n') || undefined
  const sessionId = await manager.createSession({
    cwd: opts.cwd,
    provider: resolvedProvider.provider,
    model: resolvedProvider.model,
    permissionMode,
    systemPrompt: mergedSystem,
    headlessScheduled: opts.headless && permissionMode !== 'bypassPermissions',
  })
  return {
    sessionId,
    cwd: opts.cwd,
    resumed: false,
  }
}

/** 读取 ~/.mutark/terminal-config.json 中的 bashPath（供 doctor / BashTool 检查） */
export function readConfiguredBashPath(homeDir = homedir()): string | null {
  try {
    const file = join(homeDir, '.mutark', 'terminal-config.json')
    if (!existsSync(file)) return null
    const parsed = JSON.parse(readFileSync(file, 'utf8')) as { bashPath?: unknown }
    if (typeof parsed.bashPath === 'string' && parsed.bashPath.trim()) {
      return parsed.bashPath.trim()
    }
    return null
  } catch {
    return null
  }
}

/** 确保 ~/.mutark 目录存在 */
export function ensureMutarkHome(homeDir = homedir()): string {
  const dir = join(homeDir, '.mutark')
  mkdirSync(dir, { recursive: true })
  return dir
}
