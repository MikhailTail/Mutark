/**
 * Runtime Server 入口 —— Bun.serve 承载 HTTP REST + 一条 WS 网关
 *
 * 端点边界（参考 cc-haha 的 src/server/index.ts 思想）：
 *   GET  /health            启动探针（免鉴权）
 *   POST /api/sessions      创建会话
 *   GET  /api/sessions      列出会话
 *   WS   /ws/:sessionId     桌面客户端连接（内容 + 编排事件）
 *
 * 鉴权：本地回环地址（127.0.0.1）+ 启动时下发的 token。
 * 凭证来自 Authorization: Bearer、mutark_token cookie 或 ?token= 查询参数；
 * 未设置 MUTARK_TOKEN 时不鉴权（仅供开发调试直接启动 runtime 使用）。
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
import { handleComputerUseHttp } from './computerApi.js'
import { handleBrowserUseHttp } from './browserApi.js'
import { handleMcpHttp } from './mcpApi.js'
import { handleStorageHttp } from './storageApi.js'
import { handleRuntimeSettingsHttp } from './runtimeSettingsApi.js'
import { applyProxyEnv } from '../persist/runtimeSettings.js'
import { handleMemoryHttp } from './memoryApi.js'
import { handleScheduledTasksHttp } from './scheduledApi.js'
import { ScheduledTaskService } from '../scheduled/store.js'
import { handleVoiceHttp } from './voiceApi.js'
import { VoiceService } from '../voice/service.js'
import { handlePromptOptimizeHttp } from './promptOptimizeApi.js'
import { mkdirSync } from 'node:fs'
import { homedir } from 'node:os'
import { extname, join } from 'node:path'
import { timingSafeEqual } from 'node:crypto'
import { stat } from 'node:fs/promises'

const PORT = Number(process.env.MUTARK_PORT ?? 0)
const HOST = process.env.MUTARK_HOST ?? '127.0.0.1'

/**
 * 本地鉴权 token（Electron 启动时生成，经 MUTARK_TOKEN 传入）。
 * 未设置时不鉴权——仅用于开发调试直接 `bun run runtime` 的场景；
 * 桌面应用始终设置，因此打包态必然受保护。
 */
const AUTH_TOKEN = process.env.MUTARK_TOKEN ?? ''

/** CORS 允许的 origin 白名单（逗号分隔）；打包态渲染进程是 file://，origin 为 "null" */
const ALLOWED_ORIGINS = new Set(
  (process.env.MUTARK_ALLOWED_ORIGINS ?? 'null').split(',').map(s => s.trim()).filter(Boolean),
)

const manager = new SessionManager()
const scheduledService = new ScheduledTaskService(manager)
scheduledService.start()
const voiceService = new VoiceService()

/** 常量时间比较，避免按字节提前返回泄露 token 前缀 */
function tokenMatches(presented: string, expected: string): boolean {
  if (!expected) return true
  const a = Buffer.from(presented)
  const b = Buffer.from(expected)
  if (a.length !== b.length) {
    timingSafeEqual(b, b)
    return false
  }
  return timingSafeEqual(a, b)
}

/** 从 cookie / Authorization 头 / ?token= 查询参数取凭证（后者仅给 <img>/<iframe> 这类无法带请求头的场景） */
function presentedToken(req: Request, url: URL): string {
  const header = req.headers.get('authorization') ?? ''
  const bearer = header.match(/^Bearer (.+)$/i)?.[1]
  if (bearer) return bearer
  const cookie = (req.headers.get('cookie') ?? '')
    .split(';')
    .map(s => s.trim())
    .find(s => s.startsWith('mutark_token='))
  if (cookie) return decodeURIComponent(cookie.slice('mutark_token='.length))
  return url.searchParams.get('token') ?? ''
}

interface WsData {
  sessionId: string
  replayBuffer?: MutarkEvent[]
  lastSeq: Seq
}

function isValidSessionId(id: string): boolean {
  return /^[a-zA-Z0-9_-]{1,128}$/.test(id)
}

function serverOptions(authToken: string, allowedOrigins: Set<string>, mgr: SessionManager) {
  return {
  hostname: HOST,
  port: PORT,
  async fetch(req: Request, srv: Bun.Server<WsData>) {
    const url = new URL(req.url)

    // CORS：只放行白名单 origin（dev 为 Vite 地址，打包态 file:// 的 origin 是 "null"）。
    // 不再回显任意 Origin——本机其他网页不应能跨域读取 runtime 响应。
    const origin = req.headers.get('origin')
    const corsHeaders: Record<string, string> = {
      'Access-Control-Allow-Methods': 'GET, POST, PATCH, DELETE, OPTIONS',
      'Access-Control-Allow-Headers': 'content-type, authorization',
      'Access-Control-Allow-Credentials': 'true',
      'Access-Control-Max-Age': '86400',
      Vary: 'Origin',
    }
    if (origin && ALLOWED_ORIGINS.has(origin)) corsHeaders['Access-Control-Allow-Origin'] = origin

    // 预检请求
    if (req.method === 'OPTIONS') {
      return new Response(null, { status: 204, headers: corsHeaders })
    }

    // --- health（免鉴权，仅启动探针） ---
    if (url.pathname === '/health') {
      return new Response(JSON.stringify({ ok: true }), {
        headers: { 'content-type': 'application/json', ...corsHeaders },
      })
    }

    // 其余端点都要求凭证：Bearer 头、mutark_token cookie 或 ?token= 查询参数
    if (authToken && !tokenMatches(presentedToken(req, url), authToken)) {
      return new Response(JSON.stringify({ error: 'unauthorized' }), {
        status: 401,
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

    // --- 流式文件上传（供大文件/二进制附件，避免 base64 撑爆 WebSocket 与内存） ---
    if (url.pathname === '/api/uploads' && req.method === 'POST') {
      try {
        const sid = url.searchParams.get('sessionId') || 'common'
        const safeSid = sid.replace(/[^a-zA-Z0-9_-]/g, '_').slice(0, 64) || 'common'
        const rawName = url.searchParams.get('name') || 'attachment'
        const safeName = rawName.replace(/[<>:"/\\|?*\x00-\x1f]/g, '_').slice(0, 120) || 'attachment'
        const mimeType = url.searchParams.get('mimeType') || req.headers.get('content-type') || 'application/octet-stream'
        const dir = join(homedir(), '.mutark', 'uploads', safeSid)
        mkdirSync(dir, { recursive: true })
        const filePath = join(dir, `${Date.now()}-${safeName}`)
        const written = await Bun.write(filePath, req)
        return json({ ok: true, path: filePath, name: rawName, size: written, mimeType }, 200, corsHeaders)
      } catch (err) {
        return json({ ok: false, error: (err as Error).message }, 500, corsHeaders)
      }
    }

    // --- 创建会话 ---
    if (url.pathname === '/api/sessions' && req.method === 'POST') {
      return handleCreateSession(req, corsHeaders)
    }

    // --- 列出会话 ---
    if (url.pathname === '/api/sessions' && req.method === 'GET') {
      return json(mgr.listVisibleSessions(), 200, corsHeaders)
    }

    // --- 恢复历史会话 ---
    const restoreMatch = url.pathname.match(/^\/api\/sessions\/([^/]+)\/restore$/)
    if (restoreMatch && req.method === 'POST') {
      const ok = await mgr.restoreSession(restoreMatch[1]!)
      return json({ ok, sessionId: restoreMatch[1] }, ok ? 200 : 404, corsHeaders)
    }

    // --- Fork 会话（支持主会话按轮次、跨项目 cwd、子 Agent agentId 派生） ---
    const forkMatch = url.pathname.match(/^\/api\/sessions\/([^/]+)\/fork$/)
    if (forkMatch && req.method === 'POST') {
      try {
        const body = (await req.json().catch(() => ({}))) as {
          title?: string
          cwd?: string
          agentId?: string
          upToTurn?: { kind: 'user' | 'assistant'; userIndex: number }
        }
        const result = await mgr.forkSession(decodeURIComponent(forkMatch[1]!), body)
        return json({ ok: true, ...result }, 200, corsHeaders)
      } catch (err) {
        return json({ ok: false, error: (err as Error).message }, 400, corsHeaders)
      }
    }

    // --- 导出会话 Markdown ---
    const exportMatch = url.pathname.match(/^\/api\/sessions\/([^/]+)\/export$/)
    if (exportMatch && req.method === 'GET') {
      const md = await mgr.exportSessionMarkdown(exportMatch[1]!)
      return json({ markdown: md }, 200, corsHeaders)
    }

    // --- 更新会话元信息（标题等） ---
    const metaMatch = url.pathname.match(/^\/api\/sessions\/([^/]+)$/)
    if (metaMatch && req.method === 'DELETE') {
      await mgr.deleteSession(metaMatch[1]!)
      return json({ ok: true }, 200, corsHeaders)
    }
    if (metaMatch && (req.method === 'PATCH' || req.method === 'POST')) {
      try {
        const body = (await req.json()) as { title?: string; messageCount?: number }
        mgr.getIndexDb().updateSessionMeta(metaMatch[1]!, body)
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
      return handleFsRaw(url, corsHeaders)
    }

    // --- 轨迹 ---
    if (url.pathname === '/api/trajectory' && req.method === 'GET') {
      return handleTrajectory(url, corsHeaders)
    }

    // --- 技能 REST（列表/详情/启停） ---
    const skillRes = await handleSkillsHttp(req, url, mgr, corsHeaders)
    if (skillRes) return skillRes

    // --- 插件 / 连接器 REST（列表/安装/启停/卸载） ---
    const pluginRes = await handlePluginsHttp(req, url, mgr, corsHeaders)
    if (pluginRes) return pluginRes

    // --- 内置 Agent REST（列表 / 模型覆盖） ---
    const agentRes = await handleAgentsHttp(req, url, mgr, corsHeaders)
    if (agentRes) return agentRes

    // --- 操作电脑（Computer Use）REST（配置 / 测试截屏） ---
    const computerRes = await handleComputerUseHttp(req, url, corsHeaders)
    if (computerRes) return computerRes

    // --- 浏览器操控（Browser Use）REST（配置 / 测试连接 / 关闭） ---
    const browserRes = await handleBrowserUseHttp(req, url, corsHeaders)
    if (browserRes) return browserRes

    // --- MCP 服务器 REST（列表 / 增删改 / 连通性测试） ---
    const mcpRes = await handleMcpHttp(req, url, corsHeaders, mgr)
    if (mcpRes) return mcpRes
    const storageRes = await handleStorageHttp(req, url, mgr, corsHeaders)
    if (storageRes) return storageRes
    const runtimeSettingsRes = await handleRuntimeSettingsHttp(req, url, corsHeaders)
    if (runtimeSettingsRes) return runtimeSettingsRes

    // --- 记忆 REST（列表 / 新增 / 修改 / 删除） ---
    const memRes = await handleMemoryHttp(req, url, corsHeaders)
    if (memRes) return memRes

    // --- 定时任务 REST（列表 / 创建 / 编辑 / 删除 / 立即运行） ---
    const schedRes = await handleScheduledTasksHttp(req, url, scheduledService, corsHeaders)
    if (schedRes) return schedRes

    // --- 语音输入 REST（catalog / preferences / prepare / cancel / assets / transcribe） ---
    const voiceRes = await handleVoiceHttp(req, url, voiceService, corsHeaders)
    if (voiceRes) return voiceRes

    // --- 提示词优化 REST ---
    const optRes = await handlePromptOptimizeHttp(req, url, mgr, corsHeaders)
    if (optRes) return optRes

    // --- Swarm REST（快照/分页/raw/view.html/frame） ---
    if (url.pathname.startsWith('/api/swarm/')) {
      const swarmMatch = url.pathname.match(/^\/api\/swarm\/([^/]+)/)
      const sid = swarmMatch ? decodeURIComponent(swarmMatch[1]!) : ''
      if (!sid || !isValidSessionId(sid)) return new Response('invalid sessionId', { status: 400 })
      let swarm = mgr.getSwarm(sid)
      if (!swarm) {
        // 历史会话按需恢复（与 /api/sessions/:id/restore 同语义）
        await mgr.restoreSession(sid).catch(() => false)
        swarm = mgr.getSwarm(sid)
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
    maxPayloadLength: 100 * 1024 * 1024,
    open(ws: Bun.ServerWebSocket<WsData>) {
      const { sessionId } = ws.data
      // 订阅该会话的事件
      const unsub = mgr.subscribe(sessionId, event => {
        if (ws.data.replayBuffer) return void ws.data.replayBuffer.push(event)
        safeSend(ws, JSON.stringify({ kind: 'event', event }))
      })
      ;(ws as any).__unsub = unsub
      // 重连增量回放
      void replayTo(ws, mgr, ws.data.lastSeq)
    },
    async message(ws: Bun.ServerWebSocket<WsData>, raw: string | Buffer) {
      let msg: ClientMessage
      try {
        msg = JSON.parse(String(raw)) as ClientMessage
      } catch {
        return
      }
      const runner = mgr.getRunner(ws.data.sessionId)
      if (!runner) {
        safeSend(ws, JSON.stringify({ kind: 'error', message: 'session not found' }))
        return
      }

      switch (msg.type) {
        case 'ping':
          safeSend(ws, JSON.stringify({ kind: 'control', type: 'pong' }))
          break
        case 'sync':
          await replayTo(ws, mgr, msg.lastSeq)
          break
        case 'user_message': {
          const sid = ws.data.sessionId
          // 斜杠命令：/技能名 [args] → 模型拿正文，界面只显示 /名称 参数
          let text = msg.text
          let displayText: string | undefined
          let skillMeta = msg.skill
          const slash = parseSlash(text)
          if (slash) {
            const res = mgr.expandSkillCommand(sid, slash.name, slash.args)
            if ('error' in res) {
              mgr.emitNotice(sid, res.error, 'error')
              break
            }
            text = res.modelText
            displayText = res.displayText
            skillMeta = res.skill
          }
          // 首条用户消息自动作为会话标题（后端权威，重启/侧栏可见）
          const row = mgr.getIndexDb().getSession(sid)
          if (row && !row.title) {
            const title = (slash ? `/${slash.name} ${slash.args}`.trim() : text.trim().split('\n')[0] ?? '').slice(0, 40)
            if (title) mgr.getIndexDb().updateSessionMeta(sid, { title })
          }
          // 刷新活跃时间
          mgr.getIndexDb().updateSessionMeta(sid, {})
          try {
            await mgr.submitUserMessage(sid, text, msg.attachments, skillMeta, displayText, msg.id)
          } catch (err) {
            safeSend(ws, JSON.stringify({ kind: 'error', message: (err as Error).message }))
          }
          break
        }
        case 'queue_action': {
          try {
            let text = msg.text
            let displayText: string | undefined
            if (msg.action === 'edit' && typeof text === 'string') {
              const skill = runner.queueSnapshot().items.find(item => item.id === msg.id)?.skill
              if (skill) {
                const slash = parseSlash(text)
                if (slash && slash.name !== skill.name) throw new Error('编辑时请保留原技能名称')
                const expanded = mgr.expandSkillCommand(ws.data.sessionId, skill.name, slash?.args ?? text)
                if ('error' in expanded) throw new Error(expanded.error)
                text = expanded.modelText
                displayText = expanded.displayText
              }
            }
            if (!runner.queueAction(msg.action, msg.id, text, displayText)) {
              throw new Error('消息已发送、已删除或队列状态已改变')
            }
          } catch (err) {
            safeSend(ws, JSON.stringify({ kind: 'error', message: (err as Error).message }))
          }
          break
        }
        case 'agent_reply': {
          const orch = mgr.getOrchestrator(ws.data.sessionId)
          const okReply = await orch?.sendToAgent(msg.agentId, msg.text)
          if (!okReply) safeSend(ws, JSON.stringify({ kind: 'error', message: '子 agent 不存在或正在运行' }))
          break
        }
        case 'set_permission_mode':
          mgr.setPermissionMode(ws.data.sessionId, msg.mode as import('../permissions/mode.js').PermissionMode)
          break
        case 'set_model': {
          // 附带供应商时做跨供应商热切换；非法 payload 只切模型
          const p = msg.provider
          const provider =
            p && typeof p.apiKey === 'string' && (p.apiFormat === 'anthropic' || p.apiFormat === 'openai-compat') && typeof p.providerId === 'string'
              ? { providerId: p.providerId, apiFormat: p.apiFormat, baseURL: p.baseURL, apiKey: p.apiKey, defaultModel: msg.model }
              : undefined
          mgr.setModel(ws.data.sessionId, msg.model, provider)
          break
        }
        case 'set_reasoning':
          mgr.setReasoning(ws.data.sessionId, msg.level)
          break
        case 'set_context_limit':
          mgr.setContextLimit(ws.data.sessionId, msg.contextWindow)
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
          const orch = mgr.getOrchestrator(ws.data.sessionId)
          if (!orch?.stopAgent(msg.agentId)) safeSend(ws, JSON.stringify({ kind: 'error', message: 'agent 不存在' }))
          break
        }
        case 'stop_task': {
          const orch = mgr.getOrchestrator(ws.data.sessionId)
          if (!orch?.stopTask(msg.taskId)) safeSend(ws, JSON.stringify({ kind: 'error', message: '任务不存在' }))
          break
        }
        case 'plan_approve': {
          const orch = mgr.getOrchestrator(ws.data.sessionId)
          if (!orch?.approvePlan(msg.planId, msg.feedback)) safeSend(ws, JSON.stringify({ kind: 'error', message: '计划不存在或已处理' }))
          break
        }
        case 'plan_reject': {
          const orch = mgr.getOrchestrator(ws.data.sessionId)
          if (!orch?.rejectPlan(msg.planId, msg.feedback)) safeSend(ws, JSON.stringify({ kind: 'error', message: '计划不存在或已处理' }))
          break
        }
        case 'interrupt': {
          runner.interrupt()
          const orch = mgr.getOrchestrator(ws.data.sessionId)
          // 取消挂起的计划审批（否则被 await 的 SubmitTeamPlan 卡住会话），并乐观置在途 agent 为 killed
          orch?.cancelPendingPlans('用户中止')
          orch?.interruptAllAgents()
          // swarm：只中断当前协调者回合（成员照常运行；需要停全员用 swarm_stop）
          break
        }
        case 'swarm_feedback': {
          // UI 反馈只对协调者说，由它按 " @narrator user feedback:" 转达
          try {
            await mgr.submitUserMessage(ws.data.sessionId, `[用户对 Overview 的反馈] ${msg.text}`)
          } catch (err) {
            safeSend(ws, JSON.stringify({ kind: 'error', message: (err as Error).message }))
          }
          break
        }
        case 'swarm_stop':
          await mgr.stopSwarm(ws.data.sessionId)
          break
        case 'swarm_exit':
          await mgr.exitSwarm(ws.data.sessionId)
          break
        case 'swarm_member_action': {
          const res = await mgr.swarmMemberAction(ws.data.sessionId, msg.action, msg.name, msg.model)
          if (!res.ok) safeSend(ws, JSON.stringify({ kind: 'error', message: res.reason ?? '操作失败' }))
          break
        }
      }
    },
    close(ws: Bun.ServerWebSocket<WsData>) {
      ;(ws as any).__unsub?.()
    },
  },
  }
}

const server = Bun.serve<WsData>(serverOptions(AUTH_TOKEN, ALLOWED_ORIGINS, manager))

export interface RuntimeServerOptions {
  token?: string
  allowedOrigins?: string[]
  port?: number
}

/**
 * 以指定鉴权配置启动 runtime（测试用；生产入口直接读环境变量）。
 * 返回 Bun server，调用方负责 stop()。
 */
export function startServer(opts: RuntimeServerOptions = {}): ReturnType<typeof Bun.serve<WsData>> {
  applyProxyEnv()
  return Bun.serve<WsData>({
    ...serverOptions(opts.token ?? '', new Set(opts.allowedOrigins ?? []), new SessionManager()),
    hostname: HOST,
    port: opts.port ?? 0,
  })
}

async function replayTo(ws: Bun.ServerWebSocket<WsData>, manager: SessionManager, lastSeq: Seq): Promise<void> {
  const { sessionId } = ws.data
  if (ws.data.replayBuffer) return
  const buffered: MutarkEvent[] = []
  ws.data.replayBuffer = buffered
  try {
    const history = await manager.replaySince(sessionId, lastSeq)
    // 已落盘但仍在广播队列中的事件只展示一次。保留瞬态增量与定稿的相对位置。
    const firstLive = buffered.find(e => e.seq > 0)?.seq ?? Infinity
    for (const event of [...history.filter(e => e.seq < firstLive), ...buffered]) {
      if (event.seq > 0 && event.seq <= lastSeq) continue
      if (event.seq > 0) lastSeq = event.seq
      safeSend(ws, JSON.stringify({ kind: 'event', event }))
    }
  } catch {
    ws.close(1011, '回放失败')
    return
  } finally {
    ws.data.replayBuffer = undefined
  }
  // 重连快照：未决的权限请求与用户提问只存在于运行中的 runner 内存里，
  // 不在事件流中，必须在回放后补发，否则卡片会在重连/切会话后消失（表现为"提问无法使用"）。
  const runner = manager.getRunner(sessionId)
  if (runner) {
    safeSend(ws, JSON.stringify({ kind: 'event', event: {
      v: 1, sessionId, seq: 0, ts: Date.now(), type: 'queue_snapshot', payload: runner.queueSnapshot(),
    } }))
    const perms = runner.getPendingPermissionRequests()
    if (perms.length > 0) {
      safeSend(ws, JSON.stringify({ kind: 'control', type: 'permission_snapshot', requests: perms }))
    }
    const questions = runner.getPendingQuestions()
    if (questions.length > 0) {
      safeSend(ws, JSON.stringify({ kind: 'control', type: 'ask_user_snapshot', questions }))
    }
  }
  safeSend(ws, JSON.stringify({ kind: 'control', type: 'replay_done', lastSeq }))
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

async function handleFsRaw(url: URL, corsHeaders: Record<string, string>): Promise<Response> {
  const sessionId = url.searchParams.get('sessionId') ?? ''
  const cwd = manager.getSessionCwd(sessionId)
  if (!cwd) return new Response('session not found', { status: 404, headers: corsHeaders })
  const rel = url.searchParams.get('path') ?? ''
  if (!rel) return new Response('path required', { status: 400, headers: corsHeaders })
  try {
    const abs = await safeResolve(cwd, rel)
    const st = await stat(abs)
    if (!st.isFile()) return new Response('not a file', { status: 400, headers: corsHeaders })
    // 与 readFileContent 一致的上限，防止把超大文件整体读进内存
    if (st.size > 5 * 1024 * 1024) return new Response('file too large', { status: 413, headers: corsHeaders })
    const ext = extname(abs).toLowerCase()
    const buf = await Bun.file(abs).arrayBuffer()
    return new Response(buf, {
      headers: {
        'content-type': RAW_MIME[ext] ?? 'application/octet-stream',
        'cache-control': 'no-store',
        ...corsHeaders,
      },
    })
  } catch (err) {
    return new Response(`error: ${(err as Error).message}`, { status: 400, headers: corsHeaders })
  }
}

console.log(`[mutark] runtime server listening on http://${HOST}:${server.port}`)
console.log(`[mutark] health: http://${HOST}:${server.port}/health`)
