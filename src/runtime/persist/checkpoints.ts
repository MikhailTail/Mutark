/**
 * 会话级文件检查点存储（FileCheckpointStore）
 *
 * 用于支撑对话气泡下方的「撤销到此处」回退功能（对齐 Antigravity Undo to here）：
 *   - 在 Write / Edit 工具真正修改磁盘文件前，按当前用户轮次 turnIndex（0-based 非 swarm user_message）
 *     记录该文件在本轮**首次被改写前**的原始快照（内容寻址存放在 `<sessionDir>/snapshots/<sha256>`）；
 *   - 若文件原本不存在（本轮新建），记录 `existed: false`，回退时自动删除该新建文件；
 *   - 回退到 `fromTurnIndex` 之前时，汇总所有 `turn >= fromTurnIndex` 中每个文件最早的一条快照，
 *     即可将工作区精确还原到发送该条消息前的状态，无需污染用户的 Git 仓库。
 */

import { createHash } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { writeJsonAtomicSync } from './atomic.js'

const MAX_SNAPSHOT_BYTES = 15 * 1024 * 1024

export interface FileSnapshotEntry {
  path: string
  existed: boolean
  snapshotHash?: string
}

interface CheckpointsData {
  version: 1
  turns: Record<string, FileSnapshotEntry[]>
}

export interface RevertFilePreview {
  path: string
  action: 'restore' | 'delete'
  canRestore: boolean
}

export interface RevertFilesResult {
  restored: string[]
  deleted: string[]
  errors: Array<{ path: string; error: string }>
}

function normKey(p: string): string {
  const abs = resolve(p)
  return process.platform === 'win32' ? abs.toLowerCase() : abs
}

export class FileCheckpointStore {
  private readonly filePath: string
  private readonly snapshotsDir: string
  private chain: Promise<unknown> = Promise.resolve()

  constructor(sessionDir: string) {
    this.filePath = join(sessionDir, 'checkpoints.json')
    this.snapshotsDir = join(sessionDir, 'snapshots')
  }

  private readData(): CheckpointsData {
    if (!existsSync(this.filePath)) return { version: 1, turns: {} }
    try {
      const parsed = JSON.parse(readFileSync(this.filePath, 'utf-8')) as Partial<CheckpointsData>
      if (parsed && typeof parsed === 'object' && parsed.turns && typeof parsed.turns === 'object') {
        return { version: 1, turns: parsed.turns }
      }
    } catch {
      /* ignore corrupted checkpoints */
    }
    return { version: 1, turns: {} }
  }

  private writeData(data: CheckpointsData): void {
    mkdirSync(dirname(this.filePath), { recursive: true })
    writeJsonAtomicSync(this.filePath, data)
  }

  /** 在工具写盘前捕获该文件在本轮次的原始状态（同轮次同文件仅记录首次） */
  recordBeforeWrite(turnIndex: number, absPath: string): Promise<void> {
    if (!Number.isInteger(turnIndex) || turnIndex < 0) return Promise.resolve()
    const abs = resolve(absPath)
    const run = async () => {
      const data = this.readData()
      const key = String(turnIndex)
      const list = data.turns[key] ?? []
      const targetKey = normKey(abs)
      if (list.some(item => normKey(item.path) === targetKey)) {
        return
      }

      if (existsSync(abs)) {
        const st = statSync(abs)
        if (!st.isFile()) return
        if (st.size > MAX_SNAPSHOT_BYTES) {
          // 超过上限的大文件记录占位（canRestore=false），避免撑爆磁盘
          list.push({ path: abs, existed: true })
        } else {
          const buf = readFileSync(abs)
          const hash = createHash('sha256').update(buf).digest('hex')
          mkdirSync(this.snapshotsDir, { recursive: true })
          const snapPath = join(this.snapshotsDir, hash)
          if (!existsSync(snapPath)) {
            writeFileSync(snapPath, buf)
          }
          list.push({ path: abs, existed: true, snapshotHash: hash })
        }
      } else {
        list.push({ path: abs, existed: false })
      }

      data.turns[key] = list
      this.writeData(data)
    }
    const next = this.chain.then(run, run)
    this.chain = next.catch(() => {})
    return next
  }

  /** 汇总回退到 fromTurnIndex 之前将会恢复/删除的文件清单 */
  async previewRevert(fromTurnIndex: number): Promise<RevertFilePreview[]> {
    await this.chain
    const earliest = this.collectEarliestEntries(fromTurnIndex)
    return earliest.map(entry => ({
      path: entry.path,
      action: entry.existed ? 'restore' : 'delete',
      canRestore: entry.existed
        ? Boolean(entry.snapshotHash && existsSync(join(this.snapshotsDir, entry.snapshotHash)))
        : true,
    }))
  }

  /** 执行文件回滚，并裁掉 fromTurnIndex 及之后的检查点记录 */
  async revertFromTurn(fromTurnIndex: number, restoreFiles: boolean): Promise<RevertFilesResult> {
    let result: RevertFilesResult = { restored: [], deleted: [], errors: [] }
    const run = async () => {
      const data = this.readData()
      if (restoreFiles) {
        const earliest = this.collectEarliestEntriesFromData(data, fromTurnIndex)
        for (const entry of earliest) {
          try {
            if (!entry.existed) {
              rmSync(entry.path, { force: true })
              result.deleted.push(entry.path)
            } else if (entry.snapshotHash) {
              const snapPath = join(this.snapshotsDir, entry.snapshotHash)
              if (!existsSync(snapPath)) {
                result.errors.push({ path: entry.path, error: '快照文件缺失，无法恢复' })
                continue
              }
              const bytes = readFileSync(snapPath)
              mkdirSync(dirname(entry.path), { recursive: true })
              writeFileSync(entry.path, bytes)
              result.restored.push(entry.path)
            } else {
              result.errors.push({ path: entry.path, error: '文件过大未缓存快照，已跳过恢复' })
            }
          } catch (err) {
            result.errors.push({
              path: entry.path,
              error: err instanceof Error ? err.message : String(err),
            })
          }
        }
      }

      // 裁掉 >= fromTurnIndex 的检查点，避免后续新轮次与旧检查点串号
      let changed = false
      for (const k of Object.keys(data.turns)) {
        const idx = Number(k)
        if (Number.isInteger(idx) && idx >= fromTurnIndex) {
          delete data.turns[k]
          changed = true
        }
      }
      if (changed) {
        this.writeData(data)
      }
    }
    const next = this.chain.then(run, run)
    this.chain = next.catch(() => {})
    await next
    return result
  }

  private collectEarliestEntries(fromTurnIndex: number): FileSnapshotEntry[] {
    return this.collectEarliestEntriesFromData(this.readData(), fromTurnIndex)
  }

  private collectEarliestEntriesFromData(
    data: CheckpointsData,
    fromTurnIndex: number,
  ): FileSnapshotEntry[] {
    const turnNums = Object.keys(data.turns)
      .map(Number)
      .filter(n => Number.isInteger(n) && n >= fromTurnIndex)
      .sort((a, b) => a - b)

    const seen = new Map<string, FileSnapshotEntry>()
    for (const n of turnNums) {
      for (const entry of data.turns[String(n)] ?? []) {
        const key = normKey(entry.path)
        if (!seen.has(key)) {
          seen.set(key, entry)
        }
      }
    }
    return [...seen.values()]
  }
}
