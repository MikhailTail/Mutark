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
import { isPermissionMode } from '../permissions/mode.js'
import type { ProviderConfig } from '../proxy/provider.js'
import { PROVIDER_PRESETS } from '../proxy/presets.js'
import { fetchModels, testConnection, type ProbeConfig } from '../proxy/probe.js'
import { readTree, readFileContent, safeResolve, searchFiles, browseDirectory } from './fsApi.js'
import { buildTrajectory } from './trajectory.js'
import { parseSlash } from '../skills/command.js'
import { handleSkillsHttp } from './skillApi.js'
import { handlePluginsHttp } from './pluginApi.js'
import { handleAgentsHttp } from './agentsApi.js'
import { handleSwarmHttp } from './swarmApi.js'
import { handleComputerUseHttp } from './computerApi.js'
import { handleBrowserUseHttp } from './browserApi.js'
import { closeManagedBrowser } from '../browser/controller.js'
import { handleMcpHttp } from './mcpApi.js'
import { handleStorageHttp } from './storageApi.js'
import { handleRuntimeSettingsHttp } from './runtimeSettingsApi.js'
import { applyProxyEnv } from '../persist/runtimeSettings.js'
import { getPublicProviderCatalog, resolveProviderByCardId, syncProviderCatalog } from '../persist/providerCatalog.js'
import { H5AccessService } from '../persist/h5Access.js'
import { LanAccessServer } from './lanAccessServer.js'
import { handleH5AccessHttp } from './h5AccessApi.js'
import { PublicAccessServer, isPublicAccessControlPath } from './publicAccess.js'
import {
  resolveRemoteAccessProxy,
  verifyRemoteAccessGateway,
  verifyRemoteAccessGatewayDetailed,
} from './remoteAccessConnectivity.js'
import { createResumableSocketHandler, parseResumeRequest, type ResumableSocketData, type SocketLike } from './resumableStreams.js'
import { handleMemoryHttp } from './memoryApi.js'
import { handleScheduledTasksHttp } from './scheduledApi.js'
import { ScheduledTaskService } from '../scheduled/store.js'
import { handleVoiceHttp } from './voiceApi.js'
import { VoiceService } from '../voice/service.js'
import { handlePromptOptimizeHttp } from './promptOptimizeApi.js'
import { ImConfigStore } from '../im/configStore.js'
import { ImAdapterSupervisor } from '../im/supervisor.js'
import { handleImAdaptersHttp } from './imAdaptersApi.js'
import { DiagnosticsService } from '../diagnostics/service.js'
import { handleDiagnosticsHttp } from './diagnosticsApi.js'
import { handlePermissionRulesHttp } from './permissionRulesApi.js'
import { parseImAdapterArg, runImAdapterWorker } from '../im/workerEntry.js'
import { isCliInvocation } from '../../cli/args.js'
import { createWriteStream, mkdirSync, rmSync } from 'node:fs'
import { homedir } from 'node:os'
import { extname, join } from 'node:path'
import { randomBytes, timingSafeEqual } from 'node:crypto'
import { stat } from 'node:fs/promises'

const PORT = Number(process.env.MUTARK_PORT ?? 0)
const HOST = process.env.MUTARK_HOST ?? '127.0.0.1'

/**
 * 本地鉴权 token（Electron 启动时生成，经 MUTARK_TOKEN 传入）。
 * 未设置时不鉴权——仅用于开发调试直接 `bun run runtime` 的场景；
 * 桌面应用始终设置，因此打包态必然受保护。
 */
const AUTH_TOKEN = process.env.MUTARK_TOKEN ?? ''
// 立即从 process.env 清除，避免被 Bash / MCP / 语音 / 桌面 / 浏览器等子进程继承
delete process.env.MUTARK_TOKEN

declare const __MUTARK_COMPILED_RUNTIME__: boolean | undefined
/** 由 scripts/build-runtime.ts 编译期注入：在单文件可执行产物中为 true，源码导入/测试时为 false */
const IS_COMPILED_RUNTIME = typeof __MUTARK_COMPILED_RUNTIME__ !== 'undefined' && __MUTARK_COMPILED_RUNTIME__ === true

/** 打包态/显式开启强制鉴权时，若缺失 MUTARK_TOKEN 则 fail-closed 拒绝启动 */
export function isCompiledRuntimeFailClosed(
  token: string,
  env: Record<string, string | undefined> = process.env,
  compiled = IS_COMPILED_RUNTIME,
): boolean {
  const requireAuth = compiled || env.MUTARK_COMPILED_RUNTIME === '1' || env.MUTARK_REQUIRE_AUTH === '1'
  return requireAuth && !token && env.MUTARK_ALLOW_INSECURE_DEV !== '1'
}

const FAIL_CLOSED_AUTH = isCompiledRuntimeFailClosed(AUTH_TOKEN, process.env)

/** 安全解码 URL 路径段，畸形 % 序列返回 null 而非抛 URIError 500 */
function safeDecodeParam(raw: string): string | null {
  try {
    return decodeURIComponent(raw)
  } catch {
    return null
  }
}

/** 规范化允许的 CORS/WS Origin 白名单，严禁放入不透明源 "null" */
function normalizeAllowedOrigins(origins: Iterable<string>): Set<string> {
  const out = new Set<string>()
  for (const raw of origins) {
    const trimmed = raw.trim()
    if (!trimmed || trimmed.toLowerCase() === 'null') continue
    out.add(trimmed)
  }
  return out
}

/** CORS / WS 允许的 origin 白名单（逗号分隔）；Electron 打包态使用 mutark://app，绝不放行 "null" */
const ALLOWED_ORIGINS = normalizeAllowedOrigins(
  (process.env.MUTARK_ALLOWED_ORIGINS ?? 'mutark://app').split(','),
)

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
  if (cookie) {
    const decoded = safeDecodeParam(cookie.slice('mutark_token='.length))
    if (decoded !== null) return decoded
  }
  return url.searchParams.get('token') ?? ''
}

interface WsData extends ResumableSocketData {
  sessionId: string
  replayBuffer?: MutarkEvent[]
  lastSeq: Seq
  accessKind?: 'local-desktop' | 'lan-h5' | 'remote-gateway'
}

type BusinessAccessContext = {
  accessKind: 'local-desktop' | 'lan-h5' | 'remote-gateway'
  remoteDeviceId?: string
}

function isValidSessionId(id: string): boolean {
  return /^[a-zA-Z0-9_-]{1,128}$/.test(id)
}

const PREVIEW_TOKEN_TTL_MS = 15 * 60_000
const MAX_PREVIEW_TOKENS = 256
const MAX_UPLOAD_BYTES = 50 * 1024 * 1024

interface BuiltRuntimeContext {
  options: ReturnType<typeof buildServerOptionsInner>
  h5Access: H5AccessService
  lanServer: LanAccessServer
  publicAccess: PublicAccessServer
  imConfigStore: ImConfigStore
  imSupervisor: ImAdapterSupervisor
  diagnostics: DiagnosticsService
  setServerBaseUrl: (url: string) => void
}

function serverOptions(
  authToken: string,
  rawAllowedOrigins: Set<string>,
  mgr: SessionManager,
  sched: ScheduledTaskService,
  voice: VoiceService,
  extra?: { h5HomeDir?: string; publicAccessStorePath?: string; staticDistDir?: string; diagnostics?: DiagnosticsService },
) {
  return buildRuntimeContext(authToken, rawAllowedOrigins, mgr, sched, voice, extra).options
}

function buildRuntimeContext(
  authToken: string,
  rawAllowedOrigins: Set<string>,
  mgr: SessionManager,
  sched: ScheduledTaskService,
  voice: VoiceService,
  extra?: { h5HomeDir?: string; publicAccessStorePath?: string; staticDistDir?: string; diagnostics?: DiagnosticsService },
): BuiltRuntimeContext {
  const allowedOrigins = normalizeAllowedOrigins(rawAllowedOrigins)
  /** 单会话只读 /api/fs/raw 预览子令牌（绝不暴露主 AUTH_TOKEN 给不可信 HTML 预览） */
  const previewTokens = new Map<string, { sessionId: string; expiresAt: number }>()

  const prunePreviewTokens = (now: number) => {
    for (const [k, v] of previewTokens) {
      if (v.expiresAt <= now) previewTokens.delete(k)
    }
  }

  const issuePreviewToken = (sessionId: string): { token: string; expiresAt: number } => {
    const now = Date.now()
    prunePreviewTokens(now)
    while (previewTokens.size >= MAX_PREVIEW_TOKENS) {
      const oldest = previewTokens.keys().next().value
      if (oldest === undefined) break
      previewTokens.delete(oldest)
    }
    const token = randomBytes(32).toString('hex')
    const expiresAt = now + PREVIEW_TOKEN_TTL_MS
    previewTokens.set(token, { sessionId, expiresAt })
    return { token, expiresAt }
  }

  const verifyPreviewToken = (presented: string, sessionId: string): boolean => {
    if (!presented || !sessionId) return false
    const now = Date.now()
    prunePreviewTokens(now)
    let matched = false
    for (const [expected, entry] of previewTokens) {
      if (tokenMatches(presented, expected) && entry.sessionId === sessionId && entry.expiresAt > now) {
        matched = true
      }
    }
    return matched
  }

  /** 核心业务 WS 处理器，外层包裹可续传流管理（桌面不带 ?stream= 零开销透传，手机带 ?stream= 启用 3 分钟无感续传） */
  const coreWs = {
    open(ws: SocketLike<WsData>) {
      const { sessionId } = ws.data
      const unsub = mgr.subscribe(sessionId, event => {
        if (ws.data.replayBuffer) return void ws.data.replayBuffer.push(event)
        safeSend(ws, JSON.stringify({ kind: 'event', event }))
      })
      ;(ws as any).__unsub = unsub
      const startReplay = () => void replayTo(ws, mgr, ws.data.lastSeq)
      if (!mgr.getRunner(sessionId)) {
        void mgr.restoreSession(sessionId).catch(() => false).finally(startReplay)
      } else {
        startReplay()
      }
    },
    async message(ws: SocketLike<WsData>, raw: string | Buffer) {
      let msg: ClientMessage
      try {
        msg = JSON.parse(String(raw)) as ClientMessage
      } catch {
        return
      }
      if (msg.type === 'ping') {
        safeSend(ws, JSON.stringify({ kind: 'control', type: 'pong' }))
        return
      }
      let runner = mgr.getRunner(ws.data.sessionId)
      if (!runner) {
        await mgr.restoreSession(ws.data.sessionId).catch(() => false)
        runner = mgr.getRunner(ws.data.sessionId)
      }
      if (!runner) {
        safeSend(ws, JSON.stringify({ kind: 'error', message: 'session not found' }))
        return
      }

      switch (msg.type) {
        case 'sync':
          await replayTo(ws, mgr, msg.lastSeq)
          break
        case 'user_message': {
          const sid = ws.data.sessionId
          let text = msg.text
          let displayText: string | undefined
          let skillMeta = msg.skill
          const slash = parseSlash(text)
          if (slash && slash.name.toLowerCase() === 'swarm') {
            const goal = slash.args.trim()
            const row = mgr.getIndexDb().getSession(sid)
            if (row && !row.title) {
              const title = (`Swarm: ${goal || '协作群'}`).slice(0, 40)
              mgr.getIndexDb().updateSessionMeta(sid, { title })
            }
            mgr.getIndexDb().updateSessionMeta(sid, {})
            const started = await mgr.startSwarm(sid, { goal: goal || undefined })
            if (!started.ok) {
              mgr.emitNotice(sid, started.reason ?? '启动 Swarm 失败', 'error')
            } else if (!goal) {
              mgr.emitNotice(sid, `已进入 Swarm「${started.title ?? 'Swarm'}」模式，请直接发送协作目标。`, 'info')
            }
            break
          }
          if (slash && slash.name.toLowerCase() === 'plan') {
            mgr.setPermissionMode(sid, 'plan')
            mgr.broadcast(sid, {
              v: 1,
              sessionId: sid,
              seq: 0,
              ts: Date.now(),
              type: 'permission_mode_changed',
              payload: { mode: 'plan' },
            })
            const task = slash.args.trim()
            if (!task) {
              mgr.emitNotice(sid, '已切换到计划模式（只读调研，方案需你审批后再执行）。', 'info')
              break
            }
            const expanded = await mgr.expandInlineMentions(sid, task)
            text = expanded.modelText
            displayText = `/plan ${task}`
          } else if (slash && slash.name.toLowerCase() === 'compact') {
            const res = await mgr.compactSession(sid)
            mgr.emitNotice(
              sid,
              res.ok
                ? `上下文已压缩（节省约 ${res.savedChars ?? 0} 字符，摘要 ${res.summaryChars ?? 0} 字符）。`
                : `无法压缩上下文：${res.reason ?? '未知原因'}`,
              res.ok ? 'info' : 'error',
            )
            break
          } else if (slash && slash.name.toLowerCase() === 'agents') {
            const agents = mgr.listAgents()
            const lines = agents.map(
              a => `• @${a.agentType}（${a.readOnly ? '只读' : '可写'} · 模型：${a.modelOverride ?? '继承会话'}）— ${a.whenToUse}`,
            )
            mgr.emitNotice(sid, `可用内置子代理（对话中可用 @类型 指定偏好，或由主模型按需并行派发）：\n${lines.join('\n')}`, 'info')
            break
          } else if (slash) {
            const res = mgr.expandSkillCommand(sid, slash.name, slash.args)
            if ('error' in res) {
              mgr.emitNotice(sid, res.error, 'error')
              break
            }
            const mentionArgs = slash.args ? await mgr.expandInlineMentions(sid, slash.args) : null
            const extraBlocks =
              mentionArgs && mentionArgs.modelText.length > slash.args.length
                ? mentionArgs.modelText.slice(slash.args.length)
                : ''
            text = res.modelText + extraBlocks
            displayText = res.displayText
            skillMeta = res.skill
          } else {
            const expanded = await mgr.expandInlineMentions(sid, text)
            text = expanded.modelText
            if (expanded.displayText) displayText = expanded.displayText
          }
          const row = mgr.getIndexDb().getSession(sid)
          if (row && !row.title) {
            const title = (slash ? `/${slash.name} ${slash.args}`.trim() : text.trim().split('\n')[0] ?? '').slice(0, 40)
            if (title) mgr.getIndexDb().updateSessionMeta(sid, { title })
          }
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
          if (!isPermissionMode(msg.mode)) {
            safeSend(ws, JSON.stringify({ kind: 'error', message: `无效的权限模式: ${String(msg.mode)}` }))
            break
          }
          mgr.setPermissionMode(ws.data.sessionId, msg.mode)
          break
        case 'set_model': {
          const p = msg.provider
          let provider: ProviderConfig | undefined =
            p &&
            (p.apiFormat === 'anthropic' || p.apiFormat === 'openai-compat') &&
            typeof p.providerId === 'string' &&
            (ws.data.accessKind === 'local-desktop' || !ws.data.accessKind)
              ? {
                  providerId: p.providerId,
                  apiFormat: p.apiFormat,
                  baseURL: typeof p.baseURL === 'string' ? p.baseURL : undefined,
                  apiKey: typeof p.apiKey === 'string' ? p.apiKey : '',
                  defaultModel: msg.model,
                }
              : undefined
          // 手机端/远端免密钥热切模型：按 providerCardId 在服务端查表注入真实 API Key
          if (!provider && typeof msg.providerCardId === 'string' && msg.providerCardId.trim()) {
            provider = resolveProviderByCardId(msg.providerCardId.trim(), msg.model, extra?.h5HomeDir) ?? undefined
          }
          const ok = mgr.setModel(ws.data.sessionId, msg.model, provider)
          if (!ok) {
            safeSend(ws, JSON.stringify({ kind: 'error', message: `切换模型「${msg.model}」失败：请检查供应商配置或会话状态` }))
          }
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
          orch?.cancelPendingPlans('用户中止')
          orch?.interruptAllAgents()
          break
        }
        case 'swarm_start': {
          const started = await mgr.startSwarm(ws.data.sessionId, { goal: msg.goal, title: msg.title })
          if (!started.ok) safeSend(ws, JSON.stringify({ kind: 'error', message: started.reason ?? '启动 Swarm 失败' }))
          break
        }
        case 'swarm_feedback': {
          try {
            await mgr.submitUserMessage(ws.data.sessionId, `[用户对 Swarm 的指令/反馈] ${msg.text}`)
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
          const res = await mgr.swarmMemberAction(ws.data.sessionId, msg.action, msg.name, {
            model: msg.model,
            force: msg.force,
            message: msg.message,
          })
          if (!res.ok) safeSend(ws, JSON.stringify({ kind: 'error', message: res.reason ?? '操作失败' }))
          break
        }
      }
    },
    close(ws: SocketLike<WsData>) {
      ;(ws as any).__unsub?.()
    },
  }

  const sessionSockets = createResumableSocketHandler<WsData>(coreWs)

  const handleBusinessRequest = async (
    req: Request,
    url: URL,
    corsHeaders: Record<string, string>,
    ctx: BusinessAccessContext,
    previewAuthOk = false,
  ): Promise<Response> => {
    // --- 流式文件上传（供大文件/二进制附件，限制单文件 50 MB 防磁盘耗尽 DoS） ---
    if (url.pathname === '/api/uploads' && req.method === 'POST') {
      const declaredLen = Number(req.headers.get('content-length'))
      if (Number.isFinite(declaredLen) && declaredLen > MAX_UPLOAD_BYTES) {
        return json({ ok: false, error: `上传文件超过 ${Math.round(MAX_UPLOAD_BYTES / (1024 * 1024))} MB 上限` }, 413, corsHeaders)
      }
      const sid = url.searchParams.get('sessionId') || 'common'
      const safeSid = sid.replace(/[^a-zA-Z0-9_-]/g, '_').slice(0, 64) || 'common'
      const rawName = url.searchParams.get('name') || 'attachment'
      const safeName = rawName.replace(/[<>:"/\\|?*\x00-\x1f]/g, '_').slice(0, 120) || 'attachment'
      const mimeType = url.searchParams.get('mimeType') || req.headers.get('content-type') || 'application/octet-stream'
      const dir = join(homedir(), '.mutark', 'uploads', safeSid)
      mkdirSync(dir, { recursive: true })
      const filePath = join(dir, `${Date.now()}-${safeName}`)
      let written = 0
      let tooLarge = false
      const ws = createWriteStream(filePath)
      try {
        if (req.body) {
          const reader = req.body.getReader()
          try {
            for (;;) {
              const { done, value } = await reader.read()
              if (done) break
              if (!value) continue
              written += value.byteLength
              if (written > MAX_UPLOAD_BYTES) {
                tooLarge = true
                await reader.cancel().catch(() => {})
                break
              }
              if (!ws.write(value)) {
                await new Promise<void>((resDrain, rejDrain) => {
                  const onDrain = () => {
                    ws.off('error', onErr)
                    resDrain()
                  }
                  const onErr = (e: Error) => {
                    ws.off('drain', onDrain)
                    rejDrain(e)
                  }
                  ws.once('drain', onDrain)
                  ws.once('error', onErr)
                })
              }
            }
          } finally {
            reader.releaseLock()
          }
        }
        await new Promise<void>((resEnd, rejEnd) => {
          ws.end(() => resEnd())
          ws.once('error', rejEnd)
        })
        if (tooLarge) {
          try { rmSync(filePath, { force: true }) } catch { /* ignore */ }
          return json({ ok: false, error: `上传文件超过 ${Math.round(MAX_UPLOAD_BYTES / (1024 * 1024))} MB 上限` }, 413, corsHeaders)
        }
        return json({ ok: true, path: filePath, name: rawName, size: written, mimeType }, 200, corsHeaders)
      } catch (err) {
        ws.destroy()
        try { rmSync(filePath, { force: true }) } catch { /* ignore */ }
        return json({ ok: false, error: (err as Error).message }, 500, corsHeaders)
      }
    }

    // --- 创建会话（支持手机端传 providerCardId，由服务端本地解析真实 API Key） ---
    if (url.pathname === '/api/sessions' && req.method === 'POST') {
      return handleCreateSession(req, corsHeaders, mgr, extra?.h5HomeDir)
    }

    // --- 列出会话 ---
    if (url.pathname === '/api/sessions' && req.method === 'GET') {
      return json(mgr.listVisibleSessions(), 200, corsHeaders)
    }

    // --- 会话实时活性聚合（供手机端首页「等你决定 / 进行中 / 最近」分组） ---
    if (url.pathname === '/api/sessions/activity' && req.method === 'GET') {
      return json({ items: mgr.getSessionsActivity(), serverTime: Date.now() }, 200, corsHeaders)
    }

    // --- 最近项目列表（供 IM `/projects` 指令使用） ---
    if (url.pathname === '/api/sessions/recent-projects' && req.method === 'GET') {
      return json({ projects: mgr.getRecentProjects() }, 200, corsHeaders)
    }

    // --- 恢复历史会话 ---
    const restoreMatch = url.pathname.match(/^\/api\/sessions\/([^/]+)\/restore$/)
    if (restoreMatch && req.method === 'POST') {
      const ok = await mgr.restoreSession(restoreMatch[1]!)
      return json({ ok, sessionId: restoreMatch[1] }, ok ? 200 : 404, corsHeaders)
    }

    // --- 撤销到此处：预览 & 执行（仅桌面本机可用，保护磁盘文件回滚） ---
    const revertPreviewMatch = url.pathname.match(/^\/api\/sessions\/([^/]+)\/revert-preview$/)
    if (revertPreviewMatch && req.method === 'GET') {
      if (ctx.accessKind !== 'local-desktop') {
        return json({ ok: false, error: '仅限本机桌面端执行撤销回退' }, 403, corsHeaders)
      }
      const sid = safeDecodeParam(revertPreviewMatch[1]!)
      if (!sid || !isValidSessionId(sid)) return json({ ok: false, error: 'invalid sessionId' }, 400, corsHeaders)
      const userIndex = Number(url.searchParams.get('userIndex'))
      try {
        const preview = await mgr.previewRevertSession(sid, userIndex)
        return json({ ok: true, ...preview }, 200, corsHeaders)
      } catch (err) {
        return json({ ok: false, error: (err as Error).message }, 400, corsHeaders)
      }
    }

    const revertMatch = url.pathname.match(/^\/api\/sessions\/([^/]+)\/revert$/)
    if (revertMatch && req.method === 'POST') {
      if (ctx.accessKind !== 'local-desktop') {
        return json({ ok: false, error: '仅限本机桌面端执行撤销回退' }, 403, corsHeaders)
      }
      const sid = safeDecodeParam(revertMatch[1]!)
      if (!sid || !isValidSessionId(sid)) return json({ ok: false, error: 'invalid sessionId' }, 400, corsHeaders)
      try {
        const body = (await req.json().catch(() => ({}))) as {
          userIndex?: number
          restoreFiles?: boolean
        }
        const result = await mgr.revertSession(sid, Number(body.userIndex), {
          restoreFiles: body.restoreFiles,
        })
        return json({ ok: true, ...result }, 200, corsHeaders)
      } catch (err) {
        return json({ ok: false, error: (err as Error).message }, 400, corsHeaders)
      }
    }

    // --- Fork 会话 ---
    const forkMatch = url.pathname.match(/^\/api\/sessions\/([^/]+)\/fork$/)
    if (forkMatch && req.method === 'POST') {
      const sid = safeDecodeParam(forkMatch[1]!)
      if (!sid || !isValidSessionId(sid)) return json({ ok: false, error: 'invalid sessionId' }, 400, corsHeaders)
      try {
        const body = (await req.json().catch(() => ({}))) as {
          title?: string
          cwd?: string
          agentId?: string
          upToTurn?: { kind: 'user' | 'assistant'; userIndex: number }
        }
        const result = await mgr.forkSession(sid, body)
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

    // --- 更新/删除会话元信息 ---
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

    // --- 供应商脱敏列表（手机端可读） & 桌面同步接口（仅限本地桌面调用） ---
    if (url.pathname === '/api/providers' && req.method === 'GET') {
      return json(getPublicProviderCatalog(extra?.h5HomeDir), 200, corsHeaders)
    }
    if (url.pathname === '/api/providers/sync' && req.method === 'PUT') {
      if (ctx.accessKind !== 'local-desktop') {
        return json({ error: '仅限本地桌面同步供应商配置' }, 403, corsHeaders)
      }
      try {
        const body = (await req.json()) as { providers?: unknown[]; defaultId?: string | null }
        const synced = syncProviderCatalog(
          { providers: Array.isArray(body?.providers) ? body.providers : [], defaultId: body?.defaultId ?? null },
          extra?.h5HomeDir,
        )
        return json(synced, 200, corsHeaders)
      } catch (err) {
        return json({ error: (err as Error).message }, 400, corsHeaders)
      }
    }

    // --- Provider 预设 ---
    if (url.pathname === '/api/providers/presets' && req.method === 'GET') {
      return json(PROVIDER_PRESETS, 200, corsHeaders)
    }

    // --- 拉取模型列表 / 测试连通性（仅桌面） ---
    if (url.pathname === '/api/providers/models' && req.method === 'POST') {
      return handleProbe(req, corsHeaders, 'models')
    }
    if (url.pathname === '/api/providers/test' && req.method === 'POST') {
      return handleProbe(req, corsHeaders, 'test')
    }

    // --- 只读目录浏览（供手机端新建任务选择项目目录） ---
    if (url.pathname === '/api/fs/browse' && req.method === 'GET') {
      try {
        const dirPath = url.searchParams.get('path')
        const res = await browseDirectory(dirPath, mgr.getKnownProjectRoots())
        return json(res, 200, corsHeaders)
      } catch (err) {
        return json({ error: (err as Error).message }, 400, corsHeaders)
      }
    }

    // --- 文件搜索 / 文件树 / 文件内容 / 预览令牌 / 原始文件 ---
    if (url.pathname === '/api/fs/search' && req.method === 'GET') {
      return handleFsSearch(url, corsHeaders, mgr)
    }
    if (url.pathname === '/api/fs/tree' && req.method === 'GET') {
      return handleFsTree(url, corsHeaders, mgr)
    }
    if (url.pathname === '/api/fs/file' && req.method === 'GET') {
      return handleFsFile(url, corsHeaders, mgr)
    }
    if (url.pathname === '/api/fs/preview-token' && req.method === 'POST') {
      try {
        const body = (await req.json()) as { sessionId?: string }
        const sid = typeof body?.sessionId === 'string' ? body.sessionId.trim() : ''
        if (!sid || !isValidSessionId(sid)) return json({ error: 'invalid sessionId' }, 400, corsHeaders)
        if (!mgr.getSessionCwd(sid)) return json({ error: '会话不存在' }, 404, corsHeaders)
        const issued = issuePreviewToken(sid)
        return json(issued, 200, corsHeaders)
      } catch {
        return json({ error: 'invalid json' }, 400, corsHeaders)
      }
    }
    if (url.pathname === '/api/fs/raw' && req.method === 'GET') {
      const rawHeaders = previewAuthOk ? { Vary: 'Origin' } : corsHeaders
      return handleFsRaw(url, rawHeaders, mgr)
    }

    // --- 轨迹 ---
    if (url.pathname === '/api/trajectory' && req.method === 'GET') {
      return handleTrajectory(url, corsHeaders, mgr)
    }

    // --- 技能 / 插件 / Agents / ComputerUse / BrowserUse / MCP / Storage / RuntimeSettings ---
    const skillRes = await handleSkillsHttp(req, url, mgr, corsHeaders)
    if (skillRes) return skillRes
    const pluginRes = await handlePluginsHttp(req, url, mgr, corsHeaders)
    if (pluginRes) return pluginRes
    const agentRes = await handleAgentsHttp(req, url, mgr, corsHeaders)
    if (agentRes) return agentRes
    const computerRes = await handleComputerUseHttp(req, url, corsHeaders)
    if (computerRes) return computerRes
    const browserRes = await handleBrowserUseHttp(req, url, corsHeaders)
    if (browserRes) return browserRes
    const mcpRes = await handleMcpHttp(req, url, corsHeaders, mgr)
    if (mcpRes) return mcpRes
    const storageRes = await handleStorageHttp(req, url, mgr, corsHeaders)
    if (storageRes) return storageRes
    const runtimeSettingsRes = await handleRuntimeSettingsHttp(req, url, corsHeaders)
    if (runtimeSettingsRes) return runtimeSettingsRes
    const imRes = await handleImAdaptersHttp(req, url, corsHeaders, imConfigStore, imSupervisor, ctx.accessKind)
    if (imRes) return imRes
    const diagRes = await handleDiagnosticsHttp(req, url, corsHeaders, diagnostics, mgr, ctx.accessKind === 'local-desktop')
    if (diagRes) return diagRes
    const permRulesRes = await handlePermissionRulesHttp(req, url, corsHeaders, ctx.accessKind, extra?.h5HomeDir)
    if (permRulesRes) return permRulesRes
    const memRes = await handleMemoryHttp(req, url, corsHeaders)
    if (memRes) return memRes
    const schedRes = await handleScheduledTasksHttp(req, url, sched, corsHeaders)
    if (schedRes) return schedRes
    const voiceRes = await handleVoiceHttp(req, url, voice, corsHeaders)
    if (voiceRes) return voiceRes
    const optRes = await handlePromptOptimizeHttp(req, url, mgr, corsHeaders)
    if (optRes) return optRes

    // --- Swarm REST ---
    if (url.pathname.startsWith('/api/swarm/')) {
      const swarmMatch = url.pathname.match(/^\/api\/swarm\/([^/]+)/)
      const sid = swarmMatch ? safeDecodeParam(swarmMatch[1]!) : null
      if (!sid || !isValidSessionId(sid)) return new Response('invalid sessionId', { status: 400 })
      let swarm = mgr.getSwarm(sid)
      if (!swarm) {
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
  }

  let runtimeServerBaseUrl = PORT > 0 ? `http://${HOST}:${PORT}` : ''
  const diagnostics = extra?.diagnostics ?? new DiagnosticsService({ homeDir: extra?.h5HomeDir })
  const imConfigStore = new ImConfigStore(extra?.h5HomeDir)
  const imSupervisor = new ImAdapterSupervisor({
    configStore: imConfigStore,
    getServerBaseUrl: () => runtimeServerBaseUrl,
    authToken,
    isCompiledRuntime: IS_COMPILED_RUNTIME,
  })

  const h5Access = new H5AccessService({ homeDir: extra?.h5HomeDir })
  const lanServer = new LanAccessServer({
    h5Access,
    handleBusinessRequest: (req, url, corsHeaders, ctx) => handleBusinessRequest(req, url, corsHeaders, ctx, false),
    websocket: sessionSockets as any,
    terminateDeviceStreams: deviceId => sessionSockets.terminateIdentity(deviceId),
    verifyPreviewToken,
    staticDistDir: extra?.staticDistDir,
  })
  const publicAccess = new PublicAccessServer({
    handleBusinessRequest: (req, url, corsHeaders, ctx) => handleBusinessRequest(req, url, corsHeaders, ctx, false),
    websocket: sessionSockets as any,
    terminateDeviceStreams: deviceId => sessionSockets.terminateIdentity(deviceId),
    verifyPreviewToken,
    resolveProxy: resolveRemoteAccessProxy,
    verifyGateway: verifyRemoteAccessGateway,
    verifyGatewayDetailed: verifyRemoteAccessGatewayDetailed,
    storePath: extra?.publicAccessStorePath,
    staticDistDir: extra?.staticDistDir,
  })

  const options = buildServerOptionsInner({
    authToken,
    allowedOrigins,
    verifyPreviewToken,
    handleBusinessRequest,
    h5Access,
    lanServer,
    publicAccess,
    imConfigStore,
    imSupervisor,
    sessionSockets,
  })

  return {
    options,
    h5Access,
    lanServer,
    publicAccess,
    imConfigStore,
    imSupervisor,
    diagnostics,
    setServerBaseUrl: (u: string) => {
      runtimeServerBaseUrl = u
    },
  }
}

function buildServerOptionsInner(deps: {
  authToken: string
  allowedOrigins: Set<string>
  verifyPreviewToken: (presented: string, sessionId: string) => boolean
  handleBusinessRequest: (
    req: Request,
    url: URL,
    corsHeaders: Record<string, string>,
    ctx: BusinessAccessContext,
    previewAuthOk?: boolean,
  ) => Promise<Response>
  h5Access: H5AccessService
  lanServer: LanAccessServer
  publicAccess: PublicAccessServer
  imConfigStore: ImConfigStore
  imSupervisor: ImAdapterSupervisor
  sessionSockets: ReturnType<typeof createResumableSocketHandler<WsData>>
}) {
  const { authToken, allowedOrigins, verifyPreviewToken, handleBusinessRequest, h5Access, lanServer, publicAccess, imConfigStore, imSupervisor, sessionSockets } = deps
  return {
    hostname: HOST,
    port: PORT,
    async fetch(req: Request, srv: Bun.Server<WsData>) {
      const url = new URL(req.url)

      const origin = req.headers.get('origin')
      const corsHeaders: Record<string, string> = {
        'Access-Control-Allow-Methods': 'GET, POST, PUT, PATCH, DELETE, OPTIONS',
        'Access-Control-Allow-Headers': 'content-type, authorization',
        'Access-Control-Allow-Credentials': 'true',
        'Access-Control-Max-Age': '86400',
        Vary: 'Origin',
      }
      if (origin && origin.toLowerCase() !== 'null' && allowedOrigins.has(origin)) {
        corsHeaders['Access-Control-Allow-Origin'] = origin
      }

      if (req.method === 'OPTIONS') {
        return new Response(null, { status: 204, headers: corsHeaders })
      }

      if (url.pathname === '/health') {
        return new Response(JSON.stringify({ ok: true, status: 'ok' }), {
          headers: { 'content-type': 'application/json', ...corsHeaders },
        })
      }

      const mainAuthOk = !authToken || tokenMatches(presentedToken(req, url), authToken)
      const previewAuthOk =
        !mainAuthOk &&
        req.method === 'GET' &&
        url.pathname === '/api/fs/raw' &&
        verifyPreviewToken(url.searchParams.get('previewToken') ?? '', url.searchParams.get('sessionId') ?? '')

      if (!mainAuthOk && !previewAuthOk) {
        return new Response(JSON.stringify({ error: 'unauthorized' }), {
          status: 401,
          headers: { 'content-type': 'application/json', ...corsHeaders },
        })
      }

      // --- 桌面端手机连接 & IM 接入控制面（仅本地主服务直通快路径） ---
      if (mainAuthOk) {
        const h5Res = await handleH5AccessHttp(req, url, corsHeaders, h5Access, lanServer)
        if (h5Res) return h5Res
        if (isPublicAccessControlPath(url.pathname)) {
          return publicAccess.control(req, corsHeaders)
        }
        const imFastRes = await handleImAdaptersHttp(req, url, corsHeaders, imConfigStore, imSupervisor, 'local-desktop')
        if (imFastRes) return imFastRes
      }

      // --- WebSocket 升级 ---
      const wsMatch = url.pathname.match(/^\/ws\/([^/]+)$/)
      if (wsMatch) {
        const wsOrigin = req.headers.get('origin')
        if (wsOrigin !== null && (wsOrigin.toLowerCase() === 'null' || !allowedOrigins.has(wsOrigin))) {
          return json({ error: 'forbidden origin' }, 403, corsHeaders)
        }
        const sessionId = safeDecodeParam(wsMatch[1]!)
        if (!sessionId || !isValidSessionId(sessionId)) return new Response('invalid sessionId', { status: 400 })
        const lastSeq = Number(url.searchParams.get('lastSeq') ?? 0)
        const resume = parseResumeRequest(url.searchParams)
        const ok = srv.upgrade(req, {
          data: {
            sessionId,
            lastSeq: Number.isFinite(lastSeq) ? lastSeq : 0,
            ...(resume ? { resume } : {}),
            accessKind: 'local-desktop',
          },
        })
        if (ok) return undefined
        return new Response('upgrade failed', { status: 400 })
      }

      return handleBusinessRequest(req, url, corsHeaders, { accessKind: 'local-desktop' }, previewAuthOk)
    },

    websocket: {
      maxPayloadLength: 100 * 1024 * 1024,
      open(ws: Bun.ServerWebSocket<WsData>) {
        sessionSockets.open(ws)
      },
      message(ws: Bun.ServerWebSocket<WsData>, raw: string | Buffer) {
        return sessionSockets.message(ws, raw)
      },
      close(ws: Bun.ServerWebSocket<WsData>, code: number, reason: string) {
        sessionSockets.close(ws, code, reason)
      },
      drain(ws: Bun.ServerWebSocket<WsData>) {
        sessionSockets.drain(ws)
      },
    },
  }
}

export interface RuntimeServerOptions {
  token?: string
  allowedOrigins?: string[]
  port?: number
  requireAuth?: boolean
  h5HomeDir?: string
  publicAccessStorePath?: string
  staticDistDir?: string
  diagnostics?: DiagnosticsService
}

/**
 * 以指定鉴权配置启动 runtime（测试用；生产入口直接读环境变量）。
 * 返回 Bun server，调用方负责 stop()。
 */
export function startServer(opts: RuntimeServerOptions = {}): ReturnType<typeof Bun.serve<WsData>> {
  const token = opts.token ?? ''
  if (opts.requireAuth && !token) {
    throw new Error('MUTARK_TOKEN is required when requireAuth is enabled')
  }
  applyProxyEnv()
  const mgr = new SessionManager()
  const sched = new ScheduledTaskService(mgr)
  const voice = new VoiceService()
  const built = buildRuntimeContext(token, new Set(opts.allowedOrigins ?? []), mgr, sched, voice, {
    h5HomeDir: opts.h5HomeDir,
    publicAccessStorePath: opts.publicAccessStorePath,
    staticDistDir: opts.staticDistDir,
    diagnostics: opts.diagnostics,
  })
  const server = Bun.serve<WsData>({
    ...built.options,
    hostname: HOST,
    port: opts.port ?? 0,
  })
  const origStop = server.stop.bind(server)
  ;(server as any).stop = (closeActiveConnections?: boolean) => {
    built.lanServer.stop()
    built.publicAccess.disable()
    return origStop(closeActiveConnections)
  }
  return server
}

async function replayTo(ws: SocketLike<WsData>, manager: SessionManager, lastSeq: Seq): Promise<void> {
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
  // 重连快照：未决的权限请求、用户提问与计划审批只存在于运行中的 runner 内存里，
  // 必须在回放后补发，确保桌面端与手机端重连后都能即时看到待处理决定。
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
    const plans = runner.getPendingPlanApprovals()
    if (plans.length > 0) {
      safeSend(ws, JSON.stringify({ kind: 'control', type: 'plan_approval_snapshot', plans }))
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
  mgr: SessionManager,
  h5HomeDir?: string,
): Promise<Response> {
  try {
    const body = (await req.json()) as {
      cwd: string
      provider?: ProviderConfig
      providerCardId?: string
      systemPrompt?: string
      model?: string
      sessionId?: string
      permissionMode?: import('../permissions/mode.js').PermissionMode
    }
    let resolvedProvider = body.provider
    if (!resolvedProvider || (!resolvedProvider.apiKey && body.providerCardId)) {
      const fromCatalog = resolveProviderByCardId(body.providerCardId, body.model, h5HomeDir)
      if (fromCatalog) resolvedProvider = fromCatalog
    }
    if (!body.cwd || !resolvedProvider) {
      return json({ error: 'cwd 和供应商配置必填（请先在电脑端配置至少一个模型供应商）' }, 400, corsHeaders)
    }
    if (body.sessionId !== undefined && !isValidSessionId(body.sessionId)) {
      return json({ error: 'sessionId 格式非法' }, 400, corsHeaders)
    }
    if (body.permissionMode !== undefined && !isPermissionMode(body.permissionMode)) {
      return json({ error: `无效的 permissionMode: ${String(body.permissionMode)}` }, 400, corsHeaders)
    }
    const sessionId = await mgr.createSession({
      cwd: body.cwd,
      provider: resolvedProvider,
      systemPrompt: body.systemPrompt,
      model: body.model,
      sessionId: body.sessionId,
      permissionMode: body.permissionMode,
    })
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
async function handleTrajectory(url: URL, corsHeaders: Record<string, string>, mgr: SessionManager): Promise<Response> {
  const sessionId = url.searchParams.get('sessionId') ?? ''
  if (!mgr.getRunner(sessionId)) return json({ error: '会话不存在' }, 404, corsHeaders)
  try {
    const events = await mgr.replaySince(sessionId, 0)
    const data = buildTrajectory(events)
    return json(data, 200, corsHeaders)
  } catch (err) {
    return json({ error: (err as Error).message }, 500, corsHeaders)
  }
}

/** 工作区文件搜索（@ 引用菜单）：?sessionId=xxx&q=foo&limit=20 或 ?cwd=xxx&q=foo */
async function handleFsSearch(url: URL, corsHeaders: Record<string, string>, mgr: SessionManager): Promise<Response> {
  const sessionId = url.searchParams.get('sessionId') ?? ''
  const cwdParam = url.searchParams.get('cwd') ?? ''
  const cwd = (sessionId ? mgr.getSessionCwd(sessionId) : undefined) || cwdParam
  if (!cwd) return json({ files: [] }, 200, corsHeaders)
  const q = url.searchParams.get('q') ?? ''
  const limit = Number(url.searchParams.get('limit') ?? 20)
  try {
    const files = await searchFiles(cwd, q, Number.isFinite(limit) ? limit : 20)
    return json({ files }, 200, corsHeaders)
  } catch (err) {
    return json({ error: (err as Error).message, files: [] }, 400, corsHeaders)
  }
}

/** 文件树：?sessionId=xxx&path=.&depth=2 */
async function handleFsTree(url: URL, corsHeaders: Record<string, string>, mgr: SessionManager): Promise<Response> {
  const sessionId = url.searchParams.get('sessionId') ?? ''
  const cwd = mgr.getSessionCwd(sessionId)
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
async function handleFsFile(url: URL, corsHeaders: Record<string, string>, mgr: SessionManager): Promise<Response> {
  const sessionId = url.searchParams.get('sessionId') ?? ''
  const cwd = mgr.getSessionCwd(sessionId)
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

async function handleFsRaw(url: URL, corsHeaders: Record<string, string>, mgr: SessionManager): Promise<Response> {
  const sessionId = url.searchParams.get('sessionId') ?? ''
  const cwd = mgr.getSessionCwd(sessionId)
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
        'x-content-type-options': 'nosniff',
        ...corsHeaders,
      },
    })
  } catch (err) {
    return new Response(`error: ${(err as Error).message}`, { status: 400, headers: corsHeaders })
  }
}

/** 启动 Runtime HTTP/WS 服务（供桌面端与 `mutark server start` 共用） */
export async function startHeadlessRuntimeServer(): Promise<void> {
  const port = Number(process.env.MUTARK_PORT ?? PORT)
  const host = process.env.MUTARK_HOST ?? HOST
  if (isCompiledRuntimeFailClosed(AUTH_TOKEN, process.env)) {
    console.error('[mutark] fatal: packaged runtime refuses to start without MUTARK_TOKEN (fail-closed)')
    process.exit(1)
  }
  applyProxyEnv()
  const manager = new SessionManager()
  const scheduledService = new ScheduledTaskService(manager)
  scheduledService.start()
  const voiceService = new VoiceService()
  const built = buildRuntimeContext(AUTH_TOKEN, ALLOWED_ORIGINS, manager, scheduledService, voiceService)
  built.diagnostics.installConsoleCapture()
  built.diagnostics.installProcessCapture()
  const server = Bun.serve<WsData>({ ...built.options, port, hostname: host })
  built.setServerBaseUrl(`http://${host}:${server.port}`)

  // 自动拉起所有已配置且启用的 IM 平台 Worker（崩溃隔离、独立退避重启）
  try {
    built.imSupervisor.startAllEnabled()
  } catch (err) {
    console.error('[mutark] 启动 IM 适配器监督器失败:', err)
  }

  // 若用户上次开启了局域网 H5 直连，随 runtime 自动恢复监听（端口冲突不阻断主服务启动）
  try {
    const h5Settings = built.h5Access.getSettings()
    if (h5Settings.enabled) {
      const lanPort = built.lanServer.start(h5Settings.fixedPort)
      console.log(`[mutark] LAN H5 server restored on http://0.0.0.0:${lanPort}`)
    }
  } catch (err) {
    console.error('[mutark] 恢复局域网 H5 监听失败:', err)
  }

  console.log(`[mutark] runtime server listening on http://${host}:${server.port}`)
  console.log(`[mutark] health: http://${host}:${server.port}/health`)

  // 进程信号退出时优雅回收定时任务、IM 子进程树、局域网/公网监听、MCP 子进程树与托管浏览器
  let shuttingDown = false
  const handleExitSignal = () => {
    if (shuttingDown) return
    shuttingDown = true
    scheduledService.stop()
    built.imSupervisor.shutdown(true)
    built.lanServer.stop()
    built.publicAccess.disable()
    void Promise.allSettled([manager.shutdown(), closeManagedBrowser()]).finally(() => {
      try { server.stop(true) } catch { /* ignore */ }
      process.exit(0)
    })
  }
  process.on('SIGINT', handleExitSignal)
  process.on('SIGTERM', handleExitSignal)
}

if (IS_COMPILED_RUNTIME || import.meta.main) {
  // 自举 CLI 模式：单文件 mutark-runtime.exe 通过 --cli 或 mutark/mtk 命令名直接运行 CLI（跳过服务端鉴权门禁）
  const cliDispatch = isCliInvocation(process.argv, process.execPath)
  if (cliDispatch.isCli) {
    const { runMutarkCli } = await import('../../cli/index.js')
    const exitCode = await runMutarkCli(cliDispatch.cliArgs)
    process.exit(exitCode)
  }

  // 自举 IM Worker 模式：单文件可执行文件直接以 --im-adapter <platform> 派生独立子进程
  const imWorkerPlatform = parseImAdapterArg(process.argv)
  if (imWorkerPlatform) {
    await runImAdapterWorker(imWorkerPlatform)
  }

  if (FAIL_CLOSED_AUTH) {
    console.error('[mutark] fatal: packaged runtime refuses to start without MUTARK_TOKEN (fail-closed)')
    process.exit(1)
  }
  await startHeadlessRuntimeServer()
}
