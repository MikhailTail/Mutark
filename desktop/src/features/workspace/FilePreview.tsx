/** 文件内容预览 —— 图片/PDF 用 dataUrl 直接展示，Markdown 渲染，其余代码/文本带行号 */
import { useEffect, useState } from 'react'
import { createPreviewToken, fetchFile, type FileContent } from '../../api/client'
import { injectHtmlPreviewCsp, resolveDocLink, rewriteHtmlSrcs } from './htmlPreviewSecurity'
import { MarkdownContent } from '../chat/MarkdownContent'
import { IconFolderOpen } from '../../components/icons'
import { copyText } from '../../utils/clipboard'
import hljs from 'highlight.js/lib/common'

/** HTML 转义（纯文本行渲染用） */
function escapeLine(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

/** 扩展名 → highlight.js 语言名 */
const EXT_LANG: Record<string, string> = {
  ts: 'typescript', tsx: 'typescript', js: 'javascript', jsx: 'javascript', mjs: 'javascript', cjs: 'javascript',
  json: 'json', md: 'markdown', markdown: 'markdown', css: 'css', scss: 'scss', html: 'xml', htm: 'xml', xml: 'xml',
  py: 'python', go: 'go', rs: 'rust', java: 'java', c: 'c', cpp: 'cpp', h: 'c', rb: 'ruby', php: 'php',
  sh: 'bash', bash: 'bash', yml: 'yaml', yaml: 'yaml', toml: 'ini', sql: 'sql', kt: 'kotlin', swift: 'swift',
}

/**
 * 把 hljs 整段高亮 HTML 按 \n 拆成行，并在每行内补全/重开未闭合的 span，
 * 保证逐行渲染时颜色不断裂。
 */
function splitHighlightedLines(html: string): string[] {
  const lines = html.split('\n')
  const out: string[] = []
  // 当前打开的 span 标签栈（原样，用于行首重开）
  let open: string[] = []
  for (const raw of lines) {
    // 行首重开上��未闭合的 span
    let line = open.join('')
    const tagRe = /<(\/?)span([^>]*)>/g
    let m: RegExpExecArray | null
    // 扫描本行新增标签，维护 open 栈
    while ((m = tagRe.exec(raw)) !== null) {
      if (m[1] === '/') open.pop()
      else open.push(m[0])
    }
    // 拼接本行内容
    line += raw
    // 行尾补闭合
    for (let k = open.length - 1; k >= 0; k--) line += '</span>'
    out.push(line)
  }
  return out
}

/** 把 rootDir + 相对 path 拼成完整路径段（用于面包屑） */
function fullPathSegments(rootDir: string, relPath: string): string[] {
  const norm = (s: string) => s.replace(/\\/g, '/').replace(/\/+$/, '')
  const root = norm(rootDir || '')
  const rel = norm(relPath || '').replace(/^\/+/, '')
  const joined = root ? `${root}/${rel}` : rel
  return joined.split('/').filter(Boolean)
}

/** 预览头：完整路径面包屑 + 可选预览/源码切换 + 大小 + 打开所在文件夹 */
function PreviewHead({
  rootDir,
  path,
  size,
  viewMode,
  onChangeViewMode,
}: {
  rootDir?: string
  path: string
  size: number
  viewMode?: 'preview' | 'source'
  onChangeViewMode?: (m: 'preview' | 'source') => void
}) {
  const segs = fullPathSegments(rootDir ?? '', path)
  const dirPath = (() => {
    const norm = (rootDir ?? '').replace(/\\/g, '/').replace(/\/+$/, '')
    const rel = path.replace(/\\/g, '/')
    const full = norm ? `${norm}/${rel}` : rel
    return full.replace(/\/[^/]*$/, '')
  })()
  const openFolder = () => {
    const host = (window as any).mutarkHost
    if (host?.openDir) void host.openDir(dirPath)
    else void copyText(dirPath)
  }
  return (
    <div className="preview-code-head">
      <div className="preview-path-crumbs" title={segs.join(' › ')}>
        {segs.map((s, i) => (
          <span key={i} className={i === segs.length - 1 ? 'crumb-last' : 'crumb'}>
            {s}
            {i < segs.length - 1 && <span className="crumb-sep">›</span>}
          </span>
        ))}
      </div>
      <div className="preview-head-right">
        {viewMode && onChangeViewMode && (
          <div className="preview-mode-toggle" role="tablist" aria-label="视图切换">
            <button
              type="button"
              role="tab"
              aria-selected={viewMode === 'preview'}
              className={`pmt-btn ${viewMode === 'preview' ? 'active' : ''}`}
              onClick={() => onChangeViewMode('preview')}
            >
              预览
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={viewMode === 'source'}
              className={`pmt-btn ${viewMode === 'source' ? 'active' : ''}`}
              onClick={() => onChangeViewMode('source')}
            >
              源码
            </button>
          </div>
        )}
        <span className="preview-size">{formatBytes(size)}</span>
        <button className="preview-open-folder" onClick={openFolder} title="打开所在文件夹">
          <IconFolderOpen size={15} />
        </button>
      </div>
    </div>
  )
}

const MARKDOWN_EXTS = new Set(['.md', '.markdown', '.mdx'])
const HTML_EXTS = new Set(['.html', '.htm'])

export function FilePreview({
  baseUrl,
  sessionId,
  path,
  rootDir,
  onOpenFile,
}: {
  baseUrl: string
  sessionId: string
  path: string
  /** 会话工作目录（用于显示完整路径） */
  rootDir?: string
  onOpenFile?: (path: string) => void
}) {
  const [file, setFile] = useState<FileContent | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [viewMode, setViewMode] = useState<'preview' | 'source'>('preview')
  const [previewToken, setPreviewToken] = useState<string | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    let cancelled = false
    setFile(null)
    setError(null)
    setViewMode('preview')
    setPreviewToken(null)
    fetchFile(baseUrl, sessionId, path, controller.signal)
      .then(async f => {
        if (cancelled) return
        setFile(f)
        if (f.text != null && HTML_EXTS.has(f.ext.toLowerCase())) {
          const tok = await createPreviewToken(baseUrl, sessionId, controller.signal).catch(() => '')
          if (!cancelled) setPreviewToken(tok)
        }
      })
      .catch(e => {
        if (!cancelled && !controller.signal.aborted) setError(e.message)
      })
    return () => {
      cancelled = true
      controller.abort()
    }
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
    const extLower = file.ext.toLowerCase()
    const isHtml = HTML_EXTS.has(extLower)
    const isMd = MARKDOWN_EXTS.has(extLower)
    const canToggle = isHtml || isMd

    // HTML 预览模式：沙箱 iframe 渲染成网页（仅允许脚本，禁用表单/弹窗，注入严格 CSP 与单会话只读 previewToken）
    if (isHtml && viewMode === 'preview') {
      return (
        <div className="preview-html-wrap">
          <PreviewHead rootDir={rootDir} path={path} size={file.size} viewMode={viewMode} onChangeViewMode={setViewMode} />
          {previewToken === null ? (
            <div className="empty">准备安全预览…</div>
          ) : (
            <iframe
              className="preview-html-frame"
              title={file.name}
              sandbox="allow-scripts"
              srcDoc={injectHtmlPreviewCsp(rewriteHtmlSrcs(file.text, baseUrl, sessionId, path, previewToken), baseUrl)}
            />
          )}
        </div>
      )
    }
    // Markdown 预览模式：直接渲染
    if (isMd && viewMode === 'preview') {
      return (
        <div className="preview-markdown-wrap">
          <PreviewHead rootDir={rootDir} path={path} size={file.size} viewMode={viewMode} onChangeViewMode={setViewMode} />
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
    const rawLines = file.text.split('\n')
    const ext = file.ext.replace(/^\./, '').toLowerCase()
    const lang = EXT_LANG[ext]
    // 语法高亮：支持的语言用 hljs 高亮并按行拆分；否则按纯文本行
    let lines: string[]
    if (lang && hljs.getLanguage(lang)) {
      try {
        const html = hljs.highlight(file.text, { language: lang, ignoreIllegals: true }).value
        lines = splitHighlightedLines(html)
      } catch {
        lines = rawLines.map(l => escapeLine(l))
      }
    } else {
      lines = rawLines.map(l => escapeLine(l))
    }
    const highlighted = Boolean(lang && hljs.getLanguage(lang))
    return (
      <div className="preview-code-wrap">
        <PreviewHead
          rootDir={rootDir}
          path={path}
          size={file.size}
          viewMode={canToggle ? viewMode : undefined}
          onChangeViewMode={canToggle ? setViewMode : undefined}
        />
        <div className="preview-code">
          {lines.map((line, i) => (
            <div key={i} className="preview-code-line">
              <span className="preview-ln">{i + 1}</span>
              <span className={`preview-lc ${highlighted ? 'hljs' : ''}`} dangerouslySetInnerHTML={{ __html: highlighted ? line : escapeLine(rawLines[i] ?? '') }} />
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
