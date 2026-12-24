/**
 * 插件 / 连接器 REST API —— 供设置页「插件」tab
 *
 *   GET  /api/plugins                     已安装插件列表（含技能与 token 统计）
 *   POST /api/plugins/enable              body {name} 启用插件（热更新+广播）
 *   POST /api/plugins/disable             body {name} 禁用插件（热更新+广播）
 *   POST /api/plugins/uninstall           body {name} 卸载插件（删目录+记录）
 *   POST /api/plugins/reload              重扫插件/技能并广播
 *   GET  /api/connectors                  内置连接器目录 × 安装状态
 *   POST /api/connectors/:id/prepare      安装连接器（生成插件，先 disabled）
 *   POST /api/connectors/:id/authenticate 启用连接器插件（技能型无需凭证）
 *   POST /api/connectors/:id/remove       卸载连接器（反向清理 marketplace）
 *
 * 风格同 skillApi：返回 Response 或 null（不处理则继续由上层 404）。
 */

import { loadAllPlugins, uninstallPlugin, assertSafeId } from '../plugins/registry.js'
import { listConnectors, prepareConnector, configureConnector, authenticateConnector, removeConnector, connectorSkillPreview } from '../plugins/connectors.js'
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

export async function handlePluginsHttp(
  req: Request,
  url: URL,
  manager: SessionManager,
  corsHeaders: Record<string, string>,
): Promise<Response | null> {
  // /api/plugins/*
  if (url.pathname.startsWith('/api/plugins')) {
    if (url.pathname === '/api/plugins' && req.method === 'GET') {
      const plugins = loadAllPlugins({}).map(p => ({
        name: p.name,
        displayName: p.displayName,
        version: p.version,
        description: p.description,
        enabled: p.enabled,
        builtin: !!p.builtin,
        marketplace: p.marketplace,
        connectorId: p.connectorId,
        skills: p.skills.map(s => ({ name: `${p.name}:${s}`, dir: s })),
        rules: p.rules ?? [],
        mcpServers: p.mcpServers ?? [],
        skillTokens: p.skillTokens,
      }))
      return json({ plugins }, 200, corsHeaders)
    }

    const action = url.pathname.match(/^\/api\/plugins\/(enable|disable|uninstall|reload)$/)
    if (action && req.method === 'POST') {
      const kind = action[1]!
      if (kind === 'reload') {
        manager.reloadPlugins()
        return json({ ok: true }, 200, corsHeaders)
      }
      const body = await readJson<{ name?: string }>(req)
      if (!body?.name) return json({ error: '缺少 name' }, 400, corsHeaders)
      try {
        assertSafeId(body.name)
      } catch (err) {
        return json({ error: (err as Error).message }, 400, corsHeaders)
      }
      if (kind === 'enable' || kind === 'disable') {
        const ok = manager.setPluginEnabled(body.name, kind === 'enable')
        if (!ok) return json({ error: '插件不存在' }, 404, corsHeaders)
        return json({ ok: true }, 200, corsHeaders)
      }
      // uninstall
      try {
        uninstallPlugin(body.name, {})
      } catch (err) {
        return json({ error: (err as Error).message }, 400, corsHeaders)
      }
      manager.reloadPlugins()
      return json({ ok: true }, 200, corsHeaders)
    }

    if (url.pathname === '/api/plugins/detail' && req.method === 'GET') {
      const name = url.searchParams.get('name') || ''
      const p = loadAllPlugins({}).find(x => x.name === name)
      if (!p) return json({ error: '插件不存在' }, 404, corsHeaders)
      const skills = p.skills.map(s => ({
        name: `${p.name}:${s}`,
        dir: s,
        enabled: undefined,
        preview: connectorSkillPreview(p.name) ?? null,
      }))
      return json({ plugin: { ...p, skills } }, 200, corsHeaders)
    }

    return null
  }

  // /api/connectors/*
  if (url.pathname.startsWith('/api/connectors')) {
    if (url.pathname === '/api/connectors' && req.method === 'GET') {
      return json({ connectors: listConnectors() }, 200, corsHeaders)
    }

    const m = url.pathname.match(/^\/api\/connectors\/([^/]+)\/(prepare|configure|authenticate|remove)$/)
    if (m && req.method === 'POST') {
      const id = decodeURIComponent(m[1]!)
      const kind = m[2]!
      const body = (await readJson<{ apiKey?: string }>(req)) ?? {}
      try {
        if (kind === 'prepare') {
          const res = prepareConnector(id, { apiKey: body.apiKey })
          manager.reloadPlugins()
          return json({ ok: true, ...res }, 200, corsHeaders)
        }
        if (kind === 'configure') {
          const res = configureConnector(id, { apiKey: body.apiKey })
          manager.reloadPlugins()
          return json({ ok: true, ...res }, 200, corsHeaders)
        }
        if (kind === 'authenticate') {
          authenticateConnector(id)
          manager.reloadPlugins()
          return json({ ok: true, note: '已启用' }, 200, corsHeaders)
        }
        // remove
        removeConnector(id)
        manager.reloadPlugins()
        return json({ ok: true }, 200, corsHeaders)
      } catch (err) {
        return json({ error: (err as Error).message }, 400, corsHeaders)
      }
    }

    return null
  }

  return null
}
