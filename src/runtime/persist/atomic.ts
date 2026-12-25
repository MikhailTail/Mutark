/**
 * 统一原子落盘与损坏备份工具
 *
 * 解决：
 *   1. 非原子 writeFileSync 在进程强杀/断电时写出半截 JSON；
 *   2. Windows 上 rename 前先 rmSync 目标文件导致的短暂丢文件窗口；
 *   3. JSON 解析失败时静默覆盖清空历史配置或用户记忆（改先备份为 .corrupt.<ts>）。
 */

import { randomUUID } from 'node:crypto'
import { copyFileSync, existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { mkdir, rename, rm, writeFile } from 'node:fs/promises'
import { dirname } from 'node:path'

const RETRYABLE_RENAME_CODES = new Set(['EPERM', 'EBUSY', 'EACCES'])

function sleepSync(ms: number): void {
  const end = Date.now() + ms
  while (Date.now() < end) {
    /* 短暂同步退避，仅在 Windows 杀软/索引器瞬时占用时触发 */
  }
}

/** 同步原子写：写同目录临时文件 → 带退避重试 rename 覆盖（绝不先删目标文件） */
export function writeFileAtomicSync(filePath: string, data: string | Uint8Array): void {
  mkdirSync(dirname(filePath), { recursive: true })
  const tmp = `${filePath}.${randomUUID().slice(0, 8)}.tmp`
  writeFileSync(tmp, data)
  let lastErr: unknown
  for (let attempt = 0; attempt < 6; attempt++) {
    try {
      renameSync(tmp, filePath)
      return
    } catch (err) {
      lastErr = err
      const code = (err as NodeJS.ErrnoException).code ?? ''
      if (RETRYABLE_RENAME_CODES.has(code) && attempt < 5) {
        sleepSync(20 * (attempt + 1))
        continue
      }
      break
    }
  }
  try {
    rmSync(tmp, { force: true })
  } catch {
    /* ignore */
  }
  throw lastErr
}

export function writeJsonAtomicSync(filePath: string, value: unknown): void {
  writeFileAtomicSync(filePath, JSON.stringify(value, null, 2) + '\n')
}

/** 异步原子写：写同目录临时文件 → 指数退避重试 rename（不先 rm 目标，消除丢文件窗口） */
export async function writeFileAtomic(filePath: string, data: string | Uint8Array): Promise<void> {
  await mkdir(dirname(filePath), { recursive: true })
  const tmp = `${filePath}.${randomUUID().slice(0, 8)}.tmp`
  await writeFile(tmp, data)
  let lastErr: unknown
  for (let attempt = 0; attempt < 6; attempt++) {
    try {
      await rename(tmp, filePath)
      return
    } catch (err) {
      lastErr = err
      const code = (err as NodeJS.ErrnoException).code ?? ''
      if (RETRYABLE_RENAME_CODES.has(code) && attempt < 5) {
        await new Promise(resolve => setTimeout(resolve, 25 * (attempt + 1)))
        continue
      }
      break
    }
  }
  await rm(tmp, { force: true }).catch(() => {})
  if ((lastErr as NodeJS.ErrnoException)?.code === 'ENOENT') return
  throw lastErr
}

/**
 * 安全读取 JSON 文件：若文件存在但 JSON 损坏，先备份为 `<file>.corrupt.<ts>` 再返回 null，
 * 避免后续保存静默抹掉损坏前的用户数据。
 */
export function readJsonSafeSync<T = unknown>(filePath: string): { ok: true; data: T } | { ok: false; missing: boolean } {
  if (!existsSync(filePath)) return { ok: false, missing: true }
  try {
    const text = readFileSync(filePath, 'utf8')
    return { ok: true, data: JSON.parse(text) as T }
  } catch {
    try {
      const backup = `${filePath}.corrupt.${Date.now()}`
      if (!existsSync(backup)) copyFileSync(filePath, backup)
    } catch {
      /* 备份失败不阻断回退 */
    }
    return { ok: false, missing: false }
  }
}
