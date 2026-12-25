/**
 * Computer Use REST API —— 供设置页「操作电脑」tab 与输入框 + 菜单读写配置
 *
 *   GET  /api/computer-use                  获取当前配置与平台支持状态
 *   POST /api/computer-use                  局部更新配置并持久化
 *   POST /api/computer-use/test-screenshot  测试截屏（返回分辨率与 PNG dataUrl）
 */

import { loadComputerUseConfig, saveComputerUseConfig, type ComputerUseConfig } from '../computer/config.js'
import { isComputerUsePlatformSupported, takeScreenshot } from '../computer/desktop.js'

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

export async function handleComputerUseHttp(
  req: Request,
  url: URL,
  corsHeaders: Record<string, string>,
): Promise<Response | null> {
  if (!url.pathname.startsWith('/api/computer-use')) return null

  if (url.pathname === '/api/computer-use' && req.method === 'GET') {
    return json(
      {
        config: loadComputerUseConfig(),
        platform: process.platform,
        supported: isComputerUsePlatformSupported(),
      },
      200,
      corsHeaders,
    )
  }

  if (url.pathname === '/api/computer-use' && req.method === 'POST') {
    const patch = await readJson<Partial<ComputerUseConfig>>(req)
    if (!patch || typeof patch !== 'object') {
      return json({ error: '无效的配置内容' }, 400, corsHeaders)
    }
    const config = saveComputerUseConfig(patch)
    return json({ ok: true, config }, 200, corsHeaders)
  }

  if (url.pathname === '/api/computer-use/test-screenshot' && req.method === 'POST') {
    try {
      const cfg = loadComputerUseConfig()
      if (!cfg.enabled) {
        return json({ ok: false, error: '操作电脑功能当前未启用，请先开启后再测试截屏。' }, 403, corsHeaders)
      }
      if (!cfg.allowScreenshot) {
        return json({ ok: false, error: '截屏权限已在配置中关闭。' }, 403, corsHeaders)
      }
      const shot = await takeScreenshot(cfg.maxScreenshotWidth, cfg)
      return json(
        {
          ok: true,
          width: shot.width,
          height: shot.height,
          screenWidth: shot.screenWidth,
          screenHeight: shot.screenHeight,
          dataUrl: `data:image/png;base64,${shot.dataBase64}`,
        },
        200,
        corsHeaders,
      )
    } catch (err) {
      return json({ ok: false, error: (err as Error).message }, 500, corsHeaders)
    }
  }

  return null
}
