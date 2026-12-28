/**
 * 运行时全局设置 REST API —— 代理 / AI 请求超时 / WebSearch
 *
 *   GET /api/settings/runtime   读取当前设置
 *   PUT /api/settings/runtime   保存并立即生效（自动应用代理环境变量）
 */

import {
  getDetectedSystemProxySummary,
  loadRuntimeSettings,
  saveRuntimeSettings,
  type RuntimeSettings,
  type RuntimeSettingsPatch,
} from '../persist/runtimeSettings.js'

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

function serializeSettings(s: RuntimeSettings) {
  return {
    proxyMode: s.proxyMode,
    proxyUrl: s.proxyUrl ?? '',
    detectedSystemProxy: getDetectedSystemProxySummary(),
    requestTimeoutSec: s.requestTimeoutSec,
    webSearch: {
      mode: s.webSearch.mode,
      hasTavilyApiKey: !!s.webSearch.tavilyApiKey,
      hasBraveApiKey: !!s.webSearch.braveApiKey,
      hasDeepSeekApiKey: !!s.webSearch.deepseekApiKey,
    },
  }
}

export async function handleRuntimeSettingsHttp(
  req: Request,
  url: URL,
  corsHeaders: Record<string, string>,
): Promise<Response | null> {
  if (url.pathname !== '/api/settings/runtime') return null

  if (req.method === 'GET') {
    return json(serializeSettings(loadRuntimeSettings()), 200, corsHeaders)
  }

  if (req.method === 'PUT') {
    const body = await readJson<RuntimeSettingsPatch>(req)
    if (!body) return json({ error: '无效请求体' }, 400, corsHeaders)
    try {
      const next = saveRuntimeSettings(body)
      return json({ ok: true, ...serializeSettings(next) }, 200, corsHeaders)
    } catch (err) {
      return json({ error: (err as Error).message }, 400, corsHeaders)
    }
  }

  return null
}
