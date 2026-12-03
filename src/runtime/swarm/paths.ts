/**
 * Swarm 路径与原子写 —— 所有落盘文件都限定在会话目录内
 *
 * 目录布局：
 *   <sessionDir>/swarm/board.jsonl      板（append-only）
 *   <sessionDir>/swarm/members.json     花名册 + 游标 + brief
 *   <sessionDir>/swarm/plan.json        协调者计划
 *   <sessionDir>/swarm/view.json        叙述者概览
 *   <sessionDir>/swarm/view.html        可选自定义页
 *   <sessionDir>/swarm/prefs.md         叙述者偏好
 *   <sessionDir>/artifacts/             截图 reel 允许根
 */

import { mkdir, readFile, rename, rm, writeFile } from 'node:fs/promises'
import { dirname, isAbsolute, join, relative, resolve, sep } from 'node:path'
import { randomUUID } from 'node:crypto'

export function swarmDir(sessionDir: string): string {
  return join(sessionDir, 'swarm')
}

export function swarmBoardFile(sessionDir: string): string {
  return join(swarmDir(sessionDir), 'board.jsonl')
}

export function swarmMembersFile(sessionDir: string): string {
  return join(swarmDir(sessionDir), 'members.json')
}

export function swarmMemberMessagesFile(sessionDir: string, name: string): string {
  return join(swarmDir(sessionDir), 'members', `${name}.messages.json`)
}

export function swarmPlanFile(sessionDir: string): string {
  return join(swarmDir(sessionDir), 'plan.json')
}

export function swarmViewFile(sessionDir: string): string {
  return join(swarmDir(sessionDir), 'view.json')
}

export function swarmViewHtmlFile(sessionDir: string): string {
  return join(swarmDir(sessionDir), 'view.html')
}

export function swarmPrefsFile(sessionDir: string): string {
  return join(swarmDir(sessionDir), 'prefs.md')
}

export function swarmArtifactsDir(sessionDir: string): string {
  return join(sessionDir, 'artifacts')
}

export async function ensureDir(dir: string): Promise<void> {
  await mkdir(dir, { recursive: true })
}

/** 原子写：tmp → rename；Windows 上 rename 覆盖失败时先删目标 */
export async function atomicWrite(file: string, data: string | Uint8Array): Promise<void> {
  await ensureDir(dirname(file))
  const tmp = `${file}.${randomUUID().slice(0, 8)}.tmp`
  await writeFile(tmp, data)
  try {
    await rename(tmp, file)
  } catch {
    try {
      await rm(file, { force: true })
      await rename(tmp, file)
    } catch (err) {
      await rm(tmp, { force: true }).catch(() => {})
      // 目录被并发删除时（会话关闭/测试清理）静默放弃，不让落盘噪音打断回合
      if ((err as NodeJS.ErrnoException).code === 'ENOENT') return
      throw err
    }
  }
}

export async function readTextIfExists(file: string): Promise<string | null> {
  try {
    return await readFile(file, 'utf-8')
  } catch {
    return null
  }
}

/**
 * 把 target 解析到 root 之下；越界返回 null。
 * target 可为绝对路径或以 root 为基准的相对路径。
 * 不调用 realpath（目标可能尚不存在），但会拒绝 `..` 逃逸。
 */
export function safeResolveUnder(root: string, target: string): string | null {
  const absRoot = resolve(root)
  const absTarget = isAbsolute(target) ? resolve(target) : resolve(absRoot, target)
  const rel = relative(absRoot, absTarget)
  if (rel === '') return absTarget
  if (rel === '..' || rel.startsWith('..' + sep) || isAbsolute(rel)) return null
  return absTarget
}

/** 是否位于 root（含子目录）之下 */
export function isUnder(root: string, target: string): boolean {
  return safeResolveUnder(root, target) !== null
}
