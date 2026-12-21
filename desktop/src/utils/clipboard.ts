/**
 * 写系统剪贴板的统一入口。
 *
 * 打包态 renderer 以 file:// 加载（origin "null"），Electron 里
 * navigator.clipboard.writeText 会被 Permissions API 拒绝，
 * 所以 Electron 环境走主进程 IPC（mutarkHost.copyText），
 * 浏览器开发模式退回 navigator.clipboard。
 */
export async function copyText(text: string): Promise<boolean> {
  if (typeof window !== 'undefined' && window.mutarkHost?.copyText) {
    try {
      return await window.mutarkHost.copyText(text)
    } catch {
      return false
    }
  }
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    /* 被拒（如 file:// 下的浏览器） */
  }
  return false
}
