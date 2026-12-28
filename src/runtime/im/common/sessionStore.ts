/**
 * IM 聊天窗口 ↔ Mutark 会话映射持久化（~/.mutark/im-sessions.json）
 */

import { existsSync, mkdirSync, readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { writeJsonAtomicSync } from '../../persist/atomic.js'
import type { ImPlatform } from '../types.js'

export type StoredChatSession = {
  sessionId: string
  workDir: string
  updatedAt: number
}

export class ImSessionStore {
  private readonly filePath: string

  constructor(
    private readonly platform: ImPlatform,
    baseDir = process.env.MUTARK_IM_BASE_DIR || join(homedir(), '.mutark'),
  ) {
    // 按平台独立落盘，避免多平台 Worker 并发写同一个文件造成锁冲突
    this.filePath = join(baseDir, 'im-sessions', `${platform}.json`)
  }

  private readAll(): Record<string, StoredChatSession> {
    if (!existsSync(this.filePath)) return {}
    try {
      const parsed = JSON.parse(readFileSync(this.filePath, 'utf8'))
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        return parsed as Record<string, StoredChatSession>
      }
    } catch {
      /* ignore */
    }
    return {}
  }

  private writeAll(data: Record<string, StoredChatSession>): void {
    mkdirSync(dirname(this.filePath), { recursive: true })
    writeJsonAtomicSync(this.filePath, data)
  }

  get(chatId: string): StoredChatSession | null {
    const all = this.readAll()
    const item = all[chatId]
    if (!item?.sessionId || !item?.workDir) return null
    return item
  }

  set(chatId: string, sessionId: string, workDir: string): StoredChatSession {
    const all = this.readAll()
    const entry: StoredChatSession = {
      sessionId,
      workDir,
      updatedAt: Date.now(),
    }
    all[chatId] = entry
    this.writeAll(all)
    return entry
  }

  delete(chatId: string): void {
    const all = this.readAll()
    if (!(chatId in all)) return
    delete all[chatId]
    this.writeAll(all)
  }

  getPlatform(): ImPlatform {
    return this.platform
  }
}
