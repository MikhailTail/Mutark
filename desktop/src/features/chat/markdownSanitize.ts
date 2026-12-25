/**
 * Markdown HTML 安全净化策略（防止全局 <style>/style 注入、权限审批栏点击劫持与伪造表单）
 */

export const MARKDOWN_FORBID_TAGS = [
  'style',
  'script',
  'iframe',
  'object',
  'embed',
  'form',
  'textarea',
  'select',
  'option',
  'svg',
  'math',
  'base',
  'link',
  'meta',
  'audio',
  'video',
  'source',
] as const

export const MARKDOWN_FORBID_ATTR = [
  'style',
  'target',
  'formaction',
  'action',
  'srcdoc',
  'xlink:href',
] as const

/** 允许保留的受控代码块按钮类名 */
export const ALLOWED_MARKDOWN_BUTTON_CLASSES = new Set(['md-code-copy', 'md-code-toggle'])

export const MARKDOWN_DOMPURIFY_CONFIG = {
  ADD_ATTR: ['data-lang', 'data-lines'],
  FORBID_TAGS: [...MARKDOWN_FORBID_TAGS],
  FORBID_ATTR: [...MARKDOWN_FORBID_ATTR],
}

interface PurifyLike {
  addHook: (name: 'afterSanitizeAttributes', cb: (node: Element) => void) => void
  removeHook?: (name: 'afterSanitizeAttributes') => void
  sanitize: (dirty: string, cfg?: Record<string, unknown>) => string
}

let hookRegistered = false

/** 注册一次性 DOMPurify 属性加固钩子并执行净化 */
export function sanitizeMarkdownHtml(purify: PurifyLike, rawHtml: string): string {
  if (!hookRegistered) {
    hookRegistered = true
    purify.addHook('afterSanitizeAttributes', (node: Element) => {
      const tag = node.tagName?.toLowerCase()
      if (tag === 'a') {
        node.removeAttribute('target')
        node.setAttribute('rel', 'noopener noreferrer')
      } else if (tag === 'button') {
        // 仅保留 marked 代码块渲染器生成的受控按钮，剔除用户/模型注入的任意按钮
        const cls = (node.getAttribute('class') ?? '').trim().split(/\s+/).filter(Boolean)
        const allowed = cls.length > 0 && cls.every(c => ALLOWED_MARKDOWN_BUTTON_CLASSES.has(c))
        if (!allowed) {
          node.remove()
        } else {
          node.setAttribute('type', 'button')
        }
      } else if (tag === 'input') {
        // 仅允许 GFM 任务列表的只读 checkbox
        if ((node.getAttribute('type') ?? '').toLowerCase() !== 'checkbox') {
          node.remove()
        } else {
          node.setAttribute('disabled', '')
        }
      }
    })
  }
  return purify.sanitize(rawHtml, MARKDOWN_DOMPURIFY_CONFIG)
}
