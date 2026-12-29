/**
 * 安全与权限规则 HTTP 控制面（仅限本机桌面端访问，远端手机/公网网关严格返回 403）
 *
 * 路由：
 *   - GET  /api/permissions/rules         读取当前持久化规则、内置受保护路径说明与环境变量默认剥离列表
 *   - PUT  /api/permissions/rules         保存完整或部分规则配置
 *   - POST /api/permissions/rules/add     向 allow / deny / ask 追加单条细粒度规则
 *   - POST /api/permissions/rules/remove  从 allow / deny / ask 移除单条规则
 */

import {
  addPersistentPermissionRule,
  getPermissionRulesPath,
  loadPermissionRules,
  removePersistentPermissionRule,
  savePermissionRules,
  type PermissionRulesConfig,
} from '../permissions/rulesStore.js'
import { listBuiltinProtectedSummary } from '../permissions/sensitivePaths.js'
import { ALWAYS_STRIPPED_ENV_KEYS, DEFAULT_STRIPPED_AI_ENV_KEYS } from '../shared/childEnv.js'

function jsonRes(data: unknown, status = 200, corsHeaders: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'content-type': 'application/json', 'cache-control': 'no-store', ...corsHeaders },
  })
}

function buildSnapshot(homeDir?: string) {
  return {
    config: loadPermissionRules(homeDir),
    path: getPermissionRulesPath(homeDir),
    builtinProtected: listBuiltinProtectedSummary(homeDir),
    alwaysStrippedEnvKeys: [...ALWAYS_STRIPPED_ENV_KEYS],
    defaultStrippedEnvKeys: [...DEFAULT_STRIPPED_AI_ENV_KEYS],
  }
}

export async function handlePermissionRulesHttp(
  req: Request,
  url: URL,
  corsHeaders: Record<string, string>,
  accessKind: 'local-desktop' | 'lan-h5' | 'remote-gateway',
  homeDir?: string,
): Promise<Response | null> {
  if (!url.pathname.startsWith('/api/permissions/rules')) return null

  // 严格禁止局域网或公网远端客户端读取/修改安全规则，防止远程降级桌面防线
  if (accessKind !== 'local-desktop') {
    return jsonRes({ error: '仅限桌面本机访问安全与权限规则' }, 403, corsHeaders)
  }

  try {
    if (url.pathname === '/api/permissions/rules' && req.method === 'GET') {
      return jsonRes(buildSnapshot(homeDir), 200, corsHeaders)
    }

    if (url.pathname === '/api/permissions/rules' && req.method === 'PUT') {
      const body = (await req.json()) as Partial<PermissionRulesConfig>
      if (!body || typeof body !== 'object' || Array.isArray(body)) {
        return jsonRes({ error: '请求体必须是 JSON 对象' }, 400, corsHeaders)
      }
      savePermissionRules(body, homeDir)
      return jsonRes(buildSnapshot(homeDir), 200, corsHeaders)
    }

    if (url.pathname === '/api/permissions/rules/add' && req.method === 'POST') {
      const body = (await req.json()) as { bucket?: string; rule?: string }
      if (body?.bucket !== 'allow' && body?.bucket !== 'deny' && body?.bucket !== 'ask') {
        return jsonRes({ error: 'bucket 必须为 allow / deny / ask' }, 400, corsHeaders)
      }
      if (typeof body.rule !== 'string' || !body.rule.trim()) {
        return jsonRes({ error: 'rule 不能为空' }, 400, corsHeaders)
      }
      addPersistentPermissionRule(body.bucket, body.rule, homeDir)
      return jsonRes(buildSnapshot(homeDir), 200, corsHeaders)
    }

    if (url.pathname === '/api/permissions/rules/remove' && req.method === 'POST') {
      const body = (await req.json()) as { bucket?: string; rule?: string }
      if (body?.bucket !== 'allow' && body?.bucket !== 'deny' && body?.bucket !== 'ask') {
        return jsonRes({ error: 'bucket 必须为 allow / deny / ask' }, 400, corsHeaders)
      }
      if (typeof body.rule !== 'string' || !body.rule.trim()) {
        return jsonRes({ error: 'rule 不能为空' }, 400, corsHeaders)
      }
      removePersistentPermissionRule(body.bucket, body.rule, homeDir)
      return jsonRes(buildSnapshot(homeDir), 200, corsHeaders)
    }

    return jsonRes({ error: 'not found' }, 404, corsHeaders)
  } catch (err) {
    return jsonRes({ error: (err as Error).message || '处理权限规则请求失败' }, 400, corsHeaders)
  }
}
