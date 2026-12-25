/**
 * Browser Use REST API —— 供设置页「浏览器操控」tab 与输入框 + 菜单读写配置
 *
 *   GET  /api/browser-use              获取配置、探测到的浏览器路径与运行状态
 *   POST /api/browser-use              局部更新配置并持久化
 *   POST /api/browser-use/test-launch  测试启动或连接浏览器并返回标签页数量
 *   POST /api/browser-use/close        关闭 Mutark 托管的浏览器实例
 */

import { loadBrowserUseConfig, saveBrowserUseConfig, type BrowserUseConfig } from '../browser/config.js'
import {
  browserScreenshot,
  closeManagedBrowser,
  ensureBrowserReady,
  getBrowserStatus,
  validateBrowserExecutablePath,
} from '../browser/controller.js'

function json(data: unknown, status = 200, cors: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'content-type': 'application/json', ...cors },
  })
}

async function readJson<T>(req: Request): Promise<T | null> {
  try {
    return (await req.json()) as T
  } catch {
    return null
  }
}

export async function handleBrowserUseHttp(
  req: Request,
  url: URL,
  corsHeaders: Record<string, string>,
): Promise<Response | null> {
  if (!url.pathname.startsWith('/api/browser-use')) return null

  if (url.pathname === '/api/browser-use' && req.method === 'GET') {
    const config = loadBrowserUseConfig()
    const status = await getBrowserStatus(config)
    return json({ config, ...status }, 200, corsHeaders)
  }

  if (url.pathname === '/api/browser-use' && req.method === 'POST') {
    const patch = await readJson<Partial<BrowserUseConfig>>(req)
    if (!patch || typeof patch !== 'object') {
      return json({ error: '无效的配置内容' }, 400, corsHeaders)
    }
    if (typeof patch.executablePath === 'string' && patch.executablePath.trim()) {
      try {
        patch.executablePath = validateBrowserExecutablePath(patch.executablePath)
      } catch (err) {
        return json({ error: (err as Error).message }, 400, corsHeaders)
      }
    }
    const config = saveBrowserUseConfig(patch)
    const status = await getBrowserStatus(config)
    return json({ ok: true, config, ...status }, 200, corsHeaders)
  }

  if (url.pathname === '/api/browser-use/test-launch' && req.method === 'POST') {
    try {
      const config = loadBrowserUseConfig()
      const tabs = await ensureBrowserReady(config)
      let dataUrl: string | undefined
      try {
        const shot = await browserScreenshot(config)
        dataUrl = `data:image/png;base64,${shot.dataBase64}`
      } catch {
        /* 截屏失败不影响连接成功判断 */
      }
      return json({ ok: true, tabCount: tabs.length, dataUrl }, 200, corsHeaders)
    } catch (err) {
      return json({ ok: false, error: (err as Error).message }, 500, corsHeaders)
    }
  }

  if (url.pathname === '/api/browser-use/close' && req.method === 'POST') {
    const closed = await closeManagedBrowser()
    return json({ ok: true, closed }, 200, corsHeaders)
  }

  return null
}
