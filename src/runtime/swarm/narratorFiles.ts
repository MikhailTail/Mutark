/**
 * NarratorFiles —— 叙述者产物（view.json / view.html / prefs.md）的受控读写
 *
 * 与 Antigravity swarm_board 的契约对齐：
 *   - view.json ≤64KB、闭枚举、refs 必须可核验（不合法 → 拒绝写入，保留上一版）
 *   - file action 目标必须落在允许根（swarmDir / artifacts / sessionDir）内
 *   - view.html ≤48KB，仅作沙箱 iframe 使用
 *   - 原子写
 */

import { readFile, stat } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { join, resolve } from 'node:path'
import {
  atomicWrite,
  ensureDir,
  readTextIfExists,
  safeResolveUnder,
  swarmArtifactsDir,
  swarmDir,
  swarmPrefsFile,
  swarmViewFile,
  swarmViewHtmlFile,
} from './paths.js'
import {
  validateSwarmView,
  type SwarmViewFile,
  type SwarmViewWarning,
  SWARM_VIEW_HTML_MAX_BYTES,
  SWARM_VIEW_MAX_BYTES,
} from './viewSchema.js'

export interface WriteViewResult {
  view: SwarmViewFile
  warnings: SwarmViewWarning[]
  unverified: string[]
}

export class NarratorFiles {
  constructor(private readonly sessionDir: string) {}

  get dir(): string {
    return swarmDir(this.sessionDir)
  }

  get allowedRoots(): string[] {
    return [resolve(swarmDir(this.sessionDir)), resolve(swarmArtifactsDir(this.sessionDir)), resolve(this.sessionDir)]
  }

  private inAllowedRoots(target: string): boolean {
    if (!target) return false
    if (/^https?:\/\//i.test(target)) return false
    return this.allowedRoots.some(root => safeResolveUnder(root, target) !== null)
  }

  /** 写入前清洗：丢弃越界的 file action / reel 帧，再复核大小 */
  private sanitize(view: SwarmViewFile): SwarmViewFile {
    type ViewAction = NonNullable<NonNullable<SwarmViewFile['attention']>[number]['actions']>[number]
    const cleanActions = (actions?: ViewAction[]): ViewAction[] | undefined => {
      if (!actions) return actions
      return actions.filter((a): a is ViewAction => {
        if (a.type === 'file') return typeof a.target === 'string' && this.inAllowedRoots(a.target)
        if (a.type === 'url') return typeof a.target === 'string' && /^https:\/\//i.test(a.target)
        if (a.type === 'board_post') return typeof a.target === 'number'
        if (a.type === 'open_conv') return typeof a.target === 'string'
        return false
      })
    }
    const next: SwarmViewFile = structuredClone(view)
    if (next.attention) {
      for (const item of next.attention) item.actions = cleanActions(item.actions)
    }
    if (next.workstreams) {
      for (const ws of next.workstreams) ws.actions = cleanActions(ws.actions)
    }
    if (next.reel) {
      next.reel.frames = next.reel.frames.filter(f => this.inAllowedRoots(f.path) && /\.(png|jpe?g|webp)$/i.test(f.path))
      if (next.reel.frames.length < 2) delete next.reel
    }
    return next
  }

  async writeView(raw: string, ctx: { headSeq: number; members: string[] }): Promise<WriteViewResult> {
    const validation = validateSwarmView(raw, { headSeq: ctx.headSeq, members: ctx.members })
    if (!validation.ok || !validation.view) {
      throw new Error(validation.error ?? 'view.json 不合法')
    }
    const clean = this.sanitize(validation.view)
    const serialized = JSON.stringify(clean, null, 2) + '\n'
    if (Buffer.byteLength(serialized, 'utf-8') > SWARM_VIEW_MAX_BYTES) {
      throw new Error(`view.json 清洗后仍超过 ${SWARM_VIEW_MAX_BYTES} 字节`)
    }
    await ensureDir(this.dir)
    await atomicWrite(swarmViewFile(this.sessionDir), serialized)
    return { view: clean, warnings: validation.warnings, unverified: validation.unverified }
  }

  async writeHtml(html: string): Promise<void> {
    if (Buffer.byteLength(html, 'utf-8') > SWARM_VIEW_HTML_MAX_BYTES) {
      throw new Error(`view.html 超过 ${SWARM_VIEW_HTML_MAX_BYTES} 字节`)
    }
    await ensureDir(this.dir)
    await atomicWrite(swarmViewHtmlFile(this.sessionDir), html)
  }

  async writePrefs(text: string): Promise<void> {
    if (Buffer.byteLength(text, 'utf-8') > SWARM_VIEW_MAX_BYTES) {
      throw new Error('prefs.md 过大')
    }
    await ensureDir(this.dir)
    await atomicWrite(swarmPrefsFile(this.sessionDir), text)
  }

  async readViewRaw(): Promise<string | null> {
    return readTextIfExists(swarmViewFile(this.sessionDir))
  }

  async readHtml(): Promise<string | null> {
    return readTextIfExists(swarmViewHtmlFile(this.sessionDir))
  }

  async readPrefs(): Promise<string | null> {
    return readTextIfExists(swarmPrefsFile(this.sessionDir))
  }

  /** 读取并校验 view（供 snapshot/raw） */
  async readView(ctx: { headSeq: number; members: string[] }): Promise<{
    raw: string | null
    view: SwarmViewFile | null
    error?: string
    warnings: SwarmViewWarning[]
    unverified: string[]
  }> {
    const raw = await this.readViewRaw()
    if (!raw) return { raw: null, view: null, warnings: [], unverified: [] }
    const res = validateSwarmView(raw, { headSeq: ctx.headSeq, members: ctx.members })
    if (!res.ok || !res.view) {
      return { raw, view: null, error: res.error, warnings: res.warnings, unverified: res.unverified }
    }
    return { raw, view: this.sanitize(res.view), warnings: res.warnings, unverified: res.unverified }
  }

  /** 校验 frame 路径：必须存在、位于允许根（双方均按 realpath 对称比对）、≤8MB、图片白名单 */
  async resolveFrame(target: string): Promise<{ abs: string; contentType: string; size: number }> {
    if (!target || target.includes('\0') || target.includes('%')) throw new Error('非法路径')
    const abs = this.allowedRoots.map(root => safeResolveUnder(root, target)).find(p => p !== null)
    if (!abs) throw new Error('路径越界')
    const { realpathSync } = await import('node:fs')
    const real = realpathSync(abs)
    const realRoots = this.allowedRoots.map(root => {
      try {
        return realpathSync(root)
      } catch {
        return resolve(root)
      }
    })
    if (!realRoots.some(root => safeResolveUnder(root, real) !== null)) throw new Error('realpath 越界')
    if (!existsSync(real)) throw new Error('文件不存在')
    const st = await stat(real)
    if (!st.isFile()) throw new Error('不是文件')
    if (st.size > 8 * 1024 * 1024) throw new Error('图片超过 8MB')
    const ext = real.toLowerCase().slice(real.lastIndexOf('.'))
    const map: Record<string, string> = {
      '.png': 'image/png',
      '.jpg': 'image/jpeg',
      '.jpeg': 'image/jpeg',
      '.webp': 'image/webp',
    }
    const contentType = map[ext]
    if (!contentType) throw new Error('仅支持 png/jpg/jpeg/webp')
    return { abs: real, contentType, size: st.size }
  }

  /** 读取任意允许文件（raw tab 用） */
  async rawText(file: string): Promise<string | null> {
    const map: Record<string, string> = {
      board: join(this.dir, 'board.jsonl'),
      members: join(this.dir, 'members.json'),
      view: swarmViewFile(this.sessionDir),
      plan: join(this.dir, 'plan.json'),
      prefs: swarmPrefsFile(this.sessionDir),
    }
    const target = map[file]
    if (!target) return null
    try {
      return await readFile(target, 'utf-8')
    } catch {
      return null
    }
  }
}
