/**
 * Runtime Server 入口 —— Bun.serve 承载 HTTP REST + 一条 WS 网关
 *
 * 端点边界（参考 cc-haha 的 src/server/index.ts 思想）：
 *   GET  /health            启动探针（免鉴权）
 *   POST /api/sessions      创建会话
 *   GET  /api/sessions      列出会话
 *   WS   /ws/:sessionId     桌面客户端连接（内容 + 编排事件）
 *
 * 鉴权：本地回环地址（127.0.0.1），桌面 Renderer 使用 loopback 控制地址。
 * 局域网/H5 暴露需额外 token（P3 再加，这里先只绑回环）。
 */

import { SessionManager } from './SessionManager.js'
import type { ClientMessage, MutarkEvent, Seq } from '../shared/events.js'
import type { ProviderConfig } from '../proxy/provider.js'
import { PROVIDER_PRESETS } from '../proxy/presets.js'
import { fetchModels, testConnection, type ProbeConfig } from '../proxy/probe.js'
import { readTree, readFileContent, safeResolve } from './fsApi.js'
import { buildTrajectory } from './trajectory.js'
import { parseSlash } from '../skills/command.js'
import { handleSkillsHttp } from './skillApi.js'
import { handlePluginsHttp } from './pluginApi.js'
import { handleAgentsHttp } from './agentsApi.js'
import { handleSwarmHttp } from './swarmApi.js'
import { extname } from 'node:path'

const PORT = Number(process.env.MUTARK_PORT ?? 0)
const HOST = process.env.MUTARK_HOST ?? '127.0.0.1'

const manager = new SessionManager()

interface WsData {
  sessionId: string
  lastSeq: Seq
}

function isValidSessionId(id: string): boolean {
  return /^[a-zA-Z0-9_-]{1,128}$/.test(id)
}

const server = Bun.serve<WsData>({
  hostname: HOST,
  port: PORT,
  async fetch(req, srv) {
    const url = new URL(req.url)

    // CORS：本地 runtime 允许来自任意 origin（浏览器开发模式的 localhost / file://）
    // 这是本地回环服务，仅本机访问，放开 origin 可接受
    const corsHeaders = {
      'Access-Control-Allow-Origin': req.headers.get('origin') ?? '*',
      'Access-Control-Allow-Methods': 'GET, POST, PATCH, DELETE, OPTIONS',
      'Access-Control-Allow-Headers': 'content-type',
      'Access-Control-Max-Age': '86400',
    }

    // 预检请求
    if (req.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: corsHeaders })
    }

    // --- health ---
    if (url.pathname === '/health') {
      return new Response(JSON.stringify({ ok: true }), {
        headers: { 'content-type': 'application/json', ...corsHeaders },
      })
    }

    // --- WebSocket 升级 ---
    const wsMatch = url.pathname.match(/^\/ws\/([^/]+)$/)
    if (wsMatch) {
      const sessionId = decodeURIComponent(wsMatch[1]!)
      if (!isValidSessionId(sessionId)) return new Response('invalid sessionId', { status: 400 })
      const lastSeq = Number(url.searchParams.get('lastSeq') ?? 0)
      const ok = srv.upgrade(req, { data: { sessionId, lastSeq } })
      if (ok) return undefined
      return new Response('upgrade failed', { status: 400 })
    }

    // --- 创建会话 ---
    if (url.pathname === '/api/sessions' && req.method === 'POST') {
      return handleCreateSession(req, corsHeaders)
    }

    // --- 列出会话 ---
    if (url.pathname === '/api/sessions' && req.method === 'GET') {
      return json(manager.listVisibleSessions(), 200, corsHeaders)
    }

    // --- 恢复历史会话 ---
    const restoreMatch = url.pathname.match(/^\/api\/sessions\/([^/]+)\/restore$/)
    if (restoreMatch && req.method === 'POST') {
      const ok = await manager.restoreSession(restoreMatch[1]!)
      return json({ ok, sessionId: restoreMatch[1] }, ok ? 200 : 404, corsHeaders)
    }

    // --- 导出会话 Markdown ---
    const exportMatch = url.pathname.match(/^\/api\/sessions\/([^/]+)\/export$/)
    if (exportMatch && req.method === 'GET') {
      const md = await manager.exportSessionMarkdown(exportMatch[1]!)
      return json({ markdown: md }, 200, corsHeaders)
    }

    // --- 更新会话元信息（标题等） ---
    const metaMatch = url.pathname.match(/^\/api\/sessions\/([^/]+)$/)
    if (metaMatch && req.method === 'DELETE') {
      await manager.deleteSession(metaMatch[1]!)
      return json({ ok: true }, 200, corsHeaders)
    }
    if (metaMatch && (req.method === 'PATCH' || req.method === 'POST')) {
      try {
        const body = (await req.json()) as { title?: string; messageCount?: number }
        manager.getIndexDb().updateSessionMeta(metaMatch[1]!, body)
        return json({ ok: true }, 200, corsHeaders)
      } catch (err) {
        return json({ error: (err as Error).message }, 400, corsHeaders)
      }
    }

    // --- Provider 预设 ---
    if (url.pathname === '/api/providers/presets' && req.method === 'GET') {
      return json(PROVIDER_PRESETS, 200, corsHeaders)
    }

    // --- 拉取模型列表 ---
    if (url.pathname === '/api/providers/models' && req.method === 'POST') {
      return handleProbe(req, corsHeaders, 'models')
    }

    // --- 测试连通性 ---
    if (url.pathname === '/api/providers/test' && req.method === 'POST') {
      return handleProbe(req, corsHeaders, 'test')
    }

    // --- 文件树 ---
    if (url.pathname === '/api/fs/tree' && req.method === 'GET') {
      return handleFsTree(url, corsHeaders)
    }

    // --- 文件内容 ---
    if (url.pathname === '/api/fs/file' && req.method === 'GET') {
      return handleFsFile(url, corsHeaders)
    }

    // --- 原始文件字节（HTML 预览里加载 css/js/图片等相对资源用） ---
    if (url.pathname === '/api/fs/raw' && req.method === 'GET') {
      return handleFsRaw(url)
    }

    // --- 轨迹 ---
    if (url.pathname === '/api/trajectory' && req.method === 'GET') {
      return handleTrajectory(url, corsHeaders)
    }

    // --- 技能 REST（列表/详情/启停） ---
    const skillRes = await handleSkillsHttp(req, url, manager, corsHeaders)
    if (skillRes) return skillRes

    // --- 插件 / 连接器 REST（列表/安装/启停/卸载） ---
    const pluginRes = await handlePluginsHttp(req, url, manager, corsHeaders)
    if (pluginRes) return pluginRes

    // --- 内置 Agent REST（列表 / 模型覆盖） ---
    const agentRes = await handleAgentsHttp(req, url, manager, corsHeaders)
    if (agentRes) return agentRes

    // --- Swarm REST（快照/分页/raw/view.html/frame） ---
    if (url.pathname.startsWith('/api/swarm/')) {
      const swarmMatch = url.pathname.match(/^\/api\/swarm\/([^/]+)/)
      const sid = swarmMatch ? decodeURIComponent(swarmMatch[1]!) : ''
      if (!sid || !isValidSessionId(sid)) return new Response('invalid sessionId', { status: 400 })
      let swarm = manager.getSwarm(sid)
      if (!swarm) {
        // 历史会话按需恢复（与 /api/sessions/:id/restore 同语义）
        await manager.restoreSession(sid).catch(() => false)
        swarm = manager.getSwarm(sid)
      }
      if (!swarm) {
        return new Response(JSON.stringify({ mode: 'none', sessionId: sid }), {
          status: 200,
          headers: { 'content-type': 'application/json', ...corsHeaders },
        })
      }
      const res = await handleSwarmHttp(req, url, swarm, corsHeaders)
      if (res) return res
    }

    return new Response('not found', { status: 404, headers: corsHeaders })
  },

  websocket: {
    open(ws) {
      const { sessionId } = ws.data
      // 订阅该会话的事件
      const unsub = manager.subscribe(sessionId, event => {
        safeSend(ws, JSON.stringify({ kind: 'event', event }))
      })
      ;(ws as any).__unsub = unsub
      // 重连增量回放
      void replayTo(ws, sessionId, ws.data.lastSeq)
    },
    async message(ws, raw) {
      let msg: ClientMessage
      try {
        msg = JSON.parse(String(raw)) as ClientMessage
      } catch {
        return
      }
      const runner = manager.getRunner(ws.data.sessionId)
      if (!runner) {
        safeSend(ws, JSON.stringify({ kind: 'error', message: 'session not found' }))
        return
      }

      switch (msg.type) {
        case 'ping':
          safeSend(ws, JSON.stringify({ kind: 'control', type: 'pong' }))
          break
        case 'sync':
          await replayTo(ws, ws.data.sessionId, msg.lastSeq)
          break
        case 'user_message': {
          const sid = ws.data.sessionId
          // 斜杠命令：/技能名 [args] → 模型拿正文，界面只显示 /名称 参数
          let text = msg.text
          let displayText: string | undefined
          let skillMeta = msg.skill
          const slash = parseSlash(text)
          if (slash) {
            const res = manager.expandSkillCommand(sid, slash.name, slash.args)
            if ('error' in res) {
              manager.emitNotice(sid, res.error, 'error')
              break
            }
            text = res.modelText
            displayText = res.displayText
            skillMeta = res.skill
          }
          // 首条用户消息自动作为会话标题（后端权威，重启/侧栏可见）
          const row = manager.getIndexDb().getSession(sid)
          if (row && !row.title) {
            const title = (slash ? `/${slash.name} ${slash.args}`.trim() : text.trim().split('\n')[0] ?? '').slice(0, 40)
            if (title) manager.getIndexDb().updateSessionMeta(sid, { title })
          }
          // 刷新活跃时间
          manager.getIndexDb().updateSessionMeta(sid, {})
          try {
            // swarm 模式下允许 busy 排队；legacy 保持运行中抛错
            await manager.submitUserMessage(sid, text, msg.attachments, skillMeta, displayText)
          } catch (err) {
            safeSend(ws, JSON.stringify({ kind: 'error', message: (err as Error).message }))
          }
          break
        }
        case 'agent_reply': {
          const orch = manager.getOrchestrator(ws.data.sessionId)
          const okReply = await orch?.sendToAgent(msg.agentId, msg.text)
          if (!okReply) safeSend(ws, JSON.stringify({ kind: 'error', message: '子 agent 不存在或正在运行' }))
          break
        }
        case 'set_permission_mode':
          manager.setPermissionMode(ws.data.sessionId, msg.mode as import('../permissions/mode.js').PermissionMode)
          break
        case 'set_model': {
          // 附带供应商时做跨供应商热切换；非法 payload 只切模型
          const p = msg.provider
          const provider =
            p && typeof p.apiKey === 'string' && (p.apiFormat === 'anthropic' || p.apiFormat === 'openai-compat') && typeof p.providerId === 'string'
              ? { providerId: p.providerId, apiFormat: p.apiFormat, baseURL: p.baseURL, apiKey: p.apiKey, defaultModel: msg.model }
              : undefined
          manager.setModel(ws.data.sessionId, msg.model, provider)
          break
        }
        case 'set_reasoning':
          manager.setReasoning(ws.data.sessionId, msg.level)
          break
        case 'set_context_limit':
          manager.setContextLimit(ws.data.sessionId, msg.contextWindow)
          break
        case 'permission_response':
          runner.resolvePermission(msg.payload)
          break
        case 'ask_user_response':
          runner.resolveAskUser(msg.payload)
          break
        case 'plan_approval_response':
          runner.resolvePlanApproval(msg.payload)
          break
        case 'stop_agent': {
          const orch = manager.getOrchestrator(ws.data.sessionId)
          if (!orch?.stopAgent(msg.agentId)) safeSend(ws, JSON.stringify({ kind: 'error', message: 'agent 不存在' }))
          break
        }
        case 'stop_task': {
          const orch = manager.getOrchestrator(ws.data.sessionId)
          if (!orch?.stopTask(msg.taskId)) safeSend(ws, JSON.stringify({ kind: 'error', message: '任务不存在' }))
          break
        }
        case 'plan_approve': {
          const orch = manager.getOrchestrator(ws.data.sessionId)
          if (!orch?.approvePlan(msg.planId, msg.feedback)) safeSend(ws, JSON.stringify({ kind: 'error', message: '计划不存在或已处理' }))
          break
        }
        case 'plan_reject': {
          const orch = manager.getOrchestrator(ws.data.sessionId)
          if (!orch?.rejectPlan(msg.planId, msg.feedback)) safeSend(ws, JSON.stringify({ kind: 'error', message: '计划不存在或已处理' }))
          break
        }
        case 'interrupt': {
          runner.interrupt()
          const orch = manager.getOrchestrator(ws.data.sessionId)
          // 取消挂起的计划审批（否则被 await 的 SubmitTeamPlan 卡住会话），并乐观置在途 agent 为 killed
          orch?.cancelPendingPlans('用户中止')
          orch?.interruptAllAgents()
          // swarm：只中断当前协调者回合（成员照常运行；需要停全员用 swarm_stop）
          break
        }
        case 'swarm_feedback': {
          // UI 反馈只对协调者说，由它按 " @narrator user feedback:" 转达
          try {
            await manager.submitUserMessage(ws.data.sessionId, `[用户对 Overview 的反馈] ${msg.text}`)
          } catch (err) {
            safeSend(ws, JSON.stringify({ kind: 'error', message: (err as Error).message }))
          }
          break
        }
        case 'swarm_stop':
          await manager.stopSwarm(ws.data.sessionId)
          break
        case 'swarm_exit':
          await manager.exitSwarm(ws.data.sessionId)
          break
        case 'swarm_member_action': {
          const res = await manager.swarmMemberAction(ws.data.sessionId, msg.action, msg.name, msg.model)
          if (!res.ok) safeSend(ws, JSON.stringify({ kind: 'error', message: res.reason ?? '操作失败' }))
          break
        }
      }
    },
    close(ws) {
      ;(ws as any).__unsub?.()
    },
  },
})

async function replayTo(ws: any, sessionId: string, lastSeq: Seq): Promise<void> {
  const events: MutarkEvent[] = await manager.replaySince(sessionId, lastSeq)
  for (const event of events) {
    safeSend(ws, JSON.stringify({ kind: 'event', event }))
  }
  // 重连快照：未决的权限请求与用户提问只存在于运行中的 runner 内存里，
  // 不在事件流中，必须在回放后补发，否则卡片会在重连/切会话后消失（表现为"提问无法使用"）。
  const runner = manager.getRunner(sessionId)
  if (runner) {
    const perms = runner.getPendingPermissionRequests()
    if (perms.length > 0) {
      safeSend(ws, JSON.stringify({ kind: 'control', type: 'permission_snapshot', requests: perms }))
    }
    const questions = runner.getPendingQuestions()
    if (questions.length > 0) {
      safeSend(ws, JSON.stringify({ kind: 'control', type: 'ask_user_snapshot', questions }))
    }
  }
  safeSend(ws, JSON.stringify({ kind: 'control', type: 'replay_done', lastSeq: events.at(-1)?.seq ?? lastSeq }))
}

function safeSend(ws: any, data: string): void {
  try {
    ws.send(data)
  } catch {
    /* 连接已关闭 */
  }
}

function json(data: unknown, status = 200, extra: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'content-type': 'application/json', ...extra },
  })
}

async function handleCreateSession(
  req: Request,
  corsHeaders: Record<string, string>,
): Promise<Response> {
  try {
    const body = (await req.json()) as {
      cwd: string
      provider: ProviderConfig
      systemPrompt?: string
      model?: string
      sessionId?: string
      permissionMode?: import('../permissions/mode.js').PermissionMode
    }
    if (!body.cwd || !body.provider) {
      return json({ error: 'cwd 和 provider 必填' }, 400, corsHeaders)
    }
    if (body.sessionId !== undefined && !isValidSessionId(body.sessionId)) {
      return json({ error: 'sessionId 格式非法' }, 400, corsHeaders)
    }
    const sessionId = await manager.createSession(body)
    return json({ sessionId }, 200, corsHeaders)
  } catch (err) {
    return json({ error: (err as Error).message }, 500, corsHeaders)
  }
}

/** 拉取模型 / 测试连通性 */
async function handleProbe(
  req: Request,
  corsHeaders: Record<string, string>,
  action: 'models' | 'test',
): Promise<Response> {
  try {
    const body = (await req.json()) as {
      apiFormat: 'anthropic' | 'openai-compat'
      baseURL?: string
      apiKey: string
      model?: string
    }
    const cfg: ProbeConfig = {
      apiFormat: body.apiFormat ?? 'anthropic',
      baseURL: body.baseURL,
      apiKey: body.apiKey ?? '',
      model: body.model,
    }
    // 30 秒超时
    const ac = new AbortController()
    const timer = setTimeout(() => ac.abort(), 30_000)
    try {
      if (action === 'models') {
        const result = await fetchModels(cfg, ac.signal)
        return json(result, 200, corsHeaders)
      }
      const result = await testConnection(cfg, ac.signal)
      return json(result, 200, corsHeaders)
    } finally {
      clearTimeout(timer)
    }
  } catch (err) {
    return json({ ok: false, error: (err as Error).message }, 200, corsHeaders)
  }
}

/** 轨迹：?sessionId=xxx */
async function handleTrajectory(url: URL, corsHeaders: Record<string, string>): Promise<Response> {
  const sessionId = url.searchParams.get('sessionId') ?? ''
  if (!manager.getRunner(sessionId)) return json({ error: '会话不存在' }, 404, corsHeaders)
  try {
    const events = await manager.replaySince(sessionId, 0)
    const data = buildTrajectory(events)
    return json(data, 200, corsHeaders)
  } catch (err) {
    return json({ error: (err as Error).message }, 500, corsHeaders)
  }
}

/** 文件树：?sessionId=xxx&path=.&depth=2 */
async function handleFsTree(url: URL, corsHeaders: Record<string, string>): Promise<Response> {
  const sessionId = url.searchParams.get('sessionId') ?? ''
  const cwd = manager.getSessionCwd(sessionId)
  if (!cwd) return json({ error: '会话不存在' }, 404, corsHeaders)
  const rel = url.searchParams.get('path') ?? '.'
  const depth = Number(url.searchParams.get('depth') ?? 2)
  try {
    const tree = await readTree(cwd, rel, Number.isFinite(depth) ? depth : 2)
    return json({ tree }, 200, corsHeaders)
  } catch (err) {
    return json({ error: (err as Error).message }, 400, corsHeaders)
  }
}

/** 文件内容：?sessionId=xxx&path=src/a.ts */
async function handleFsFile(url: URL, corsHeaders: Record<string, string>): Promise<Response> {
  const sessionId = url.searchParams.get('sessionId') ?? ''
  const cwd = manager.getSessionCwd(sessionId)
  if (!cwd) return json({ error: '会话不存在' }, 404, corsHeaders)
  const rel = url.searchParams.get('path') ?? ''
  if (!rel) return json({ error: 'path 必填' }, 400, corsHeaders)
  try {
    const content = await readFileContent(cwd, rel)
    return json(content, 200, corsHeaders)
  } catch (err) {
    return json({ error: (err as Error).message }, 400, corsHeaders)
  }
}

/** 原始文件：按真实 MIME 返回字节（HTML 预览加载相对资源用） */
const RAW_MIME: Record<string, string> = {
  '.html': 'text/html; charset=utf-8', '.htm': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8', '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml', '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
  '.gif': 'image/gif', '.webp': 'image/webp', '.ico': 'image/x-icon',
  '.woff': 'font/woff', '.woff2': 'font/woff2', '.ttf': 'font/ttf',
}

async function handleFsRaw(url: URL): Promise<Response> {
  const sessionId = url.searchParams.get('sessionId') ?? ''
  const cwd = manager.getSessionCwd(sessionId)
  if (!cwd) return new Response('session not found', { status: 404 })
  const rel = url.searchParams.get('path') ?? ''
  if (!rel) return new Response('path required', { status: 400 })
  try {
    const abs = await safeResolve(cwd, rel)
    const ext = extname(abs).toLowerCase()
    const buf = await Bun.file(abs).arrayBuffer()
    return new Response(buf, {
      headers: {
        'content-type': RAW_MIME[ext] ?? 'application/octet-stream',
        'cache-control': 'no-store',
        'access-control-allow-origin': '*',
      },
    })
  } catch (err) {
    return new Response(`error: ${(err as Error).message}`, { status: 400 })
  }
}

console.log(`[mutark] runtime server listening on http://${HOST}:${server.port}`)
console.log(`[mutark] health: http://${HOST}:${server.port}/health`)
