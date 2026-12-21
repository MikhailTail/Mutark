/**
 * Memory 存储 —— 持久化到 ~/.mutark/memory.json
 *
 * 支持两种作用域：
 *   - global：跨项目全局生效（用户偏好、通用约定、长期背景）
 *   - project：绑定到指定 cwd（项目架构、命令、业务约定）
 */

import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join, resolve } from 'node:path'

export type MemoryScope = 'global' | 'project'

export interface MemoryItem {
  id: string
  content: string
  scope: MemoryScope
  cwd?: string
  tags: string[]
  enabled: boolean
  createdAt: number
  updatedAt: number
}

export interface MemorySettings {
  /** 对话完成后是否由模型自主判断是否提取并保存新记忆（默认开启） */
  autoSave: boolean
}

export const DEFAULT_MEMORY_SETTINGS: MemorySettings = {
  autoSave: true,
}

interface MemoryFile {
  items: MemoryItem[]
  settings?: MemorySettings
}

export function getMemoryPath(homeDir = homedir()): string {
  return join(homeDir, '.mutark', 'memory.json')
}

function normCwd(cwd?: string): string {
  if (!cwd || !cwd.trim()) return ''
  return resolve(cwd).replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase()
}

function readMemoryFile(homeDir = homedir()): MemoryFile {
  const path = getMemoryPath(homeDir)
  try {
    if (!existsSync(path)) return { items: [], settings: { ...DEFAULT_MEMORY_SETTINGS } }
    const parsed = JSON.parse(readFileSync(path, 'utf8')) as Partial<MemoryFile>
    const items = Array.isArray(parsed.items)
      ? parsed.items.filter(x => x && typeof x.id === 'string' && typeof x.content === 'string')
      : []
    const autoSave =
      typeof parsed.settings?.autoSave === 'boolean'
        ? parsed.settings.autoSave
        : DEFAULT_MEMORY_SETTINGS.autoSave
    return { items, settings: { autoSave } }
  } catch {
    return { items: [], settings: { ...DEFAULT_MEMORY_SETTINGS } }
  }
}

function writeMemoryFile(file: MemoryFile, homeDir = homedir()): void {
  const path = getMemoryPath(homeDir)
  mkdirSync(dirname(path), { recursive: true })
  writeFileSync(path, JSON.stringify(file, null, 2), 'utf8')
}

export function loadMemorySettings(homeDir = homedir()): MemorySettings {
  return readMemoryFile(homeDir).settings ?? { ...DEFAULT_MEMORY_SETTINGS }
}

export function saveMemorySettings(patch: Partial<MemorySettings>, homeDir = homedir()): MemorySettings {
  const file = readMemoryFile(homeDir)
  const next: MemorySettings = {
    autoSave: typeof patch.autoSave === 'boolean' ? patch.autoSave : (file.settings?.autoSave ?? DEFAULT_MEMORY_SETTINGS.autoSave),
  }
  writeMemoryFile({ items: file.items, settings: next }, homeDir)
  return next
}

export function loadMemories(homeDir = homedir()): MemoryItem[] {
  return readMemoryFile(homeDir).items
}

export function saveMemories(items: MemoryItem[], homeDir = homedir()): MemoryItem[] {
  const file = readMemoryFile(homeDir)
  writeMemoryFile({ items, settings: file.settings ?? { ...DEFAULT_MEMORY_SETTINGS } }, homeDir)
  return items
}

export function addMemory(
  input: { content: string; scope?: MemoryScope; cwd?: string; tags?: string[]; enabled?: boolean },
  homeDir = homedir(),
): MemoryItem {
  const content = input.content.trim()
  if (!content) throw new Error('记忆内容不能为空')
  const now = Date.now()
  const scope: MemoryScope = input.scope === 'project' ? 'project' : 'global'
  const item: MemoryItem = {
    id: crypto.randomUUID(),
    content,
    scope,
    ...(scope === 'project' && input.cwd ? { cwd: resolve(input.cwd) } : {}),
    tags: Array.isArray(input.tags) ? input.tags.map(t => t.trim()).filter(Boolean) : [],
    enabled: input.enabled ?? true,
    createdAt: now,
    updatedAt: now,
  }
  const list = loadMemories(homeDir)
  list.unshift(item)
  saveMemories(list, homeDir)
  return item
}

export function patchMemory(
  id: string,
  patch: Partial<Pick<MemoryItem, 'content' | 'scope' | 'cwd' | 'tags' | 'enabled'>>,
  homeDir = homedir(),
): MemoryItem | null {
  const list = loadMemories(homeDir)
  const idx = list.findIndex(x => x.id === id)
  if (idx < 0) return null
  const prev = list[idx]!
  const scope: MemoryScope = patch.scope ?? prev.scope
  const next: MemoryItem = {
    ...prev,
    ...(typeof patch.content === 'string' ? { content: patch.content.trim() } : {}),
    scope,
    ...(scope === 'project'
      ? { cwd: patch.cwd ? resolve(patch.cwd) : prev.cwd }
      : { cwd: undefined }),
    ...(Array.isArray(patch.tags) ? { tags: patch.tags.map(t => t.trim()).filter(Boolean) } : {}),
    ...(typeof patch.enabled === 'boolean' ? { enabled: patch.enabled } : {}),
    updatedAt: Date.now(),
  }
  if (!next.content) throw new Error('记忆内容不能为空')
  list[idx] = next
  saveMemories(list, homeDir)
  return next
}

export function deleteMemory(id: string, homeDir = homedir()): boolean {
  const list = loadMemories(homeDir)
  const next = list.filter(x => x.id !== id)
  if (next.length === list.length) return false
  saveMemories(next, homeDir)
  return true
}

export function searchMemories(query: string, cwd?: string, homeDir = homedir()): MemoryItem[] {
  const q = query.trim().toLowerCase()
  const targetCwd = normCwd(cwd)
  return loadMemories(homeDir).filter(m => {
    if (m.scope === 'project' && targetCwd && normCwd(m.cwd) !== targetCwd) return false
    if (!q) return true
    return (
      m.content.toLowerCase().includes(q) ||
      m.tags.some(t => t.toLowerCase().includes(q)) ||
      (m.cwd ?? '').toLowerCase().includes(q)
    )
  })
}

/** 生成注入 system prompt 的记忆块（全局 + 当前项目已启用记忆） */
export function formatMemoriesForPrompt(cwd?: string, homeDir = homedir()): string {
  const targetCwd = normCwd(cwd)
  const relevant = loadMemories(homeDir).filter(m => {
    if (!m.enabled) return false
    if (m.scope === 'global') return true
    return !!targetCwd && normCwd(m.cwd) === targetCwd
  })
  if (relevant.length === 0) return ''
  const globals = relevant.filter(m => m.scope === 'global').slice(0, 30)
  const locals = relevant.filter(m => m.scope === 'project').slice(0, 30)
  const lines: string[] = ['## 持久化记忆（User & Project Memory）']
  if (globals.length > 0) {
    lines.push('### 全局记忆')
    for (const m of globals) lines.push(`- ${m.content}${m.tags.length ? ` [tags: ${m.tags.join(', ')}]` : ''}`)
  }
  if (locals.length > 0) {
    lines.push('### 当前项目记忆')
    for (const m of locals) lines.push(`- ${m.content}${m.tags.length ? ` [tags: ${m.tags.join(', ')}]` : ''}`)
  }
  return lines.join('\n')
}
