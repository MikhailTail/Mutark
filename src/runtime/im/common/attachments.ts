/**
 * IM 出站 Markdown 图片提取器与目录安全校验
 *
 * 在流式文本输出中捕获 `![alt](src)`，仅允许读取位于当前工作目录内的本地图片文件，
 * 避免路径穿越泄露敏感文件。
 */

import { existsSync, readFileSync, realpathSync, statSync } from 'node:fs'
import { extname, isAbsolute, resolve } from 'node:path'
import { isPathInsideRoot } from './httpClient.js'

const MAX_OUTBOUND_IMAGE_BYTES = 10 * 1024 * 1024

const MIME_BY_EXT: Record<string, string> = {
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.gif': 'image/gif',
  '.webp': 'image/webp',
  '.bmp': 'image/bmp',
}

export type OutboundImageCandidate = {
  id: string
  alt: string
  source: string
}

export type LoadedOutboundImage = {
  buffer: Buffer
  mime: string
  filename: string
}

const MD_IMAGE_RE = /!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/g

export class ImageBlockWatcher {
  private buffer = ''
  private emitted = new Set<string>()

  push(delta: string): OutboundImageCandidate[] {
    if (!delta) return []
    this.buffer += delta
    const found: OutboundImageCandidate[] = []
    MD_IMAGE_RE.lastIndex = 0
    let m: RegExpExecArray | null
    while ((m = MD_IMAGE_RE.exec(this.buffer)) !== null) {
      const alt = (m[1] ?? '').trim()
      const source = (m[2] ?? '').trim().replace(/^<|>$/g, '')
      if (!source || source.startsWith('http://') || source.startsWith('https://')) continue
      if (this.emitted.has(source)) continue
      this.emitted.add(source)
      found.push({ id: source, alt, source })
    }
    // 保留尾部防止跨块截断，避免内存无限增长
    if (this.buffer.length > 16_384) {
      this.buffer = this.buffer.slice(-4_096)
    }
    return found
  }

  reset(): void {
    this.buffer = ''
    this.emitted.clear()
  }
}

export function loadSafeOutboundImage(
  rawSource: string,
  workDir: string,
): LoadedOutboundImage | null {
  try {
    let localPath = rawSource
    if (localPath.startsWith('file://')) {
      localPath = decodeURIComponent(new URL(localPath).pathname)
      if (process.platform === 'win32' && /^\/[A-Za-z]:/.test(localPath)) {
        localPath = localPath.slice(1)
      }
    }
    const resolvedPath = isAbsolute(localPath) ? resolve(localPath) : resolve(workDir, localPath)
    if (!existsSync(resolvedPath)) return null
    const realTarget = realpathSync(resolvedPath)
    const realWorkDir = realpathSync(resolve(workDir))
    if (!isPathInsideRoot(realTarget, realWorkDir)) return null

    const st = statSync(realTarget)
    if (!st.isFile() || st.size <= 0 || st.size > MAX_OUTBOUND_IMAGE_BYTES) return null
    const ext = extname(realTarget).toLowerCase()
    const mime = MIME_BY_EXT[ext]
    if (!mime) return null

    return {
      buffer: readFileSync(realTarget),
      mime,
      filename: realTarget.split(/[\\/]/).pop() || `image${ext}`,
    }
  } catch {
    return null
  }
}
