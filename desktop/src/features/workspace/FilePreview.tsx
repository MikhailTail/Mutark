/** 文件内容预览 —— 图片/PDF 用 dataUrl 直接展示，Markdown 渲染，其余代码/文本带行号 */
import { useEffect, useState } from 'react'
import { fetchFile, type FileContent } from '../../api/client'
import { MarkdownContent } from '../chat/MarkdownContent'

const MARKDOWN_EXTS = new Set(['.md', '.markdown', '.mdx'])
const HTML_EXTS = new Set(['.html', '.htm'])

/**
 * 把 HTML 里的相对资源路径重写为会话文件接口 URL，让 iframe(srcDoc) 能加载
 * 同目录的 css/js/图片。已带协议或 data: 的保持不动。
 */
function rewriteHtmlSrcs(html: string, baseUrl: string, sessionId: string, htmlPath: string): string {
  const dir = htmlPath.replace(/\\/g, '/').replace(/\/[^/]*$/, '') // 去掉文件名，保留目录
  const fileUrl = (rel: string) => {
    const joined = dir ? `${dir}/${rel}` : rel
    // 用 raw 端点返回真实字节（css/js/图片），而非 JSON 包装
    return `${baseUrl}/api/fs/raw?sessionId=${encodeURIComponent(sessionId)}&path=${encodeURIComponent(joined)}`
  }
  const rewriteAttr = (attr: string) => (m: string, q: string, val: string) => {
    const v = val.trim()
    if (!v || /^(https?:|data:|blob:|#|\/\/|javascript:)/i.test(v)) return m
    const [pathPart, suffix] = v.split(/(?=[?#])/)
    return `${attr}=${q}${fileUrl(pathPart!)}${suffix ?? ''}${q}`
  }
  return html
    .replace(/(src|href)\s*=\s*(["'])(.*?)\2/gi, (m, attr, q, val) => rewriteAttr(attr)(m, q, val))
}

/** 把 Markdown 里的相对链接解析成相对当前文件目录的路径（去掉 #hash / ?query） */
function resolveDocLink(href: string, currentPath: string): string | null {
  const h = href.trim()
  if (!h || /^(https?:|mailto:|javascript:|data:|blob:|\/\/)/i.test(h) || h.startsWith('#')) return null
  const clean = h.split(/[?#]/)[0]!
  if (!clean) return null
  const norm = currentPath.replace(/\\/g, '/')
  const dir = norm.replace(/\/[^/]*$/, '')
  const parts = (dir ? `${dir}/${clean}` : clean).split('/')
  const out: string[] = []
  for (const p of parts) {
    if (p === '' || p === '.') continue
    if (p === '..') out.pop()
    else out.push(p)
  }
  // Windows 风格返回（与 sessionPath 一致）
  return out.join('\\')
}

export function FilePreview({
  baseUrl,
  sessionId,
  path,
  onOpenFile,
}: {
  baseUrl: string
  sessionId: string
  path: string
  onOpenFile?: (path: string) => void
}) {
  const [file, setFile] = useState<FileContent | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    setFile(null)
    setError(null)
    fetchFile(baseUrl, sessionId, path)
      .then(setFile)
      .catch(e => setError(e.message))
  }, [baseUrl, sessionId, path])

  if (error) return <div className="preview-error">无法预览：{error}</div>
  if (!file) return <div className="empty">加载中…</div>

  if (file.dataUrl) {
    if (file.ext === '.pdf') {
      return <iframe className="preview-frame" src={file.dataUrl} title={file.name} />
    }
    return (
      <div className="preview-image-wrap">
        <img className="preview-image" src={file.dataUrl} alt={file.name} />
      </div>
    )
  }

  if (file.text != null) {
    // HTML 直接在沙箱 iframe 里渲染成网页（同目录相对资源走会话文件接口）
    if (HTML_EXTS.has(file.ext.toLowerCase())) {
      return (
        <div className="preview-html-wrap">
          <div className="preview-code-head">
            <span>{file.name}</span>
            <span className="preview-size">{formatBytes(file.size)}</span>
          </div>
          <iframe
            className="preview-html-frame"
            title={file.name}
            sandbox="allow-scripts allow-forms allow-popups"
            srcDoc={rewriteHtmlSrcs(file.text, baseUrl, sessionId, path)}
          />
        </div>
      )
    }
    // Markdown 直接渲染
    if (MARKDOWN_EXTS.has(file.ext.toLowerCase())) {
      return (
        <div className="preview-markdown-wrap">
          <div className="preview-code-head">
            <span>{file.name}</span>
            <span className="preview-size">{formatBytes(file.size)}</span>
          </div>
          <div className="preview-markdown">
            <MarkdownContent
              content={file.text}
              onLinkClick={href => {
                const target = resolveDocLink(href, path)
                if (target && onOpenFile) onOpenFile(target)
              }}
            />
          </div>
        </div>
      )
    }
    const lines = file.text.split('\n')
    return (
      <div className="preview-code-wrap">
        <div className="preview-code-head">
          <span>{file.name}</span>
          <span className="preview-size">{formatBytes(file.size)}</span>
        </div>
        <div className="preview-code">
          {lines.map((line, i) => (
            <div key={i} className="preview-code-line">
              <span className="preview-ln">{i + 1}</span>
              <span className="preview-lc">{line || ' '}</span>
            </div>
          ))}
        </div>
      </div>
    )
  }

  return <div className="empty">二进制文件，暂不支持预览</div>
}

function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / 1024 / 1024).toFixed(1)} MB`
}
