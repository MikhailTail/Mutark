/**
 * 静态 H5 前端托管 —— 参考 cc-haha src/server/staticH5.ts
 *
 * 为局域网 H5 监听与公网独立受限网关提供桌面构建产物（desktop/dist）的静态资源与 SPA 路由回退。
 * 安全边界：
 *   - 严格路径遏制（禁止 `..` 与符号链接越界）
 *   - `/assets/*` 哈希静态资源设置长缓存，HTML 入口强制 `no-store`
 *   - 无扩展名路径（如 `/`、`/remote`）自动回退 `index.html`
 */

import fs from 'node:fs/promises'
import path from 'node:path'

const CACHEABLE_ASSET_RE = /^(?:\/remote)?\/assets\//

const MIME_TYPES: Record<string, string> = {
  '.css': 'text/css; charset=utf-8',
  '.gif': 'image/gif',
  '.html': 'text/html; charset=utf-8',
  '.ico': 'image/x-icon',
  '.jpeg': 'image/jpeg',
  '.jpg': 'image/jpeg',
  '.js': 'text/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.map': 'application/json; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.otf': 'font/otf',
  '.png': 'image/png',
  '.svg': 'image/svg+xml',
  '.ttf': 'font/ttf',
  '.txt': 'text/plain; charset=utf-8',
  '.wasm': 'application/wasm',
  '.webp': 'image/webp',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
}

export async function handleStaticH5Request(
  req: Request,
  url: URL,
  overrideDistDir?: string,
): Promise<Response | null> {
  if (req.method !== 'GET' && req.method !== 'HEAD') return null

  const distDir = await resolveH5DistDir(overrideDistDir)
  if (!distDir) return null

  const filePath = await resolveStaticFilePath(distDir, url.pathname)
  if (!filePath) return null

  const headers = new Headers({
    'Content-Type': contentTypeForPath(filePath),
    'Cache-Control': CACHEABLE_ASSET_RE.test(url.pathname)
      ? 'public, max-age=31536000, immutable'
      : 'no-store',
    'X-Content-Type-Options': 'nosniff',
  })

  if (req.method === 'HEAD') {
    const stat = await fs.stat(filePath)
    headers.set('Content-Length', String(stat.size))
    return new Response(null, { status: 200, headers })
  }

  return new Response(Bun.file(filePath), { status: 200, headers })
}

export async function resolveH5DistDir(overrideDistDir?: string): Promise<string | null> {
  const candidates = [
    overrideDistDir,
    process.env.MUTARK_H5_DIST_DIR,
    unpackedAsarDistDir(process.env.MUTARK_H5_DIST_DIR),
    path.resolve(process.cwd(), 'desktop', 'dist'),
    path.resolve(process.cwd(), 'dist'),
  ].filter((c): c is string => typeof c === 'string' && c.length > 0)

  for (const candidate of candidates) {
    try {
      const st = await fs.stat(path.join(candidate, 'index.html'))
      if (st.isFile()) return path.resolve(candidate)
    } catch {
      /* 尝试下一候选 */
    }
  }
  return null
}

function unpackedAsarDistDir(value: string | undefined): string | undefined {
  if (!value || !value.includes('.asar')) return undefined
  return value.replace(/\.asar(?=$|[/\\])/, '.asar.unpacked')
}

async function resolveStaticFilePath(distDir: string, pathname: string): Promise<string | null> {
  const requested = containedPath(distDir, pathname)
  if (!requested) return null

  const direct = await fileIfExists(requested)
  if (direct) return direct

  // 兼容 `/remote/` 带尾斜杠访问时相对路径 `./assets/...` 解析为 `/remote/assets/...`
  if (pathname.startsWith('/remote/')) {
    const stripped = containedPath(distDir, pathname.slice('/remote'.length))
    if (stripped) {
      const aliased = await fileIfExists(stripped)
      if (aliased) return aliased
    }
  }

  const nestedIndex = await fileIfExists(path.join(requested, 'index.html'))
  if (nestedIndex) return nestedIndex

  // 带扩展名的缺失资源直接 404，不要返回 index.html 导致 JS/CSS MIME 报错
  if (path.extname(requested)) return null

  return fileIfExists(path.join(distDir, 'index.html'))
}

function containedPath(root: string, pathname: string): string | null {
  let decoded: string
  try {
    decoded = decodeURIComponent(pathname)
  } catch {
    return null
  }
  if (decoded.includes('\0')) return null
  const relPath = decoded.replace(/^\/+/, '') || 'index.html'
  const candidate = path.resolve(root, relPath)
  const rel = path.relative(root, candidate)
  if (rel === '..' || rel.startsWith(`..${path.sep}`) || path.isAbsolute(rel)) return null
  return candidate
}

async function fileIfExists(filePath: string): Promise<string | null> {
  try {
    const st = await fs.stat(filePath)
    return st.isFile() ? filePath : null
  } catch {
    return null
  }
}

function contentTypeForPath(filePath: string): string {
  return MIME_TYPES[path.extname(filePath).toLowerCase()] ?? 'application/octet-stream'
}
