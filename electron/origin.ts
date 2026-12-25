/**
 * 自定义应用协议（mutark://app）与开发源的规范 Origin 解析工具
 *
 * 背景：Node.js / Electron 主进程的 WHATWG URL 实现仅对 http/https/ws/wss/ftp 等
 * 特殊协议计算 `.origin`，对自定义协议 `mutark://app/index.html` 会返回 `"null"`。
 * 直接比较 `new URL(url).origin === 'mutark://app'` 会恒为 false，导致主进程 IPC 全部被拒。
 */

export const MUTARK_APP_ORIGIN = 'mutark://app'

export function extractAppOrigin(rawUrl: string): string {
  try {
    const u = new URL(rawUrl)
    if (u.protocol === 'mutark:') {
      if (!u.hostname) return ''
      return `mutark://${u.hostname.toLowerCase()}`
    }
    return u.origin
  } catch {
    return ''
  }
}

export function isTrustedAppUrl(rawUrl: string, trustedOrigin: string): boolean {
  const origin = extractAppOrigin(rawUrl)
  return Boolean(origin) && origin !== 'null' && origin === trustedOrigin
}
