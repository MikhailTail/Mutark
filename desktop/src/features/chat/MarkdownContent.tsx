/**
 * MarkdownContent —— 助手回复的 Markdown 渲染
 *
 * 参考 cc-haha src/components/markdown/MarkdownRenderer：marked 解析 + DOMPurify 净化。
 * 支持标题/粗体/斜体/列表/引用/表格/行内代码/代码块/链接。
 *
 * 安全性：DOMPurify 净化后再 dangerouslySetInnerHTML，防 XSS。
 */

import { memo, useMemo } from 'react'
import { marked } from 'marked'
import DOMPurify from 'dompurify'
import hljs from 'highlight.js/lib/common'
import { copyText } from '../../utils/clipboard'
import { sanitizeMarkdownHtml } from './markdownSanitize'

marked.setOptions({
  gfm: true,
  breaks: true,
})

const MAX_HIGHLIGHT_AUTO_CHARS = 12_000
/** 流式输出期抑制高开销的 hljs.highlightAuto（O(N × 语言数)），定稿后自动恢复完整高亮 */
let streamingRenderMode = false

/** 代码块语法高亮（highlight.js，按 lang 或自动识别），生成带 hljs 类名的高亮 HTML */
function highlightCode(text: string, lang?: string): { html: string; lang: string } {
  const l = (lang ?? '').toLowerCase()
  try {
    if (l && hljs.getLanguage(l)) {
      return { html: hljs.highlight(text, { language: l, ignoreIllegals: true }).value, lang: l }
    }
    if (streamingRenderMode || text.length > MAX_HIGHLIGHT_AUTO_CHARS) {
      return { html: escapeHtml(text), lang: l || 'code' }
    }
    const auto = hljs.highlightAuto(text)
    return { html: auto.value, lang: auto.language ?? 'code' }
  } catch {
    return { html: escapeHtml(text), lang: l || 'code' }
  }
}

const CODE_FOLD_LINES = 18
const CODE_FOLD_CHARS = 1200

// 代码块渲染成带复制按钮的容器 + 语法高亮（长文本/长代码自动折叠）
const renderer = new marked.Renderer()
renderer.code = ({ text, lang }: { text: string; lang?: string }) => {
  const safeLang = (lang ?? '').replace(/[^\w+-]/g, '')
  const { html, lang: usedLang } = highlightCode(text, safeLang)
  const lineCount = text.replace(/\n$/, '').split('\n').length
  const collapsible = lineCount > CODE_FOLD_LINES || text.length > CODE_FOLD_CHARS
  const meta = collapsible ? `<span class="md-code-lines">${lineCount} 行</span>` : ''
  const cls = collapsible ? 'md-code-block is-collapsible is-collapsed' : 'md-code-block'
  const toggle = collapsible
    ? `<button type="button" class="md-code-toggle" data-lines="${lineCount}">展开全部（共 ${lineCount} 行）</button>`
    : ''
  return `<div class="${cls}" data-lang="${safeLang}"><div class="md-code-head"><span class="md-code-head-left"><span>${usedLang || 'code'}</span>${meta}</span><button type="button" class="md-code-copy">复制</button></div><pre class="md-pre"><code class="hljs language-${safeLang}">${html}</code></pre>${toggle}</div>`
}
// 表格外包一层滚动容器：既能整宽自适应，又能在超宽时横向滚动（圆角在 table 上）
const baseRenderer = new marked.Renderer()
renderer.table = function (this: unknown, token: any) {
  const inner = baseRenderer.table.call(this as never, token)
  return `<div class="md-table-wrap">${inner}</div>`
}
// 外链标记为可点击（配合点击回调切到内置浏览器）；相对链接保持默认
renderer.link = function (this: unknown, token: any) {
  const html = baseRenderer.link.call(this as never, token)
  const href = String(token?.href ?? '')
  if (/^https?:\/\//i.test(href)) return html.replace(/^<a /, '<a class="md-external-link" ')
  return html
}
marked.use({ renderer })

function escapeHtml(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

export const MarkdownContent = memo(function MarkdownContent({
  content,
  onLinkClick,
  streaming = false,
}: {
  content: string
  /** 点击链接时的回调（href 原样传入）；提供后会阻止默认导航 */
  onLinkClick?: (href: string) => void
  /** 流式增量渲染期关闭耗时的 highlightAuto 自动语言探测 */
  streaming?: boolean
}) {
  const html = useMemo(() => {
    const prevMode = streamingRenderMode
    streamingRenderMode = streaming
    try {
      const raw = marked.parse(content) as string
      // 严格净化：禁用 <style>/style/<form>/<iframe>/<svg>，仅保留受控代码块按钮与只读任务复选框
      return sanitizeMarkdownHtml(DOMPurify, raw)
    } finally {
      streamingRenderMode = prevMode
    }
  }, [content, streaming])

  const onClick = (e: React.MouseEvent) => {
    const target = e.target as HTMLElement
    if (target.classList.contains('md-code-toggle')) {
      const block = target.closest('.md-code-block')
      if (!block) return
      const collapsed = block.classList.toggle('is-collapsed')
      const lines = target.getAttribute('data-lines') ?? ''
      target.textContent = collapsed ? `展开全部（共 ${lines} 行）` : '收起'
      return
    }
    if (target.classList.contains('md-code-copy')) {
      const code = target.closest('.md-code-block')?.querySelector('code')?.textContent ?? ''
      void copyText(code).then(ok => {
        if (!ok) return
        target.textContent = '✓ 已复制'
        target.classList.add('copied')
        setTimeout(() => {
          target.textContent = '复制'
          target.classList.remove('copied')
        }, 1500)
      })
      return
    }
    // 链接点击：阻止 Electron 默认整窗导航（否则会黑屏），交给回调处理
    const link = target.closest('a') as HTMLAnchorElement | null
    if (link) {
      e.preventDefault()
      const href = link.getAttribute('href') ?? ''
      if (onLinkClick) {
        onLinkClick(href)
      } else if (/^https?:\/\//i.test(href) && window.mutarkHost?.openExternal) {
        // 无内部处理器时，外链交给系统浏览器，避免整窗导航黑屏
        void window.mutarkHost.openExternal(href)
      }
    }
  }

  return (
    <div
      className="msg-markdown"
      onClick={onClick}
      dangerouslySetInnerHTML={{ __html: html }}
    />
  )
})
