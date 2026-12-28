/**
 * 文件系统读取 —— 供工作区文件树与文件预览使用
 *
 * 安全：所有路径必须落在会话的 workDir 之内，拒绝目录穿越（../）与绝对路径越界。
 * 符号链接按真实路径校验（realpath 后再比较），防止借道逃逸。
 */

import { readdir, readFile, stat, realpath } from 'node:fs/promises'
import { homedir } from 'node:os'
import { join, relative, isAbsolute, resolve, extname, basename, dirname, sep } from 'node:path'

export interface TreeNode {
  name: string
  path: string // 相对 workDir
  type: 'file' | 'dir'
  children?: TreeNode[]
}

const IGNORED = new Set([
  'node_modules',
  '.git',
  'dist',
  'dist-electron',
  'dist-runtime',
  'release',
  '.wt',
  'build',
  '.next',
  '.cache',
  '.turbo',
])

function isOutsideRoot(relPath: string): boolean {
  return relPath === '..' || relPath.startsWith('..' + sep) || isAbsolute(relPath)
}

/** 校验 path 是否在 root 内，返回绝对路径；越界抛错 */
export async function safeResolve(root: string, rel: string): Promise<string> {
  const rootReal = await realpath(root).catch(() => resolve(root))
  const abs = isAbsolute(rel) ? rel : resolve(rootReal, rel)
  const relToRoot = relative(rootReal, abs)
  if (isOutsideRoot(relToRoot)) {
    throw new Error('路径越界，禁止访问工作目录之外')
  }
  // 对已存在的目标再做一次 realpath 校验（防符号链接逃逸）
  const absReal = await realpath(abs).catch(() => abs)
  const relReal = relative(rootReal, absReal)
  if (isOutsideRoot(relReal)) {
    throw new Error('路径越界（符号链接），禁止访问')
  }
  return absReal
}

/** 读取目录树（限制最大深度 1..8，避免深目录树 DoS） */
export async function readTree(root: string, rel = '.', maxDepth = 2): Promise<TreeNode[]> {
  const clampedDepth = Math.min(8, Math.max(1, Number.isFinite(maxDepth) ? Math.round(maxDepth) : 2))
  const base = await safeResolve(root, rel)
  const entries = await readdir(base, { withFileTypes: true })
  const nodes: TreeNode[] = []
  for (const e of entries) {
    if (IGNORED.has(e.name)) continue
    const childRel = rel === '.' ? e.name : join(rel, e.name)
    if (e.isDirectory()) {
      const node: TreeNode = { name: e.name, path: childRel, type: 'dir' }
      if (clampedDepth > 1) {
        try {
          node.children = await readTree(root, childRel, clampedDepth - 1)
        } catch {
          node.children = []
        }
      }
      nodes.push(node)
    } else {
      nodes.push({ name: e.name, path: childRel, type: 'file' })
    }
  }
  // 目录在前，文件在后，各自按名排序
  nodes.sort((a, b) => (a.type === b.type ? a.name.localeCompare(b.name) : a.type === 'dir' ? -1 : 1))
  return nodes
}

export interface SearchFileHit {
  path: string
  name: string
  type: 'file' | 'dir'
}

/** 轻量工作区文件模糊搜索（供 @ 引用菜单使用，限制遍历上限防大仓库卡顿） */
export async function searchFiles(root: string, query: string, limit = 24): Promise<SearchFileHit[]> {
  const base = await safeResolve(root, '.')
  const q = query.trim().toLowerCase().replace(/\\/g, '/')
  const maxHits = Math.min(50, Math.max(1, Number.isFinite(limit) ? Math.round(limit) : 24))
  const MAX_VISITED = 1800
  const MAX_DEPTH = 6

  const hits: Array<{ item: SearchFileHit; score: number }> = []
  const queue: Array<{ abs: string; rel: string; depth: number }> = [{ abs: base, rel: '', depth: 0 }]
  let visited = 0

  while (queue.length > 0 && visited < MAX_VISITED) {
    const cur = queue.shift()!
    let entries
    try {
      entries = await readdir(cur.abs, { withFileTypes: true })
    } catch {
      continue
    }
    for (const e of entries) {
      if (visited >= MAX_VISITED) break
      if (IGNORED.has(e.name)) continue
      if (e.name.startsWith('.') && e.name !== '.env' && e.name !== '.mutark') continue
      visited++
      const rel = cur.rel ? `${cur.rel}/${e.name}` : e.name
      const isDir = e.isDirectory()
      const lowerRel = rel.toLowerCase()
      const lowerName = e.name.toLowerCase()

      if (!q) {
        if (!isDir) {
          hits.push({ item: { path: rel, name: e.name, type: 'file' }, score: cur.depth * 10 })
        }
      } else {
        let score = -1
        if (lowerName === q || lowerRel === q) score = 0
        else if (lowerName.startsWith(q)) score = 10 + cur.depth
        else if (lowerRel.startsWith(q)) score = 20 + cur.depth
        else if (lowerName.includes(q)) score = 30 + cur.depth
        else if (lowerRel.includes(q)) score = 40 + cur.depth
        if (score >= 0) {
          hits.push({
            item: { path: rel, name: e.name, type: isDir ? 'dir' : 'file' },
            score: score + (isDir ? 5 : 0),
          })
        }
      }

      if (isDir && cur.depth + 1 < MAX_DEPTH) {
        queue.push({ abs: join(cur.abs, e.name), rel, depth: cur.depth + 1 })
      }
    }
  }

  hits.sort((a, b) => a.score - b.score || a.item.path.length - b.item.path.length || a.item.path.localeCompare(b.item.path))
  return hits.slice(0, maxHits).map(h => h.item)
}

export interface FileContent {
  path: string
  name: string
  ext: string
  size: number
  /** 文本文件返回内容；二进制文件为 null */
  text: string | null
  /** 二进制文件返回 base64 data URL（图片等） */
  dataUrl: string | null
  isBinary: boolean
}

const TEXT_EXTS = new Set([
  '.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs', '.json', '.md', '.txt', '.css', '.scss', '.less',
  '.html', '.htm', '.xml', '.yaml', '.yml', '.toml', '.ini', '.sh', '.bash', '.py', '.rs', '.go',
  '.java', '.c', '.cpp', '.h', '.hpp', '.rb', '.php', '.sql', '.env', '.gitignore', '.lock', '.svg',
])
const IMAGE_EXTS = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.ico'])

function mimeFor(ext: string): string {
  const map: Record<string, string> = {
    '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif',
    '.webp': 'image/webp', '.bmp': 'image/bmp', '.ico': 'image/x-icon', '.svg': 'image/svg+xml',
    '.pdf': 'application/pdf',
  }
  return map[ext] ?? 'application/octet-stream'
}

/** 读取文件内容 */
export async function readFileContent(root: string, rel: string): Promise<FileContent> {
  const abs = await safeResolve(root, rel)
  const st = await stat(abs)
  if (!st.isFile()) throw new Error('不是文件')
  if (st.size > 5 * 1024 * 1024) throw new Error('文件过大（>5MB），暂不支持预览')
  const ext = extname(abs).toLowerCase()
  const name = basename(abs)

  if (TEXT_EXTS.has(ext) || ext === '') {
    const text = await readFile(abs, 'utf-8')
    return { path: rel, name, ext, size: st.size, text, dataUrl: null, isBinary: false }
  }
  if (IMAGE_EXTS.has(ext) || ext === '.pdf') {
    const buf = await readFile(abs)
    const dataUrl = `data:${mimeFor(ext)};base64,${buf.toString('base64')}`
    return { path: rel, name, ext, size: st.size, text: null, dataUrl, isBinary: true }
  }
  // 未知类型：尝试按文本读，失败则视为二进制
  try {
    const text = await readFile(abs, 'utf-8')
    if (text.includes('\u0000')) throw new Error('binary')
    return { path: rel, name, ext, size: st.size, text, dataUrl: null, isBinary: false }
  } catch {
    return { path: rel, name, ext, size: st.size, text: null, dataUrl: null, isBinary: true }
  }
}

export interface BrowseDirResult {
  path: string
  parent: string | null
  entries: Array<{ name: string; path: string }>
  roots: string[]
}

const BROWSE_SKIP = new Set([
  'node_modules',
  '$RECYCLE.BIN',
  'System Volume Information',
  'AppData',
  '.git',
  '.cache',
])

async function isWithinAnyRoot(targetReal: string, roots: string[]): Promise<boolean> {
  for (const r of roots) {
    const rReal = await realpath(r).catch(() => resolve(r))
    const rel = relative(rReal, targetReal)
    if (!isOutsideRoot(rel)) return true
  }
  return false
}

/**
 * 只读目录浏览（供手机端新建任务选择项目目录）
 * 安全边界：拒绝 UNC 路径与 null 字节；只允许浏览用户主目录及已有项目根目录（或其父目录/子目录）。
 */
export async function browseDirectory(
  targetPath?: string | null,
  extraRoots: string[] = [],
): Promise<BrowseDirResult> {
  const home = homedir()
  const rootSet = new Set<string>()
  const safeRoots: string[] = []
  const addRoot = async (candidate: string) => {
    if (!candidate || candidate.includes('\0') || candidate.startsWith('\\\\') || candidate.startsWith('//')) return
    try {
      const abs = await realpath(candidate).catch(() => resolve(candidate))
      const st = await stat(abs)
      if (!st.isDirectory()) return
      const key = process.platform === 'win32' ? abs.toLowerCase() : abs
      if (rootSet.has(key)) return
      rootSet.add(key)
      safeRoots.push(abs)
    } catch {
      /* ignore */
    }
  }
  await addRoot(home)
  for (const r of extraRoots) await addRoot(r)

  // 允许在已有项目所在父目录下选择兄弟项目目录（例如 D:\Mutark 的父目录 D:\），但绝不放开任意网络 UNC
  const boundaryRoots = [...safeRoots]
  for (const r of safeRoots) {
    const p = dirname(r)
    if (p && p !== r) boundaryRoots.push(p)
  }

  let requested = (targetPath ?? '').trim() || home
  if (requested.includes('\0') || requested.startsWith('\\\\') || requested.startsWith('//')) {
    throw new Error('非法的目录路径')
  }
  const resolved = await realpath(requested).catch(() => resolve(requested))
  if (!(await isWithinAnyRoot(resolved, boundaryRoots))) {
    throw new Error('目录不在允许浏览的范围内')
  }
  const st = await stat(resolved)
  if (!st.isDirectory()) throw new Error('目标不是目录')

  const rawEntries = await readdir(resolved, { withFileTypes: true })
  const entries: Array<{ name: string; path: string }> = []
  for (const e of rawEntries) {
    if (!e.isDirectory()) continue
    if (BROWSE_SKIP.has(e.name) || e.name.startsWith('.')) continue
    entries.push({ name: e.name, path: join(resolved, e.name) })
  }
  entries.sort((a, b) => a.name.localeCompare(b.name))

  const parentCandidate = dirname(resolved)
  const parent =
    parentCandidate && parentCandidate !== resolved && (await isWithinAnyRoot(parentCandidate, boundaryRoots))
      ? parentCandidate
      : null

  return {
    path: resolved,
    parent,
    entries: entries.slice(0, 200),
    roots: safeRoots.slice(0, 32),
  }
}
