/**
 * SwarmManager —— 单会话的 swarm 总控
 *
 * 职责：
 *   - 板的读写与事件投影
 *   - 成员生命周期（add/kill/model/title/channel/plan）
 *   - 异步回合调度：park → 板事件唤醒 → busy 合并 → 限频
 *   - 协调者唤醒（注入 SessionRunner 队列）
 *   - 重启恢复（stopped + baseline），@ 复活
 *
 * 与 legacy AgentOrchestrator 完全独立；两者在同一 session 互斥。
 */

import type { ChatMessage, ModelClient } from '../proxy/types.js'
import type { Tool } from '../tools/Tool.js'
import type { PermissionMode } from '../permissions/mode.js'
import type { SessionRunner } from '../loop/SessionRunner.js'
import type {
  AgentActivityPayload,
  AgentMessagePayload,
  MutarkEvent,
  SwarmMemberPayload,
  SwarmRole,
  SwarmWorkspaceInfo,
} from '../shared/events.js'
import { SwarmBoard, toBoardPostPayload, type BoardRecord, type ChannelState } from './board.js'
import type { BoardPostPayload } from '../shared/events.js'
import { SwarmRoster, type SwarmMemberRecord } from './roster.js'
import {
  swarmBoardFile,
  swarmDir,
  swarmMembersFile,
  swarmMemberMessagesFile,
  swarmPlanFile,
  readTextIfExists,
  atomicWrite,
  ensureDir,
  safeResolveUnder,
} from './paths.js'
import { join } from 'node:path'
import { postWakes, expandName, isValidMemberName, isVisibleTo } from './mentions.js'
import { MemberRuntime } from './memberRuntime.js'
import { memberPrompt, coordinatorPrompt, ROLE_TOOL_WHITELIST } from './roles.js'
import { createSwarmCoordinatorTools, createSwarmMemberTools } from './swarmTools.js'
import { swarmPlanSchema } from './viewSchema.js'
import { SwarmWorkspaceManager, type WorkspaceResult } from './workspace.js'
import { NarratorFiles } from './narratorFiles.js'
import type { SwarmViewFile } from './viewSchema.js'

export interface SwarmDeps {
  sessionId: string
  sessionDir: string
  cwd: string
  modelClient: ModelClient
  /** 协调者基础工具（内置 + AskUserQuestion 等，进入 swarm 时再叠加 swarm 工具） */
  coordinatorBaseTools: Tool<any>[]
  /** 成员基础工具（仅内置工具，不含 AskUser/ExitPlanMode） */
  memberBaseTools: Tool<any>[]
  baseSystemPrompt: string
  model: string
  maxTokens: number
  contextWindow: number
  permissionMode?: PermissionMode
  summarize?: (msgs: ChatMessage[]) => Promise<string>
  getSessionProvider?: () => { provider: import('../proxy/provider.js').ProviderConfig; model: string } | undefined
  requestPermission: NonNullable<import('../tools/Tool.js').ToolContext['requestPermission']>
  runner: SessionRunner
  signal: AbortSignal
  emit: (type: MutarkEvent['type'], payload: unknown) => void
  /** 瞬态成员实时流式活动回调（不落盘，实时广播给前端抽屉与名册） */
  emitAgentActivity?: (p: AgentActivityPayload) => void
  listModels?: (opts?: { all?: boolean }) => Promise<string[]>
  /** monitor tick 间隔（测试可调；默认 3 分钟） */
  monitorIntervalMs?: number
}

export interface AddInput {
  name: string
  brief: string
  role?: SwarmRole
  model?: string
  n?: number
  tasks?: string[]
  workspace?: 'inherit' | 'share' | 'branch'
  fork?: string
  channels?: string[]
  title?: string
  /** 该成员每回合最大轮数（对齐 cc-haha maxTurns；缺省不限制） */
  maxTurns?: number
}

export interface CallerIdentity {
  name: string
  role: SwarmRole | 'coordinator'
}

export interface SwarmEdge {
  from: string
  to: string
  count: number
  lastSeq: number
}

export interface SwarmAttentionItem {
  id: string
  kind: string
  severity: string
  title: string
  why: string
  detail?: string
  refs: Array<{ seq?: number; member?: string }>
  since?: number
}

export interface SwarmSnapshot {
  version: 1
  sessionId: string
  mode: 'swarm' | 'none'
  restored: boolean
  title: string
  headSeq: number
  asOf: string
  coordinator: SwarmMemberPayload
  members: SwarmMemberPayload[]
  messages: BoardPostPayload[]
  channels: ChannelState[]
  edges: SwarmEdge[]
  plan: unknown | null
  view: SwarmViewFile | null
  viewSource: 'file' | 'runtime'
  viewStale: boolean
  viewError?: string
  hasViewHtml: boolean
  allowedFiles: string[]
  systemAttention: SwarmAttentionItem[]
  narratorState: string
  flags: { swarmEnabled: boolean }
  raw?: {
    members: SwarmMemberRecord[]
    board: BoardRecord[]
    view: string | null
  }
}

const WAKE_WINDOW_MS = 60_000
const WAKE_MAX_PER_WINDOW = 5
const MAX_FANOUT = 16
const WORKER_CHATTER_CAP = 6

function truncate(text: string, max: number): string {
  return text.length > max ? text.slice(0, max) + '…' : text
}

export class SwarmManager {
  private board!: SwarmBoard
  private roster!: SwarmRoster
  private runtimes = new Map<string, MemberRuntime>()
  private memberBusy = new Map<string, boolean>()
  private pendingWake = new Map<string, number>()
  private memberWakeTimers = new Map<string, ReturnType<typeof setTimeout>>()
  private memberAborts = new Map<string, AbortController>()
  private memberAbortCleanups = new Map<string, () => void>()
  private wakeLog = new Map<string, number[]>()
  private pairChatterCounts = new Map<string, number>()
  private edgeCounts = new Map<string, SwarmEdge>()
  private turnPromises = new Map<string, Promise<void>>()
  private coordinatorWakeTimer: ReturnType<typeof setTimeout> | null = null
  private disposed = false
  /** 退出 swarm 模式后暂停所有板唤醒（再次 /swarm 恢复） */
  private suspended = false
  private wasRestored = false
  private monitorTimer: ReturnType<typeof setTimeout> | null = null
  private monitorAlertAt = 0
  private monitorAlertCount = 0
  private monitorLastAlertHead = 0
  private monitorQuietTicks = 0
  private monitorLastTickHead = -1
  private swarmDone = false
  private removeTurnEndHook: (() => void) | null = null
  private workspaces: SwarmWorkspaceManager
  private narratorFiles: NarratorFiles

  private constructor(
    private readonly deps: SwarmDeps,
    board: SwarmBoard,
    roster: SwarmRoster,
  ) {
    this.board = board
    this.roster = roster
    this.workspaces = new SwarmWorkspaceManager(deps.cwd)
    this.narratorFiles = new NarratorFiles(deps.sessionDir)
  }

  static async load(deps: SwarmDeps): Promise<SwarmManager> {
    const board = await SwarmBoard.open(swarmBoardFile(deps.sessionDir))
    const roster = await SwarmRoster.load(swarmMembersFile(deps.sessionDir), { model: deps.model })
    const mgr = new SwarmManager(deps, board, roster)
    await mgr.init()
    return mgr
  }

  private async init(): Promise<void> {
    const hasState = this.roster.list().length > 0 || this.board.head > 0 || this.roster.title !== ''
    this.wasRestored = hasState
    if (hasState) {
      // 重启：非 killed 成员 → stopped，设置复活基线，防止旧帖在启动时引发唤醒风暴
      for (const rec of this.roster.list()) {
        if (rec.killed) continue
        rec.state = 'stopped'
        rec.waitSince = null
        rec.restoreBaselineSeq = this.board.head
      }
      this.roster.coordinator.state = 'waiting'
      this.roster.coordinator.lastReadSeq = this.board.head
      this.roster.restored = true
      await this.roster.save()
    }
    // 恢复 [done] 标记与边索引
    const existingPosts = this.board.readAll()
    for (const r of existingPosts) {
      this.recordEdges(r)
    }
    for (let i = existingPosts.length - 1; i >= 0; i--) {
      const r = existingPosts[i]!
      if (r.agent === 'coordinator' && r.text.trim().startsWith('[done]')) {
        this.swarmDone = !r.mentionsAll && !(r.mentions && r.mentions.length > 0)
        break
      }
    }
    this.board.subscribe(record => this.onBoardPost(record))
    this.removeTurnEndHook = this.deps.runner.onTurnEnd(outcome => {
      // 未进入 swarm 的会话不产生任何 swarm 事件（legacy 行为零差异）
      if (!this.active) return
      this.roster.coordinator.state = 'waiting'
      this.roster.coordinator.updatedAt = Date.now()
      void this.roster.save()
      this.emitMember(this.coordinatorPayload())
      this.resetMonitorTimer()
      void outcome
    })
    this.activateCoordinatorTools()
  }

  // -------------------------------------------------------------------------
  // 查询
  // -------------------------------------------------------------------------

  get active(): boolean {
    if (this.suspended) return false
    return this.roster.title !== '' || this.roster.list().length > 0 || this.board.head > 0
  }

  get restored(): boolean {
    return this.wasRestored
  }

  get title(): string {
    return this.roster.title
  }

  get headSeq(): number {
    return this.board.head
  }

  channelList() {
    return this.board.channels()
  }

  memberPayload(rec: SwarmMemberRecord): SwarmMemberPayload {
    return {
      name: rec.name,
      role: rec.role,
      model: rec.model,
      state: rec.killed ? 'killed' : rec.state,
      wakeMode: rec.wakeMode,
      waitSince: rec.waitSince,
      lastReadSeq: rec.lastReadSeq,
      lastPostSeq: this.lastPostSeq(rec.name),
      lastPostTime: this.lastPostTime(rec.name),
      unread: Math.max(0, this.board.head - rec.lastReadSeq),
      addedBy: rec.addedBy,
      channels: rec.channels,
      workspace: rec.workspace,
      quotaBlocked: rec.quotaBlocked,
      reason: rec.reason,
    }
  }

  coordinatorPayload(): SwarmMemberPayload {
    return {
      name: 'coordinator',
      role: 'coordinator',
      model: this.roster.coordinator.model,
      state: this.roster.coordinator.state,
      wakeMode: 'mentions',
      waitSince: null,
      lastReadSeq: this.roster.coordinator.lastReadSeq,
      lastPostSeq: this.lastPostSeq('coordinator'),
      lastPostTime: this.lastPostTime('coordinator'),
      unread: Math.max(0, this.board.head - this.roster.coordinator.lastReadSeq),
      channels: ['main'],
    }
  }

  members(): SwarmMemberPayload[] {
    return [this.coordinatorPayload(), ...this.roster.list().map(rec => this.memberPayload(rec))]
  }

  private lastPostSeq(agent: string): number | null {
    return this.board.lastPostSeq(agent)
  }

  private lastPostTime(agent: string): number | null {
    return this.board.lastPostTime(agent)
  }

  /** REST 快照（P3 扩展 view/plan/systemAttention） */
  snapshot() {
    return {
      mode: this.active ? ('swarm' as const) : ('none' as const),
      sessionId: this.deps.sessionId,
      restored: this.wasRestored,
      title: this.roster.title,
      headSeq: this.board.head,
      asOf: new Date().toISOString(),
      coordinator: this.coordinatorPayload(),
      members: this.roster.list().map(rec => this.memberPayload(rec)),
      channels: this.board.channels(),
    }
  }

  // -------------------------------------------------------------------------
  // 协调者工具切换
  // -------------------------------------------------------------------------

  private activateCoordinatorTools(): void {
    if (!this.active) return
    // legacy 编排工具与 swarm 工具互斥（同一 session 二选一）
    const LEGACY_ORCH_TOOLS = new Set([
      'Agent',
      'SendMessage',
      'TaskCreate',
      'TaskList',
      'TaskUpdate',
      'SubmitTeamPlan',
      'ExitPlanMode',
    ])
    const base = this.deps.coordinatorBaseTools.filter(t => !LEGACY_ORCH_TOOLS.has(t.name))
    const tools = [...base, ...createSwarmCoordinatorTools(this)]
    this.deps.runner.setToolsAndPrompt(
      tools,
      coordinatorPrompt(this.deps.baseSystemPrompt, this.roster.title),
    )
  }

  deactivateCoordinatorTools(): void {
    this.deps.runner.setToolsAndPrompt(this.deps.coordinatorBaseTools, this.deps.baseSystemPrompt)
  }

  /** 热更新基础工具与系统提示（MCP/技能变更时保留 Swarm 协调者提示与工具过滤，避免覆写失效） */
  refreshBaseToolsAndPrompt(tools: Tool<any>[], baseSystemPrompt: string): void {
    const SWARM_ONLY_TOOLS = new Set(['swarm', 'post_message', 'read_board', 'swarm_wait'])
    const cleanTools = tools.filter(t => !SWARM_ONLY_TOOLS.has(t.name))
    // 仅在未处于 swarm 模式或传入完整基础工具时更新 coordinatorBaseTools；
    // 若当前处于 swarm 模式，只合并 MCP 工具增量，保留退出时可恢复的 legacy 编排工具。
    if (this.active) {
      const prevNonMcp = this.deps.coordinatorBaseTools.filter(t => !t.name.startsWith('mcp__'))
      const nextMcp = cleanTools.filter(t => t.name.startsWith('mcp__'))
      this.deps.coordinatorBaseTools = [...prevNonMcp, ...nextMcp]
    } else {
      this.deps.coordinatorBaseTools = cleanTools
    }
    this.deps.baseSystemPrompt = baseSystemPrompt
    if (this.active) {
      this.activateCoordinatorTools()
    } else {
      this.deps.runner.setToolsAndPrompt(this.deps.coordinatorBaseTools, baseSystemPrompt)
    }
  }

  /** 仅热更新基础系统提示（切换模型/供应商时同步最新模型身份，绝不触发任何 Swarm 事件） */
  refreshBaseSystemPrompt(baseSystemPrompt: string): void {
    this.deps.baseSystemPrompt = baseSystemPrompt
    if (this.active) {
      this.deps.runner.setSystemPrompt(coordinatorPrompt(baseSystemPrompt, this.roster.title))
    } else {
      this.deps.runner.setSystemPrompt(baseSystemPrompt)
    }
  }

  /** 退出 swarm 模式：暂停板唤醒（内部恢复由 startSwarm 完成，UI/后端已无启动入口） */
  setSuspended(v: boolean): void {
    this.suspended = v
    if (v) this.stopMonitorTimer()
  }

  // -------------------------------------------------------------------------
  // 生命周期
  // -------------------------------------------------------------------------

  async startSwarm(input: { goal?: string; title?: string }): Promise<{ title: string }> {
    this.suspended = false
    if (input.title) this.roster.title = input.title.slice(0, 120)
    if (!this.roster.title) this.roster.title = 'swarm'
    this.roster.coordinator.state = 'waiting'
    await this.roster.save()
    this.emit('swarm_title', { title: this.roster.title })
    this.activateCoordinatorTools()
    if (this.roster.list().some(m => m.role === 'monitor' && !m.killed)) this.resetMonitorTimer()
    if (input.goal && input.goal.trim()) {
      // goal 作为协调者的第一条输入（由用户触发）
      this.deps.runner.enqueueInput(`[Swarm goal] ${input.goal.trim()}`)
    }
    return { title: this.roster.title }
  }

  async add(input: AddInput, caller: CallerIdentity): Promise<{ names: string[]; headSeq: number }> {
    if (input.title && caller.role === 'coordinator') {
      await this.setTitle(input.title, caller)
    }
    const role: SwarmRole = input.role ?? 'worker'
    if (caller.role !== 'coordinator' && role !== 'worker' && role !== 'verifier') {
      throw new Error('只有协调者可以添加 monitor/narrator')
    }
    if (caller.role !== 'coordinator' && (role === 'monitor' || role === 'narrator')) {
      throw new Error('worker 只能添加 worker/verifier helper')
    }
    if ((role === 'monitor' || role === 'narrator') && (input.tasks || (input.n ?? 1) > 1)) {
      throw new Error(`${role} 只能添加单个成员`)
    }
    const base = (input.name || '').toLowerCase()
    if (!isValidMemberName(base)) {
      throw new Error('成员名需匹配 ^[a-z][a-z0-9_-]{0,23}$，且不能是 all/coordinator/main')
    }
    if (input.fork !== undefined && input.fork !== '') {
      const forkName = input.fork
      const validFork = forkName === 'coordinator' || (isValidMemberName(forkName) && !!this.roster.get(forkName))
      if (!validFork) {
        throw new Error(`非法的 fork 目标成员：${forkName}`)
      }
    }

    const names: string[] = []
    const briefs: string[] = []
    if (input.tasks && input.tasks.length > 0) {
      if (input.tasks.length > MAX_FANOUT) {
        throw new Error(`tasks 数量不能超过 ${MAX_FANOUT}`)
      }
      input.tasks.forEach((slice, i) => {
        names.push(`${base}-${i + 1}`)
        briefs.push(`${input.brief}\n\n你的分片: ${slice}`)
      })
    } else {
      const n = Math.max(1, Math.min(MAX_FANOUT, input.n ?? 1))
      for (let i = 0; i < n; i++) {
        names.push(n > 1 ? `${base}-${i + 1}` : base)
        briefs.push(input.brief)
      }
    }
    for (const name of names) {
      if (this.roster.get(name)) throw new Error(`成员名「${name}」已存在（killed 名字不可复用）`)
    }

    const channels = ['main', ...(input.channels ?? [])].filter((c, i, arr) => arr.indexOf(c) === i)
    for (const ch of channels) {
      if (ch === 'main') continue
      if (!this.board.channel(ch)) throw new Error(`频道 #${ch} 不存在，请先 swarm{action:"channel",op:"create"}`)
    }

    const callerRec = caller.role === 'coordinator' ? undefined : this.roster.get(caller.name)
    const callerModel = callerRec?.model ?? this.roster.coordinator.model
    const homeChannel = channels.find(c => c !== 'main') ?? 'main'

    // 先创建所有工作区（失败则回滚已创建的，避免半成品成员）；narrator 固定在 swarmDir 运行，跳过 git worktree
    const createdWorkspaces = new Map<string, WorkspaceResult>()
    if (input.workspace && input.workspace !== 'inherit' && role !== 'narrator') {
      try {
        for (const name of names) {
          createdWorkspaces.set(name, await this.workspaces.create(name, input.workspace))
        }
      } catch (err) {
        for (const ws of createdWorkspaces.values()) {
          await this.workspaces.remove(ws, true).catch(() => {})
        }
        throw err
      }
    }

    for (let i = 0; i < names.length; i++) {
      const name = names[i]!
      const brief = briefs[i]!
      const createdWs = createdWorkspaces.get(name)
      await this.board.post({
        agent: caller.role === 'coordinator' ? 'coordinator' : caller.name,
        text: `@${name} ${brief}`,
        kind: 'brief',
        channel: homeChannel,
      })
      const member: SwarmMemberRecord = {
        name,
        role,
        addedBy: caller.name,
        brief,
        model: input.model ?? callerModel,
        conversationId: `swarm:${name}`,
        state: 'waiting',
        wakeMode: role === 'narrator' ? 'any' : 'mentions',
        waitSince: this.board.head,
        lastReadSeq: this.board.head,
        lastInjectedSeq: this.board.head,
        lastNudgedSeq: 0,
        lastParkBlockedSeq: 0,
        killed: false,
        channels,
        workspace: createdWs
          ? { mode: createdWs.mode, path: createdWs.path, branch: createdWs.branch, baseSha: createdWs.baseSha }
          : { mode: 'inherit' },
        quotaBlocked: false,
        failures: 0,
        ...(input.maxTurns ? { maxTurns: input.maxTurns } : {}),
        createdAt: Date.now(),
        updatedAt: Date.now(),
      }
      this.roster.upsert(member)
      await this.roster.save()
      this.emitMember(this.memberPayload(member))
      void this.runMemberTurn(name, { initial: true, fork: input.fork })
    }
    if (role === 'monitor') this.resetMonitorTimer()
    return { names, headSeq: this.board.head }
  }

  async kill(name: string, caller: CallerIdentity, force = false): Promise<{ ok: boolean; reason?: string }> {
    const rec = this.roster.get(name)
    if (!rec) return { ok: false, reason: '成员不存在' }
    if (caller.role !== 'coordinator') {
      const allowed = caller.name === name || rec.addedBy === caller.name
      if (!allowed) return { ok: false, reason: '只能 kill 自己或自己添加的 helper' }
    }
    if (rec.killed) return { ok: false, reason: '成员已被 kill' }
    if (rec.workspace && rec.workspace.mode !== 'inherit') {
      const dirty = await this.workspaces.isDirty(rec.workspace)
      const unlanded = dirty ? false : await this.workspaces.hasUnlanded(rec.workspace)
      if ((dirty || unlanded) && !force) {
        return {
          ok: false,
          reason: dirty
            ? '工作区有未提交改动；先 commit 并 land，或传 force:true 丢弃'
            : '工作区有未 land 的提交；先 swarm{action:"land"}，或传 force:true 丢弃',
        }
      }
    }
    // 先标记 killed、中止在途回合与审批并等待其释放目录句柄，再删除工作区（防 Windows EBUSY）
    rec.killed = true
    rec.state = 'killed'
    rec.waitSince = null
    const wakeTimer = this.memberWakeTimers.get(name)
    if (wakeTimer) {
      clearTimeout(wakeTimer)
      this.memberWakeTimers.delete(name)
    }
    this.memberAbortCleanups.get(name)?.()
    this.memberAbortCleanups.delete(name)
    this.memberAborts.get(name)?.abort()
    this.memberAborts.delete(name)
    void this.deps.runner.cancelPermissionsForAgent(`swarm:${name}`)
    const inflightTurn = this.turnPromises.get(name)
    if (inflightTurn) {
      await Promise.race([inflightTurn.catch(() => {}), new Promise<void>(r => setTimeout(r, 3000))])
    }
    if (rec.workspace && rec.workspace.mode !== 'inherit') {
      try {
        await this.workspaces.remove(rec.workspace, true)
      } catch (err) {
        console.warn(`[mutark] 清理 @${name} 工作区失败（成员已终止）:`, (err as Error).message)
      }
    }
    await this.roster.save()
    this.runtimes.delete(name)
    this.memberBusy.delete(name)
    this.emitMember(this.memberPayload(rec))
    await this.board.post({
      agent: caller.role === 'coordinator' ? 'coordinator' : caller.name,
      text: `[kill] @${name}`,
      kind: 'system',
      control: { op: 'kill', member: name },
    })
    if (rec.role === 'monitor') this.stopMonitorTimer()
    return { ok: true }
  }

  async setModel(name: string, model: string, caller: CallerIdentity): Promise<{ ok: boolean; reason?: string; switched?: string[] }> {
    const normalized = name.trim().toLowerCase()
    if (normalized === 'coordinator') {
      if (caller.role !== 'coordinator') return { ok: false, reason: '只有协调者能切换协调者模型' }
      if (this.deps.runner.busy) return { ok: false, reason: '协调者正在运行，等回合结束再切换' }
      this.roster.coordinator.model = model
      this.deps.runner.setModel(model)
      await this.roster.save()
      this.emitMember(this.coordinatorPayload())
      return { ok: true, switched: ['coordinator'] }
    }

    // 支持 name="all"（切换全部归属活跃成员）及组名展开（如 parser -> parser-1..k）
    let targets: SwarmMemberRecord[] = []
    if (normalized === 'all') {
      targets = this.roster
        .list()
        .filter(
          r =>
            !r.killed &&
            (caller.role === 'coordinator' || r.name === caller.name || r.addedBy === caller.name),
        )
      if (targets.length === 0) return { ok: false, reason: '没有可切换模型的活跃成员' }
    } else {
      const direct = this.roster.get(normalized)
      if (direct) {
        targets = [direct]
      } else {
        const expanded = expandName(normalized, this.roster.names())
        targets = expanded
          .map(n => this.roster.get(n))
          .filter((r): r is SwarmMemberRecord => Boolean(r && !r.killed))
      }
      if (targets.length === 0) return { ok: false, reason: '成员不存在' }
    }

    // 权限与状态前置校验（单成员调用严格报错；批量调用过滤或报错）
    for (const rec of targets) {
      if (rec.killed) return { ok: false, reason: `killed 成员 @${rec.name} 不可切换模型` }
      if (caller.role !== 'coordinator' && caller.name !== rec.name && rec.addedBy !== caller.name) {
        return { ok: false, reason: '只能切换自己或自己添加的 helper 的模型' }
      }
      if (this.memberBusy.get(rec.name)) {
        if (targets.length === 1) return { ok: false, reason: '成员正在运行，等回合结束再切换' }
      }
    }

    const eligible = targets.filter(r => !this.memberBusy.get(r.name))
    if (eligible.length === 0) return { ok: false, reason: '目标成员均正在运行，等回合结束再切换' }

    const toResume: string[] = []
    for (const rec of eligible) {
      const wasQuotaBlocked = Boolean(rec.quotaBlocked)
      rec.model = model
      if (wasQuotaBlocked) rec.reason = undefined
      rec.quotaBlocked = false
      const runtime = this.runtimes.get(rec.name)
      if (runtime) runtime.model = model
      this.emitMember(this.memberPayload(rec))
      if (wasQuotaBlocked) toResume.push(rec.name)
    }
    await this.roster.save()
    const switched = eligible.map(r => r.name)
    await this.board.post({
      agent: caller.role === 'coordinator' ? 'coordinator' : caller.name,
      text: `[model] ${switched.map(n => '@' + n).join(' ')} → ${model}`,
      kind: 'system',
      control: { op: 'model', members: switched, next: { model } },
    })
    // 因额度不足暂停的成员切完模型后自动恢复继续未完成的工作（对齐 Antigravity）
    for (const memberName of toResume) {
      if (!this.disposed && !this.suspended) {
        this.scheduleMemberWake(memberName, this.board.head)
      }
    }
    return { ok: true, switched }
  }

  /** 手动唤醒或复活指定成员（用于 stopped 或 waiting 成员） */
  async wakeMember(name: string, message?: string): Promise<{ ok: boolean; reason?: string }> {
    const rec = this.roster.get(name.trim().toLowerCase())
    if (!rec) return { ok: false, reason: '成员不存在' }
    if (rec.killed) return { ok: false, reason: '已移除成员无法唤醒' }
    if (this.memberBusy.get(rec.name)) return { ok: false, reason: '成员正在运行中' }
    rec.failures = 0
    rec.quotaBlocked = false
    rec.reason = undefined
    rec.state = 'waiting'
    await this.roster.save()
    this.emitMember(this.memberPayload(rec))
    const wakeText = message?.trim()
      ? `@${rec.name} ${message.trim()}`
      : `@${rec.name} 请检查留言板最新进展并继续当前任务。`
    await this.post('coordinator', wakeText)
    return { ok: true }
  }

  /** 读取成员对话记录（优先内存实时态，回退落盘 members/<name>.messages.json） */
  async getMemberTranscript(name: string): Promise<Array<Omit<AgentMessagePayload, 'agentId' | 'scope'>>> {
    const clean = name.trim().toLowerCase()
    if (!isValidMemberName(clean) || !this.roster.get(clean)) return []
    let rawMsgs: ChatMessage[] | undefined = this.runtimes.get(clean)?.messages
    if (!rawMsgs) {
      const membersDir = join(swarmDir(this.deps.sessionDir), 'members')
      const safeFile = safeResolveUnder(membersDir, `${clean}.messages.json`)
      const raw = safeFile ? await readTextIfExists(safeFile) : null
      if (raw) {
        try {
          const parsed = JSON.parse(raw)
          if (Array.isArray(parsed)) rawMsgs = parsed as ChatMessage[]
        } catch {
          /* ignore */
        }
      }
    }
    if (!rawMsgs) return []
    const out: Array<Omit<AgentMessagePayload, 'agentId' | 'scope'>> = []
    for (const msg of rawMsgs) {
      if (msg.role === 'user') {
        const textParts: string[] = []
        for (const block of msg.content) {
          if (block.type === 'text' && block.text) textParts.push(block.text)
          else if (block.type === 'tool_result') {
            out.push({
              kind: 'tool_result',
              toolUseId: block.tool_use_id,
              text: block.content,
              isError: block.is_error,
            })
          }
        }
        if (textParts.length > 0) out.push({ kind: 'user', text: textParts.join('\n') })
      } else if (msg.role === 'assistant') {
        for (const block of msg.content) {
          if (block.type === 'text' && block.text) {
            out.push({ kind: 'assistant_text', text: block.text })
          } else if (block.type === 'tool_use') {
            out.push({
              kind: 'tool_call',
              toolName: block.name,
              toolUseId: block.id,
              input: block.input,
              text: JSON.stringify(block.input).slice(0, 200),
            })
          }
        }
      }
    }
    return out
  }

  /** UI 切换模型：协调者模型跟随（成员模型不变；非 Swarm 会话绝不落盘也不发 swarm_member，避免误触发 Swarm UI） */
  setCoordinatorModel(model: string): void {
    this.roster.coordinator.model = model
    this.deps.runner.setModel(model)
    if (!this.active) return
    void this.roster.save()
    this.emitMember(this.coordinatorPayload())
  }

  setPermissionMode(mode: PermissionMode): void {
    this.deps.permissionMode = mode
    for (const runtime of this.runtimes.values()) runtime.setPermissionMode(mode)
  }

  /** 热切换底层模型客户端（跨供应商切换时同步到所有在途/活跃成员） */
  setModelClient(client: ModelClient): void {
    this.deps.modelClient = client
    for (const runtime of this.runtimes.values()) runtime.setModelClient(client)
  }

  getPermissionMode(): PermissionMode {
    return this.deps.permissionMode ?? 'default'
  }

  getMemberWorkspaceMode(name: string): 'inherit' | 'share' | 'branch' | undefined {
    return this.roster.get(name)?.workspace?.mode
  }

  setContextLimit(contextWindow: number): void {
    if (contextWindow <= 0) return
    this.deps.contextWindow = contextWindow
    for (const runtime of this.runtimes.values()) runtime.setContextLimit(contextWindow)
  }

  async setTitle(title: string, caller: CallerIdentity): Promise<{ ok: boolean; reason?: string }> {
    if (caller.role !== 'coordinator') return { ok: false, reason: '只有协调者能改标题' }
    this.roster.title = title.slice(0, 120)
    await this.roster.save()
    this.emit('swarm_title', { title: this.roster.title })
    return { ok: true }
  }

  async listModels(all = false): Promise<string[]> {
    if (this.deps.listModels) {
      try {
        const models = await this.deps.listModels({ all })
        if (models.length > 0) return models
      } catch {
        /* 探测失败回退到当前模型 */
      }
    }
    return [this.roster.coordinator.model]
  }

  // -------------------------------------------------------------------------
  // 板
  // -------------------------------------------------------------------------

  async post(agent: string, text: string, channel?: string): Promise<BoardRecord> {
    if (agent !== 'coordinator' && !this.roster.get(agent)) throw new Error(`未知成员 @${agent}`)
    const rec = await this.board.post({ agent, text, channel })
    // board.subscribe 已统一广播 board_post 与唤醒；这里只推进发送者游标
    this.advanceCursor(agent, rec.seq)
    await this.roster.save()
    return rec
  }

  readBoard(
    agent: string,
    input: { since?: number; limit?: number; channel?: string; seqs?: number[]; status?: boolean; q?: string; member?: string },
  ): BoardRecord[] | SwarmMemberPayload[] {
    if (input.status) {
      return this.members()
    }
    const viewer = this.viewerOf(agent)
    const records = this.board.read({
      since: input.since,
      limit: input.limit ?? 20,
      channel: input.channel,
      seqs: input.seqs,
      q: input.q,
      member: input.member,
      viewer,
    })
    const maxSeq = records.reduce((m, r) => Math.max(m, r.seq), 0)
    if (maxSeq > 0) this.advanceCursor(agent, maxSeq)
    return records
  }

  async wait(
    agent: string,
    input: { since: number; mentionsOnly?: boolean },
  ): Promise<{ posts: BoardRecord[]; terminal?: { kind: 'wait'; since: number } }> {
    const viewer = this.viewerOf(agent)
    const mentionsOnly = input.mentionsOnly ?? true
    const predicate = (r: BoardRecord): boolean => {
      if (r.seq <= input.since) return false
      if (r.agent === agent) return false
      if (!isVisibleTo(r, viewer)) return false
      if (!mentionsOnly) return true
      const member = agent === 'coordinator' ? null : this.roster.get(agent)
      if (!member) {
        return Boolean(r.mentionsAll) || (r.mentions ?? []).some(n => expandName(n, ['coordinator']).includes('coordinator'))
      }
      return postWakes(r, { name: member.name, channels: member.channels, role: member.role }, this.roster.names())
    }
    const existing = this.board.read({ since: input.since, limit: 100, viewer })
    const matchedExisting = existing.filter(predicate)
    if (matchedExisting.length > 0) {
      const lastSeq = existing[existing.length - 1]!.seq
      this.advanceCursor(agent, lastSeq)
      return { posts: matchedExisting }
    }
    const hit = await this.board.waitForPost(input.since, predicate, 250, this.deps.signal)
    if (hit) {
      const posts = this.board.read({ since: input.since, limit: 100, viewer }).filter(predicate)
      const lastSeq = posts.length > 0 ? posts[posts.length - 1]!.seq : hit.seq
      this.advanceCursor(agent, lastSeq)
      return { posts }
    }
    // park：状态由当前回合结束时落为 waiting
    const rec = agent === 'coordinator' ? null : this.roster.get(agent)
    if (rec) {
      rec.waitSince = this.board.head
      rec.state = 'waiting'
      await this.roster.save()
      this.emit('swarm_waiting', {
        member: rec.name,
        since: this.board.head,
        mentionsOnly,
        state: 'waiting',
      })
    }
    return { posts: [], terminal: { kind: 'wait', since: this.board.head } }
  }

  async channelOp(
    input: { op: 'create' | 'archive' | 'subscribe' | 'unsubscribe' | 'list'; channel?: string; topic?: string; name?: string },
    caller: CallerIdentity,
  ): Promise<unknown> {
    if (input.op === 'list') return this.board.channels()
    const channel = (input.channel ?? '').toLowerCase()
    if (!/^[a-z][a-z0-9-]{0,23}$/.test(channel) || channel === 'main' || channel === 'all' || channel === 'here') {
      throw new Error('频道名需匹配 ^[a-z][a-z0-9-]{0,23}$，且不能是 main/all/here')
    }
    if (input.op === 'create' || input.op === 'archive') {
      if (caller.role !== 'coordinator') throw new Error('只有协调者能创建/归档频道')
    }
    if (input.op === 'create') {
      if (this.board.channel(channel)) throw new Error(`频道 #${channel} 已存在`)
      await this.board.post({
        agent: 'coordinator',
        text: `[channel] create #${channel}${input.topic ? ` — ${input.topic}` : ''}`,
        kind: 'system',
        control: { op: 'create', channel, topic: input.topic },
      })
      this.emit('swarm_channel', { op: 'create', channel, topic: input.topic })
      return this.board.channels()
    }
    if (input.op === 'archive') {
      await this.board.post({
        agent: 'coordinator',
        text: `[channel] archive #${channel}`,
        kind: 'system',
        control: { op: 'archive', channel },
      })
      this.emit('swarm_channel', { op: 'archive', channel })
      return this.board.channels()
    }
    // subscribe / unsubscribe：协调者可移动任何人，成员只能移动自己
    const targetName = (input.name ?? caller.name).toLowerCase()
    if (caller.role !== 'coordinator' && targetName !== caller.name) {
      throw new Error('只能移动自己')
    }
    const target = this.roster.get(targetName)
    if (!target) throw new Error('成员不存在')
    if (!this.board.channel(channel)) throw new Error(`频道 #${channel} 不存在`)
    if (input.op === 'subscribe') {
      if (!target.channels.includes(channel)) target.channels.push(channel)
    } else {
      target.channels = target.channels.filter(c => c !== channel)
    }
    await this.roster.save()
    await this.board.post({
      agent: caller.role === 'coordinator' ? 'coordinator' : caller.name,
      text: `[channel] ${input.op} @${targetName} #${channel}`,
      kind: 'system',
      control: { op: input.op, channel, members: [targetName] },
    })
    this.emit('swarm_channel', { op: input.op, channel, members: [targetName] })
    this.emitMember(this.memberPayload(target))
    return this.board.channels()
  }

  async writePlan(plan: unknown, caller: CallerIdentity): Promise<void> {
    if (caller.role !== 'coordinator') throw new Error('只有协调者能写 plan')
    const parsed = swarmPlanSchema.safeParse(plan)
    if (!parsed.success) throw new Error(`plan 不符合契约: ${parsed.error.issues[0]?.message ?? 'unknown'}`)
    const file = swarmPlanFile(this.deps.sessionDir)
    await ensureDir(swarmDir(this.deps.sessionDir))
    await atomicWrite(file, JSON.stringify(parsed.data, null, 2) + '\n')
    this.emit('swarm_plan', { plan: parsed.data })
  }

  /** 把成员 workspace 的提交 land 回主工作区（仅协调者） */
  async land(name: string, caller: CallerIdentity): Promise<{ ok: boolean; sha?: string; conflicts?: string[]; reason?: string }> {
    if (caller.role !== 'coordinator') return { ok: false, reason: '只有协调者能 land' }
    const rec = this.roster.get(name)
    if (!rec) return { ok: false, reason: '成员不存在' }
    const ws = rec.workspace
    if (!ws || ws.mode === 'inherit' || !ws.path || !ws.branch) {
      return { ok: false, reason: '该成员没有 share/branch 工作区' }
    }
    const res = await this.workspaces.land({
      mode: ws.mode,
      path: ws.path,
      branch: ws.branch,
      baseSha: ws.baseSha,
    })
    if (res.ok && res.sha) {
      // 记录已 land 的最新源提交 SHA，使 hasUnlanded 变为 false 且避免二次 land 重复 cherry-pick
      ws.baseSha = res.sha
      await this.roster.save()
      await this.board.post({
        agent: 'coordinator',
        text: `[land] @${name} ${res.sha.slice(0, 12)}`,
        kind: 'system',
        control: { op: 'land', member: name, next: { sha: res.sha } },
      })
    }
    return res
  }

  async readPlanFile(): Promise<unknown | null> {
    const raw = await readTextIfExists(swarmPlanFile(this.deps.sessionDir))
    if (!raw) return null
    try {
      const parsed = swarmPlanSchema.safeParse(JSON.parse(raw))
      return parsed.success ? parsed.data : null
    } catch {
      return null
    }
  }

  // -------------------------------------------------------------------------
  // 叙述者产物 / REST 快照
  // -------------------------------------------------------------------------

  private viewCtx(): { headSeq: number; members: string[] } {
    return { headSeq: this.board.head, members: ['coordinator', ...this.roster.names()] }
  }

  private emitViewMeta(asOfSeq: number, updatedAt: string): void {
    this.emit('swarm_view', {
      asOfSeq,
      updatedAt,
      stale: asOfSeq < this.board.head,
      source: 'file' as const,
    })
  }

  async writeNarratorFile(
    name: string,
    target: 'view' | 'html' | 'prefs',
    content: string,
    _caller: CallerIdentity,
  ): Promise<unknown> {
    const rec = this.roster.get(name)
    if (!rec || rec.role !== 'narrator') throw new Error('只有 narrator 能写 Overview 文件')
    if (target === 'view') {
      const res = await this.narratorFiles.writeView(content, this.viewCtx())
      this.emitViewMeta(res.view.as_of_seq, res.view.updated_at)
      return { ok: true, warnings: res.warnings, unverified: res.unverified }
    }
    if (target === 'html') {
      await this.narratorFiles.writeHtml(content)
      const cur = await this.narratorFiles.readView(this.viewCtx())
      if (cur.view) this.emitViewMeta(cur.view.as_of_seq, cur.view.updated_at)
      return { ok: true }
    }
    if (target === 'prefs') {
      await this.narratorFiles.writePrefs(content)
      return { ok: true }
    }
    throw new Error('未知 target（view/html/prefs）')
  }

  /** 完整快照（REST /api/swarm/:id） */
  async snapshotFull(opts: { since?: number; limit?: number; omitRaw?: boolean } = {}): Promise<SwarmSnapshot> {
    const viewRes = await this.narratorFiles.readView(this.viewCtx())
    const htmlRes = await this.narratorFiles.readHtml()
    const plan = await this.readPlanFile()
    const limit = Math.min(Math.max(opts.limit ?? 200, 1), 500)
    const messages = this.board.read({
      since: opts.since,
      limit,
      viewer: { name: 'coordinator', channels: [], role: 'coordinator' },
    })
    const members = this.roster.list().map(r => this.memberPayload(r))
    const effectiveView = viewRes.view ?? (this.active ? this.synthesizeRuntimeView(plan) : null)
    const systemAttention = this.computeSystemAttention(viewRes.view, viewRes.error)
    const snapshot: SwarmSnapshot = {
      version: 1,
      sessionId: this.deps.sessionId,
      mode: this.active ? 'swarm' : 'none',
      restored: this.wasRestored,
      title: this.roster.title,
      headSeq: this.board.head,
      asOf: new Date().toISOString(),
      coordinator: this.coordinatorPayload(),
      members,
      messages: messages.map(toBoardPostPayload),
      channels: this.board.channels(),
      edges: this.computeEdges(),
      plan,
      view: effectiveView,
      viewSource: viewRes.view ? 'file' : 'runtime',
      viewStale: viewRes.view ? viewRes.view.as_of_seq < this.board.head : false,
      viewError: viewRes.error,
      hasViewHtml: htmlRes !== null,
      allowedFiles: this.narratorFiles.allowedRoots,
      systemAttention,
      narratorState: this.narratorState(),
      flags: { swarmEnabled: true },
    }
    if (!opts.omitRaw) {
      snapshot.raw = {
        members: this.roster.list(),
        board: this.board.readAll(),
        view: viewRes.raw,
      }
    }
    return snapshot
  }

  /** 无 narrator view.json 时，按 plan.json + 花名册 + 留言板实时合成 Overview 数据（对齐 Antigravity） */
  private synthesizeRuntimeView(planRaw: unknown): SwarmViewFile {
    const plan = planRaw as {
      goal?: { title: string; line: string }
      tasks?: Record<string, string>
      threads?: Array<{ id: string; title: string; goal: string; tasks: string[] }>
    } | null
    const allPosts = this.board.readAll()
    const liveMembers = this.roster.list().filter(m => !m.killed && m.role !== 'narrator' && m.role !== 'monitor')
    const workingCount = liveMembers.filter(m => m.state === 'working').length
    const doneByMember = new Map<string, BoardRecord>()
    for (const p of allPosts) {
      if (p.kind === 'done' || /\[done\]/i.test(p.text)) {
        doneByMember.set(p.agent, p)
      }
    }

    const workstreams: NonNullable<SwarmViewFile['workstreams']> = []
    if (plan?.tasks && Object.keys(plan.tasks).length > 0) {
      for (const [taskKey, taskDesc] of Object.entries(plan.tasks)) {
        const owners = liveMembers
          .filter(m => m.name === taskKey || m.name.startsWith(`${taskKey}-`) || m.brief.includes(taskKey))
          .map(m => m.name)
        const ownerRecs = owners.map(o => this.roster.get(o)).filter((r): r is SwarmMemberRecord => Boolean(r))
        const anyWorking = ownerRecs.some(r => r.state === 'working')
        const anyBlocked = ownerRecs.some(r => r.quotaBlocked || r.state === 'stopped')
        const allDone = owners.length > 0 && owners.every(o => doneByMember.has(o))
        const state = anyBlocked ? 'blocked' : anyWorking ? 'active' : allDone ? 'done' : owners.length > 0 ? 'active' : 'queued'
        const lastPost = ownerRecs
          .map(r => this.board.lastPostSeq(r.name))
          .filter((s): s is number => s !== null)
          .sort((a, b) => b - a)[0]
        const id = taskKey.toLowerCase().replace(/[^a-z0-9-]+/g, '-').slice(0, 40) || 'ws'
        workstreams.push({
          id,
          title: taskDesc.slice(0, 80),
          owners,
          state,
          note: ownerRecs[0]?.reason || (allDone ? '已回报完成' : anyWorking ? '正在执行中…' : undefined),
          refs: lastPost ? [{ seq: lastPost }] : owners[0] ? [{ member: owners[0] }] : [{ member: 'coordinator' }],
        })
      }
    } else {
      for (const m of liveMembers) {
        const donePost = doneByMember.get(m.name)
        const state = m.quotaBlocked || m.state === 'stopped'
          ? 'blocked'
          : m.state === 'working'
            ? 'active'
            : donePost
              ? 'done'
              : 'queued'
        const lastSeq = this.board.lastPostSeq(m.name)
        workstreams.push({
          id: m.name.replace(/[^a-z0-9-]+/g, '-').slice(0, 40),
          title: m.brief.split('\n')[0]?.slice(0, 80) || `@${m.name}`,
          owners: [m.name],
          state,
          note: m.reason || (donePost ? truncate(donePost.text.replace(/@coordinator\s*/i, ''), 120) : undefined),
          refs: lastSeq ? [{ seq: lastSeq }] : [{ member: m.name }],
        })
      }
    }

    const milestones: NonNullable<SwarmViewFile['milestones']> = allPosts
      .filter(p => (p.kind === 'done' || /\[done\]/i.test(p.text)) && !p.control)
      .slice(-8)
      .map(p => ({
        id: `ms-${p.seq}`,
        text: `@${p.agent}: ${truncate(p.text.replace(/@coordinator\s*/i, '').replace(/^\[done\]\s*/i, ''), 140)}`,
        refs: [{ seq: p.seq }],
      }))

    const threads: SwarmViewFile['threads'] =
      plan?.threads && plan.threads.length > 0
        ? plan.threads.slice(0, 6).map(t => ({
            id: t.id.toLowerCase().replace(/[^a-z0-9-]+/g, '-').slice(0, 40) || 'thread',
            title: t.title,
            goal: t.goal,
            workstreams: t.tasks.map(k => k.toLowerCase().replace(/[^a-z0-9-]+/g, '-').slice(0, 40)),
            attention: [],
          }))
        : undefined

    const headline =
      this.swarmDone
        ? '协作任务已完成，可检查成果或退出 Swarm 模式。'
        : workingCount > 0
          ? `${workingCount} 位成员正在并行推进（共 ${liveMembers.length} 位成员 · #${this.board.head} 条留言）`
          : liveMembers.length > 0
            ? `${liveMembers.length} 位成员待命中（留言板 #${this.board.head}）`
            : 'Swarm 已就绪，协调者正在拆解目标并组建成员…'

    return {
      version: 1,
      as_of_seq: this.board.head,
      updated_at: new Date().toISOString(),
      headline,
      goal: plan?.goal ?? { title: this.roster.title || 'Swarm', line: '' },
      workstreams,
      milestones,
      threads,
    }
  }

  private narratorState(): string {
    const narrators = this.roster.list().filter(m => m.role === 'narrator')
    if (narrators.length === 0) return 'absent'
    const alive = narrators.filter(m => !m.killed)
    if (alive.length === 0) return 'killed'
    const latest = alive[alive.length - 1]!
    return latest.quotaBlocked ? 'paused' : latest.state
  }

  /** Board 分页读取（REST /messages） */
  readSwarmMessages(opts: {
    since?: number
    before?: number
    limit?: number
    channel?: string
    q?: string
    member?: string
  }) {
    const limit = Math.min(Math.max(opts.limit ?? 100, 1), 500)
    const { total, items, hasMore } = this.board.queryTail({
      since: opts.since,
      before: opts.before,
      limit,
      channel: opts.channel,
      q: opts.q,
      member: opts.member,
    })
    return {
      headSeq: this.board.head,
      total,
      hasMore,
      nextBefore: items.length > 0 ? items[0]!.seq : undefined,
      messages: items.map(toBoardPostPayload),
    }
  }

  async rawSwarmFile(file: string): Promise<string | null> {
    if (!['board', 'members', 'view', 'plan', 'prefs'].includes(file)) return null
    const raw = await this.narratorFiles.rawText(file)
    if (raw !== null) return raw
    // 文件尚未生成时返回合理的空值（而不是 404），避免 Raw 页签报错
    if (file === 'members') {
      return (
        JSON.stringify(
          {
            version: 1,
            title: this.roster.title,
            restored: this.wasRestored,
            coordinator: this.roster.coordinator,
            members: Object.fromEntries(this.roster.list().map(m => [m.name, m])),
            updatedAt: Date.now(),
          },
          null,
          2,
        ) + '\n'
      )
    }
    return ''
  }

  async swarmViewHtml(): Promise<string | null> {
    return this.narratorFiles.readHtml()
  }

  async resolveSwarmFrame(path: string) {
    return this.narratorFiles.resolveFrame(path)
  }

  private recordEdges(record: BoardRecord): void {
    if (record.control || record.kind === 'system') return
    const names = ['coordinator', ...this.roster.names()]
    const targets = new Set<string>()
    if (record.mentionsAll) {
      for (const n of names) if (n !== record.agent) targets.add(n)
    }
    for (const m of record.mentions ?? []) {
      const expanded = expandName(m, names)
      if (expanded.length > 0) {
        for (const n of expanded) targets.add(n)
      } else if (record.kind === 'brief') {
        targets.add(m.toLowerCase())
      }
    }
    for (const ch of record.mentionsChannels ?? []) {
      for (const n of this.roster.channelSubscribers(ch)) targets.add(n)
    }
    for (const t of targets) {
      if (record.agent === t) continue
      const key = `${record.agent}->${t}`
      const cur = this.edgeCounts.get(key)
      if (cur) {
        cur.count += 1
        cur.lastSeq = Math.max(cur.lastSeq, record.seq)
      } else {
        this.edgeCounts.set(key, { from: record.agent, to: t, count: 1, lastSeq: record.seq })
      }
    }
  }

  private computeEdges(): Array<{ from: string; to: string; count: number; lastSeq: number }> {
    return [...this.edgeCounts.values()]
  }

  private computeSystemAttention(view: SwarmViewFile | null, viewError?: string): SwarmAttentionItem[] {
    const items: SwarmAttentionItem[] = []
    const head = this.board.head
    const coordinator = this.coordinatorPayload()
    if (coordinator.unread > 0 && this.roster.coordinator.state === 'waiting') {
      items.push({
        id: 'sys-coordinator-unread',
        kind: 'fyi',
        severity: 'low',
        title: `协调者有 ${coordinator.unread} 条未读`,
        why: '板上有新消息未被协调者读取',
        refs: [{ seq: head }],
      })
    }
    for (const rec of this.roster.list()) {
      if (rec.killed) continue
      if (rec.quotaBlocked) {
        items.push({
          id: `sys-quota-${rec.name}`,
          kind: 'quota',
          severity: 'high',
          title: `@${rec.name} 额度不足`,
          why: rec.reason ?? '模型请求返回 quota 错误，需切换模型',
          refs: [{ member: rec.name }],
        })
      } else if (rec.state === 'stopped') {
        items.push({
          id: `sys-stopped-${rec.name}`,
          kind: 'error',
          severity: 'med',
          title: `@${rec.name} 已停止`,
          why: rec.reason ?? '连续失败或重启后未复活',
          refs: [{ member: rec.name }],
        })
      }
    }
    if (view?.as_of_seq !== undefined && view.as_of_seq < head) {
      items.push({
        id: 'sys-narrator-stale',
        kind: 'fyi',
        severity: 'low',
        title: 'narrator 视图落后',
        why: `view.json 停在 #${view.as_of_seq}，板已到 #${head}`,
        refs: [{ seq: head }],
      })
    }
    if (viewError) {
      items.push({
        id: 'sys-view-error',
        kind: 'error',
        severity: 'med',
        title: 'view.json 解析失败',
        why: viewError,
        refs: [{ seq: head }],
      })
    }
    return items
  }

  // -------------------------------------------------------------------------
  // 唤醒与回合调度
  // -------------------------------------------------------------------------

  private viewerOf(agent: string): { name: string; channels: string[]; role?: string } {
    if (agent === 'coordinator') return { name: 'coordinator', channels: [], role: 'coordinator' }
    const rec = this.roster.get(agent)
    if (!rec) return { name: agent, channels: ['main'] }
    return { name: rec.name, channels: rec.channels, role: rec.role }
  }

  private advanceCursor(agent: string, seq: number): void {
    if (seq <= 0) return
    if (agent === 'coordinator') {
      this.roster.setCoordinatorRead(seq)
      return
    }
    const rec = this.roster.get(agent)
    if (rec) rec.lastReadSeq = Math.max(rec.lastReadSeq, seq)
  }

  private onBoardPost(record: BoardRecord): void {
    if (this.disposed) return
    if (this.suspended) return
    this.emit('board_post', toBoardPostPayload(record))
    if (record.kind === 'system' || record.control) return // 控制消息不唤醒成员
    this.recordEdges(record)

    // [done]：协调者发一行不带 @ 的 [done] → monitor 休眠；新的 @ 分工重新启动
    if (record.agent === 'coordinator') {
      this.pairChatterCounts.clear()
      if (record.text.trim().startsWith('[done]') && !record.mentionsAll && !(record.mentions && record.mentions.length > 0)) {
        this.swarmDone = true
        this.stopMonitorTimer()
      } else if (record.mentionsAll || (record.mentions && record.mentions.length > 0)) {
        this.swarmDone = false
        this.resetMonitorTimer()
      }
    } else if (!this.swarmDone) {
      this.resetMonitorTimer()
    }

    // @monitor resume：重启后恢复计时器并立即 tick
    const monitor = this.roster.list().find(m => m.role === 'monitor' && !m.killed)
    if (
      monitor &&
      ((record.mentions ?? []).includes(monitor.name) || (record.mentionsAll && record.text.includes('resume'))) &&
      /resume/i.test(record.text)
    ) {
      this.swarmDone = false
      this.resetMonitorTimer()
      setTimeout(() => {
        if (!this.memberBusy.get(monitor.name)) void this.runMemberTurn(monitor.name, { tick: true })
      }, 100)
    }

    // 发送者游标
    if (record.agent === 'coordinator') this.roster.setCoordinatorRead(record.seq)
    else {
      const sender = this.roster.get(record.agent)
      if (sender) sender.lastReadSeq = Math.max(sender.lastReadSeq, record.seq)
    }

    // 协调者唤醒：@coordinator / @all
    const coordHit =
      record.agent !== 'coordinator' &&
      (Boolean(record.mentionsAll) ||
        (record.mentions ?? []).some(n => expandName(n, ['coordinator']).includes('coordinator')))
    if (coordHit) this.scheduleCoordinatorWake()

    const senderRec = record.agent === 'coordinator' ? null : this.roster.get(record.agent)
    const senderIsWorker =
      senderRec !== null &&
      senderRec !== undefined &&
      (senderRec.role === 'worker' || senderRec.role === 'verifier')

    // 成员唤醒
    const names = this.roster.names()
    for (const rec of this.roster.list()) {
      if (rec.killed || rec.state === 'killed' || rec.name === record.agent) continue
      if (rec.role === 'monitor') continue // monitor 只由运行时 timer 唤醒
      if (rec.restoreBaselineSeq !== undefined && record.seq <= rec.restoreBaselineSeq) continue
      const hit =
        rec.wakeMode === 'any'
          ? isVisibleTo(record, { name: rec.name, channels: rec.channels, role: rec.role })
          : postWakes(record, { name: rec.name, channels: rec.channels, role: rec.role }, names)
      if (!hit) continue

      // worker-to-worker 连续互 @ 熔断：无协调者介入超过上限时上报 @coordinator
      if (
        senderIsWorker &&
        !coordHit &&
        (rec.role === 'worker' || rec.role === 'verifier')
      ) {
        const pairKey = [record.agent, rec.name].sort().join(':')
        const nextCount = (this.pairChatterCounts.get(pairKey) ?? 0) + 1
        this.pairChatterCounts.set(pairKey, nextCount)
        if (nextCount >= WORKER_CHATTER_CAP) {
          this.pairChatterCounts.delete(pairKey)
          void this.board.post({
            agent: record.agent,
            text: `@coordinator [escalate] @${record.agent} 与 @${rec.name} 在无协调者介入下已连续互 @ ${nextCount} 次，已暂停自动唤醒，请协调者介入裁决。`,
            kind: 'system',
          })
          this.scheduleCoordinatorWake()
          continue
        }
      }

      this.scheduleMemberWake(rec.name, record.seq)
    }
  }

  private scheduleCoordinatorWake(): void {
    if (this.coordinatorWakeTimer) return
    this.coordinatorWakeTimer = setTimeout(() => {
      this.coordinatorWakeTimer = null
      void this.injectCoordinator()
    }, 100)
  }

  private async injectCoordinator(): Promise<void> {
    if (this.disposed) return
    const since = this.roster.coordinator.lastReadSeq
    const records = this.board.read({ since, limit: 100, viewer: this.viewerOf('coordinator') })
    if (records.length === 0) return
    // 仅推进到本批次实际下发的最后一条 seq，防止未读超过 100 条时直接跳游标丢消息
    const batchEndSeq = records[records.length - 1]!.seq
    this.roster.setCoordinatorRead(batchEndSeq)
    this.roster.coordinator.state = 'working'
    await this.roster.save()
    this.emitMember(this.coordinatorPayload())
    const text = this.buildCoordinatorInjection(records)
    this.emit('swarm_wake', {
      member: 'coordinator',
      fromSeq: since + 1,
      toSeq: batchEndSeq,
      reason: records.some(r => r.mentionsAll) ? 'all' : 'mention',
      text,
    })
    this.deps.runner.enqueueInput(text, {
      injected: 'swarm',
      boardSeq: batchEndSeq,
      marker: `[swarm-injected through #${batchEndSeq}]`,
    })
    if (batchEndSeq < this.board.head) {
      this.scheduleCoordinatorWake()
    }
  }

  private buildCoordinatorInjection(records: BoardRecord[]): string {
    const lines = [
      `[Swarm board] 协调者被唤醒：板上你有 ${records.length} 条未读（#${records[0]!.seq}..#${records[records.length - 1]!.seq}）。`,
      '未读：',
      ...records.map(r => `#${r.seq} [${r.agent}] ${truncate(r.text, 1500)}`),
      '',
      '花名册：',
      this.rosterLines(),
      '规则：用 @name 点名分派；引用 #序号；不要复述别人的结论；完成时先发一行不带 @ 的 [done]。',
    ]
    return lines.join('\n')
  }

  private rosterLines(): string {
    const lines = [`coordinator=${this.roster.coordinator.state}`]
    for (const rec of this.roster.list()) {
      const since = rec.waitSince !== null ? `(since #${rec.waitSince})` : ''
      lines.push(`${rec.name}=${rec.killed ? 'killed' : rec.state}${since}`)
    }
    return lines.join(', ')
  }

  private markWakeRateLimited(rec: SwarmMemberRecord, seq: number): void {
    rec.lastParkBlockedSeq = Math.max(rec.lastParkBlockedSeq, seq)
    rec.state = 'waiting'
    rec.reason = '唤醒过于频繁（stuck），等待人工处理'
    void this.roster.save()
    this.emitMember(this.memberPayload(rec))
  }

  private scheduleMemberWake(name: string, seq: number): void {
    const prev = this.pendingWake.get(name) ?? 0
    if (seq > prev) this.pendingWake.set(name, seq)
    if (this.memberBusy.get(name)) return
    // 50ms 防抖合并突发消息，避免同一时刻多条帖文连续扣减唤醒配额误判 stuck
    if (this.memberWakeTimers.has(name)) return
    const timer = setTimeout(() => {
      this.memberWakeTimers.delete(name)
      if (this.disposed || this.suspended || this.memberBusy.get(name)) return
      const targetSeq = this.pendingWake.get(name) ?? seq
      if (!this.consumeWakeBudget(name)) {
        const rec = this.roster.get(name)
        if (rec) this.markWakeRateLimited(rec, targetSeq)
        return
      }
      void this.runMemberTurn(name, {})
    }, 50)
    this.memberWakeTimers.set(name, timer)
  }

  private consumeWakeBudget(name: string): boolean {
    const now = Date.now()
    const arr = (this.wakeLog.get(name) ?? []).filter(t => now - t < WAKE_WINDOW_MS)
    if (arr.length >= WAKE_MAX_PER_WINDOW) return false
    arr.push(now)
    this.wakeLog.set(name, arr)
    return true
  }

  private async runMemberTurn(
    name: string,
    opts: { initial?: boolean; fork?: string; tick?: boolean; tickDiagnostics?: string },
  ): Promise<void> {
    if (this.disposed || this.suspended) return
    const rec = this.roster.get(name)
    if (!rec || rec.killed) return
    if (this.memberBusy.get(name)) {
      this.pendingWake.set(name, Math.max(this.pendingWake.get(name) ?? 0, this.board.head))
      return
    }
    this.memberBusy.set(name, true)
    this.pendingWake.delete(name)
    rec.state = 'working'
    rec.waitSince = null
    rec.reason = undefined
    await this.roster.save()
    this.emitMember(this.memberPayload(rec))

    const headBefore = this.board.head
    const promise = (async () => {
      try {
        const runtime = await this.ensureRuntime(rec, opts)
        const { text, consumedSeq } = this.buildMemberInjection(rec, opts)
        rec.lastInjectedSeq = consumedSeq
        rec.lastReadSeq = Math.max(rec.lastReadSeq, consumedSeq)
        if (consumedSeq < this.board.head) {
          this.pendingWake.set(name, Math.max(this.pendingWake.get(name) ?? 0, this.board.head))
        }
        await this.roster.save()
        const result = await runtime.run(text)
        // 持久化成员对话历史，支持会话重启后 fork:<member> 懒加载
        await atomicWrite(
          swarmMemberMessagesFile(this.deps.sessionDir, name),
          JSON.stringify(runtime.messages),
        ).catch(() => {})
        if (this.disposed || rec.killed) return
        // 结果兜底（R1）：worker/verifier 整回合没有上板且给出了结论 → 自动以 [done] 汇报，
        // 避免异步化后“最终文本只存在于返回值里”导致协调者收不到。
        const posted = this.board.hasPostSince(rec.name, headBefore)
        if (
          !posted &&
          (rec.role === 'worker' || rec.role === 'verifier') &&
          result.lastText.trim().length > 0 &&
          (result.outcome.kind === 'done' || result.outcome.kind === 'idle')
        ) {
          try {
            await this.board.post({
              agent: rec.name,
              text: `@coordinator [done] ${truncate(result.lastText, 800)}`,
              kind: 'done',
            })
          } catch {
            /* 板写失败不阻断状态流转 */
          }
        }
        if (result.quota) {
          rec.quotaBlocked = true
          rec.state = 'waiting'
          rec.reason = '模型额度不足（quota）'
          const monitor = this.roster.list().find(m => m.role === 'monitor' && !m.killed)
          const monitorTag = monitor ? ` @${monitor.name}` : ''
          try {
            await this.board.post({
              agent: rec.name,
              text: `@coordinator${monitorTag} [quota_blocked] 模型 ${rec.model} 额度不足，已暂停等待。请调用 swarm{action:"model", name:"${rec.name}", model:"<备选模型>"} 切换模型后恢复。`,
              kind: 'message',
            })
          } catch {
            /* ignore */
          }
        } else if (result.outcome.kind === 'interrupted') {
          // 主动中断（stopAll/interrupt）不计入失败次数，也不覆盖停机原因
          rec.state = 'waiting'
          rec.waitSince = this.board.head
          if (!this.suspended && !this.disposed) {
            rec.reason = result.outcome.detail ?? 'interrupted'
          }
        } else if (result.outcome.kind === 'failed') {
          rec.failures += 1
          rec.state = rec.failures >= 3 ? 'stopped' : 'waiting'
          rec.reason = result.outcome.detail ?? result.outcome.kind
          if (rec.state === 'waiting') rec.waitSince = this.board.head
          if (!posted && (rec.role === 'worker' || rec.role === 'verifier')) {
            try {
              await this.board.post({
                agent: rec.name,
                text: `@coordinator [failure] ${truncate(rec.reason ?? '执行失败', 500)}`,
                kind: 'done',
              })
            } catch {
              /* ignore */
            }
          }
        } else {
          rec.failures = 0
          rec.state = 'waiting'
          rec.waitSince = this.board.head
          rec.reason = undefined
        }
      } catch (err) {
        if (!rec.killed) {
          rec.failures += 1
          rec.state = rec.failures >= 3 ? 'stopped' : 'waiting'
          rec.reason = (err as Error).message
        }
      } finally {
        this.memberBusy.set(name, false)
        if (!this.disposed && !rec.killed) {
          await this.roster.save()
          this.emitMember(this.memberPayload(rec))
          if (rec.state === 'waiting') {
            this.emit('swarm_waiting', {
              member: rec.name,
              since: rec.waitSince ?? this.board.head,
              mentionsOnly: rec.wakeMode === 'mentions',
              state: 'waiting',
            })
          }
          const pending = this.pendingWake.get(name)
          if (pending !== undefined && pending > rec.lastReadSeq && !this.memberBusy.get(name)) {
            if (!this.consumeWakeBudget(name)) {
              this.pendingWake.delete(name)
              this.markWakeRateLimited(rec, pending)
            } else {
              setTimeout(() => {
                if (!this.disposed && !this.suspended && !rec.killed && !this.memberBusy.get(name)) {
                  void this.runMemberTurn(name, {})
                }
              }, 250)
            }
          }
          if (rec.role !== 'monitor' && !this.suspended) this.resetMonitorTimer()
        }
      }
    })()
    this.turnPromises.set(name, promise)
    await promise
    this.turnPromises.delete(name)
  }

  private async ensureRuntime(
    rec: SwarmMemberRecord,
    opts: { initial?: boolean; fork?: string; tick?: boolean },
  ): Promise<MemberRuntime> {
    const existing = this.runtimes.get(rec.name)
    if (existing) return existing

    // 工作区：P1 仅支持 inherit；share/branch 在 P2 接入 SwarmWorkspaceManager
    const workspace: SwarmWorkspaceInfo = rec.workspace ?? { mode: 'inherit' }
    let cwd = this.deps.cwd
    if (rec.role === 'narrator') {
      cwd = swarmDir(this.deps.sessionDir)
      await ensureDir(cwd)
    } else if (workspace.mode !== 'inherit' && workspace.path) {
      cwd = workspace.path
    }

    this.memberAbortCleanups.get(rec.name)?.()
    const abort = new AbortController()
    const onGlobalAbort = () => abort.abort()
    if (this.deps.signal.aborted) {
      abort.abort()
    } else {
      this.deps.signal.addEventListener('abort', onGlobalAbort, { once: true })
      this.memberAbortCleanups.set(rec.name, () => {
        this.deps.signal.removeEventListener('abort', onGlobalAbort)
      })
    }
    this.memberAborts.set(rec.name, abort)

    const initialMessages = await this.resolveForkMessages(rec, opts.fork)
    const runtime = new MemberRuntime({
      name: rec.name,
      role: rec.role,
      model: rec.model,
      cwd,
      allTools: [...this.deps.memberBaseTools, ...createSwarmMemberTools(this, rec.name, rec.role)],
      toolSpec: ROLE_TOOL_WHITELIST[rec.role] ? { tools: ROLE_TOOL_WHITELIST[rec.role]! } : {},
      systemPrompt: memberPrompt({
        role: rec.role,
        name: rec.name,
        title: this.roster.title,
        brief: rec.brief,
        channels: rec.channels,
        revived: rec.restoreBaselineSeq !== undefined,
        // brief 只由首条注入消息承载一次，避免系统提示与用户消息重复发送
        includeBrief: false,
      }),
      initialMessages,
      modelClient: this.deps.modelClient,
      maxTokens: this.deps.maxTokens,
      contextWindow: this.deps.contextWindow,
      maxSteps: rec.maxTurns,
      summarize: this.deps.summarize,
      getSessionProvider: this.deps.getSessionProvider,
      requestPermission: req => this.deps.requestPermission({ ...req, agentId: `swarm:${rec.name}` }),
      permissionMode: this.deps.permissionMode,
      signal: abort.signal,
      emitAgentMessage: (p: AgentMessagePayload) => this.emit('agent_message', p),
      emitAgentActivity: this.deps.emitAgentActivity,
    })
    this.runtimes.set(rec.name, runtime)
    return runtime
  }

  private async resolveForkMessages(rec: SwarmMemberRecord, fork?: string): Promise<ChatMessage[] | undefined> {
    if (!fork) return undefined
    if (fork === 'coordinator') return this.deps.runner.getMessagesSnapshot()
    // 严格校验 fork 目标为当前花名册内的合法成员名，防止路径穿越读取跨会话 *.messages.json
    if (!isValidMemberName(fork) || !this.roster.get(fork)) return undefined
    const source = this.runtimes.get(fork)
    if (source) return structuredClone(source.messages)
    const membersDir = join(swarmDir(this.deps.sessionDir), 'members')
    const safeFile = safeResolveUnder(membersDir, `${fork}.messages.json`)
    if (!safeFile) return undefined
    const raw = await readTextIfExists(safeFile)
    if (!raw) return undefined
    try {
      const parsed = JSON.parse(raw)
      return Array.isArray(parsed) ? (parsed as ChatMessage[]) : undefined
    } catch {
      return undefined
    }
  }

  private buildMemberInjection(
    rec: SwarmMemberRecord,
    opts: { initial?: boolean; fork?: string; tick?: boolean; tickDiagnostics?: string },
  ): { text: string; consumedSeq: number } {
    if (opts.tick) {
      return {
        text: opts.tickDiagnostics
          ? `[monitor] tick: check the swarm for a stall\n${opts.tickDiagnostics}`
          : '[monitor] tick: check the swarm for a stall',
        consumedSeq: this.board.head,
      }
    }
    const viewer = { name: rec.name, channels: rec.channels, role: rec.role }
    const hasEmptyHistory = !this.runtimes.get(rec.name)?.messages.length
    const revived = hasEmptyHistory && !opts.initial
    if (opts.initial || revived) {
      const header = memberPrompt({
        role: rec.role,
        name: rec.name,
        title: this.roster.title,
        brief: rec.brief,
        channels: rec.channels,
        revived,
      })
      const history = this.board.readTailMatching(
        revived ? 60 : 10,
        r => isVisibleTo(r, viewer) && r.kind !== 'brief',
      )
      const historyText = history.length
        ? '\n\n板面历史（节选）：\n' + history.map(r => `#${r.seq} [${r.agent}] ${truncate(r.text, 800)}`).join('\n')
        : ''
      return {
        text: `${header}${historyText}\n\n当前板 head=#${this.board.head}。你的上一次已读 #${rec.lastReadSeq}。`,
        consumedSeq: this.board.head,
      }
    }
    const rawBatch = this.board.read({ since: rec.lastReadSeq, limit: 100, viewer })
    const consumedSeq = rawBatch.length > 0 ? rawBatch[rawBatch.length - 1]!.seq : this.board.head
    const records = rawBatch.filter(r => r.agent !== rec.name)
    const status = `花名册：${this.rosterLines()}`
    if (records.length === 0) {
      return { text: `[Swarm board] 你被唤醒，但暂无与你相关的新帖。${status}`, consumedSeq }
    }
    return {
      text: [
        `[Swarm board] @${rec.name}，你有 ${records.length} 条未读：`,
        ...records.map(r => `#${r.seq} [${r.agent}] ${truncate(r.text, 1500)}`),
        '',
        status,
        '规则：被 @ 只代表被唤醒，不代表同意；需要挂起时调用 swarm_wait。',
      ].join('\n'),
      consumedSeq,
    }
  }

  // -------------------------------------------------------------------------
  // 监控/停止/销毁
  // -------------------------------------------------------------------------

  private resetMonitorTimer(): void {
    this.stopMonitorTimer()
    if (this.disposed || this.suspended || !this.active || this.swarmDone) return
    const hasMonitor = this.roster.list().some(m => m.role === 'monitor' && !m.killed)
    if (!hasMonitor) return
    const interval = this.deps.monitorIntervalMs ?? 3 * 60_000
    this.monitorTimer = setTimeout(() => {
      this.monitorTimer = null
      void this.monitorTick()
    }, interval)
  }

  /** 事件驱动的静默停滞检测：仅在全 swarm 静默且未完成时唤醒 monitor，并注入结构化诊断 */
  private async monitorTick(): Promise<void> {
    if (this.disposed || this.suspended || !this.active || this.swarmDone) return
    const monitor = this.roster.list().find(m => m.role === 'monitor' && !m.killed)
    if (!monitor) {
      this.stopMonitorTimer()
      return
    }
    if (this.memberBusy.get(monitor.name) || [...this.memberBusy.values()].some(Boolean)) {
      this.resetMonitorTimer()
      return
    }

    const live = this.roster.list().filter(m => !m.killed && m.role !== 'narrator')
    const allIdle =
      live.every(m => m.state === 'waiting' || m.state === 'stopped') &&
      this.roster.coordinator.state === 'waiting'
    if (!allIdle) {
      this.monitorQuietTicks = 0
      this.resetMonitorTimer()
      return
    }
    const head = this.board.head
    if (head !== this.monitorLastTickHead) {
      this.monitorQuietTicks = 0
      this.monitorLastTickHead = head
    } else {
      this.monitorQuietTicks += 1
    }
    // 连续 5 个 tick 无进展且无人 working → 休眠
    if (this.monitorQuietTicks >= 5) {
      this.stopMonitorTimer()
      return
    }
    if (head > this.monitorLastAlertHead) this.monitorAlertCount = 0
    if (this.monitorAlertCount >= 3) {
      this.resetMonitorTimer()
      return
    }
    const now = Date.now()
    if (now - this.monitorAlertAt < 10 * 60_000) {
      this.resetMonitorTimer()
      return
    }
    this.monitorAlertAt = now
    this.monitorAlertCount += 1
    this.monitorLastAlertHead = head
    const tickDiagnostics = await this.buildMonitorDiagnostics()
    if (this.disposed || this.suspended || !this.active || this.swarmDone) return
    void this.runMemberTurn(monitor.name, { tick: true, tickDiagnostics })
    this.resetMonitorTimer()
  }

  private async buildMonitorDiagnostics(): Promise<string> {
    const lines: string[] = [
      `diagnostics: boardHead=#${this.board.head}, quietTicks=${this.monitorQuietTicks}/5, coordinator=${this.roster.coordinator.state} (unread=${Math.max(0, this.board.head - this.roster.coordinator.lastReadSeq)})`,
    ]
    const quotaBlocked = this.roster.list().filter(m => !m.killed && m.quotaBlocked)
    if (quotaBlocked.length > 0) {
      lines.push(
        `- quotaBlocked: ${quotaBlocked.map(m => `@${m.name}(model=${m.model})`).join(', ')}`,
      )
    }
    const stopped = this.roster.list().filter(m => !m.killed && m.state === 'stopped')
    if (stopped.length > 0) {
      lines.push(
        `- stopped: ${stopped.map(m => `@${m.name}(failures=${m.failures}, reason=${m.reason ?? 'unknown'})`).join(', ')}`,
      )
    }
    const pendingPerms = this.deps.runner.getPendingPermissionRequests?.() ?? []
    if (pendingPerms.length > 0) {
      lines.push(
        `- pendingPermissions: ${pendingPerms.map(p => `${p.agentId ?? 'coordinator'}(tool=${p.toolName}, id=${p.requestId})`).join(', ')}`,
      )
    }
    const unlanded: string[] = []
    for (const m of this.roster.list()) {
      if (m.killed || !m.workspace || m.workspace.mode === 'inherit') continue
      if (await this.workspaces.hasUnlanded(m.workspace)) {
        const dirty = await this.workspaces.isDirty(m.workspace)
        unlanded.push(`@${m.name}(branch=${m.workspace.branch ?? '?'}, dirty=${dirty})`)
      }
    }
    if (unlanded.length > 0) {
      lines.push(`- unlandedWorkspaces: ${unlanded.join(', ')}`)
    }
    return lines.join('\n')
  }

  private stopMonitorTimer(): void {
    if (this.monitorTimer) clearTimeout(this.monitorTimer)
    this.monitorTimer = null
  }

  async stopAll(reason: string): Promise<void> {
    this.stopMonitorTimer()
    if (this.coordinatorWakeTimer) clearTimeout(this.coordinatorWakeTimer)
    this.coordinatorWakeTimer = null
    for (const timer of this.memberWakeTimers.values()) clearTimeout(timer)
    this.memberWakeTimers.clear()
    for (const cleanup of this.memberAbortCleanups.values()) cleanup()
    this.memberAbortCleanups.clear()
    for (const abort of this.memberAborts.values()) abort.abort()
    this.pendingWake.clear()
    this.deps.runner.clearInputQueue()
    for (const rec of this.roster.list()) {
      if (rec.killed) continue
      void this.deps.runner.cancelPermissionsForAgent(`swarm:${rec.name}`)
    }
    const pending = [...this.turnPromises.values()]
    if (pending.length > 0) {
      await Promise.race([
        Promise.allSettled(pending),
        new Promise<void>(resolve => setTimeout(resolve, 3000)),
      ])
    }
    // 丢弃被中断的运行时，下次唤醒时自动重新注入 brief 并用全新 AbortController 重建
    this.runtimes.clear()
    this.memberAborts.clear()
    this.stopMonitorTimer()
    for (const rec of this.roster.list()) {
      if (rec.killed) continue
      rec.state = 'waiting'
      rec.waitSince = this.board.head
      rec.reason = reason
    }
    this.roster.coordinator.state = 'waiting'
    if (this.active) {
      await this.roster.save()
      for (const rec of this.roster.list()) this.emitMember(this.memberPayload(rec))
      this.emitMember(this.coordinatorPayload())
    }
  }

  async dispose(): Promise<void> {
    this.disposed = true
    this.stopMonitorTimer()
    if (this.coordinatorWakeTimer) clearTimeout(this.coordinatorWakeTimer)
    this.coordinatorWakeTimer = null
    for (const timer of this.memberWakeTimers.values()) clearTimeout(timer)
    this.memberWakeTimers.clear()
    for (const cleanup of this.memberAbortCleanups.values()) cleanup()
    this.memberAbortCleanups.clear()
    for (const abort of this.memberAborts.values()) abort.abort()
    const pending = [...this.turnPromises.values()]
    await Promise.race([
      Promise.allSettled(pending),
      new Promise<void>(resolve => setTimeout(resolve, 5000)),
    ])
    for (const name of this.roster.names()) {
      void this.deps.runner.cancelPermissionsForAgent(`swarm:${name}`)
    }
    this.removeTurnEndHook?.()
    this.removeTurnEndHook = null
    if (this.active || this.wasRestored) {
      try {
        await this.roster.save()
        await this.board.flush()
      } catch {
        /* 目录可能已被删除 */
      }
    }
    this.runtimes.clear()
    this.memberAborts.clear()
    this.memberBusy.clear()
    this.pendingWake.clear()
    this.turnPromises.clear()
  }

  /** 给工具层使用：当前成员的模型/频道查询 */
  memberRecord(name: string): SwarmMemberRecord | undefined {
    return this.roster.get(name)
  }

  coordinatorRecord() {
    return this.roster.coordinator
  }

  /** 供工具层 emit（例如 narrator 写文件后） */
  emitEvent(type: MutarkEvent['type'], payload: unknown): void {
    this.emit(type, payload)
  }

  private emit(type: MutarkEvent['type'], payload: unknown): void {
    this.deps.emit(type, payload)
  }

  private emitMember(payload: SwarmMemberPayload): void {
    // 非 Swarm 会话绝不广播 swarm_member，杜绝无故弹出 Swarm UI
    if (!this.active) return
    this.emit('swarm_member', payload)
  }
}
