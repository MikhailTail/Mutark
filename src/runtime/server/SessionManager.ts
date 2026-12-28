/**
 * SessionManager —— 会话生命周期 + 事件广播
 *
 * 负责：
 *   - 创建/加载会话（SessionRunner + EventLog + SQLite 记录）
 *   - 把每个会话的事件广播给所有订阅该 session 的 WS 客户端
 *   - 处理重连：客户端带 lastSeq，从 EventLog 回放增量
 *
 * 单进程模型：所有会话在同一 Server 进程内，agent loop 以 async 方式运行。
 * （P1 阶段如需隔离可把每个 SessionRunner 迁到 worker_threads，接口不变。）
 */

import { join, resolve, relative, isAbsolute, delimiter as pathDelimiter } from 'node:path'
import { homedir } from 'node:os'
import { rm } from 'node:fs/promises'
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import type { MutarkEvent, Seq } from '../shared/events.js'
import { EventLog } from '../persist/jsonl.js'
import { FileCheckpointStore, type RevertFilePreview, type RevertFilesResult } from '../persist/checkpoints.js'
import { readFileContent } from './fsApi.js'
import { IndexDb } from '../persist/sqlite.js'
import { writeJsonAtomicSync } from '../persist/atomic.js'
import { encryptSecret, decryptSecret } from '../persist/secret.js'
import { SessionRunner, type SessionRunnerOptions } from '../loop/SessionRunner.js'
import { createModelClient, type ProviderConfig } from '../proxy/provider.js'
import {
  DEFAULT_CONTEXT_WINDOW,
  resolveContextWindow,
  modelKey,
  presetContextWindow,
  rememberMeasuredWindow,
  loadMeasuredWindows,
  snapshotMeasuredWindows,
  type WindowSource,
} from '../proxy/contextWindow.js'
import { getPreset } from '../proxy/presets.js'
import { fetchModels, discoverContextWindow, findContextWindowForModel } from '../proxy/probe.js'
import type { ChatMessage } from '../proxy/types.js'
import { getBuiltinTools } from '../tools/builtin.js'
import { AgentOrchestrator } from '../orchestrator/AgentOrchestrator.js'
import { createOrchestratorTools } from '../orchestrator/orchestratorTools.js'
import { AskUserQuestionTool } from '../tools/askUser.js'
import { ExitPlanModeTool } from '../tools/planMode.js'
import { SkillTool, expandSkillBody, stripSkillFrontmatter } from '../tools/skill.js'
import { ComputerUseTool } from '../tools/computerUse.js'
import { BrowserUseTool } from '../tools/browserUse.js'
import { MemoryTool } from '../tools/memory.js'
import { SessionReferenceTool, registerSessionRefHooks } from '../tools/sessionRef.js'
import { addMemory, formatMemoriesForPrompt, loadMemories, loadMemorySettings } from '../memory/store.js'
import { loadAll as loadAllSkills, setEnabled as setSkillEnabledCfg, getByName as getSkillByName } from '../skills/registry.js'
import { builtinPluginsRoot, loadPluginRules, setPluginEnabled as setPluginEnabledCfg } from '../plugins/registry.js'
import { McpManager } from '../mcp/manager.js'
import { createMcpTools } from '../mcp/tools.js'
import { AgentRegistry } from '../agents/registry.js'
import type { AgentSummary } from '../agents/types.js'
import type { SkillRecord } from '../skills/types.js'
import { SwarmManager } from '../swarm/SwarmManager.js'
import { swarmEnabled } from '../swarm/flags.js'

type Subscriber = (event: MutarkEvent) => void

/**
 * 解析额外允许的工具访问根目录：provider.allowedRoots 与环境变量 MUTARK_ALLOWED_ROOTS
 * （按系统路径分隔符分隔）合并去重。默认返回空数组 → 工具只能访问 cwd。
 */
function resolveAllowedRoots(provider: ProviderConfig): string[] {
  const out: string[] = []
  const push = (p?: string | null) => {
    const v = (p ?? '').trim()
    if (v && !out.includes(v)) out.push(v)
  }
  for (const r of provider.allowedRoots ?? []) push(r)
  const env = process.env.MUTARK_ALLOWED_ROOTS
  if (env) for (const r of env.split(pathDelimiter)) push(r)
  return out
}

export interface CreateSessionParams {
  sessionId?: string
  cwd: string
  provider: ProviderConfig
  systemPrompt?: string
  model?: string
  /** 执行权限模式（照搬 cc-haha） */
  permissionMode?: import('../permissions/mode.js').PermissionMode
  /** 测试/扩展：覆盖默认 modelClient 创建 */
  modelClientFactory?: (p: ProviderConfig) => import('../proxy/types.js').ModelClient
  /** 内部：从历史会话恢复。此时 provider 里的 contextWindow 若是自动快照则不应视为用户覆盖 */
  restoring?: boolean
  /** 内部：定时任务后台非交互模式（遇到需审批工具立即拒绝而非挂起 5 分钟） */
  headlessScheduled?: boolean
}

export class SessionManager {
  private sessions = new Map<string, SessionRunner>()
  private orchestrators = new Map<string, AgentOrchestrator>()
  private swarms = new Map<string, SwarmManager>()
  private eventLogs = new Map<string, EventLog>()
  private checkpoints = new Map<string, FileCheckpointStore>()
  private subscribers = new Map<string, Set<Subscriber>>()
  private sessionCwd = new Map<string, string>()
  private sessionModelInfo = new Map<string, { model: string; providerId?: string }>()
  private sessionCustomSystemPrompt = new Map<string, string | undefined>()
  private sessionAborts = new Map<string, AbortController>()
  /** 会话级可变模型/客户端引用（供 summarize/extractMemories/Swarm 动态读取，热切供应商即时生效） */
  private sessionClientRefs = new Map<
    string,
    { client: import('../proxy/types.js').ModelClient; model: string; provider: ProviderConfig }
  >()
  /** 合并同 sessionId 的并发 restoreSession 请求，防止构造双份 EventLog/Runner 写坏日志 */
  private restoring = new Map<string, Promise<boolean>>()
  private baseDir: string
  private db: IndexDb
  private closed = false
  /** 内置 agent 注册表（模型覆盖存 <baseDir>/agent-settings.json） */
  private agentRegistry: AgentRegistry
  /** 持久化 MCP 运行时（用户 mcp.json + 已启用插件声明的 MCP 服务器） */
  private mcpManager: McpManager

  constructor(baseDir = join(homedir(), '.mutark')) {
    this.baseDir = baseDir
    this.agentRegistry = new AgentRegistry(baseDir)
    this.mcpManager = new McpManager({
      onChange: () => {
        if (!this.closed) this.refreshActiveSessionToolsAndPrompts()
      },
    })
    void this.mcpManager.syncAll().catch(() => {
      /* 后台预热失败不影响应用启动 */
    })
    registerSessionRefHooks({
      listSessions: () =>
        this.listVisibleSessions().map(s => ({
          id: s.id,
          title: s.title,
          cwd: s.cwd,
          model: s.model ?? undefined,
          updatedAt: s.updatedAt,
        })),
      readSession: async (sessionId, limit = 20) => {
        const row = this.db.getSession(sessionId)
        if (!row) return null
        const events = await this.replaySince(sessionId, 0)
        const messages: Array<{ role: string; text: string }> = []
        for (const e of events) {
          const p = e.payload as Record<string, unknown> | null
          if (e.type === 'user_message') {
            const t = extractUserText(p)
            if (t) messages.push({ role: 'user', text: t.slice(0, 2000) })
          } else if (e.type === 'assistant_message') {
            const t = extractAssistantText(p)
            if (t) messages.push({ role: 'assistant', text: t.slice(0, 2000) })
          }
        }
        return {
          title: row.title,
          cwd: row.cwd,
          messages: messages.slice(-Math.min(60, Math.max(1, limit))),
        }
      },
    })
    this.db = new IndexDb(join(baseDir, 'index.sqlite'))
    // 恢复上次探测到的上下文窗口（例如 1M）。否则应用重启后会退回默认 200k。
    try {
      const file = join(baseDir, 'context-windows.json')
      if (existsSync(file)) loadMeasuredWindows(JSON.parse(readFileSync(file, 'utf-8')) as Record<string, unknown>)
    } catch {
      /* 缓存损坏时忽略，后续探测会覆盖 */
    }
  }

  /** 持久化探测到的上下文窗口缓存（原子写防损坏） */
  private persistMeasuredWindows(): void {
    try {
      writeJsonAtomicSync(join(this.baseDir, 'context-windows.json'), snapshotMeasuredWindows())
    } catch {
      /* 写失败不影响运行 */
    }
  }

  async createSession(params: CreateSessionParams): Promise<string> {
    const sessionId = params.sessionId ?? crypto.randomUUID()
    const sessionDir = join(this.baseDir, 'sessions', sessionId)
    const eventLog = new EventLog(sessionDir, sessionId)
    await eventLog.init()
    this.eventLogs.set(sessionId, eventLog)

    const modelClient = params.modelClientFactory
      ? params.modelClientFactory(params.provider)
      : createModelClient(params.provider)

    // 解析上下文窗口：用户显式设置 > measured（已持久化）> known > preset > 默认。
    // 恢复历史会话时，旧 providerJson 里的 contextWindow 可能只是上次自动探测的快照，
    // 只有带 contextWindowExplicit 标记时才当作真正的用户覆盖。
    const model = params.model ?? params.provider.defaultModel
    const explicitWindow =
      params.provider.contextWindowExplicit === true ||
      (!params.restoring &&
        typeof params.provider.contextWindow === 'number' &&
        params.provider.contextWindow > 0)
        ? params.provider.contextWindow
        : undefined
    // 旧数据没有 contextWindowExplicit 标记：仅当有真正的 contextWindowHint，
    // 或旧 contextWindow 不是默认 200k 时才作为“上次探测值”沿用；
    // 否则绝不能把默认 200k 误升格成 measured（"运行时探测"）并永久写死。
    const legacyHint = explicitWindow
      ? undefined
      : typeof params.provider.contextWindowHint === 'number' && params.provider.contextWindowHint > 0
        ? params.provider.contextWindowHint
        : params.restoring &&
            typeof params.provider.contextWindow === 'number' &&
            params.provider.contextWindow > 0 &&
            params.provider.contextWindow !== DEFAULT_CONTEXT_WINDOW
          ? params.provider.contextWindow
          : undefined
    const resolved = resolveContextWindow(
      model,
      undefined,
      modelKey(params.provider.apiFormat, params.provider.baseURL, model),
      presetContextWindow(getPreset(params.provider.providerId), model),
      legacyHint,
    )
    const contextWindow = explicitWindow ?? resolved.value
    const contextSource = explicitWindow ? 'api' : resolved.source
    // 仅当 resolved 来自真实上游上限（api / measured）且非恢复历史会话时才拦截超限，
    // 避免用户为 1M 模型手动设置 >200k 窗口后在未命中缓存时重启恢复报错永久打不开。
    const hasAuthoritativeCap = resolved.source === 'api' || resolved.source === 'measured'
    if (explicitWindow && hasAuthoritativeCap && explicitWindow > resolved.value) {
      if (!params.restoring) {
        const fmt = (n: number) => (n >= 1_000_000 ? `${(n / 1_000_000).toFixed(1)}M` : `${Math.round(n / 1000)}k`)
        throw new Error(`上下文长度 ${fmt(explicitWindow)} 超过模型 ${model} 的上限 ${fmt(resolved.value)}`)
      }
    }

    // 可变会话模型/客户端持有者：setModel 热切换供应商或模型后，摘要器与记忆提取器自动生效
    const clientRef = { client: modelClient, model, provider: params.provider }
    this.sessionClientRefs.set(sessionId, clientRef)
    const summarize = (oldMessages: ChatMessage[]) => makeSummarizer(clientRef.client, clientRef.model)(oldMessages)
    const extractMemories = (u: string, a: string, c: string) =>
      makeMemoryExtractor(clientRef.client, clientRef.model)(u, a, c)
    let lastUserTurn = ''
    let lastAssistantTurn = ''

    // 会话级 abort 控制器（供编排器与主 loop 共享中断信号；delete/close/shutdown 时触发并释放）
    const sessionAbort = new AbortController()
    this.sessionAborts.set(sessionId, sessionAbort)
    this.sessionCustomSystemPrompt.set(sessionId, params.systemPrompt)

    // runner 在编排器之后创建；子 agent 的权限审批要复用 runner 的同一套机制，
    // 因此用可变持有者延迟解引用（编排器真正执行工具时 runner 已就绪）。
    let runnerRef: SessionRunner | null = null

    // 编排器事件 → 落盘 + 同步 lastSeq + 广播
    const emitAndTrack = (event: MutarkEvent) => {
      try {
        this.db.updateSessionSeq(sessionId, event.seq)
      } catch {
        /* 会话记录可能尚未插入或已删除 */
      }
      this.broadcast(sessionId, event)

      const p = event.payload as unknown as Record<string, unknown> | null
      if (event.type === 'user_message') {
        const text = extractUserText(p)
        if (text) {
          lastUserTurn = text
          lastAssistantTurn = ''
        }
      } else if (event.type === 'assistant_message') {
        const text = extractAssistantText(p)
        if (text) lastAssistantTurn = lastAssistantTurn ? `${lastAssistantTurn}\n${text}` : text
      } else if (event.type === 'status' && p?.status === 'idle' && lastUserTurn && lastAssistantTurn) {
        const u = lastUserTurn
        const a = lastAssistantTurn
        lastUserTurn = ''
        lastAssistantTurn = ''
        if (loadMemorySettings().autoSave && !this.closed) {
          void extractMemories(u, a, params.cwd)
            .then(saved => {
              if (saved.length > 0) {
                this.emitNotice(sessionId, `已自动保存 ${saved.length} 条记忆（可在「设置 → 记忆」管理）`, 'info')
              }
            })
            .catch(() => {
              /* 后台记忆提取失败不影响主对话 */
            })
        }
      }
    }

    const emitOrch = async (type: MutarkEvent['type'], payload: unknown): Promise<void> => {
      const event = await eventLog.append(type, payload)
      emitAndTrack(event)
    }

    const orchestrator = new AgentOrchestrator({
      sessionId,
      cwd: params.cwd,
      allowedRoots: resolveAllowedRoots(params.provider),
      modelClient,
      tools: [...getBuiltinTools(), SkillTool, MemoryTool, SessionReferenceTool],
      systemPrompt: composeSystemPrompt(params.cwd, params.systemPrompt, { model: params.model ?? params.provider.defaultModel, providerId: params.provider.providerId }, this.baseDir),
      model: params.model ?? params.provider.defaultModel,
      maxTokens: 0,
      emitAgentSpawned: p => {
        void emitOrch('agent_spawned', p)
        this.db.upsertAgent({
          agentId: p.agentId,
          sessionId,
          name: p.name,
          role: p.role ?? null,
          parentAgentId: p.parentAgentId ?? null,
          teamName: p.teamName ?? null,
          worktree: p.worktree ?? null,
          planId: p.planId ?? null,
          status: 'running',
          color: p.color ?? null,
          agentType: p.agentType,
          updatedAt: Date.now(),
        })
      },
      emitAgentStatus: (agentId, status, detail) => void emitOrch('agent_status', { agentId, status, detail }),
      emitAgentMessage: p => void emitOrch('agent_message', p),
      emitAgentActivity: p =>
        this.broadcast(sessionId, {
          v: 1,
          sessionId,
          seq: 0,
          ts: Date.now(),
          type: 'agent_activity',
          payload: p,
        } as MutarkEvent),
      emitMailbox: m =>
        void emitOrch('mailbox_event', {
          messageId: m.id,
          from: m.from,
          to: m.to,
          type: m.type,
          summary: m.summary,
        }),
      // 子 agent 的权限审批复用主会话 runner 的同一套机制（同一 UI、同一事件日志、同一超时）
      requestPermission: req =>
        runnerRef ? runnerRef.requestPermission(req) : Promise.resolve({ allowed: false, denyMessage: '会话尚未就绪' }),
      askUser: req =>
        runnerRef
          ? runnerRef.requestAskUserFromAgent(req)
          : Promise.resolve({ answers: [{ question: req.questions[0]?.question ?? '', answer: '（会话尚未就绪）' }] }),
      permissionMode: params.permissionMode,
      contextWindow,
      summarize,
      getSessionProvider: () => ({ provider: clientRef.provider, model: clientRef.model }),
      // 团队计划变更 → 事件 + sqlite（team_plans 表）
      emitPlanChanged: p => {
        void emitOrch('plan_changed', {
          planId: p.planId,
          teamName: p.teamName,
          revision: p.revision,
          state: p.state,
          members: p.members,
          tasks: p.tasks,
        })
        this.db.upsertPlan(p.planId, sessionId, p.teamName, p.revision, p.state, JSON.stringify(p))
      },
      signal: sessionAbort.signal,
    })

    // 任务板变更 → 事件 + SQLite
    orchestrator.taskboard.subscribe(t => {
      void emitOrch('task_updated', {
        taskId: t.taskId,
        subject: t.subject,
        status: t.status,
        ownerId: t.ownerId,
        blockedBy: t.blockedBy,
        assignee: t.ownerId,
      })
      this.db.upsertTask({
        taskId: t.taskId,
        sessionId,
        subject: t.subject,
        description: t.description ?? null,
        status: t.status,
        ownerId: t.ownerId ?? null,
        blockedBy: JSON.stringify(t.blockedBy),
        updatedAt: t.updatedAt,
      })
    })

    // 主 agent 工具池 = 内置工具 + 技能 + 记忆 + 跨会话引用 + 编排工具 + 操作电脑 + 浏览器操控 + MCP 工具
    const tools = [
      ...getBuiltinTools(),
      SkillTool,
      MemoryTool,
      SessionReferenceTool,
      AskUserQuestionTool,
      ExitPlanModeTool,
      ComputerUseTool,
      BrowserUseTool,
      ...createOrchestratorTools(orchestrator, this.agentRegistry),
      ...createMcpTools(this.mcpManager),
    ]

    const opts: SessionRunnerOptions = {
      sessionId,
      baseDir: this.baseDir,
      cwd: params.cwd,
      modelClient,
      tools,
      toolSpec: {},
      systemPrompt: composeSystemPrompt(params.cwd, params.systemPrompt, { model: params.model ?? params.provider.defaultModel, providerId: params.provider.providerId }, this.baseDir),
      model: params.model ?? params.provider.defaultModel,
      maxTokens: 0,
      permissionMode: params.permissionMode,
      ...(params.headlessScheduled ? { permissionTimeoutMs: 1 } : {}),
      allowedRoots: resolveAllowedRoots(params.provider),
      summarize,
      contextWindow,
      contextSource,
      eventLog,
      onEvent: event => emitAndTrack(event),
      // 瞬态流式增量：只广播，不落盘（seq 用 0，前端只按 type 处理）
      onTransient: (type, payload) =>
        this.broadcast(sessionId, {
          v: 1,
          sessionId,
          seq: 0,
          ts: Date.now(),
          type,
          payload,
        } as MutarkEvent),
      externalSignal: sessionAbort.signal,
      // 计划批准等运行时自发的模式切换：落盘 + 同步子 agent/swarm + 通知前端
      onPermissionModeChanged: mode => this.setPermissionMode(sessionId, mode),
      getSessionProvider: () => ({ provider: clientRef.provider, model: clientRef.model }),
      onBeforeFileWrite: (turnIndex, absPath) =>
        this.getCheckpointStore(sessionId).recordBeforeWrite(turnIndex, absPath),
    }

    const runner = new SessionRunner(opts)
    runnerRef = runner
    await runner.restore()
    // 恢复历史会话时，用刚解析出的上下文窗口覆盖回放里最后一条旧 context_usage（否则重开会显示 200k）
    if (params.restoring) await runner.refreshContextUsage()
    this.sessions.set(sessionId, runner)
    this.orchestrators.set(sessionId, orchestrator)
    this.sessionCwd.set(sessionId, params.cwd)
    this.sessionModelInfo.set(sessionId, {
      model: params.model ?? params.provider.defaultModel,
      providerId: params.provider.providerId,
    })

    // Swarm（对齐 Antigravity native swarm）：会话级互斥的第二种多 Agent 模式。
    // 未启用 flag 时不创建，legacy 行为完全不变。
    if (swarmEnabled()) {
      try {
        const swarm = await SwarmManager.load({
          sessionId,
          sessionDir,
          cwd: params.cwd,
          modelClient,
          // 完整 legacy 工具集：退出 swarm 时原样恢复；进入 swarm 时由 SwarmManager 过滤掉编排工具
          coordinatorBaseTools: tools,
          memberBaseTools: [...getBuiltinTools(), SkillTool],
          baseSystemPrompt: composeSystemPrompt(params.cwd, params.systemPrompt, { model, providerId: params.provider.providerId }, this.baseDir),
          model,
          maxTokens: 0,
          contextWindow,
          permissionMode: params.permissionMode,
          summarize,
          getSessionProvider: () => ({ provider: clientRef.provider, model: clientRef.model }),
          requestPermission: req =>
            runnerRef
              ? runnerRef.requestPermission(req)
              : Promise.resolve({ allowed: false, denyMessage: '会话尚未就绪' }),
          runner,
          signal: sessionAbort.signal,
          emit: (type, payload) => {
            void emitOrch(type, payload)
          },
          emitAgentActivity: p =>
            this.broadcast(sessionId, {
              v: 1,
              sessionId,
              seq: 0,
              ts: Date.now(),
              type: 'agent_activity',
              payload: { ...p, scope: 'swarm' },
            }),
          listModels: async opts => {
            const curProv = clientRef.provider
            const curModel = clientRef.model
            const presets = [
              curModel,
              curProv.defaultModel,
              ...(getPreset(curProv.providerId)?.suggestedModels ?? []),
            ].filter((m): m is string => Boolean(m))
            const uniquePresets = [...new Set(presets)]
            if (!opts?.all) return uniquePresets
            try {
              const res = await fetchModels({
                apiFormat: curProv.apiFormat,
                baseURL: curProv.baseURL,
                apiKey: curProv.apiKey,
                model: curModel,
              })
              if (res.ok && res.models.length > 0) {
                return [...new Set([...uniquePresets, ...res.models])]
              }
              return uniquePresets
            } catch {
              return uniquePresets
            }
          },
          monitorIntervalMs: process.env.MUTARK_SWARM_MONITOR_MS
            ? Number(process.env.MUTARK_SWARM_MONITOR_MS)
            : undefined,
        })
        this.swarms.set(sessionId, swarm)
      } catch (err) {
        console.error('[mutark] swarm 初始化失败:', err)
      }
    }

    const now = Date.now()
    const existing = this.db.getSession(sessionId)
    this.db.upsertSession({
      id: sessionId,
      cwd: params.cwd,
      title: existing?.title ?? '',
      createdAt: existing?.createdAt ?? now,
      updatedAt: now,
      lastSeq: eventLog.currentSeq,
    })
    // 刷新全局活动 provider（有有效 apiKey 时），供旧会话恢复时回退使用
    if (params.provider.apiKey) this.saveActiveProvider(params.provider)
    // 记录恢复所需的元信息（不覆盖已有标题）
    this.db.updateSessionMeta(sessionId, {
      model: params.model ?? params.provider.defaultModel,
      permissionMode: params.permissionMode ?? 'default',
      providerJson: JSON.stringify({
        providerId: params.provider.providerId,
        apiFormat: params.provider.apiFormat,
        // apiKey 落盘加密（避免数据库/备份被拷走后明文泄漏）
        apiKey: encryptSecret(params.provider.apiKey, this.baseDir),
        baseURL: params.provider.baseURL,
        defaultModel: params.provider.defaultModel,
        contextWindow,
        ...(explicitWindow ? { contextWindowExplicit: true } : {}),
        ...(legacyHint ? { contextWindowHint: legacyHint } : {}),
      }),
    })

    // 自动探测模型真实上下文窗口（不阻塞会话创建）：
    //   1) 问 provider 的 /models 拿 context_length
    //   2) 拿不到再发最小探测请求，从错误信息解析
    // 只有用户显式指定 contextWindow 或处于离线测试环境（非本机回环端点）时跳过。
    if (!explicitWindow && !shouldSkipContextProbe(params.provider.baseURL)) {
      void this.probeContextWindow(sessionId, params.provider, model, contextWindow)
    }

    return sessionId
  }

  /** 异步探测模型真实窗口；拿到且与当前不同则热更新 */
  private async probeContextWindow(
    sessionId: string,
    provider: ProviderConfig,
    model: string,
    current: number,
  ): Promise<void> {
    const cfg = { apiFormat: provider.apiFormat, baseURL: provider.baseURL, apiKey: provider.apiKey, model }
    const key = modelKey(provider.apiFormat, provider.baseURL, model)
    let found: number | undefined
    const probeSignal = AbortSignal.timeout(15_000)
    try {
      // 1) /models 元数据（支持忽略大小写与去前缀匹配）
      const r = await fetchModels(cfg, probeSignal)
      const fromCatalog = r.ok ? findContextWindowForModel(r.contextWindows, model) : undefined
      if (fromCatalog && fromCatalog > 0) {
        found = fromCatalog
      }
      // 2) 降级：探测请求
      if (!found) {
        const d = await discoverContextWindow(cfg, probeSignal)
        if (d && d > 0) found = d
      }
      if (!found) {
        console.warn(`[context-probe] 未获取到模型 ${model} 的上下文窗口 (endpoint=${r.endpointTried ?? cfg.baseURL ?? 'default'}, ok=${r.ok}, err=${r.error ?? 'none'}, catalogCount=${r.contextWindows ? Object.keys(r.contextWindows).length : 0})`)
      }
    } catch (err) {
      console.warn(`[context-probe] 探测异常 (${model}):`, err instanceof Error ? err.message : String(err))
      return // 探测失败保持当前值
    }
    if (!found || !Number.isFinite(found) || found <= 0) return
    rememberMeasuredWindow(key, found)
    // 持久化探测缓存：全局生效
    this.persistMeasuredWindows()
    // 竞态守卫：仅当会话仍在使用被探测模型且用户未显式覆盖上下文上限时才回写该会话
    const curRow = this.db.getSession(sessionId)
    if (!curRow || (curRow.model && curRow.model !== model)) return
    try {
      const p = curRow.providerJson ? (JSON.parse(curRow.providerJson) as Record<string, unknown>) : null
      if (p?.contextWindowExplicit === true) return
    } catch {
      /* ignore */
    }
    this.persistContextHint(sessionId, found)
    if (found !== current) {
      // 热更新（runner.setContextLimit 会顺带 emit context_usage 让 UI 刷新）
      this.applyContextLimit(sessionId, found, 'measured')
    }
  }

  /** 把探测值写回该会话的 providerJson 作为 hint（不算用户显式设置） */
  private persistContextHint(sessionId: string, window: number): void {
    const row = this.db.getSession(sessionId)
    if (!row?.providerJson) return
    try {
      const p = JSON.parse(row.providerJson) as Record<string, unknown>
      p.contextWindowHint = window
      p.contextWindow = window
      this.db.updateSessionMeta(sessionId, { providerJson: JSON.stringify(p) })
    } catch {
      /* 忽略损坏的 providerJson */
    }
  }

  /** 全局活动 provider 文件（对齐 cc-haha：key 全局实时读取，会话不依赖旧快照） */
  private activeProviderPath(): string {
    return join(this.baseDir, 'active-provider.json')
  }

  /** 保存当前活动 provider（创建会话时刷新；apiKey 加密落盘） */
  saveActiveProvider(provider: ProviderConfig): void {
    try {
      if (!existsSync(this.baseDir)) mkdirSync(this.baseDir, { recursive: true })
      const data = {
        providerId: provider.providerId,
        apiFormat: provider.apiFormat,
        apiKey: encryptSecret(provider.apiKey, this.baseDir),
        baseURL: provider.baseURL,
        defaultModel: provider.defaultModel,
      }
      writeFileSync(this.activeProviderPath(), JSON.stringify(data, null, 2), 'utf-8')
    } catch {
      /* 忽略写入失败 */
    }
  }

  /** 读取全局活动 provider（解密 apiKey）；无则返回 null */
  private loadActiveProvider(): { providerId: string; apiFormat: any; apiKey: string; baseURL?: string; defaultModel: string } | null {
    try {
      const p = JSON.parse(readFileSync(this.activeProviderPath(), 'utf-8'))
      if (typeof p.apiKey === 'string') p.apiKey = decryptSecret(p.apiKey, this.baseDir)
      return p
    } catch {
      return null
    }
  }

  /**
   * 恢复历史会话：若进程内已存在则直接复用；否则按 sqlite 里保存的
   * provider/model/permissionMode 重建 runner（jsonl 事件会自动回放）。
   */
  async restoreSession(sessionId: string): Promise<boolean> {
    if (this.sessions.has(sessionId)) return true
    const inflight = this.restoring.get(sessionId)
    if (inflight) return inflight
    const promise = this.doRestoreSession(sessionId).finally(() => {
      if (this.restoring.get(sessionId) === promise) this.restoring.delete(sessionId)
    })
    this.restoring.set(sessionId, promise)
    return promise
  }

  private async doRestoreSession(sessionId: string): Promise<boolean> {
    if (this.sessions.has(sessionId)) return true
    const row = this.db.getSession(sessionId)
    if (!row) return false
    let provider: ProviderConfig
    try {
      const p = row.providerJson ? JSON.parse(row.providerJson) : null
      if (!p) return false
      // apiKey 可能是密文（脱敏存储）；解密后重建 provider
      if (typeof p.apiKey === 'string') p.apiKey = decryptSecret(p.apiKey, this.baseDir)
      provider = p as ProviderConfig
      // 对齐 cc-haha：会话旧快照若缺 apiKey（或用空 key 建的历史会话），
      // 回退到全局活动 provider，避免"旧会话永久报无认证"。
      const active = this.loadActiveProvider()
      if (active) {
        if (!provider.apiKey) {
          provider.apiKey = active.apiKey
          if (!provider.apiFormat) provider.apiFormat = active.apiFormat
          if (!provider.providerId) provider.providerId = active.providerId
          if (!provider.baseURL) provider.baseURL = active.baseURL
        }
        // 快照无 model 时也回退全局默认模型
        if (!provider.defaultModel) provider.defaultModel = active.defaultModel
      }
    } catch {
      return false
    }
    await this.createSession({
      sessionId,
      cwd: row.cwd,
      provider,
      model: row.model || provider.defaultModel,
      permissionMode: (row.permissionMode as any) || 'default',
      restoring: true,
    })
    // 清理崩溃/重启前遗留的僵尸挂起状态（待审计划、未决权限/提问/计划弹窗、滞留 running 成员）
    await this.cleanupStalePendingState(sessionId)
    return true
  }

  /** 把某会话重启前遗留的挂起请求与待审计划关闭，避免回放出现永远无法交互的僵尸卡片 */
  private async cleanupStalePendingState(sessionId: string): Promise<void> {
    const log = this.eventLogs.get(sessionId) ?? new EventLog(join(this.baseDir, 'sessions', sessionId), sessionId)
    if (!this.eventLogs.has(sessionId)) await log.init()

    const appendAndBroadcast = async (type: MutarkEvent['type'], payload: unknown) => {
      const event = await log.append(type, payload)
      try {
        this.db.updateSessionSeq(sessionId, event.seq)
      } catch {
        /* ignore */
      }
      this.broadcast(sessionId, event)
    }

    // 1) 待审团队计划 → cancelled
    const plans = this.db.listPlans(sessionId).filter(p => p.state === 'review_pending')
    for (const p of plans) {
      this.db.upsertPlan(p.planId, sessionId, p.teamName, p.revision + 1, 'cancelled', p.record)
      await appendAndBroadcast('plan_changed', {
        planId: p.planId,
        teamName: p.teamName,
        revision: p.revision + 1,
        state: 'cancelled',
        feedback: '会话重启，待审计划已作废',
      })
    }

    // 2) 未决的 permission / ask_user / plan_approval 请求 & 滞留 running 的子 agent
    const events = await log.readAll()
    const openPerms = new Set<string>()
    const openAsks = new Set<string>()
    const openPlanApprovals = new Set<string>()
    const runningAgents = new Set<string>()
    for (const e of events) {
      const p = e.payload as any
      if (e.type === 'permission_request' && p?.requestId) openPerms.add(p.requestId)
      else if (e.type === 'permission_resolved' && p?.requestId) openPerms.delete(p.requestId)
      else if (e.type === 'ask_user_request' && p?.requestId) openAsks.add(p.requestId)
      else if (e.type === 'ask_user_resolved' && p?.requestId) openAsks.delete(p.requestId)
      else if (e.type === 'plan_approval_request' && p?.requestId) openPlanApprovals.add(p.requestId)
      else if (e.type === 'plan_approval_resolved' && p?.requestId) openPlanApprovals.delete(p.requestId)
      else if (e.type === 'agent_spawned' && p?.agentId) runningAgents.add(p.agentId)
      else if (e.type === 'agent_status' && p?.agentId) {
        if (p.status === 'running') runningAgents.add(p.agentId)
        else runningAgents.delete(p.agentId)
      }
    }
    for (const requestId of openPerms) {
      await appendAndBroadcast('permission_resolved', { requestId, allowed: false })
    }
    for (const requestId of openAsks) {
      await appendAndBroadcast('ask_user_resolved', { requestId })
    }
    for (const requestId of openPlanApprovals) {
      await appendAndBroadcast('plan_approval_resolved', { requestId, approved: false })
    }
    for (const agentId of runningAgents) {
      await appendAndBroadcast('agent_status', { agentId, status: 'killed', detail: '会话重启，已终止' })
    }
  }

  /** 只热更新 runner/orch 的窗口（不落盘） */
  private applyContextLimit(sessionId: string, contextWindow: number, source?: WindowSource): boolean {
    const runner = this.sessions.get(sessionId)
    const orch = this.orchestrators.get(sessionId)
    if (!runner && !orch) return false
    runner?.setContextLimit(contextWindow, source)
    orch?.setContextLimit(contextWindow)
    this.swarms.get(sessionId)?.setContextLimit(contextWindow)
    return true
  }

  /**
   * 运行时调整上下文窗口（用户手动设置；持久化到 providerJson）。
   * contextWindow <= 0 表示恢复自动：清除用户覆盖并按 measured/known/默认重新解析、重新探测。
   */
  setContextLimit(sessionId: string, contextWindow: number): boolean {
    const row = this.db.getSession(sessionId)
    let provider: ProviderConfig | null = null
    try {
      provider = row?.providerJson ? (JSON.parse(row.providerJson) as ProviderConfig) : null
    } catch {
      provider = null
    }
    const model = row?.model || provider?.defaultModel || ''

    let nextWindow = contextWindow
    let nextSource: WindowSource = 'api'
    if (!(contextWindow > 0)) {
      if (!provider || !model) return false
      const resolved = resolveContextWindow(
        model,
        undefined,
        modelKey(provider.apiFormat, provider.baseURL, model),
        presetContextWindow(getPreset(provider.providerId), model),
      )
      nextWindow = resolved.value
      nextSource = resolved.source
    }
    if (!this.applyContextLimit(sessionId, nextWindow, nextSource)) return false

    if (provider) {
      try {
        provider.contextWindow = nextWindow
        if (contextWindow > 0) provider.contextWindowExplicit = true
        else {
          delete provider.contextWindowExplicit
          delete provider.contextWindowHint
        }
        this.db.updateSessionMeta(sessionId, { providerJson: JSON.stringify(provider) })
      } catch {
        /* 忽略损坏的 providerJson */
      }
      // 恢复自动时重新探测真实窗口
      if (!(contextWindow > 0)) {
        try {
          const decrypted: ProviderConfig = {
            ...provider,
            apiKey: provider.apiKey ? decryptSecret(provider.apiKey, this.baseDir) : '',
          }
          void this.probeContextWindow(sessionId, decrypted, model, nextWindow)
        } catch {
          /* ignore */
        }
      }
    }
    return true
  }

  getRunner(sessionId: string): SessionRunner | undefined {
    return this.sessions.get(sessionId)
  }

  /** 汇总所有历史会话涉及的最近项目目录（供 IM `/projects` 列表使用） */
  getRecentProjects(): Array<{
    projectPath: string
    realPath: string
    projectName: string
    modifiedAt: string
    sessionCount: number
  }> {
    const rows = this.listVisibleSessions()
    const byDir = new Map<
      string,
      { projectPath: string; realPath: string; projectName: string; updatedAt: number; sessionCount: number }
    >()
    for (const row of rows) {
      const cwd = (row.cwd || '').trim()
      if (!cwd) continue
      const normalized = resolve(cwd)
      const key = process.platform === 'win32' ? normalized.toLowerCase() : normalized
      const existing = byDir.get(key)
      if (existing) {
        existing.sessionCount += 1
        if ((row.updatedAt ?? 0) > existing.updatedAt) existing.updatedAt = row.updatedAt ?? 0
      } else {
        const parts = normalized.split(/[\\/]+/).filter(Boolean)
        byDir.set(key, {
          projectPath: normalized,
          realPath: normalized,
          projectName: parts[parts.length - 1] || normalized,
          updatedAt: row.updatedAt ?? 0,
          sessionCount: 1,
        })
      }
    }
    return [...byDir.values()]
      .filter(p => existsSync(p.realPath))
      .sort((a, b) => b.updatedAt - a.updatedAt)
      .map(p => ({
        projectPath: p.projectPath,
        realPath: p.realPath,
        projectName: p.projectName,
        modifiedAt: new Date(p.updatedAt || Date.now()).toISOString(),
        sessionCount: p.sessionCount,
      }))
  }

  /** 汇总全部可见会话的实时活性（供手机端首页「等你决定 / 进行中 / 最近」分组） */
  getSessionsActivity(): Array<{
    sessionId: string
    status: 'waiting' | 'running' | 'idle'
    waitingKind?: 'permission' | 'question' | 'plan'
    pendingCount: number
    runningSince: number | null
    activeSubagents: number
    swarmActive: boolean
  }> {
    const rows = this.listVisibleSessions()
    return rows.map(row => {
      const sid = row.id
      const runner = this.sessions.get(sid)
      const orch = this.orchestrators.get(sid)
      const swarm = this.swarms.get(sid)
      const perms = runner?.getPendingPermissionRequests().length ?? 0
      const qs = runner?.getPendingQuestions().length ?? 0
      const plans = runner?.getPendingPlanApprovals().length ?? 0
      const pendingCount = perms + qs + plans
      const waitingKind: 'permission' | 'question' | 'plan' | undefined =
        perms > 0 ? 'permission' : qs > 0 ? 'question' : plans > 0 ? 'plan' : undefined
      const running = runner?.isTurnRunning() ?? false
      const runningSince = runner?.getTurnStartedAt() ?? null
      const activeSubagents = orch
        ? orch.listAgents().filter(a => a.status === 'running' || a.status === 'pending').length
        : 0
      const swarmActive = swarm ? swarm.active : false
      const status: 'waiting' | 'running' | 'idle' =
        pendingCount > 0 ? 'waiting' : running || activeSubagents > 0 ? 'running' : 'idle'
      return {
        sessionId: sid,
        status,
        ...(waitingKind ? { waitingKind } : {}),
        pendingCount,
        runningSince,
        activeSubagents,
        swarmActive,
      }
    })
  }

  /** 已知全部项目根目录（供手机端只读目录浏览边界白名单使用） */
  getKnownProjectRoots(): string[] {
    const out = new Set<string>()
    for (const row of this.listVisibleSessions()) {
      if (row.cwd && row.cwd.trim() && row.cwd !== '.') out.add(row.cwd.trim())
    }
    return [...out]
  }

  /** 会话的工作目录（文件树/预览用） */
  getSessionCwd(sessionId: string): string | undefined {
    return this.sessionCwd.get(sessionId)
  }

  /** 导出会话为 Markdown（从 jsonl 事件拼 user/assistant 文本） */
  async exportSessionMarkdown(sessionId: string): Promise<string> {
    const row = this.db.getSession(sessionId)
    const events = await this.replaySince(sessionId, 0)
    const lines: string[] = []
    if (row?.title) lines.push(`# ${row.title}`, '')
    for (const e of events) {
      const p = e.payload as any
      if (e.type === 'user_message') {
        // 用户提问也要导出（否则导出内容缺少"我说了什么"）
        if (typeof p.text === 'string' && p.text.trim()) lines.push(`**用户：** ${p.text.trim()}`, '')
      } else if (e.type === 'assistant_message') {
        const text = (p.message?.content ?? [])
          .filter((b: any) => b.type === 'text')
          .map((b: any) => b.text)
          .join('')
        if (text.trim()) lines.push(text.trim(), '')
      }
    }
    return lines.join('\n') || '（空会话）'
  }

  /** 删除会话：校验 sessionId、触发 sessionAbort 并等待回合收敛，再清索引、jsonl、uploads 与 worktrees */
  async deleteSession(sessionId: string): Promise<void> {
    if (!/^[a-zA-Z0-9_-]{1,128}$/.test(sessionId)) {
      throw new Error(`非法的 sessionId: ${sessionId}`)
    }
    this.sessionAborts.get(sessionId)?.abort()
    this.sessionAborts.delete(sessionId)
    // 先中断运行中的主回合并等待其收敛（否则它会继续往已删目录写），再释放 swarm/子 agent
    await this.sessions.get(sessionId)?.shutdown().catch(() => {})
    await this.swarms.get(sessionId)?.dispose().catch(() => {})
    await this.orchestrators.get(sessionId)?.dispose().catch(() => {})
    // 关闭并移除运行中的会话
    this.sessions.delete(sessionId)
    this.orchestrators.delete(sessionId)
    this.swarms.delete(sessionId)
    this.eventLogs.delete(sessionId)
    this.checkpoints.delete(sessionId)
    this.subscribers.delete(sessionId)
    this.sessionCwd.delete(sessionId)
    this.sessionModelInfo.delete(sessionId)
    this.sessionCustomSystemPrompt.delete(sessionId)
    this.sessionClientRefs.delete(sessionId)
    this.db.deleteSession(sessionId)
    const dir = join(this.baseDir, 'sessions', sessionId)
    const uploadDir = join(this.baseDir, 'uploads', sessionId)
    await rm(dir, { recursive: true, force: true }).catch(() => {})
    await rm(uploadDir, { recursive: true, force: true }).catch(() => {})
  }

  /** 会话的编排器（用于向子 agent 发消息） */
  getOrchestrator(sessionId: string): AgentOrchestrator | undefined {
    return this.orchestrators.get(sessionId)
  }

  /** 会话的 Swarm 管理器（未启用/未创建时为 undefined） */
  getSwarm(sessionId: string): SwarmManager | undefined {
    return this.swarms.get(sessionId)
  }

  /** 后台定时任务专用：直接同步跑完一轮并返回真实 AgentTurnOutcome（区分 done/failed/interrupted） */
  async runScheduledTurn(
    sessionId: string,
    text: string,
  ): Promise<import('../loop/AgentStateMachine.js').AgentTurnOutcome> {
    const runner = this.sessions.get(sessionId)
    if (!runner) return { kind: 'failed', detail: '会话不存在' }
    let recorded: import('../loop/AgentStateMachine.js').AgentTurnOutcome | null = null
    const off = runner.onTurnEnd(outcome => {
      if (!recorded) recorded = outcome
    })
    try {
      await runner.sendUserMessage(text)
    } finally {
      off()
    }
    return recorded ?? { kind: 'done' }
  }

  /** 普通用户输入与板唤醒分别排队，Swarm 保持异步提交。 */
  async submitUserMessage(
    sessionId: string,
    text: string,
    attachments?: import('../shared/events.js').UserAttachment[],
    skill?: { name: string },
    displayText?: string,
    id?: string,
  ): Promise<void> {
    const runner = this.sessions.get(sessionId)
    if (!runner) throw new Error('会话不存在')
    const pending = runner.sendUserMessage(text, attachments, skill, displayText, id)
    if (this.swarms.get(sessionId)?.active) {
      void pending.catch(err => this.emitNotice(sessionId, String(err), 'error'))
      return
    }
    await pending
  }

  /** 显式启动 Swarm 模式（仅由用户 /swarm 命令或显式操作触发，模型不可自行调用） */
  async startSwarm(sessionId: string, input: { goal?: string; title?: string }): Promise<{ ok: boolean; title?: string; reason?: string }> {
    const swarm = this.swarms.get(sessionId)
    if (!swarm) return { ok: false, reason: 'Swarm 未启用（检查 MUTARK_SWARM 环境变量）' }
    const res = await swarm.startSwarm({
      goal: input.goal,
      title: input.title || (input.goal ? input.goal.trim().split('\n')[0]!.slice(0, 60) : undefined),
    })
    const eventLog = this.eventLogs.get(sessionId)
    if (eventLog) {
      const ev = await eventLog.append('swarm_mode', { mode: 'swarm', title: res.title })
      this.broadcast(sessionId, ev)
    } else {
      this.broadcast(sessionId, {
        v: 1,
        sessionId,
        seq: 0,
        ts: Date.now(),
        type: 'swarm_mode',
        payload: { mode: 'swarm', title: res.title },
      })
    }
    return { ok: true, title: res.title }
  }

  /** 停止 swarm：全员 park、停 timer、不删板（可再唤醒） */
  async stopSwarm(sessionId: string): Promise<void> {
    await this.swarms.get(sessionId)?.stopAll('用户停止 swarm')
  }

  /** 退出 swarm 模式：全员 park、停表并恢复 legacy 工具（板/花名册保留） */
  async exitSwarm(sessionId: string): Promise<void> {
    const swarm = this.swarms.get(sessionId)
    if (!swarm) return
    await swarm.stopAll('已退出 swarm')
    swarm.setSuspended(true)
    swarm.deactivateCoordinatorTools()
    const eventLog = this.eventLogs.get(sessionId)
    if (eventLog) {
      const ev = await eventLog.append('swarm_mode', { mode: 'none' })
      this.broadcast(sessionId, ev)
    } else {
      this.broadcast(sessionId, {
        v: 1,
        sessionId,
        seq: 0,
        ts: Date.now(),
        type: 'swarm_mode',
        payload: { mode: 'none' },
      })
    }
    // 保留 SwarmManager 实例：已恢复的历史 swarm 会话仍可读取板与花名册
  }

  /** UI 操作（kill / model / land / wake；第 4 参兼容旧的 string model 签名） */
  async swarmMemberAction(
    sessionId: string,
    action: 'kill' | 'model' | 'land' | 'wake',
    name: string,
    modelOrOpts?: string | { model?: string; force?: boolean; message?: string },
  ): Promise<{ ok: boolean; reason?: string }> {
    const swarm = this.swarms.get(sessionId)
    if (!swarm) return { ok: false, reason: 'Swarm 未启用' }
    const opts = typeof modelOrOpts === 'string' ? { model: modelOrOpts } : (modelOrOpts ?? {})
    const caller = { name: 'coordinator', role: 'coordinator' as const }
    if (action === 'kill') return swarm.kill(name, caller, opts.force ?? false)
    if (action === 'land') return swarm.land(name, caller)
    if (action === 'wake') return swarm.wakeMember(name, opts.message)
    if (!opts.model) return { ok: false, reason: '缺少 model' }
    return swarm.setModel(name, opts.model, caller)
  }

  /** 运行时切换某会话的权限模式（主对话 + 子 agent + swarm 成员），并落盘供恢复时读取 */
  setPermissionMode(sessionId: string, mode: import('../permissions/mode.js').PermissionMode): boolean {
    const runner = this.sessions.get(sessionId)
    const orch = this.orchestrators.get(sessionId)
    if (!runner && !orch) return false
    runner?.setPermissionMode(mode)
    orch?.setPermissionMode(mode)
    this.swarms.get(sessionId)?.setPermissionMode(mode)
    try {
      this.db.updateSessionMeta(sessionId, { permissionMode: mode })
    } catch (err) {
      console.error('[mutark] 权限模式落盘失败:', err)
    }
    this.broadcast(sessionId, {
      v: 1,
      sessionId,
      seq: 0,
      ts: Date.now(),
      type: 'permission_mode_changed',
      payload: { mode },
    })
    return true
  }

  /** 运行时热切换某会话的模型（主对话 + 子 agent + swarm 协调者） */
  setModel(sessionId: string, model: string, provider?: ProviderConfig): boolean {
    const runner = this.sessions.get(sessionId)
    const orch = this.orchestrators.get(sessionId)
    if (!runner && !orch) return false
    runner?.setModel(model)
    orch?.setModel(model)
    const swarm = this.swarms.get(sessionId)
    if (swarm) swarm.setCoordinatorModel(model)

    // 同步更新 sessionModelInfo 与 sessionClientRefs（确保摘要器/记忆提取/提示刷新/Fork 全部跟随新模型）
    const prevInfo = this.sessionModelInfo.get(sessionId)
    const nextProviderId = provider?.providerId ?? prevInfo?.providerId
    this.sessionModelInfo.set(sessionId, {
      model,
      providerId: nextProviderId,
    })
    const clientRef = this.sessionClientRefs.get(sessionId)
    if (clientRef) clientRef.model = model

    // 跨供应商热切换：重建底层模型客户端（下一次模型请求即用新 endpoint/key）
    let persistedProviderJson: string | undefined
    if (provider) {
      try {
        const client = createModelClient({ ...provider, defaultModel: model })
        runner?.setModelClient(client)
        orch?.setModelClient(client)
        swarm?.setModelClient(client)
        if (clientRef) {
          clientRef.client = client
          clientRef.provider = { ...provider, defaultModel: model }
        }
      } catch (err) {
        console.error('[mutark] 热切换模型客户端失败:', err)
        return false
      }
      // 持久化 provider 快照（apiKey 加密），避免恢复历史会话时退回旧供应商导致 400/403
      try {
        const row = this.db.getSession(sessionId)
        let merged: Record<string, unknown> = {}
        if (row?.providerJson) {
          try {
            merged = JSON.parse(row.providerJson) as Record<string, unknown>
          } catch {
            merged = {}
          }
        }
        merged = {
          ...merged,
          providerId: provider.providerId,
          apiFormat: provider.apiFormat,
          baseURL: provider.baseURL,
          apiKey: provider.apiKey ? encryptSecret(provider.apiKey, this.baseDir) : '',
          defaultModel: model,
        }
        delete merged.contextWindowHint
        delete merged.contextWindowExplicit
        persistedProviderJson = JSON.stringify(merged)
      } catch {
        /* 读取会话行失败时忽略 */
      }
    }

    // 热更新系统提示，确保提示词内「当前实际使用的模型」同步生效（主对话 + 子 Agent + Swarm 协调者）
    try {
      const nextPrompt = this.composeSessionPrompt(sessionId, this.sessionCwd.get(sessionId) ?? process.cwd())
      if (swarm) swarm.refreshBaseSystemPrompt(nextPrompt)
      else runner?.setSystemPrompt(nextPrompt)
      orch?.setSystemPrompt(nextPrompt)
    } catch {
      /* ignore */
    }

    // 持久化，避免下次恢复历史会话时又回到旧模型导致 400
    try {
      this.db.updateSessionMeta(sessionId, {
        model,
        ...(persistedProviderJson ? { providerJson: persistedProviderJson } : {}),
      })
    } catch {
      /* 会话记录可能尚未写入 */
    }

    // 广播模型热切换事件给前端同步标签模型显示
    this.broadcast(sessionId, {
      v: 1,
      sessionId,
      seq: 0,
      ts: Date.now(),
      type: 'model_changed',
      payload: { model, providerId: nextProviderId },
    })

    // 切换模型后重新解析并异步探测新模型的真实上下文窗口
    try {
      const row = this.db.getSession(sessionId)
      const stored = row?.providerJson ? (JSON.parse(row.providerJson) as ProviderConfig) : undefined
      const effectiveProvider: ProviderConfig | undefined = provider ?? (stored ? {
        ...stored,
        apiKey: stored.apiKey ? decryptSecret(stored.apiKey, this.baseDir) : '',
      } : undefined)
      if (effectiveProvider) {
        const resolved = resolveContextWindow(
          model,
          undefined,
          modelKey(effectiveProvider.apiFormat, effectiveProvider.baseURL, model),
          presetContextWindow(getPreset(effectiveProvider.providerId), model),
        )
        this.applyContextLimit(sessionId, resolved.value, resolved.source)
        void this.probeContextWindow(sessionId, effectiveProvider, model, resolved.value)
      }
    } catch {
      /* 忽略探测触发异常 */
    }
    return true
  }

  /** 运行时设置推理强度（0..4，null 关闭；仅主会话） */
  setReasoning(sessionId: string, level: number | null): boolean {
    const runner = this.sessions.get(sessionId)
    if (!runner) return false
    runner.setReasoning(level)
    return true
  }

  /** 列出某会话 cwd 下的技能（含已禁用，供设置页展示） */
  listSkills(cwd: string): SkillRecord[] {
    try {
      return loadAllSkills({ cwd, baseDir: skillBaseDir() })
    } catch {
      return []
    }
  }

  /** 内置 agent 列表（设置页 Agents 栏） */
  listAgents(): AgentSummary[] {
    return this.agentRegistry.listAgents()
  }

  /** 设置某 agent 的模型覆盖（null/空串 = 恢复继承会话模型）；返回 false 表示 agent 不存在 */
  setAgentModel(agentType: string, model: string | null): boolean {
    return this.agentRegistry.setAgentModel(agentType, model)
  }

  /** 读取某技能详情（正文去 frontmatter）；仅限注册表已知 name */
  getSkillDetail(cwd: string, name: string): { record: SkillRecord; body: string } | null {
    const rec = getSkillByName({ cwd, baseDir: this.baseDir }, name)
    if (!rec) return null
    try {
      const raw = readFileSync(rec.file, 'utf-8')
      const body = stripSkillFrontmatter(raw)
      return { record: rec, body }
    } catch {
      return null
    }
  }

  /** 针对指定会话重算系统提示（保留自定义 systemPrompt 与当前 baseDir） */
  private composeSessionPrompt(sid: string, fallbackCwd: string): string {
    const scwd = this.sessionCwd.get(sid) ?? fallbackCwd
    return composeSystemPrompt(scwd, this.sessionCustomSystemPrompt.get(sid), this.sessionModelInfo.get(sid), this.baseDir)
  }

  /**
   * 启用/禁用技能：写配置 → 对已打开会话热更新系统提示（保留 Swarm/自定义提示）→ 广播 skills_updated。
   * 返回 false 表示技能不存在。
   */
  setSkillEnabled(cwd: string, name: string, enabled: boolean): boolean {
    const rec = getSkillByName({ cwd, baseDir: this.baseDir }, name)
    if (!rec) return false
    setSkillEnabledCfg(this.baseDir, name, enabled)
    // 统一走 broadcastSkillsUpdated → refreshActiveSessionToolsAndPrompts（保留 Swarm 协调者提示与自定义提示）
    this.broadcastSkillsUpdated('settings')
    return true
  }

  /**
   * 删除技能：真实删除对应技能文件夹及其中的所有文件，并清理禁用记录、热更新已打开会话。
   * 内置插件自带的技能不允许直接删除（应通过「插件」页禁用）。
   */
  deleteSkill(cwd: string, name: string): { ok: true; deletedDir: string } | { ok: false; error: string; status: number } {
    const rec = getSkillByName({ cwd, baseDir: this.baseDir }, name)
    if (!rec) return { ok: false, error: '技能不存在', status: 404 }

    const targetDir = resolve(rec.dir)
    const skillFile = join(targetDir, 'SKILL.md')
    if (!existsSync(targetDir) || !existsSync(skillFile)) {
      return { ok: false, error: `技能目录无效或缺少 SKILL.md：${targetDir}`, status: 400 }
    }

    // 防止误删随安装包分发的内置插件技能
    const bRoot = builtinPluginsRoot()
    if (bRoot) {
      const rel = relative(resolve(bRoot), targetDir)
      if (rel && !rel.startsWith('..') && !isAbsolute(rel)) {
        return {
          ok: false,
          error: '内置插件自带技能不支持直接删除，请前往「设置 → 插件」禁用对应插件。',
          status: 400,
        }
      }
    }

    try {
      rmSync(targetDir, { recursive: true, force: true })
    } catch (err) {
      return { ok: false, error: `删除技能目录失败：${(err as Error).message}`, status: 500 }
    }

    // 顺带清除 skill-settings.json 中可能残留的禁用项
    try {
      setSkillEnabledCfg(this.baseDir, name, true)
    } catch {
      /* ignore */
    }

    this.broadcastSkillsUpdated('settings')
    return { ok: true, deletedDir: targetDir }
  }

  /** 向所有已打开会话热更新工具池与系统提示（保留非 MCP 工具、自定义提示以及 Swarm 协调者提示） */
  private refreshActiveSessionToolsAndPrompts(): void {
    const mcpTools = createMcpTools(this.mcpManager)
    for (const [sid, runner] of this.sessions) {
      const p = this.composeSessionPrompt(sid, process.cwd())
      try {
        const tp = runner.getToolsAndPrompt()
        const nonMcpTools = tp.tools.filter(t => !t.name.startsWith('mcp__'))
        const nextTools = [...nonMcpTools, ...mcpTools]
        const swarm = this.swarms.get(sid)
        if (swarm) {
          // 保留 Swarm 协调者模式提示与工具过滤（避免热更新覆写协调者指令）
          swarm.refreshBaseToolsAndPrompt(nextTools, p)
        } else {
          runner.setToolsAndPrompt(nextTools, p)
        }
      } catch {
        /* ignore */
      }
    }
  }

  getMcpManager(): McpManager {
    return this.mcpManager
  }

  async syncMcp(): Promise<void> {
    await this.mcpManager.syncAll()
    this.refreshActiveSessionToolsAndPrompts()
  }

  /** 向所有已打开会话广播 skills_updated（统一热更新提示 + 通知前端） */
  private broadcastSkillsUpdated(source: 'settings' | 'scan' | 'plugins'): void {
    this.refreshActiveSessionToolsAndPrompts()
    for (const sid of this.sessions.keys()) {
      this.broadcast(sid, {
        v: 1,
        sessionId: sid,
        seq: 0,
        ts: Date.now(),
        type: 'skills_updated',
        payload: { source },
      } as MutarkEvent)
    }
  }

  /**
   * 插件启停：写 installed_plugins.json → 热更新所有会话提示 → 广播。
   * 返回 false 表示插件不存在。
   */
  setPluginEnabled(name: string, enabled: boolean): boolean {
    try {
      setPluginEnabledCfg(name, enabled, {})
    } catch {
      return false
    }
    this.broadcastSkillsUpdated('plugins')
    void this.syncMcp().catch(() => {})
    return true
  }

  /** 重扫插件/技能（安装/卸载后调用），热更新并广播 */
  reloadPlugins(): void {
    this.broadcastSkillsUpdated('plugins')
    void this.syncMcp().catch(() => {})
  }

  /** 立即压缩指定会话上下文（/compact 命令） */
  async compactSession(sessionId: string): Promise<{ ok: boolean; reason?: string; savedChars?: number; summaryChars?: number }> {
    const runner = this.sessions.get(sessionId)
    if (!runner) return { ok: false, reason: '会话不存在' }
    return runner.compactNow()
  }

  /**
   * 解析并展开行内 @ 引用（@技能名 / @文件路径），对齐 Antigravity：
   *   - `@skill-name`（含 `plugin:skill`）：注入 SKILL.md 指令块
   *   - `@path/to/file`：安全校验落在 cwd 内后，注入只读文件内容片段（单文件上限 12KB、总量上限 36KB）
   * 仅作用于 modelText，用户气泡 displayText 保持清爽原文；邮箱如 a@b.com 不匹配。
   */
  async expandInlineMentions(
    sessionId: string,
    text: string,
  ): Promise<{ modelText: string; displayText?: string; skills: string[]; files: string[] }> {
    const matches = [...text.matchAll(/(?:^|[\s(（[【,，;；])@([a-zA-Z0-9_.:/\\-]{1,180})/g)]
    if (matches.length === 0) return { modelText: text, skills: [], files: [] }

    const cwd = this.sessionCwd.get(sessionId) ?? process.cwd()
    const seen = new Set<string>()
    const blocks: string[] = []
    const skills: string[] = []
    const files: string[] = []
    let totalBytes = 0
    const MAX_REFS = 6
    const MAX_FILE_CHARS = 12_000
    const MAX_TOTAL_CHARS = 36_000

    for (const m of matches) {
      if (skills.length + files.length >= MAX_REFS || totalBytes >= MAX_TOTAL_CHARS) break
      const token = (m[1] ?? '').replace(/[.,;:!?)\]】）》]+$/, '')
      if (!token || seen.has(token)) continue
      seen.add(token)

      // 1) 优先匹配已启用的技能（含插件命名空间 plugin:skill）
      const rec = getSkillByName({ cwd, baseDir: this.baseDir }, token)
      if (rec && rec.enabled) {
        try {
          const raw = readFileSync(rec.file, 'utf-8')
          const body = stripSkillFrontmatter(raw).slice(0, MAX_FILE_CHARS)
          const srcLabel = rec.pluginName ? `plugin:${rec.pluginName}` : rec.source
          blocks.push(`<referenced_skill name="${rec.name}" source="${srcLabel}">\n${body}\n</referenced_skill>`)
          skills.push(rec.name)
          totalBytes += body.length
          continue
        } catch {
          /* ignore */
        }
      }

      // 2) 其次匹配当前工作区内的文件（safeResolve 严防目录穿越与符号链接越界）
      const relPath = token.replace(/\\/g, '/')
      if (relPath.includes('/') || relPath.includes('.')) {
        try {
          const fc = await readFileContent(cwd, relPath)
          if (fc.text !== null) {
            const snippet =
              fc.text.length > MAX_FILE_CHARS
                ? `${fc.text.slice(0, MAX_FILE_CHARS)}\n…（已截断，共 ${fc.text.length} 字符，需要完整内容请调用 Read）`
                : fc.text
            blocks.push(`<referenced_file path="${fc.path}">\n${snippet}\n</referenced_file>`)
            files.push(fc.path)
            totalBytes += snippet.length
          }
        } catch {
          /* 非文件路径或越界时静默跳过，交由模型按原文理解 */
        }
      }
    }

    if (blocks.length === 0) return { modelText: text, skills, files }
    return {
      displayText: text,
      modelText: `${text}\n\n${blocks.join('\n\n')}`,
      skills,
      files,
    }
  }

  /**
   * 解析并展开 /技能名 命令为用户消息文本。
   * 返回 { text, skill } 或 { error }。
   */
  expandSkillCommand(
    sessionId: string,
    name: string,
    args: string,
  ): { displayText: string; modelText: string; skill: { name: string } } | { error: string } {
    const cwd = this.sessionCwd.get(sessionId) ?? process.cwd()
    const rec = getSkillByName({ cwd, baseDir: this.baseDir }, name)
    if (!rec) return { error: `未知技能命令 /${name}。可在 设置→技能 查看可用技能。` }
    if (!rec.enabled) return { error: `技能「${rec.name}」已被禁用，请在 设置→技能 中启用。` }
    if (!rec.userInvocable) return { error: `技能「${rec.name}」不开放用户直接触发（user-invocable: false）。` }
    let raw: string
    try {
      raw = readFileSync(rec.file, 'utf-8')
    } catch (err) {
      return { error: `读取技能失败：${(err as Error).message}` }
    }
    const body = stripSkillFrontmatter(raw)
    const expanded = expandSkillBody(body, args)
    // 界面上只显示 /名称 参数；完整技能正文仅作为模型上下文（对齐 cc-haha）
    const displayText = args.trim() ? `/${rec.name} ${args.trim()}` : `/${rec.name}`
    const modelText = args.trim() ? `[技能 /${rec.name}] ${args.trim()}\n---\n${expanded}` : `[技能 /${rec.name}]\n---\n${expanded}`
    return { displayText, modelText, skill: { name: rec.name } }
  }

  /** 向指定会话推一条瞬态提示（不落盘） */
  emitNotice(sessionId: string, text: string, tone: 'info' | 'error' = 'info'): void {
    this.broadcast(sessionId, {
      v: 1,
      sessionId,
      seq: 0,
      ts: Date.now(),
      type: 'notice',
      payload: { text, tone },
    } as MutarkEvent)
  }

  subscribe(sessionId: string, fn: Subscriber): () => void {
    let set = this.subscribers.get(sessionId)
    if (!set) {
      set = new Set()
      this.subscribers.set(sessionId, set)
    }
    set.add(fn)
    return () => set!.delete(fn)
  }

  broadcast(sessionId: string, event: MutarkEvent): void {
    const set = this.subscribers.get(sessionId)
    if (!set) return
    for (const fn of set) fn(event)
  }

  /** 重连回放：从 EventLog 取 seq > lastSeq 的事件 */
  async replaySince(sessionId: string, lastSeq: Seq): Promise<MutarkEvent[]> {
    const existing = this.eventLogs.get(sessionId)
    if (existing) return existing.readSince(lastSeq)
    const sessionDir = join(this.baseDir, 'sessions', sessionId)
    const log = new EventLog(sessionDir, sessionId)
    return log.readSince(lastSeq)
  }

  getIndexDb(): IndexDb {
    return this.db
  }

  /** 侧栏可见的历史会话：只显示发过消息（有标题）的会话，隐藏空会话 */
  listVisibleSessions(): import('../persist/sqlite.js').SessionRow[] {
    return this.db.listSessions().filter(s => !!s.title)
  }

  private getCheckpointStore(sessionId: string): FileCheckpointStore {
    let store = this.checkpoints.get(sessionId)
    if (!store) {
      store = new FileCheckpointStore(join(this.baseDir, 'sessions', sessionId))
      this.checkpoints.set(sessionId, store)
    }
    return store
  }

  /**
   * 预览「撤销到此处」：计算将被裁掉的轮次数、待回填的原始用户输入文本，
   * 以及从该轮次起经 Write/Edit 修改过、可恢复/删除的文件清单。
   */
  async previewRevertSession(
    sessionId: string,
    userIndex: number,
  ): Promise<{
    userIndex: number
    targetText: string
    removedTurns: number
    files: RevertFilePreview[]
    hasBashAfter: boolean
  }> {
    if (!Number.isInteger(userIndex) || userIndex < 0) {
      throw new Error('无效的轮次序号 userIndex')
    }
    const row = this.db.getSession(sessionId)
    if (!row) throw new Error('会话不存在')

    const events = await this.replaySince(sessionId, 0)
    const userPositions: Array<{ idx: number; text: string }> = []
    for (let i = 0; i < events.length; i++) {
      const e = events[i]!
      if (e.type !== 'user_message') continue
      const p = e.payload as { text?: string; injected?: string } | null
      if (p?.injected === 'swarm') continue
      userPositions.push({ idx: i, text: typeof p?.text === 'string' ? p.text : '' })
    }
    if (userIndex >= userPositions.length) {
      throw new Error('目标消息轮次不存在')
    }

    const cutEventIdx = userPositions[userIndex]!.idx
    let hasBashAfter = false
    for (let i = cutEventIdx; i < events.length; i++) {
      const e = events[i]!
      if (e.type === 'tool_use_complete') {
        const p = e.payload as { name?: string } | null
        if (p?.name === 'Bash') {
          hasBashAfter = true
          break
        }
      }
    }

    const files = await this.getCheckpointStore(sessionId).previewRevert(userIndex)
    return {
      userIndex,
      targetText: userPositions[userIndex]!.text,
      removedTurns: userPositions.length - userIndex,
      files,
      hasBashAfter,
    }
  }

  /**
   * 执行「撤销到此处」（对齐 Antigravity Undo to here）：
   *   1. 若当前会话有运行中的回合/子 Agent，先优雅中断并等待收敛；
   *   2. 严格截断第 userIndex 条非 swarm 用户消息及之后全部事件并原子重写 events.jsonl；
   *   3. 按需通过 FileCheckpointStore 恢复/删除从该轮次起经 Write/Edit 改写的文件；
   *   4. 重建内存中的 SessionRunner 使模型上下文与回退点 100% 同步，并返回该条消息原文供回填输入框。
   */
  async revertSession(
    sessionId: string,
    userIndex: number,
    opts: { restoreFiles?: boolean } = {},
  ): Promise<{
    sessionId: string
    userIndex: number
    restoredText: string
    keptEventsCount: number
    filesResult: RevertFilesResult
  }> {
    if (!/^[a-zA-Z0-9_-]{1,128}$/.test(sessionId)) {
      throw new Error(`非法的 sessionId: ${sessionId}`)
    }
    if (!Number.isInteger(userIndex) || userIndex < 0) {
      throw new Error('无效的轮次序号 userIndex')
    }
    const row = this.db.getSession(sessionId)
    if (!row) throw new Error('会话不存在')

    // 1. 中断并卸载当前活跃的 runner / swarm / orchestrator（保留 subscribers 与会话目录）
    this.sessionAborts.get(sessionId)?.abort()
    this.sessionAborts.delete(sessionId)
    await this.sessions.get(sessionId)?.shutdown().catch(() => {})
    await this.swarms.get(sessionId)?.dispose().catch(() => {})
    await this.orchestrators.get(sessionId)?.dispose().catch(() => {})
    this.sessions.delete(sessionId)
    this.swarms.delete(sessionId)
    this.orchestrators.delete(sessionId)
    this.sessionClientRefs.delete(sessionId)

    const sessionDir = join(this.baseDir, 'sessions', sessionId)
    let eventLog = this.eventLogs.get(sessionId)
    if (!eventLog) {
      eventLog = new EventLog(sessionDir, sessionId)
      await eventLog.init()
      this.eventLogs.set(sessionId, eventLog)
    }

    // 2. 定位第 userIndex 条非 swarm user_message，截断其自身及之后的所有事件
    const allEvents = await eventLog.readAll()
    let seenUsers = 0
    let cutEventIdx = -1
    let restoredText = ''
    for (let i = 0; i < allEvents.length; i++) {
      const e = allEvents[i]!
      if (e.type !== 'user_message') continue
      const p = e.payload as { text?: string; injected?: string } | null
      if (p?.injected === 'swarm') continue
      if (seenUsers === userIndex) {
        cutEventIdx = i
        restoredText = typeof p?.text === 'string' ? p.text : ''
        break
      }
      seenUsers += 1
    }
    if (cutEventIdx < 0) {
      await this.restoreSession(sessionId).catch(() => false)
      throw new Error('目标消息轮次不存在')
    }

    const keptEvents = allEvents.slice(0, cutEventIdx)
    const newLastSeq = await eventLog.rewrite(keptEvents)

    // 清理挂起的预输入队列文件，避免恢复后自动弹出旧排队消息
    try {
      rmSync(join(sessionDir, 'pending-inputs.json'), { force: true })
    } catch {
      /* ignore */
    }

    // 3. 回滚该轮次及之后经 Write/Edit 修改的文件并裁剪检查点
    const filesResult = await this.getCheckpointStore(sessionId).revertFromTurn(
      userIndex,
      opts.restoreFiles !== false,
    )

    // 4. 更新索引并按截断后的事件日志重建 runner（确保模型上下文、todos、用量与事件日志一致）
    this.db.updateSessionSeq(sessionId, newLastSeq)
    this.db.updateSessionMeta(sessionId, { messageCount: userIndex })
    this.eventLogs.delete(sessionId)
    await this.restoreSession(sessionId)

    return {
      sessionId,
      userIndex,
      restoredText,
      keptEventsCount: keptEvents.length,
      filesResult,
    }
  }

  /**
   * Fork 会话（支持主会话按轮次 Fork、跨项目 cwd Fork，以及从子 Agent 对话独立派生新会话）
   */
  async forkSession(
    sourceSessionId: string,
    opts: {
      title?: string
      cwd?: string
      agentId?: string
      /** 按轮次截断：userIndex 为 0-based 用户消息序号 */
      upToTurn?: { kind: 'user' | 'assistant'; userIndex: number }
    } = {},
  ): Promise<{ sessionId: string; title: string; cwd: string }> {
    const srcRow = this.db.getSession(sourceSessionId)
    if (!srcRow) throw new Error('源会话不存在')

    const newSessionId = crypto.randomUUID()
    const targetCwd = opts.cwd?.trim() || srcRow.cwd
    const baseTitle = srcRow.title || '对话'
    const newTitle = opts.title?.trim() || (opts.agentId ? `${baseTitle} · ${opts.agentId} (Fork)` : `${baseTitle} (Fork)`)
    const now = Date.now()

    const srcEvents = await this.replaySince(sourceSessionId, 0)
    const sessionDir = join(this.baseDir, 'sessions', newSessionId)
    const newLog = new EventLog(sessionDir, newSessionId)
    await newLog.init()

    const cut = opts.upToTurn
    let copiedUserCount = 0
    if (opts.agentId) {
      // 从子 Agent 对话派生独立主会话：完整重建 user / assistant(text + tool_use) / tool_result 历史
      let seenUsers = 0
      let pendingAssistantBlocks: Array<Record<string, unknown>> = []
      const flushAssistant = async () => {
        if (pendingAssistantBlocks.length === 0) return
        await newLog.append('assistant_message', {
          message: { role: 'assistant', content: pendingAssistantBlocks },
        })
        pendingAssistantBlocks = []
      }
      for (const e of srcEvents) {
        if (e.type !== 'agent_message') continue
        const p = e.payload as unknown as Record<string, unknown> | null
        if (!p || p.agentId !== opts.agentId) continue
        const kind = p.kind
        if (kind === 'user' && typeof p.text === 'string') {
          await flushAssistant()
          if (cut && seenUsers > cut.userIndex) break
          await newLog.append('user_message', { text: p.text })
          seenUsers++
          copiedUserCount++
          if (cut?.kind === 'user' && seenUsers - 1 === cut.userIndex) break
        } else if (kind === 'assistant_text' && typeof p.text === 'string') {
          pendingAssistantBlocks.push({ type: 'text', text: p.text })
        } else if (kind === 'tool_call') {
          const toolUseId = typeof p.toolUseId === 'string' && p.toolUseId ? p.toolUseId : crypto.randomUUID()
          const toolName = typeof p.toolName === 'string' && p.toolName ? p.toolName : 'unknown'
          const input = p.input && typeof p.input === 'object' && !Array.isArray(p.input) ? p.input : {}
          pendingAssistantBlocks.push({ type: 'tool_use', id: toolUseId, name: toolName, input })
          await newLog.append('tool_started', { toolUseId, toolName, input })
        } else if (kind === 'tool_result') {
          await flushAssistant()
          const resultText =
            typeof p.text === 'string'
              ? p.text
              : typeof p.content === 'string'
                ? p.content
                : ''
          await newLog.append('tool_result', {
            toolUseId: p.toolUseId,
            content: resultText,
            isError: !!p.isError,
          })
        }
      }
      await flushAssistant()
    } else {
      // 主会话 Fork：复制主对话事件链（传 upToTurn 时严格按轮次截断）
      const COPY_TYPES = new Set<string>([
        'user_message',
        'assistant_message',
        'tool_started',
        'tool_use_complete',
        'tool_result',
        'context_compacted',
      ])
      let seenUsers = 0
      for (const e of srcEvents) {
        if (!COPY_TYPES.has(e.type)) continue
        if (e.type === 'user_message') {
          if (cut && seenUsers > cut.userIndex) break
          await newLog.append(e.type, e.payload)
          seenUsers++
          copiedUserCount++
          if (cut?.kind === 'user' && seenUsers - 1 === cut.userIndex) break
          continue
        }
        await newLog.append(e.type, e.payload)
      }
    }

    // 复用源会话最后一次对话的模型与供应商配置；若源会话快照缺失，回退到全局活动供应商
    const liveInfo = this.sessionModelInfo.get(sourceSessionId)
    let resolvedProviderJson = ''
    let resolvedModel = liveInfo?.model || srcRow.model || ''
    try {
      const parsed = srcRow.providerJson ? (JSON.parse(srcRow.providerJson) as Record<string, unknown>) : null
      if (parsed && typeof parsed === 'object') {
        const active = this.loadActiveProvider()
        const merged: Record<string, unknown> = { ...parsed }
        if ((!merged.apiKey || typeof merged.apiKey !== 'string') && active?.apiKey) {
          merged.apiKey = encryptSecret(active.apiKey, this.baseDir)
          if (!merged.apiFormat) merged.apiFormat = active.apiFormat
          if (!merged.providerId) merged.providerId = active.providerId
          if (!merged.baseURL && active.baseURL) merged.baseURL = active.baseURL
        }
        if (resolvedModel) {
          merged.defaultModel = resolvedModel
        } else if (typeof merged.defaultModel === 'string' && merged.defaultModel.trim()) {
          resolvedModel = merged.defaultModel.trim()
        } else if (active?.defaultModel) {
          resolvedModel = active.defaultModel
          merged.defaultModel = active.defaultModel
        }
        resolvedProviderJson = JSON.stringify(merged)
      }
    } catch {
      resolvedProviderJson = ''
    }
    if (!resolvedProviderJson) {
      const active = this.loadActiveProvider()
      if (active) {
        if (!resolvedModel) resolvedModel = active.defaultModel
        resolvedProviderJson = JSON.stringify({
          providerId: active.providerId,
          apiFormat: active.apiFormat,
          apiKey: active.apiKey ? encryptSecret(active.apiKey, this.baseDir) : '',
          ...(active.baseURL ? { baseURL: active.baseURL } : {}),
          defaultModel: resolvedModel || active.defaultModel,
        })
      }
    }

    this.db.upsertSession({
      id: newSessionId,
      cwd: targetCwd,
      title: newTitle,
      createdAt: now,
      updatedAt: now,
      lastSeq: newLog.currentSeq,
      model: resolvedModel,
      permissionMode: srcRow.permissionMode || 'default',
      providerJson: resolvedProviderJson,
      messageCount: copiedUserCount,
    })

    return { sessionId: newSessionId, title: newTitle, cwd: targetCwd }
  }

  /** 关闭数据库连接（测试/退出时调用；不等待后台回合收敛） */
  close(): void {
    if (this.closed) return
    this.closed = true
    for (const ac of this.sessionAborts.values()) ac.abort()
    this.sessionAborts.clear()
    void this.mcpManager.shutdown()
    for (const orch of this.orchestrators.values()) void orch.dispose()
    for (const swarm of this.swarms.values()) void swarm.dispose()
    this.db.close()
  }

  /** 优雅关闭：等待主回合并中止在途 swarm/编排器后再关库（测试/重启迁移用） */
  async shutdown(): Promise<void> {
    if (this.closed) return
    this.closed = true
    for (const ac of this.sessionAborts.values()) ac.abort()
    this.sessionAborts.clear()
    await Promise.allSettled([
      this.mcpManager.shutdown(),
      ...[...this.sessions.values()].map(r => r.shutdown()),
    ])
    await Promise.allSettled([
      ...[...this.swarms.values()].map(s => s.dispose()),
      ...[...this.orchestrators.values()].map(o => o.dispose()),
    ])
    this.db.close()
  }
}

/** 把消息数组拍成纯文本（供摘要器读取） */
function messagesToText(msgs: ChatMessage[]): string {
  const parts: string[] = []
  for (const m of msgs) {
    for (const b of m.content) {
      if (b.type === 'text') parts.push(`[${m.role}] ${b.text}`)
      else if (b.type === 'thinking') parts.push(`[${m.role}:thinking] ${b.thinking}`)
      else if (b.type === 'tool_use') parts.push(`[tool ${b.name}] ${JSON.stringify(b.input).slice(0, 500)}`)
      else if (b.type === 'tool_result') parts.push(`[tool_result] ${b.content.slice(0, 800)}`)
      else if (b.type === 'image') parts.push('[user:image]（用户上传的图片）')
    }
  }
  return parts.join('\n')
}

/**
 * 构造摘要函数：用当前模型把早期对话压成一段 markdown 摘要。
 * 不发工具、限制输出长度；失败则抛错（调用方 compactHistory 会捕获并不压缩）。
 */
function makeSummarizer(
  modelClient: import('../proxy/types.js').ModelClient,
  model: string,
): (msgs: ChatMessage[]) => Promise<string> {
  const system = [
    '你是对话摘要器。请把下面这段早期对话压缩成简明扼要的 markdown 摘要。',
    '必须保留：用户的目标与偏好、已完成的改动（文件/命令）、关键决策、尚未完成的事项、重要上下文。',
    '不要编造，不要包含寒暄。只输出摘要正文。',
  ].join('\n')
  return async (msgs: ChatMessage[]) => {
    const text = messagesToText(msgs).slice(0, 200_000)
    let out = ''
    // 20 秒超时：摘要请求卡住时中止，避免压缩阶段长时间挂起
    const ac = new AbortController()
    const timer = setTimeout(() => ac.abort(), 20_000)
    try {
      for await (const ev of modelClient.stream({
        model,
        system,
        messages: [{ role: 'user', content: [{ type: 'text', text }] }],
        tools: [],
        maxTokens: 2048,
        signal: ac.signal,
      })) {
        if (ev.type === 'text_delta') out += ev.delta
      }
    } finally {
      clearTimeout(timer)
    }
    return out.trim()
  }
}

function extractUserText(p: Record<string, unknown> | null): string {
  if (!p) return ''
  if (typeof p.text === 'string') return p.text.trim()
  const msg = p.message as { content?: Array<{ type?: string; text?: string }> } | undefined
  if (Array.isArray(msg?.content)) {
    return msg.content
      .filter(b => b.type === 'text' && typeof b.text === 'string')
      .map(b => b.text!)
      .join('\n')
      .trim()
  }
  return ''
}

function extractAssistantText(p: Record<string, unknown> | null): string {
  if (!p) return ''
  if (typeof p.text === 'string') return p.text.trim()
  const msg = p.message as { content?: Array<{ type?: string; text?: string }> } | undefined
  if (Array.isArray(msg?.content)) {
    return msg.content
      .filter(b => b.type === 'text' && typeof b.text === 'string')
      .map(b => b.text!)
      .join('\n')
      .trim()
  }
  return ''
}

/**
 * 自主记忆提取器：在每轮对话结束后后台运行，由模型自主判断是否值得保存新记忆。
 * 没有长期价值（如寒暄、一次性报错排查）时返回 []，不保存任何内容。
 */
function makeMemoryExtractor(
  modelClient: import('../proxy/types.js').ModelClient,
  model: string,
): (userText: string, assistantText: string, cwd: string) => Promise<Array<{ id: string; content: string }>> {
  const system = [
    '你是 Mutark 的长期记忆判断器。请审视本轮对话，自主决定是否有值得跨对话长期记住的信息。',
    '只有当信息满足以下条件之一时才保存：用户明确的偏好或习惯、项目架构/技术栈/构建规范、长期有效的约束或重要决策。',
    '不要保存寒暄、临时状态、一次性调试过程或与已有记忆重复的内容。',
    '请只输出严格 JSON 数组（最多 2 条），不要输出任何额外解释或 markdown 代码块：',
    '[{"content":"简洁的一句话记忆","scope":"global"|"project","tags":["可选标签"]}]',
    '如果没有任何值得保存的内容，请只输出：[]',
  ].join('\n')

  return async (userText: string, assistantText: string, cwd: string) => {
    const existing = loadMemories()
      .filter(m => m.enabled)
      .slice(0, 30)
      .map(m => `- [${m.scope}] ${m.content}`)
      .join('\n')
    const prompt = [
      existing ? `已有记忆（请勿重复）：\n${existing}\n` : '已有记忆：无\n',
      `当前项目目录：${cwd}`,
      `\n用户消息：\n${userText.slice(0, 3000)}`,
      `\n助手回复：\n${assistantText.slice(0, 3000)}`,
    ].join('\n')

    let out = ''
    const ac = new AbortController()
    const timer = setTimeout(() => ac.abort(), 15_000)
    try {
      for await (const ev of modelClient.stream({
        model,
        system,
        messages: [{ role: 'user', content: [{ type: 'text', text: prompt }] }],
        tools: [],
        maxTokens: 512,
        signal: ac.signal,
      })) {
        if (ev.type === 'text_delta') out += ev.delta
      }
    } finally {
      clearTimeout(timer)
    }

    const cleaned = out.trim().replace(/^```(?:json)?\s*/i, '').replace(/\s*```$/, '').trim()
    const start = cleaned.indexOf('[')
    const end = cleaned.lastIndexOf(']')
    if (start < 0 || end <= start) return []
    let parsed: unknown
    try {
      parsed = JSON.parse(cleaned.slice(start, end + 1))
    } catch {
      return []
    }
    if (!Array.isArray(parsed)) return []

    const existingLower = new Set(loadMemories().map(m => m.content.trim().toLowerCase()))
    const saved: Array<{ id: string; content: string }> = []
    for (const raw of parsed.slice(0, 2)) {
      if (!raw || typeof raw !== 'object') continue
      const o = raw as { content?: unknown; scope?: unknown; tags?: unknown }
      const content = typeof o.content === 'string' ? o.content.trim() : ''
      if (!content || content.length < 4 || existingLower.has(content.toLowerCase())) continue
      const scope = o.scope === 'project' ? 'project' : 'global'
      const tags = Array.isArray(o.tags) ? o.tags.filter((t): t is string => typeof t === 'string') : []
      const item = addMemory({ content, scope, cwd: scope === 'project' ? cwd : undefined, tags })
      existingLower.add(content.toLowerCase())
      saved.push({ id: item.id, content: item.content })
    }
    return saved
  }
}

export interface SessionModelInfo {
  model: string
  providerId?: string
}

/** 基础系统提示（不含技能清单） */
export function defaultSystemPrompt(modelInfo?: SessionModelInfo): string {
  const isWin = process.platform === 'win32'
  const envLine = isWin
    ? '当前运行环境：Windows，Bash 工具直接执行 Windows PowerShell 5.1 命令（不是 git-bash / WSL / pwsh 7）。规则：(1) 不要再嵌套 `powershell -Command`；(2) 不要使用 `&&` 或 `||`，请用 `;` 并检查 `$LASTEXITCODE` / `$?`；(3) 不要使用 `head` / `tail` / `grep` / `rm -rf` / `date +"..."` 等 POSIX 命令，请用 `Select-Object -First/-Last`、`Select-String`、`Remove-Item -Recurse -Force`、`Get-Date -Format "yyyy-MM-dd HH:mm:ss"`；(4) `timeout` 参数单位为秒（默认 120，最大 600）。'
    : `当前运行环境：${process.platform}，Bash 工具执行 bash -lc；\`timeout\` 参数单位为秒（默认 120，最大 600）。`

  const modelLine = modelInfo?.model
    ? `当前实际使用的模型：${modelInfo.model}${modelInfo.providerId ? `（供应商：${modelInfo.providerId}）` : ''}。当用户询问你是什么模型或身份时，请以该真实模型为准如实回答，不要自称 Claude 或其他未使用的模型。`
    : '当用户询问你是什么模型或身份时，请如实回答你当前实际运行的模型，不要默认自称 Claude。'

  return [
    '你是 Mutark 的编程助手，运行在用户本机的桌面应用中。',
    modelLine,
    envLine,
    '你可以读写文件、执行命令来完成软件工程任务。读取、写入、修改和搜索文件时优先使用 Read / Write / Edit / Glob / Grep 专用工具，尽量一次构造正确参数避免无谓重试。',
    '修改文件前会由系统向用户请求批准。',
    '需要澄清需求时用 AskUserQuestion 向用户提问（选项+自定义）。',
    '当用户表达了长期有效的偏好、约定、项目规范或重要决策时，你也可以主动调用 Memory 工具（save）保存为全局或项目级记忆。',
    '窗口最大化/分屏等快捷键优先直接用 ComputerUse `key_press`（支持 `win+up` 等组合键）。',
    '当你需要多条互不依赖的只读信息（读多个文件、查多个路径、跑多条只读命令）时，尽量在同一个回合里一次性并行发起所有调用，不要一条一条串行探测——每次串行往返都会额外消耗一次模型请求。',
    '在计划模式（permission mode = plan）下：你只能只读探索，先充分调研并写出完整的实施计划，然后调用 ExitPlanMode 把计划提交给用户审批；用户批准后才可开始实施，被拒绝则按用户反馈修订计划后再次提交。',
  ].join('\n')
}

/** 测试环境下自动跳过指向公网端点的后台上下文探测，避免离线测试向 api.anthropic.com 发 401 噪音；指向本机回环 mock 服务时照常探测 */
export function shouldSkipContextProbe(
  baseURL?: string,
  env: Record<string, string | undefined> = process.env,
  argv: string[] = process.argv,
): boolean {
  if (env.MUTARK_DISABLE_NET_PROBE === '1') return true
  const inTest =
    env.NODE_ENV === 'test' ||
    env.BUN_ENV === 'test' ||
    argv.some(a => a === 'test' || /(?:^|[\\/])[^\\/]+\.test\.[cm]?[jt]sx?$/.test(a))
  if (!inTest) return false
  if (!baseURL || !baseURL.trim()) return true
  try {
    const host = new URL(baseURL).hostname.toLowerCase().replace(/^\[|\]$/g, '')
    return host !== '127.0.0.1' && host !== 'localhost' && host !== '::1'
  } catch {
    return true
  }
}

/** 本机技能根目录（缺省 ~/.mutark；允许调用方传入自定义 baseDir） */
function skillBaseDir(baseDir?: string): string {
  return baseDir || join(homedir(), '.mutark')
}

/** 读取 cwd 下可用技能（已启用、允许模型调用） */
function availableSkills(cwd: string, baseDir?: string): SkillRecord[] {
  try {
    return loadAllSkills({ cwd, baseDir: skillBaseDir(baseDir) }).filter(s => s.enabled && !s.disableModelInvocation)
  } catch {
    return []
  }
}

/** 生成系统提示里的「可用技能」清单块（按约 4000 字符预算截断）；无技能返回空串 */
export function skillsBlock(cwd: string, baseDir?: string): string {
  const list = availableSkills(cwd, baseDir)
  if (list.length === 0) return ''
  const lines = [
    '<available_skills>（需要某技能时调用 Skill 工具获取正文；格式 Skill{skill:"名称", args:"可选参数"}）',
  ]
  const budget = 4000
  let used = 0
  let omitted = 0
  for (const s of list) {
    const line = `- ${s.name}: ${s.whenToUse || s.description || '(无描述)'}`
    if (used + line.length > budget) {
      omitted++
      continue
    }
    lines.push(line)
    used += line.length
  }
  if (omitted > 0) lines.push(`…另有 ${omitted} 个技能因篇幅截断`)
  lines.push('用户也可直接以 /技能名 触发；插件技能名形如 plugin:skill。')
  lines.push('</available_skills>')
  return lines.join('\n')
}

function pluginRulesBlock(): string {
  try {
    const entries = loadPluginRules({})
    if (entries.length === 0) return ''
    const parts: string[] = ['<plugin_rules>']
    for (const entry of entries) {
      parts.push(`## [${entry.pluginName}] ${entry.file}\n\n${entry.content}`)
    }
    parts.push('</plugin_rules>')
    return parts.join('\n\n')
  } catch {
    return ''
  }
}

/** 拼接基础提示 + 插件规则 + 技能清单 + 持久化记忆 */
function composeSystemPrompt(cwd: string, custom?: string, modelInfo?: SessionModelInfo, baseDir?: string): string {
  const base = custom ?? defaultSystemPrompt(modelInfo)
  const parts = [base]
  const rulesTxt = pluginRulesBlock()
  if (rulesTxt) parts.push(rulesTxt)
  const skillTxt = skillsBlock(cwd, baseDir)
  if (skillTxt) parts.push(skillTxt)
  const memTxt = formatMemoriesForPrompt(cwd)
  if (memTxt) parts.push(memTxt)
  return parts.join('\n\n')
}
