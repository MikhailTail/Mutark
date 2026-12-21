/**
 * 存储路径 REST API —— 供设置页「存储路径」tab 查看与修改 Mutark 独立的
 * skills / plugins / mcp.json 存放位置，以及是否兼容扫描外部 Claude/Agents skills。
 *
 *   GET /api/storage/paths   读取当前有效路径与默认值
 *   PUT /api/storage/paths   更新路径并立即热重载技能 / 插件 / MCP
 */

import { loadStoragePaths, saveStoragePaths, type StoragePathsConfig } from '../persist/storagePaths.js'
import type { SessionManager } from './SessionManager.js'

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

export async function handleStorageHttp(
  req: Request,
  url: URL,
  manager: SessionManager,
  corsHeaders: Record<string, string>,
): Promise<Response | null> {
  if (url.pathname !== '/api/storage/paths') return null

  if (req.method === 'GET') {
    return json(loadStoragePaths(), 200, corsHeaders)
  }

  if (req.method === 'PUT') {
    const body = await readJson<StoragePathsConfig>(req)
    if (!body) return json({ error: '无效请求体' }, 400, corsHeaders)
    try {
      const updated = saveStoragePaths(body)
      manager.reloadPlugins()
      return json({ ok: true, ...updated }, 200, corsHeaders)
    } catch (err) {
      return json({ error: (err as Error).message }, 400, corsHeaders)
    }
  }

  return null
}
