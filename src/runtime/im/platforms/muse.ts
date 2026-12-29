/**
 * Meta Muse 官方 Remote Streamable HTTP MCP 渠道适配器（`--im-adapter muse`）
 *
 * 架构：
 *   - 在本地回环端口（默认 127.0.0.1:17464）启动标准 MCP Streamable HTTP + OAuth 2.1 Server；
 *   - 根据 tunnelMode 自动复用随包 `cloudflared`（Quick Tunnel / Named Tunnel）或自定义反代，
 *     对外暴露公网 `https://.../mcp` 供 Meta Muse Custom Connector 连接；
 *   - 暴露 10 个带风险分级 annotations 的工具，经 ImHttpClient + ImWsBridge 访问本机 Mutark，
 *     严格受 allowedProjectRoots 目录白名单与 allowRemoteApproval 安全开关保护；
 *   - 实时通过 WorkerHealthReporter 上报公网 Endpoint、隧道阶段、OAuth 授权数与最近 20 条工具调用审计。
 */

import type {
  AskUserRequestPayload,
  PermissionRequestPayload,
} from '../../shared/events.js'
import { resolveRemoteAccessProxy } from '../../server/remoteAccessConnectivity.js'
import { formatToolSummary } from '../common/format.js'
import type { WorkerHealthReporter } from '../common/healthReporter.js'
import { ImHttpClient } from '../common/httpClient.js'
import { ImWsBridge, type IncomingWsMessage } from '../common/wsBridge.js'
import { startMuseCloudflareTunnel, type MuseCloudflareTunnelHandle } from '../common/cloudflared.js'
import type { MuseAdapterConfig, MuseTunnelMode } from '../types.js'
import {
  MuseMcpServer,
  type MuseMcpServerHandlers,
  type MuseMcpToolDefinition,
  type MuseMcpToolResult,
} from './museMcpServer.js'

export const DEFAULT_MUSE_LOCAL_PORT = 17464
const DEFAULT_SYNC_WAIT_SEC = 45
const MAX_STORED_TOOL_LOGS = 24
const MAX_REPLY_CHARS = 32_000

export const MUSE_MCP_TOOLS: MuseMcpToolDefinition[] = [
  {
    name: 'mutark_get_status',
    description:
      'Get the online status of the user’s local Mutark desktop agent, default working directory, allowed workspace roots, and configured model providers (redacted, no API keys).',
    inputSchema: {
      type: 'object',
      properties: {},
      additionalProperties: false,
    },
    annotations: {
      title: 'Get Local Mutark Status',
      readOnlyHint: true,
      destructiveHint: false,
      idempotentHint: true,
      openWorldHint: false,
    },
  },
  {
    name: 'mutark_list_projects',
    description: 'List recent local project directories inside Mutark’s allowed workspace roots.',
    inputSchema: {
      type: 'object',
      properties: {},
      additionalProperties: false,
    },
    annotations: {
      title: 'List Allowed Local Projects',
      readOnlyHint: true,
      destructiveHint: false,
      idempotentHint: true,
      openWorldHint: false,
    },
  },
  {
    name: 'mutark_list_sessions',
    description: 'List active and historical Mutark coding/assistant sessions inside allowed workspace roots.',
    inputSchema: {
      type: 'object',
      properties: {
        limit: {
          type: 'number',
          description: 'Maximum number of recent sessions to return (default 20, max 50).',
        },
      },
      additionalProperties: false,
    },
    annotations: {
      title: 'List Mutark Sessions',
      readOnlyHint: true,
      destructiveHint: false,
      idempotentHint: true,
      openWorldHint: false,
    },
  },
  {
    name: 'mutark_read_session',
    description:
      'Read the Markdown conversation transcript and live execution status of a specific Mutark session.',
    inputSchema: {
      type: 'object',
      properties: {
        sessionId: { type: 'string', description: 'Target Mutark session ID.' },
        maxChars: {
          type: 'number',
          description: 'Maximum trailing characters of the transcript to return (default 12000).',
        },
      },
      required: ['sessionId'],
      additionalProperties: false,
    },
    annotations: {
      title: 'Read Mutark Session Transcript',
      readOnlyHint: true,
      destructiveHint: false,
      idempotentHint: true,
      openWorldHint: false,
    },
  },
  {
    name: 'mutark_create_session',
    description:
      'Create a new Mutark session in an allowed local project directory (defaults to the configured default project directory).',
    inputSchema: {
      type: 'object',
      properties: {
        workDir: {
          type: 'string',
          description: 'Absolute local directory path inside allowedProjectRoots (optional).',
        },
      },
      additionalProperties: false,
    },
    annotations: {
      title: 'Create Mutark Session',
      readOnlyHint: false,
      destructiveHint: false,
      idempotentHint: false,
      openWorldHint: false,
    },
  },
  {
    name: 'mutark_send_message',
    description:
      'Send a task or instruction to the local Mutark agent. Waits up to syncWaitSec for completion; for longer tasks or permission prompts, immediately returns status="running" or status="waiting_approval" along with sessionId so you can poll via mutark_get_turn_progress.',
    inputSchema: {
      type: 'object',
      properties: {
        message: { type: 'string', description: 'Task prompt or instruction for Mutark.' },
        sessionId: {
          type: 'string',
          description: 'Existing Mutark session ID. If omitted, reuses the last Muse session or creates a new one.',
        },
        workDir: {
          type: 'string',
          description: 'Optional allowed working directory when creating a new session.',
        },
        waitSeconds: {
          type: 'number',
          description: 'Optional override for synchronous wait timeout in seconds (1..120).',
        },
      },
      required: ['message'],
      additionalProperties: false,
    },
    annotations: {
      title: 'Run Task in Local Mutark',
      readOnlyHint: false,
      destructiveHint: true,
      idempotentHint: false,
      openWorldHint: true,
    },
  },
  {
    name: 'mutark_get_turn_progress',
    description:
      'Poll the live status, partial/final assistant reply, recent tool calls, and pending approvals of a Mutark session.',
    inputSchema: {
      type: 'object',
      properties: {
        sessionId: { type: 'string', description: 'Target Mutark session ID.' },
      },
      required: ['sessionId'],
      additionalProperties: false,
    },
    annotations: {
      title: 'Poll Mutark Turn Progress',
      readOnlyHint: true,
      destructiveHint: false,
      idempotentHint: true,
      openWorldHint: false,
    },
  },
  {
    name: 'mutark_interrupt_session',
    description: 'Interrupt/stop the currently running agent turn in a Mutark session.',
    inputSchema: {
      type: 'object',
      properties: {
        sessionId: { type: 'string', description: 'Target Mutark session ID.' },
      },
      required: ['sessionId'],
      additionalProperties: false,
    },
    annotations: {
      title: 'Interrupt Mutark Session',
      readOnlyHint: false,
      destructiveHint: false,
      idempotentHint: true,
      openWorldHint: false,
    },
  },
  {
    name: 'mutark_list_pending_approvals',
    description:
      'List all pending permission requests, user questions, or plan approvals currently blocking a Mutark session.',
    inputSchema: {
      type: 'object',
      properties: {
        sessionId: {
          type: 'string',
          description: 'Optional session ID filter; omit to list across all tracked sessions.',
        },
      },
      additionalProperties: false,
    },
    annotations: {
      title: 'List Pending Mutark Approvals',
      readOnlyHint: true,
      destructiveHint: false,
      idempotentHint: true,
      openWorldHint: false,
    },
  },
  {
    name: 'mutark_resolve_approval',
    description:
      'Approve or deny a pending permission request, plan approval, or answer a question in Mutark. Requires allowRemoteApproval to be enabled in Mutark desktop settings.',
    inputSchema: {
      type: 'object',
      properties: {
        sessionId: { type: 'string', description: 'Target Mutark session ID.' },
        requestId: { type: 'string', description: 'Pending requestId returned by Mutark.' },
        kind: {
          type: 'string',
          enum: ['permission', 'plan', 'question'],
          description: 'Type of pending request (default "permission").',
        },
        approved: {
          type: 'boolean',
          description: 'Whether to approve (true) or deny (false) for permission/plan requests.',
        },
        alwaysAllow: {
          type: 'boolean',
          description: 'Optional: allow similar permission requests for the rest of the session.',
        },
        feedback: {
          type: 'string',
          description: 'Optional denial reason, plan feedback, or answer text.',
        },
      },
      required: ['sessionId', 'requestId'],
      additionalProperties: false,
    },
    annotations: {
      title: 'Resolve Mutark Approval',
      readOnlyHint: false,
      destructiveHint: true,
      idempotentHint: false,
      openWorldHint: false,
    },
  },
]

interface TrackedSessionRun {
  sessionId: string
  phase: 'idle' | 'running' | 'waiting_approval' | 'completed' | 'interrupted' | 'failed'
  replyText: string
  hasStreamedText: boolean
  toolLogs: string[]
  pendingPermissions: Map<string, PermissionRequestPayload>
  pendingQuestions: Map<string, AskUserRequestPayload>
  pendingPlans: Map<string, { requestId: string; plan: string }>
  lastError: string | null
  updatedAt: number
  waiters: Set<() => void>
}

export interface MuseToolsDeps {
  httpClient: ImHttpClient
  wsBridge: ImWsBridge
  defaultWorkDir: string
  allowedProjectRoots: string[]
  allowRemoteApproval: boolean
  syncWaitSec: number
  verifyPairingCode: MuseMcpServerHandlers['verifyPairingCode']
  onInbound?: () => void
  onOutbound?: () => void
  onStatsChange?: MuseMcpServerHandlers['onStatsChange']
}

export function createMuseToolsHandlers(deps: MuseToolsDeps): MuseMcpServerHandlers {
  const runs = new Map<string, TrackedSessionRun>()
  let lastSessionId: string | null = null

  const getRun = (sessionId: string): TrackedSessionRun => {
    let run = runs.get(sessionId)
    if (!run) {
      run = {
        sessionId,
        phase: 'idle',
        replyText: '',
        hasStreamedText: false,
        toolLogs: [],
        pendingPermissions: new Map(),
        pendingQuestions: new Map(),
        pendingPlans: new Map(),
        lastError: null,
        updatedAt: Date.now(),
        waiters: new Set(),
      }
      runs.set(sessionId, run)
    }
    return run
  }

  const notifyWaiters = (run: TrackedSessionRun) => {
    for (const wake of [...run.waiters]) wake()
  }

  const pendingSummary = (run: TrackedSessionRun) => {
    const items: Array<Record<string, unknown>> = []
    for (const p of run.pendingPermissions.values()) {
      items.push({
        kind: 'permission',
        requestId: p.requestId,
        toolName: p.toolName,
        displayName: p.displayName,
        input: p.input,
      })
    }
    for (const q of run.pendingQuestions.values()) {
      items.push({
        kind: 'question',
        requestId: q.requestId,
        questions: q.questions,
      })
    }
    for (const pl of run.pendingPlans.values()) {
      items.push({
        kind: 'plan',
        requestId: pl.requestId,
        planPreview: pl.plan.slice(0, 1200),
      })
    }
    return items
  }

  const handleWsMessage = (sessionId: string, msg: IncomingWsMessage) => {
    const run = getRun(sessionId)
    run.updatedAt = Date.now()

    if (msg.kind === 'error') {
      run.lastError = msg.message
      run.phase = 'failed'
      deps.wsBridge.markActivity(sessionId, false, pendingSummary(run).length)
      notifyWaiters(run)
      return
    }

    if (msg.kind === 'control') {
      if (msg.type === 'permission_snapshot') {
        for (const r of msg.requests) run.pendingPermissions.set(r.requestId, r)
      } else if (msg.type === 'ask_user_snapshot') {
        for (const q of msg.questions) run.pendingQuestions.set(q.requestId, q)
      } else if (msg.type === 'plan_approval_snapshot') {
        for (const p of msg.plans) run.pendingPlans.set(p.requestId, p)
      }
      if (pendingSummary(run).length > 0 && run.phase === 'running') {
        run.phase = 'waiting_approval'
        notifyWaiters(run)
      }
      deps.wsBridge.markActivity(sessionId, run.phase === 'running', pendingSummary(run).length)
      return
    }

    const ev = msg.event
    switch (ev.type) {
      case 'content_delta': {
        if (ev.payload.blockType === 'text' && ev.payload.delta) {
          run.hasStreamedText = true
          run.replyText = (run.replyText + ev.payload.delta).slice(-MAX_REPLY_CHARS)
        }
        break
      }
      case 'assistant_message': {
        if (!run.hasStreamedText && Array.isArray(ev.payload?.message?.content)) {
          const text = ev.payload.message.content
            .map((b: unknown) =>
              b && typeof b === 'object' && (b as Record<string, unknown>).type === 'text'
                ? String((b as Record<string, unknown>).text ?? '')
                : '',
            )
            .join('')
            .trim()
          if (text) {
            run.hasStreamedText = true
            run.replyText = text.slice(-MAX_REPLY_CHARS)
          }
        }
        break
      }
      case 'tool_use_complete': {
        const line = formatToolSummary(ev.payload.name, ev.payload.input)
        run.toolLogs.push(line)
        if (run.toolLogs.length > MAX_STORED_TOOL_LOGS) {
          run.toolLogs.splice(0, run.toolLogs.length - MAX_STORED_TOOL_LOGS)
        }
        break
      }
      case 'permission_request': {
        run.pendingPermissions.set(ev.payload.requestId, ev.payload)
        run.phase = 'waiting_approval'
        deps.wsBridge.markActivity(sessionId, false, pendingSummary(run).length)
        notifyWaiters(run)
        break
      }
      case 'permission_resolved': {
        run.pendingPermissions.delete(ev.payload.requestId)
        if (pendingSummary(run).length === 0 && run.phase === 'waiting_approval') {
          run.phase = 'running'
        }
        deps.wsBridge.markActivity(sessionId, run.phase === 'running', pendingSummary(run).length)
        break
      }
      case 'ask_user_request': {
        run.pendingQuestions.set(ev.payload.requestId, ev.payload)
        run.phase = 'waiting_approval'
        deps.wsBridge.markActivity(sessionId, false, pendingSummary(run).length)
        notifyWaiters(run)
        break
      }
      case 'ask_user_resolved': {
        run.pendingQuestions.delete(ev.payload.requestId)
        if (pendingSummary(run).length === 0 && run.phase === 'waiting_approval') {
          run.phase = 'running'
        }
        deps.wsBridge.markActivity(sessionId, run.phase === 'running', pendingSummary(run).length)
        break
      }
      case 'plan_approval_request': {
        run.pendingPlans.set(ev.payload.requestId, ev.payload)
        run.phase = 'waiting_approval'
        deps.wsBridge.markActivity(sessionId, false, pendingSummary(run).length)
        notifyWaiters(run)
        break
      }
      case 'plan_approval_resolved': {
        run.pendingPlans.delete(ev.payload.requestId)
        if (pendingSummary(run).length === 0 && run.phase === 'waiting_approval') {
          run.phase = 'running'
        }
        deps.wsBridge.markActivity(sessionId, run.phase === 'running', pendingSummary(run).length)
        break
      }
      case 'status': {
        const st = ev.payload.status
        if (st === 'done' || st === 'idle') {
          run.phase = 'completed'
          deps.wsBridge.markActivity(sessionId, false, pendingSummary(run).length)
          notifyWaiters(run)
        } else if (st === 'interrupted') {
          run.phase = 'interrupted'
          deps.wsBridge.markActivity(sessionId, false, pendingSummary(run).length)
          notifyWaiters(run)
        } else if (st === 'failed') {
          run.phase = 'failed'
          deps.wsBridge.markActivity(sessionId, false, pendingSummary(run).length)
          notifyWaiters(run)
        }
        break
      }
    }
  }

  const ensureSessionAllowed = async (sessionId: string): Promise<{ ok: true } | { ok: false; error: string }> => {
    const sessions = await deps.httpClient.listSessions()
    const match = sessions.find(s => s.id === sessionId)
    if (!match) {
      return { ok: false, error: `会话不存在或不在允许访问的工作目录白名单内：${sessionId}` }
    }
    return { ok: true }
  }

  const ensureConnected = async (sessionId: string): Promise<void> => {
    if (deps.wsBridge.getSessionId(sessionId) === sessionId && deps.wsBridge.isConnected(sessionId)) {
      return
    }
    const restored = await deps.httpClient.restoreSession(sessionId).catch(() => false)
    if (!restored) {
      throw new Error(`无法恢复或连接会话：${sessionId}`)
    }
    await deps.wsBridge.connect(sessionId, sessionId, m => handleWsMessage(sessionId, m), {
      startFromLatest: true,
    })
  }

  const waitForTurnStop = (run: TrackedSessionRun, timeoutMs: number): Promise<void> => {
    if (run.phase !== 'running') return Promise.resolve()
    return new Promise(resolve => {
      let done = false
      const finish = () => {
        if (done) return
        done = true
        clearTimeout(timer)
        run.waiters.delete(onWake)
        resolve()
      }
      const onWake = () => {
        if (run.phase !== 'running') finish()
      }
      const timer = setTimeout(finish, timeoutMs)
      run.waiters.add(onWake)
    })
  }

  const formatStructured = (obj: Record<string, unknown>, headline?: string): string =>
    headline ? `${headline}\n\n\`\`\`json\n${JSON.stringify(obj, null, 2)}\n\`\`\`` : JSON.stringify(obj, null, 2)

  return {
    tools: MUSE_MCP_TOOLS,
    verifyPairingCode: deps.verifyPairingCode,
    onInbound: deps.onInbound,
    onOutbound: deps.onOutbound,
    onStatsChange: deps.onStatsChange,

    async callTool(name: string, args: Record<string, unknown>): Promise<MuseMcpToolResult> {
      switch (name) {
        case 'mutark_get_status': {
          const catalog = await deps.httpClient.getProviders()
          const sessions = await deps.httpClient.listSessions()
          const payload = {
            online: true,
            defaultWorkDir: deps.defaultWorkDir,
            allowedProjectRoots: deps.allowedProjectRoots,
            allowRemoteApproval: deps.allowRemoteApproval,
            syncWaitSec: deps.syncWaitSec,
            sessionCount: sessions.length,
            lastSessionId,
            defaultProviderId: catalog.defaultProviderId,
            providers: catalog.providers.map(p => ({
              id: p.id,
              name: p.name,
              apiFormat: p.apiFormat,
              model: p.model,
            })),
          }
          return {
            text: formatStructured(payload, 'Local Mutark status'),
            structuredContent: payload,
            summary: `sessions=${sessions.length}`,
          }
        }

        case 'mutark_list_projects': {
          const projects = await deps.httpClient.listRecentProjects()
          const payload = {
            defaultWorkDir: deps.defaultWorkDir,
            allowedProjectRoots: deps.allowedProjectRoots,
            projects,
          }
          return {
            text: formatStructured(payload, `Found ${projects.length} allowed projects`),
            structuredContent: payload,
            summary: `projects=${projects.length}`,
          }
        }

        case 'mutark_list_sessions': {
          const limitRaw = typeof args.limit === 'number' && Number.isFinite(args.limit) ? args.limit : 20
          const limit = Math.max(1, Math.min(50, Math.floor(limitRaw)))
          const sessions = (await deps.httpClient.listSessions()).slice(0, limit)
          const payload = {
            total: sessions.length,
            sessions: sessions.map(s => ({
              id: s.id,
              title: s.title,
              cwd: s.cwd,
              model: s.model ?? null,
              messageCount: s.messageCount ?? 0,
              updatedAt: s.updatedAt ?? null,
              livePhase: runs.get(s.id)?.phase ?? 'idle',
            })),
          }
          return {
            text: formatStructured(payload, `Listed ${sessions.length} Mutark sessions`),
            structuredContent: payload,
            summary: `sessions=${sessions.length}`,
          }
        }

        case 'mutark_read_session': {
          const sessionId = typeof args.sessionId === 'string' ? args.sessionId.trim() : ''
          if (!sessionId) return { text: '缺少必填参数 sessionId', isError: true }
          const allowed = await ensureSessionAllowed(sessionId)
          if (!allowed.ok) return { text: allowed.error, denied: true, sessionId }
          const maxCharsRaw =
            typeof args.maxChars === 'number' && Number.isFinite(args.maxChars) ? args.maxChars : 12_000
          const maxChars = Math.max(500, Math.min(50_000, Math.floor(maxCharsRaw)))
          const markdown = await deps.httpClient.exportSessionMarkdown(sessionId)
          const trimmed = markdown.length > maxChars ? `...(truncated)...\n${markdown.slice(-maxChars)}` : markdown
          const run = runs.get(sessionId)
          const payload = {
            sessionId,
            livePhase: run?.phase ?? 'idle',
            pendingApprovals: run ? pendingSummary(run) : [],
            transcript: trimmed,
          }
          return {
            text: trimmed || '(会话尚无消息记录)',
            structuredContent: payload,
            sessionId,
            summary: `chars=${trimmed.length}`,
          }
        }

        case 'mutark_create_session': {
          const requestedDir =
            typeof args.workDir === 'string' && args.workDir.trim()
              ? args.workDir.trim()
              : deps.defaultWorkDir
          const resolvedDir = deps.httpClient.resolveAllowedProjectPath(requestedDir)
          if (!resolvedDir) {
            return {
              text: `目录不在允许访问的项目根目录白名单内：${requestedDir}`,
              denied: true,
              summary: 'workDir blocked by whitelist',
            }
          }
          const sessionId = await deps.httpClient.createSession(resolvedDir)
          lastSessionId = sessionId
          const payload = { sessionId, workDir: resolvedDir }
          return {
            text: formatStructured(payload, `Created Mutark session ${sessionId}`),
            structuredContent: payload,
            sessionId,
            summary: `created ${sessionId}`,
          }
        }

        case 'mutark_send_message': {
          const message = typeof args.message === 'string' ? args.message.trim() : ''
          if (!message) return { text: '缺少必填参数 message', isError: true }

          let sessionId = typeof args.sessionId === 'string' ? args.sessionId.trim() : ''
          if (sessionId) {
            const allowed = await ensureSessionAllowed(sessionId)
            if (!allowed.ok) return { text: allowed.error, denied: true, sessionId }
          } else if (typeof args.workDir === 'string' && args.workDir.trim()) {
            const resolvedDir = deps.httpClient.resolveAllowedProjectPath(args.workDir.trim())
            if (!resolvedDir) {
              return {
                text: `目录不在允许访问的项目根目录白名单内：${args.workDir.trim()}`,
                denied: true,
                summary: 'workDir blocked',
              }
            }
            sessionId = await deps.httpClient.createSession(resolvedDir)
          } else if (lastSessionId && (await ensureSessionAllowed(lastSessionId)).ok) {
            sessionId = lastSessionId
          } else {
            const resolvedDir = deps.httpClient.resolveAllowedProjectPath(deps.defaultWorkDir)
            if (!resolvedDir) {
              return { text: `默认工作目录无效或不在白名单内：${deps.defaultWorkDir}`, denied: true }
            }
            sessionId = await deps.httpClient.createSession(resolvedDir)
          }

          lastSessionId = sessionId
          await ensureConnected(sessionId)

          const run = getRun(sessionId)
          run.phase = 'running'
          run.replyText = ''
          run.hasStreamedText = false
          run.toolLogs = []
          run.lastError = null
          run.updatedAt = Date.now()
          deps.wsBridge.markActivity(sessionId, true, pendingSummary(run).length)

          const sent = deps.wsBridge.sendUserMessage(sessionId, message)
          if (!sent) {
            run.phase = 'failed'
            return { text: '发送消息到 Mutark 会话失败（WebSocket 未就绪）', isError: true, sessionId }
          }

          const waitSecRaw =
            typeof args.waitSeconds === 'number' && Number.isFinite(args.waitSeconds)
              ? args.waitSeconds
              : deps.syncWaitSec
          const waitMs = Math.max(1, Math.min(120, waitSecRaw)) * 1000
          await waitForTurnStop(run, waitMs)

          const phase = run.phase as TrackedSessionRun['phase']
          const approvals = pendingSummary(run)
          const payload = {
            sessionId,
            status: phase,
            reply: run.replyText,
            toolLogs: run.toolLogs,
            pendingApprovals: approvals,
            lastError: run.lastError,
            ...(phase === 'running'
              ? { hint: 'Task is still running locally. Call mutark_get_turn_progress with this sessionId to fetch updates.' }
              : {}),
            ...(phase === 'waiting_approval'
              ? {
                  hint: deps.allowRemoteApproval
                    ? 'Task paused for approval. Review pendingApprovals and call mutark_resolve_approval, or approve in Mutark desktop.'
                    : 'Task paused for approval. Remote approval is disabled — please approve directly in Mutark desktop or Mobile Connect.',
                }
              : {}),
          }
          const text =
            phase === 'completed' && run.replyText
              ? `${run.replyText}\n\n[sessionId: ${sessionId}]`
              : formatStructured(payload, `Mutark session ${sessionId} status: ${phase}`)
          return {
            text,
            structuredContent: payload,
            isError: phase === 'failed',
            sessionId,
            summary: `${phase} (${run.toolLogs.length} tools)`,
          }
        }

        case 'mutark_get_turn_progress': {
          const sessionId = typeof args.sessionId === 'string' ? args.sessionId.trim() : ''
          if (!sessionId) return { text: '缺少必填参数 sessionId', isError: true }
          const allowed = await ensureSessionAllowed(sessionId)
          if (!allowed.ok) return { text: allowed.error, denied: true, sessionId }
          const run = runs.get(sessionId)
          const payload = {
            sessionId,
            status: run?.phase ?? 'idle',
            reply: run?.replyText ?? '',
            toolLogs: run?.toolLogs ?? [],
            pendingApprovals: run ? pendingSummary(run) : [],
            lastError: run?.lastError ?? null,
            updatedAt: run?.updatedAt ?? null,
          }
          return {
            text: formatStructured(payload, `Session ${sessionId} progress: ${payload.status}`),
            structuredContent: payload,
            sessionId,
            summary: `${payload.status}`,
          }
        }

        case 'mutark_interrupt_session': {
          const sessionId = typeof args.sessionId === 'string' ? args.sessionId.trim() : ''
          if (!sessionId) return { text: '缺少必填参数 sessionId', isError: true }
          const allowed = await ensureSessionAllowed(sessionId)
          if (!allowed.ok) return { text: allowed.error, denied: true, sessionId }
          await ensureConnected(sessionId)
          const ok = deps.wsBridge.sendInterrupt(sessionId)
          const payload = { sessionId, interrupted: ok }
          return {
            text: ok ? `已向会话 ${sessionId} 发送中止指令。` : `中止指令发送失败：${sessionId}`,
            structuredContent: payload,
            isError: !ok,
            sessionId,
            summary: ok ? 'interrupted' : 'interrupt failed',
          }
        }

        case 'mutark_list_pending_approvals': {
          const filterSid = typeof args.sessionId === 'string' ? args.sessionId.trim() : ''
          const list: Array<{ sessionId: string; approvals: Array<Record<string, unknown>> }> = []
          for (const [sid, run] of runs) {
            if (filterSid && sid !== filterSid) continue
            const approvals = pendingSummary(run)
            if (approvals.length > 0) list.push({ sessionId: sid, approvals })
          }
          const payload = {
            allowRemoteApproval: deps.allowRemoteApproval,
            sessions: list,
          }
          return {
            text: formatStructured(payload, `Pending approval sessions: ${list.length}`),
            structuredContent: payload,
            ...(filterSid ? { sessionId: filterSid } : {}),
            summary: `pending=${list.length}`,
          }
        }

        case 'mutark_resolve_approval': {
          const sessionId = typeof args.sessionId === 'string' ? args.sessionId.trim() : ''
          const requestId = typeof args.requestId === 'string' ? args.requestId.trim() : ''
          if (!sessionId || !requestId) {
            return { text: '缺少必填参数 sessionId 或 requestId', isError: true }
          }
          if (!deps.allowRemoteApproval) {
            return {
              text: '本机已禁用 Muse 远程审批高危操作。请在 Mutark 桌面端直接确认，或在「设置 → IM 接入 → Muse」中显式开启「允许远程审批」。',
              denied: true,
              sessionId,
              summary: 'remote approval disabled',
            }
          }
          const allowed = await ensureSessionAllowed(sessionId)
          if (!allowed.ok) return { text: allowed.error, denied: true, sessionId }
          await ensureConnected(sessionId)

          const kind = typeof args.kind === 'string' ? args.kind : 'permission'
          const approved = args.approved === true
          const feedback = typeof args.feedback === 'string' ? args.feedback : undefined
          const run = getRun(sessionId)
          let sent = false

          if (kind === 'plan') {
            sent = deps.wsBridge.sendPlanApprovalResponse(sessionId, {
              requestId,
              approved,
              feedback,
            })
            if (sent) run.pendingPlans.delete(requestId)
          } else if (kind === 'question') {
            const q = run.pendingQuestions.get(requestId)
            const firstKey = q?.questions?.[0]?.question ?? 'answer'
            sent = deps.wsBridge.sendAskUserResponse(sessionId, {
              requestId,
              answers: [{ question: firstKey, answer: feedback ?? (approved ? '确认' : '取消') }],
            })
            if (sent) run.pendingQuestions.delete(requestId)
          } else {
            sent = deps.wsBridge.sendPermissionResponse(sessionId, {
              requestId,
              allowed: approved,
              alwaysAllow: args.alwaysAllow === true,
              denyMessage: !approved ? feedback : undefined,
            })
            if (sent) run.pendingPermissions.delete(requestId)
          }

          if (sent && pendingSummary(run).length === 0 && run.phase === 'waiting_approval') {
            run.phase = 'running'
          }
          const payload = { sessionId, requestId, kind, approved, sent }
          return {
            text: sent
              ? `已提交审批决定（${kind} / ${approved ? '批准' : '拒绝'}）。`
              : '提交审批决定失败（会话连接不可用）。',
            structuredContent: payload,
            isError: !sent,
            sessionId,
            summary: `${kind}:${approved ? 'allow' : 'deny'}`,
          }
        }

        default:
          return { text: `未知工具：${name}`, isError: true }
      }
    },
  }
}

function normalizeCustomPublicOrigin(raw?: string): string | null {
  const trimmed = (raw ?? '').trim().replace(/\/+$/, '')
  if (!trimmed) return null
  try {
    const u = new URL(trimmed)
    if (u.protocol !== 'https:' && u.protocol !== 'http:') return null
    return u.origin
  } catch {
    return null
  }
}

export async function runMuseAdapter(opts: {
  config: MuseAdapterConfig
  serverBaseUrl: string
  authToken: string
  defaultWorkDir: string
  allowedProjectRoots: string[]
  health: WorkerHealthReporter
}): Promise<() => Promise<void>> {
  const { config, serverBaseUrl, authToken, defaultWorkDir, allowedProjectRoots, health } = opts
  const accessToken = config.accessToken?.trim() ?? ''
  if (!accessToken) {
    throw new Error('Muse Access Token 尚未配置')
  }

  const tunnelMode: MuseTunnelMode =
    config.tunnelMode === 'named' || config.tunnelMode === 'custom' ? config.tunnelMode : 'quick'
  const localPort =
    typeof config.localPort === 'number' &&
    Number.isInteger(config.localPort) &&
    config.localPort >= 1024 &&
    config.localPort <= 65535
      ? config.localPort
      : DEFAULT_MUSE_LOCAL_PORT
  const syncWaitSec =
    typeof config.syncWaitSec === 'number' && Number.isFinite(config.syncWaitSec)
      ? Math.max(5, Math.min(120, Math.round(config.syncWaitSec)))
      : DEFAULT_SYNC_WAIT_SEC
  const allowRemoteApproval = config.allowRemoteApproval === true

  const httpClient = new ImHttpClient(serverBaseUrl, authToken, allowedProjectRoots)
  const wsBridge = new ImWsBridge(serverBaseUrl, authToken)

  let publicOrigin: string | null = normalizeCustomPublicOrigin(config.publicUrl)
  let tunnelHandle: MuseCloudflareTunnelHandle | null = null
  let stopping = false
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null

  const verifyPairingCode: MuseMcpServerHandlers['verifyPairingCode'] = async (code, clientName) => {
    try {
      const headers: Record<string, string> = { 'content-type': 'application/json' }
      if (authToken) headers.authorization = `Bearer ${authToken}`
      const res = await fetch(`${serverBaseUrl.replace(/\/$/, '')}/api/adapters/pairing/consume`, {
        method: 'POST',
        headers,
        body: JSON.stringify({
          platform: 'muse',
          code,
          userId: `muse-oauth:${clientName}:${Date.now()}`,
          displayName: clientName || 'Meta Muse (OAuth)',
        }),
        signal: AbortSignal.timeout(8_000),
      })
      const data = (await res.json().catch(() => null)) as
        | { ok: true }
        | { ok: false; reason?: 'none' | 'expired' | 'mismatch' }
        | null
      if (data?.ok) return { ok: true }
      return { ok: false, reason: data?.reason ?? 'mismatch' }
    } catch {
      return { ok: false, reason: 'error' }
    }
  }

  let mcpServer!: MuseMcpServer
  const handlers = createMuseToolsHandlers({
    httpClient,
    wsBridge,
    defaultWorkDir,
    allowedProjectRoots,
    allowRemoteApproval,
    syncWaitSec,
    verifyPairingCode,
    onInbound: () => health.markInbound(),
    onOutbound: () => health.markOutbound(),
    onStatsChange: stats => {
      health.patchMeta({
        activeMcpSessions: stats.activeMcpSessions,
        oauthClientCount: stats.oauthClientCount,
        recentCalls: stats.recentCalls,
      })
    },
  })

  mcpServer = new MuseMcpServer({
    getAccessToken: () => accessToken,
    getPublicOrigin: () => publicOrigin,
    handlers,
  })

  const localServer = Bun.serve({
    hostname: '127.0.0.1',
    port: localPort,
    fetch(req, srv) {
      const ip =
        req.headers.get('cf-connecting-ip')?.trim() ||
        req.headers.get('x-forwarded-for')?.split(',')[0]?.trim() ||
        srv.requestIP(req)?.address ||
        '127.0.0.1'
      return mcpServer.handleRequest(req, ip)
    },
  })

  const boundPort = localServer.port ?? localPort
  const actualLocalUrl = `http://127.0.0.1:${boundPort}/mcp`
  console.log(`[im:muse] Local MCP server listening on ${actualLocalUrl}`)

  const pushEndpointMeta = (phase: 'starting' | 'registering' | 'ready' | 'local' | 'error') => {
    health.patchMeta({
      localUrl: actualLocalUrl,
      endpointUrl: publicOrigin ? `${publicOrigin}/mcp` : actualLocalUrl,
      tunnelMode,
      tunnelPhase: phase,
      ...mcpServer.getStats(),
    })
  }

  if (tunnelMode === 'custom') {
    pushEndpointMeta(publicOrigin ? 'ready' : 'local')
    health.setOnline(publicOrigin ? `Custom (${new URL(publicOrigin).hostname})` : `Local :${localServer.port}`)
  } else {
    const startTunnelLoop = async (): Promise<void> => {
      if (stopping) return
      if (tunnelMode === 'named' && !config.tunnelToken?.trim()) {
        health.setError('Named Tunnel 模式需要先填写 Cloudflare Tunnel Token', 'CONFIG_MISSING')
        pushEndpointMeta('error')
        return
      }
      pushEndpointMeta('starting')
      const { proxyUrl } = await resolveRemoteAccessProxy().catch(() => ({ proxyUrl: null }))
      try {
        const handle = await startMuseCloudflareTunnel({
          mode: tunnelMode,
          localPort: boundPort,
          token: config.tunnelToken,
          proxyUrl,
          onPhase: phase => pushEndpointMeta(phase),
          onExit: (code, signal) => {
            if (stopping) return
            tunnelHandle = null
            health.setReconnecting(`Cloudflare 隧道已断开 (code=${code ?? 'null'}, signal=${signal ?? 'none'})，正在重连...`)
            pushEndpointMeta('starting')
            reconnectTimer = setTimeout(() => {
              reconnectTimer = null
              void startTunnelLoop()
            }, 3_000)
          },
        })
        if (stopping) {
          await handle.stop()
          return
        }
        tunnelHandle = handle
        if (tunnelMode === 'quick' && handle.url) {
          publicOrigin = handle.url
        }
        pushEndpointMeta('ready')
        const hostLabel = publicOrigin ? new URL(publicOrigin).hostname : 'Named Tunnel'
        health.setOnline(`${tunnelMode === 'quick' ? 'Quick Tunnel' : 'Named Tunnel'} · ${hostLabel}`)
        console.log(`[im:muse] Tunnel online → ${publicOrigin ? `${publicOrigin}/mcp` : actualLocalUrl}`)
      } catch (err) {
        if (stopping) return
        const msg = err instanceof Error ? err.message : String(err)
        console.error('[im:muse] Cloudflare tunnel failed:', msg)
        health.setError(msg, 'TUNNEL_ERROR')
        pushEndpointMeta('error')
        // 10s 后自动重试（除非 Named Token 明确被拒）
        if (!/Token 无效/i.test(msg)) {
          reconnectTimer = setTimeout(() => {
            reconnectTimer = null
            void startTunnelLoop()
          }, 10_000)
        }
      }
    }

    await startTunnelLoop()
  }

  return async () => {
    stopping = true
    if (reconnectTimer) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
    if (tunnelHandle) {
      await tunnelHandle.stop().catch(() => {})
      tunnelHandle = null
    }
    mcpServer.close()
    wsBridge.closeAll()
    try {
      localServer.stop(true)
    } catch {
      /* ignore */
    }
  }
}
