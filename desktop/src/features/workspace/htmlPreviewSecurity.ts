/**
 * 工作区 HTML 文件预览安全辅助（纯函数，无 DOM 依赖，便于跨端单测）
 */

/**
 * 为工作区 HTML 预览注入严格 CSP：仅允许加载本机 runtime 预览源的静态资源与内联脚本/样式，
 * 彻底阻断 fetch/XHR/WebSocket/iframe/form 外泄（connect-src 'none'）。
 * 将 <meta CSP> 置于文档最前端，防止利用 <!-- <head> --> 注释绕过正则注入。
 */
export function injectHtmlPreviewCsp(html: string, baseUrl: string): string {
  let assetOrigin = ''
  try {
    const u = new URL(baseUrl)
    if (u.protocol === 'http:' || u.protocol === 'https:') assetOrigin = u.origin
  } catch {
    assetOrigin = ''
  }
  const srcAllow = assetOrigin ? ` ${assetOrigin}` : ''
  const csp = [
    "default-src 'none'",
    `script-src 'unsafe-inline'${srcAllow}`,
    `style-src 'unsafe-inline'${srcAllow}`,
    `img-src data: blob:${srcAllow}`,
    `font-src data: blob:${srcAllow}`,
    `media-src data: blob:${srcAllow}`,
    "connect-src 'none'",
    "frame-src 'none'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
  ].join('; ')
  const meta = `<meta http-equiv="Content-Security-Policy" content="${csp}">`
  const body = html.replace(/^\uFEFF?\s*(?:<!doctype\b[^>]*>\s*)?/i, '')
  return `<!DOCTYPE html>${meta}\n${body}`
}

/**
 * 把 HTML 里的相对资源路径重写为会话文件接口 URL，让 iframe(srcDoc) 能加载
 * 同目录的 css/js/图片。仅附带单会话只读 previewToken，绝不注入主 runtimeToken。
 */
export function rewriteHtmlSrcs(
  html: string,
  baseUrl: string,
  sessionId: string,
  htmlPath: string,
  previewToken = '',
): string {
  const dir = htmlPath.replace(/\\/g, '/').replace(/\/[^/]*$/, '') // 去掉文件名，保留目录
  const fileUrl = (rel: string) => {
    const joined = dir ? `${dir}/${rel}` : rel
    // 用 raw 端点返回真实字节（css/js/图片），并仅附带受限只读 previewToken
    const qs =
      `sessionId=${encodeURIComponent(sessionId)}&path=${encodeURIComponent(joined)}` +
      (previewToken ? `&previewToken=${encodeURIComponent(previewToken)}` : '')
    return `${baseUrl}/api/fs/raw?${qs}`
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

/**
 * 把 Markdown 里的相对链接解析成相对当前文件目录的跨平台 POSIX 路径（去掉 #hash / ?query），
 * 使用 `/` 分隔符同时兼容 Windows / macOS / Linux。
 */
export function resolveDocLink(href: string, currentPath: string): string | null {
  const h = href.trim()
  if (!h || /^(https?:|mailto:|javascript:|data:|blob:|\/\/)/i.test(h) || h.startsWith('#')) return null
  const clean = h.split(/[?#]/)[0]!
  if (!clean) return null
  const norm = currentPath.replace(/\\/g, '/')
  const dir = norm.includes('/') ? norm.replace(/\/[^/]*$/, '') : ''
  const parts = (dir ? `${dir}/${clean}` : clean).split('/')
  const out: string[] = []
  for (const p of parts) {
    if (p === '' || p === '.') continue
    if (p === '..') out.pop()
    else out.push(p)
  }
  return out.join('/')
}
