/**
 * AgentOrchestrator —— 多 Agent 编排总控
 *
 * 把 mailbox / taskboard / worktree 串起来，对外提供：
 *   - spawnWorkerAgent：生成一个写类 sub-agent（独占 worktree，跑一次子回合）
 *   - forkAgent：生成一个只读 sub-agent（继承父上下文，不隔离 worktree）
 *   - sendMessage：向指定 agent 发消息（写入 mailbox，事件广播给通信流）
 *   - 任务分配 / 认领
 *
 * 生成路径从 cc-haha 的 4 条简化为 2 条（见计划 §3.1）。所有子 agent 都
 * 通过 resolveToolPool(isSubAgent=true) 过滤工具，拿不到 Agent 工具（防递归）。
 */

import { randomUUID } from 'node:crypto'
import type { ChatMessage, ModelClient } from '../proxy/types.js'
import type { Tool } from '../tools/Tool.js'
import type { AgentToolSpec } from '../tools/pool.js'
import { runAgentTurn } from '../loop/AgentStateMachine.js'
import { estimateTokens, compactHistory } from '../context/compact.js'
import { Mailbox, type MailboxMessage } from './mailbox.js'
import { TaskBoard } from './taskboard.js'
import { WorktreeManager } from './worktree.js'
import { createPeerTools } from './peerTools.js'
import { AskUserQuestionTool } from '../tools/askUser.js'
import type { AgentActivityPayload, AgentId, AgentSpawnedPayload, AgentStatus, AgentMessagePayload } from '../shared/events.js'

/** 团队协作说明（追加在子 agent 系统提示末尾） */
const TEAM_MEMBER_SYSTEM_NOTE =
  '你是团队中的一名成员。可以用 ListPeers 查看其他成员，用 SendMessage 给某成员或 main 发消息，用 CheckMessages 读取别人发给你的消息。遇到需要其他成员的信息时，直接发消息询问，随后调用 CheckMessages 查看回复，不要凭空假设。\n' +
  '重要：完成任务后调用 CompleteTask 结束本轮。如果发了询问消息、CheckMessages 也没有回复，**不要反复催问**（最多一次提醒），应基于已有信息给出结论，或调用 CompleteTask 结束并在文本中说明缺少什么，交由 leader 处理。严禁为等待他人而无限循环。'

export interface SubAgentConfig {
  name: string
  agentType: string
  prompt: string
  /** 本次派发的父工具调用，只属于该次调用上下文。 */
  parentToolUseId?: string
  role?: string
  color?: string
  /** 只读 agent 不分配 worktree，直接在主 cwd 只读运行 */
  readOnly?: boolean
  toolSpec?: AgentToolSpec
  model?: string
  /** 该子 agent 本回合最大轮数（对齐 cc-haha 的 maxTurns；缺省不限制） */
  maxTurns?: number
  /** 覆盖子 agent 系统提示（来自内置 agent 定义）；缺省用会话系统提示 */
  systemPrompt?: string
  /** 覆盖子 agent 权限模式（如 guide 的 dontAsk）；缺省跟随会话 */
  permissionMode?: import('../permissions/mode.js').PermissionMode
}

/**
 * 子 agent 的有效权限模式（对齐 cc-haha runAgent.ts 的父模式优先规则）：
 * 父会话显式选择的放行模式（bypassPermissions / acceptEdits）始终优先，
 * 子 agent 定义里的 permissionMode 不得把权限降级；其余模式允许子 agent 覆盖。
 */
export function effectiveChildPermissionMode(
  parentMode: import('../permissions/mode.js').PermissionMode,
  childMode: import('../permissions/mode.js').PermissionMode | undefined,
): import('../permissions/mode.js').PermissionMode {
  if (parentMode === 'bypassPermissions' || parentMode === 'acceptEdits') return parentMode
  return childMode ?? parentMode
}

export interface OrchestratorDeps {
  sessionId: string
  cwd: string
  /** 额外允许访问的根目录（子 agent 与主会话一致；见 ToolContext.allowedRoots） */
  allowedRoots?: string[]
  modelClient: ModelClient
  tools: Tool<any>[]
  systemPrompt: string
  model: string
  maxTokens: number
  emitAgentSpawned: (p: AgentSpawnedPayload) => void
  emitAgentStatus: (agentId: AgentId, status: AgentStatus, detail?: string) => void
  emitAgentMessage: (p: AgentMessagePayload) => void
  /** 子 agent 瞬态实时进度（思考/流式输出/正在执行的工具与命令输出预览），不落盘 */
  emitAgentActivity?: (p: AgentActivityPayload) => void
  emitMailbox: (m: MailboxMessage) => void
  /** 团队计划状态变更（plan_changed 事件） */
  emitPlanChanged?: (p: {
    planId: string
    teamName: string
    revision: number
    state: string
    members: Array<{ id: string; name: string; agentType: string }>
    tasks: Array<{ id: string; subject: string; assignee?: string }>
  }) => void
  requestPermission: NonNullable<import('../tools/Tool.js').ToolContext['requestPermission']>
  /** 向用户提问（子 agent 的 AskUserQuestion 冒泡到同一用户） */
  askUser?: NonNullable<import('../tools/Tool.js').ToolContext['askUser']>
  /** 执行权限模式（子 agent 遵守同一策略） */
  permissionMode?: import('../permissions/mode.js').PermissionMode
  /** 上下文窗口（token），子 agent 压缩阈值用（缺省 200k） */
  contextWindow?: number
  /** 摘要器（子 agent 压缩用） */
  summarize?: (msgs: ChatMessage[]) => Promise<string>
  /** 读取当前会话实时供应商与模型（供子 agent 内 WebSearch/WebFetch 调用模型自带搜索） */
  getSessionProvider?: () => { provider: import('../proxy/provider.js').ProviderConfig; model: string } | undefined
  signal: AbortSignal
}

const COLORS = ['#e06c75', '#61afef', '#98c379', '#e5c07b', '#c678dd', '#56b6c2']

/** 团队组建计划视图（轻量：成员 + 任务 + 状态机） */
export type TeamPlanState = 'review_pending' | 'approved' | 'cancelled'
export interface TeamPlanView {
  planId: string
  teamName: string
  revision: number
  state: TeamPlanState
  members: Array<{ id: string; name: string; agentType: string }>
  tasks: Array<{ id: string; subject: string; assignee?: string }>
  feedback?: string
}

export class AgentOrchestrator {
  readonly mailbox = new Mailbox()
  readonly taskboard = new TaskBoard()
  /** 团队组建计划（按 planId 存内存；持久化由 SessionManager 落 sqlite） */
  readonly plans = new Map<string, TeamPlanView>()
  /** 挂起的计划审批 Promise（planId → resolve） */
  private pendingPlans = new Map<string, (r: { approved: boolean; feedback?: string }) => void>()
  private worktrees: WorktreeManager | null
  private agents = new Map<AgentId, { name: string; status: AgentStatus; spawn: AgentSpawnedPayload }>()
  /** 保留每个子 agent 的会话上下文，支持后续继续对话 */
  private sessions = new Map<
    AgentId,
    { messages: ChatMessage[]; cwd: string; config: SubAgentConfig; running: boolean; turnToken: number }
  >()
  /** 正在异步创建 worktree 中的同名成员占位，防止并发 spawnSubAgent 绕过去重 */
  private spawningNames = new Set<string>()
  private nextTurnToken = 0
  private disposed = false
  /** 每个子 agent 的独立中断控制器（用于手动停止/强制结束） */
  private agentAborts = new Map<AgentId, AbortController>()
  /** 待自动唤醒的收件人（已收到 peer 消息但当前不在运行，需要起一个新回合回复） */
  private pendingWake = new Set<AgentId>()
  /** 已安排自动唤醒的成员（防抖，避免多条消息 / 连续 sendFromPeer 重复起回合） */
  private wakeScheduled = new Set<AgentId>()
  private colorIdx = 0
  /** 当前权限模式（可变，运行时切换即时生效） */
  private permissionMode: import('../permissions/mode.js').PermissionMode
  /** 当前默认模型（可变，热切换；子 agent 未指定模型时用它） */
  private model: string
  /** 当前上下文窗口（可变，热切换；子 agent 压缩阈值用它） */
  private contextWindow: number

  /** 运行时调整上下文窗口（子 agent 下一轮压缩阈值即生效） */
  setContextLimit(contextWindow: number): void {
    if (contextWindow > 0) this.contextWindow = contextWindow
  }

  setPermissionMode(mode: import('../permissions/mode.js').PermissionMode): void {
    this.permissionMode = mode
  }

  getPermissionMode(): import('../permissions/mode.js').PermissionMode {
    return this.permissionMode
  }

  setModel(model: string): void {
    this.model = model
  }

  /** 热切换子 agent 的底层模型客户端（切换供应商时用） */
  setModelClient(client: ModelClient): void {
    this.deps.modelClient = client
  }

  /** 热更新子 agent 基础系统提示（切换模型/供应商时同步最新模型身份） */
  setSystemPrompt(systemPrompt: string): void {
    this.deps.systemPrompt = systemPrompt
  }

  constructor(private deps: OrchestratorDeps) {
    this.permissionMode = deps.permissionMode ?? 'default'
    this.model = deps.model
    this.contextWindow = deps.contextWindow ?? 200_000
    this.worktrees = new WorktreeManager(deps.cwd)
    // mailbox 消息 → 事件广播
    this.mailbox.subscribe(m => this.deps.emitMailbox(m))
    // taskboard 变更 → 由外层转成 task_updated 事件（这里通过回调在 Server 侧接）
    this.taskboard.subscribe(t => {
      // Server 会监听并广播；这里保留 hook
      void t
    })
  }

  private nextColor(): string {
    const c = COLORS[this.colorIdx % COLORS.length]!
    this.colorIdx++
    return c
  }

  private broadcastTargets(): AgentId[] {
    return [...this.agents.keys()]
  }

  /**
   * 按名字查找可复用的成员（严格去重：同名只保留一个实例）。
   * — 只返回「可用」实例：跳过 killed（被用户强制停止，语义上已永久退场）；
   *   若同名成员全是 killed，返回 undefined，让调用方新建成员。
   */
  private findAgentByName(name: string): { agentId: AgentId; running: boolean } | undefined {
    for (const [agentId, a] of this.agents) {
      if (a.name === name && a.status !== 'killed') {
        const session = this.sessions.get(agentId)
        return { agentId, running: session?.running ?? a.status === 'running' }
      }
    }
    return undefined
  }

  /**
   * 生成一个 sub-agent 并运行一个回合。返回其最终文本输出。
   *
   * 严格按名字去重：若同名成员已存在，则不再新建实例——
   *   - 空闲：复用其上下文继续执行（追加本次任务）
   *   - 运行中：拒绝新实例，返回提示（避免重复成员）
   */
  /**
   * 会话级中断：中断所有在途子 agent 并"乐观"置 killed。
   * 若模型客户端不响应 signal（回合迟迟不结束），团队页也不会一直显示 running；
   * 若之后回合真的返回结果，runAgentSession 会再覆盖为 completed/failed。
   */
  interruptAllAgents(): void {
    for (const [agentId, a] of this.agents) {
      this.agentAborts.get(agentId)?.abort()
      // 不提前清除 session.running，防止旧回合尚未退出前新消息并发交错写 session.messages；
      // 仅乐观将状态标为 killed，由 runAgentSession 的 finally 在归属令牌匹配时释放 running
      if (a.status === 'running') {
        a.status = 'killed'
        this.deps.emitAgentStatus(agentId, 'killed', '会话已中断')
      }
    }
  }

  /** 是否有待审阅的团队计划（供 Agent 工具提前判定，避免派发后才发现被拒） */
  hasPendingPlan(): boolean {
    return this.pendingPlans.size > 0
  }

  async spawnSubAgent(config: SubAgentConfig): Promise<string> {
    if (this.disposed) {
      return '编排器已关闭，无法派发新成员。'
    }
    // 状态闸门：有待审阅的团队计划时，禁止派发成员（比调度顺序更可靠，
    // 防止同一批工具调用里 Agent 与 SubmitTeamPlan 并发绕过审批）
    if (this.pendingPlans.size > 0) {
      return '有团队计划待审批，请等用户批准后再派发成员。'
    }
    if (this.spawningNames.has(config.name)) {
      return `成员「${config.name}」正在启动中，未重复创建。`
    }
    const existing = this.findAgentByName(config.name)
    if (existing) {
      if (existing.running) {
        return `成员「${config.name}」正在执行中，未重复创建。`
      }
      // 复用上下文时也标记本次派发的起点。普通跟进和自动唤醒没有父调用。
      if (config.parentToolUseId) {
        const { spawn } = this.agents.get(existing.agentId)!
        this.deps.emitAgentSpawned({ ...spawn, parentToolUseId: config.parentToolUseId })
      }
      await this.sendToAgent(existing.agentId, config.prompt)
      return (this.lastText.get(existing.agentId) ?? '') + this.drainMainMessages(existing.agentId)
    }

    this.spawningNames.add(config.name)
    const agentId = `${config.name}-${randomUUID().slice(0, 8)}`
    const color = config.color ?? this.nextColor()
    const readOnly = config.readOnly ?? false

    // 写类 agent 分配 worktree
    let cwd = this.deps.cwd
    let worktreePath: string | undefined
    try {
      if (!readOnly) {
        try {
          const wt = await this.worktrees!.create(agentId)
          cwd = wt.path
          worktreePath = wt.path
        } catch (err) {
          // git 不可用或非仓库时退化为共享 cwd。这不安全（多个写 agent 会互相覆盖），
          // 所以要显式记录 + 通过通信流警示，而不是静默吞掉。
          const msg = err instanceof Error ? err.message : String(err)
          console.warn(`[mutark] worktree 隔离失败，成员「${config.name}」将共享主 cwd（${msg}）`)
          cwd = this.deps.cwd
          this.mailbox.send({
            from: agentId,
            to: 'main',
            type: 'message',
            summary: `⚠ 成员「${config.name}」无法建立 worktree 隔离，将于共享目录运行（可能与其它写成员冲突）`,
          })
        }
      }
      if (this.disposed) {
        if (worktreePath) await this.worktrees?.remove(agentId, true).catch(() => {})
        return '编排器已关闭，派发已取消。'
      }

      const spawn: AgentSpawnedPayload = {
        agentId,
        name: config.name,
        role: config.role,
        parentAgentId: 'main',
        worktree: worktreePath,
        color,
        agentType: config.agentType,
        parentToolUseId: config.parentToolUseId,
      }
      this.agents.set(agentId, { name: config.name, status: 'running', spawn })
      this.deps.emitAgentSpawned(spawn)
      this.deps.emitAgentStatus(agentId, 'running')

      const messages: ChatMessage[] = [{ role: 'user', content: [{ type: 'text', text: config.prompt }] }]
      this.deps.emitAgentMessage({ agentId, kind: 'user', text: config.prompt })
      const turnToken = ++this.nextTurnToken
      this.sessions.set(agentId, { messages, cwd, config, running: true, turnToken })
    } finally {
      this.spawningNames.delete(config.name)
    }

    await this.trackTurn(agentId, () => this.runAgentSession(agentId))
    const text = this.lastText.get(agentId) ?? ''
    // 排除刚结束的 agent 自己那条"完成并汇报"（其结论已在返回值里，避免重复）
    return text + this.drainMainMessages(agentId)
  }

  /** 记录在途回合 promise，供 dispose 等待收敛 */
  private turnPromises = new Map<AgentId, Promise<void>>()

  private async trackTurn(agentId: AgentId, run: () => Promise<void>): Promise<void> {
    const p = run()
    this.turnPromises.set(agentId, p)
    try {
      await p
    } finally {
      if (this.turnPromises.get(agentId) === p) this.turnPromises.delete(agentId)
    }
  }

  /**
   * 取走发给 leader（main）的未读消息，拼成文本附在 spawn 返回值里，
   * 让 leader 真正"收到"子 agent 的消息（否则只会在通信流画线）。
   * @param excludeFrom 跳过该成员发来的消息（通常是刚结束、其结论已直接返回的那个）
   */
  private drainMainMessages(excludeFrom?: AgentId): string {
    const msgs = this.mailbox.claimUnread('main')
    const nameOf = (id: AgentId): string => this.agents.get(id)?.name ?? id
    const kept = msgs.filter(m => m.from !== excludeFrom)
    if (kept.length === 0) return ''
    const lines = kept.map(m => `- ${nameOf(m.from)}：${typeof m.body === 'string' && m.body ? m.body : m.summary}`)
    return `\n\n[成员发给你的消息]\n${lines.join('\n')}`
  }

  /** 子 agent 自报任务完成（把名下第一个未完成任务标为 done） */
  completeOwnTask(agentId: AgentId): { taskId: string | null } {
    const t = this.taskboard.list().find(
      x => x.ownerId === agentId && x.status !== 'done' && x.status !== 'failed',
    )
    if (!t) return { taskId: null }
    this.taskboard.setStatus(t.taskId, 'done')
    return { taskId: t.taskId }
  }

  /** 手动把某个任务标记完成（并停止其认领者，若仍在运行） */
  stopTask(taskId: string): boolean {
    const t = this.taskboard.get(taskId)
    if (!t) return false
    if (t.status !== 'done' && t.status !== 'failed') {
      this.taskboard.setStatus(taskId, 'done')
    }
    if (t.ownerId) {
      const owner = this.agents.get(t.ownerId)
      if (owner && owner.status === 'running') this.stopAgent(t.ownerId)
    }
    return true
  }

  /** 复用子 agent 会话继续对话：追加一条 user 消息并再跑一轮 */
  async sendToAgent(agentId: AgentId, text: string): Promise<boolean> {
    if (this.disposed) return false
    const session = this.sessions.get(agentId)
    const agent = this.agents.get(agentId)
    if (!session || !agent) return false
    if (session.running) return false // 正在跑，拒绝并发
    // 主动调用方已接管本次回合：清掉待唤醒标记，避免 wakeAgent 稍后再起一轮重复回合
    this.pendingWake.delete(agentId)
    // 把此前收到的未读消息一并并入本次输入，避免读不到回复
    const unread = this.readInbox(agentId)
    const unreadText = unread.length
      ? '\n\n[其他成员发给你的消息]\n' + unread.map(m => `来自 ${m.from}: ${m.text}`).join('\n')
      : ''
    const fullText = text + unreadText
    session.messages.push({ role: 'user', content: [{ type: 'text', text: fullText }] })
    this.deps.emitAgentMessage({ agentId, kind: 'user', text: fullText })
    session.running = true
    session.turnToken = ++this.nextTurnToken
    agent.status = 'running'
    this.deps.emitAgentStatus(agentId, 'running')
    await this.trackTurn(agentId, () => this.runAgentSession(agentId))
    // 不在此 drain：把发给 main 的消息留在收件箱，下次 spawnSubAgent 会拼进返回值交给 leader
    return true
  }

  private lastText = new Map<AgentId, string>()

  /** 跑一轮子 agent 回合（spawn 与 continue 共用） */
  private async runAgentSession(agentId: AgentId): Promise<void> {
    const session = this.sessions.get(agentId)
    if (!session || this.disposed) return
    const myTurnToken = session.turnToken
    const { messages, cwd, config } = session
    this.lastText.delete(agentId)
    let finalText = ''
    let lastInputTokens = 0
    let turnStatus: 'done' | 'failed' | 'interrupted' | null = null
    let turnDetail: string | undefined
    // 每个 agent 独立的中断控制器，并与会话级 signal 联动
    const ac = new AbortController()
    this.agentAborts.set(agentId, ac)
    const onExternalAbort = () => ac.abort()
    if (this.deps.signal.aborted) ac.abort()
    else this.deps.signal.addEventListener('abort', onExternalAbort, { once: true })
    // 子 agent 的工具集 = 基础工具 + 成员通信工具（绑定自身 id）+ 向用户提问
    // （AskUserQuestion 通过 askUser 回调冒泡到同一用户，同步等待，允许子 agent 使用）
    const tools = [...this.deps.tools, ...createPeerTools(this, agentId, config.name), AskUserQuestionTool]
    // readOnly=true（含 forkAgent 与内置只读派发）兜底禁用一切写/Shell/桌面操控工具，防止共享主 cwd 并发写
    const READ_ONLY_FORBIDDEN = ['Write', 'Edit', 'NotebookEdit', 'Bash', 'ComputerUse', 'BrowserUse']
    const baseSpec = config.toolSpec ?? {}
    const effectiveToolSpec = config.readOnly
      ? {
          ...baseSpec,
          disallowedTools: Array.from(new Set([...(baseSpec.disallowedTools ?? []), ...READ_ONLY_FORBIDDEN])),
        }
      : baseSpec
    try {
      await runAgentTurn({
        modelClient: this.deps.modelClient,
        getSessionProvider: this.deps.getSessionProvider,
        allTools: tools,
        toolSpec: effectiveToolSpec,
        isSubAgent: true,
        cwd,
        allowedRoots: this.deps.allowedRoots,
        agentId,
        systemPrompt: `${config.systemPrompt ?? this.deps.systemPrompt}\n\n${TEAM_MEMBER_SYSTEM_NOTE}`,
        model: config.model ?? this.model,
        maxTokens: this.deps.maxTokens,
        maxSteps: config.maxTurns,
        getMessages: () => messages,
        appendMessages: m => messages.push(...m),
        // 子 agent 同样需要压缩，否则长任务必超窗口
        estimateTokens: () => Math.max(estimateTokens(messages), lastInputTokens),
        compactThreshold: Math.round(this.contextWindow * 0.8),
        compact: this.deps.summarize
          ? async () => {
              const before = estimateTokens(messages)
              const res = await compactHistory(messages, this.deps.summarize!)
              if (!res.changed) return null
              // 摘要比原文还长时不采纳（否则越压越大）
              if (estimateTokens(res.messages) >= before) return null
              messages.splice(0, messages.length, ...res.messages)
              lastInputTokens = 0
              const summaryChars = res.messages[0]?.content.reduce((n, b) => n + (b.type === 'text' ? b.text.length : 0), 0) ?? 0
              return { savedChars: res.savedChars, summaryChars }
            }
          : undefined,
        requestPermission: req => this.deps.requestPermission({ ...req, agentId }),
        askUser: this.deps.askUser,
        permissionMode: effectiveChildPermissionMode(this.permissionMode, config.permissionMode),
        getPermissionMode: () => effectiveChildPermissionMode(this.permissionMode, config.permissionMode),
        emit: e => {
          if (e.type === 'status') {
            this.deps.emitAgentActivity?.({ agentId, kind: 'phase', phase: e.status })
            if (e.status === 'done' || e.status === 'failed' || e.status === 'interrupted') {
              turnStatus = e.status
              turnDetail = e.detail
            }
          } else if (e.type === 'content_delta') {
            if (e.blockType === 'text' && e.delta) {
              this.deps.emitAgentActivity?.({ agentId, kind: 'text_delta', delta: e.delta })
            } else if (e.blockType === 'thinking' && e.delta) {
              this.deps.emitAgentActivity?.({ agentId, kind: 'thinking_delta', delta: e.delta })
            }
          } else if (e.type === 'tool_started') {
            this.deps.emitAgentActivity?.({
              agentId,
              kind: 'tool_started',
              toolUseId: e.toolUseId,
              startedAt: e.startedAt,
              input: e.updatedInput,
            })
          } else if (e.type === 'tool_preview') {
            this.deps.emitAgentActivity?.({
              agentId,
              kind: 'tool_preview',
              toolUseId: e.toolUseId,
              preview: e.snapshot,
            })
          } else if (e.type === 'assistant_message') {
            // 转发每条 assistant 消息（文本 + 工具调用）到 UI
            for (const block of e.message.content) {
              if (block.type === 'text' && block.text) {
                finalText = block.text
                this.deps.emitAgentMessage({ agentId, kind: 'assistant_text', text: block.text })
              } else if (block.type === 'tool_use') {
                this.deps.emitAgentMessage({
                  agentId,
                  kind: 'tool_call',
                  toolName: block.name,
                  toolUseId: block.id,
                  input: block.input,
                  text: JSON.stringify(block.input).slice(0, 200),
                })
              }
            }
          } else if (e.type === 'tool_result') {
            this.deps.emitAgentMessage({
              agentId,
              kind: 'tool_result',
              toolUseId: e.toolUseId,
              text: e.content,
              isError: e.isError,
            })
          } else if (e.type === 'model_request' && e.usage?.inputTokens) {
            lastInputTokens = e.usage.inputTokens
          }
        },
        signal: ac.signal,
      })
      if (this.disposed) return
      // 被中断（会话级 abort 或手动停止）时置为 killed，避免团队页永远显示 running
      if (ac.signal.aborted || turnStatus === 'interrupted') {
        const a = this.agents.get(agentId)
        if (a && a.status !== 'killed' && a.status !== 'completed' && a.status !== 'failed') {
          a.status = 'killed'
          this.deps.emitAgentStatus(agentId, 'killed', '会话已被中断')
        }
        return
      }
      // 模型调用异常或超最大步数时，runAgentTurn 会发 status:'failed' 并正常返回，此处必须准确落为 failed
      if (turnStatus === 'failed') {
        const reason = turnDetail || '子 agent 执行失败'
        this.lastText.set(agentId, `执行失败：${reason}`)
        const a = this.agents.get(agentId)
        if (a) a.status = 'failed'
        this.deps.emitAgentStatus(agentId, 'failed', reason)
        this.mailbox.send({
          from: agentId,
          to: 'main',
          type: 'message',
          summary: `失败：${reason.slice(0, 120)}`,
          body: reason,
        })
        return
      }
      this.lastText.set(agentId, finalText)
      const a = this.agents.get(agentId)
      if (a) a.status = 'completed'
      this.deps.emitAgentStatus(agentId, 'completed')
      // 子 agent 向 leader 汇报结论：记入通信流
      this.mailbox.send({
        from: agentId,
        to: 'main',
        type: 'message',
        summary: `完成并汇报：${(finalText || '（无文本输出）').slice(0, 120)}`,
        body: finalText,
      })
    } catch (err) {
      if (this.disposed) return
      if (ac.signal.aborted) {
        const a = this.agents.get(agentId)
        if (a && a.status !== 'killed' && a.status !== 'completed' && a.status !== 'failed') {
          a.status = 'killed'
          this.deps.emitAgentStatus(agentId, 'killed', '会话已被中断')
        }
        return
      }
      const a = this.agents.get(agentId)
      if (a) a.status = 'failed'
      this.deps.emitAgentStatus(agentId, 'failed', (err as Error).message)
      this.mailbox.send({
        from: agentId,
        to: 'main',
        type: 'message',
        summary: `失败：${(err as Error).message.slice(0, 120)}`,
      })
    } finally {
      // 仅由持有当前 turnToken 的回合释放 running，防止 stop/interrupt 后与新回合交错写 messages
      if (session.turnToken === myTurnToken) {
        session.running = false
      }
      this.deps.signal.removeEventListener('abort', onExternalAbort)
      if (this.agentAborts.get(agentId) === ac) this.agentAborts.delete(agentId)
      // 回合期间若收到过 peer 消息（pendingWake），而收尾时没人接管，则补一次唤醒，
      // 避免“发消息给运行中的成员 → 它完成 → 消息留在收件箱无人读”。
      if (!this.disposed && this.pendingWake.has(agentId) && !session.running) {
        const status = this.agents.get(agentId)?.status
        if (status && status !== 'killed') {
          queueMicrotask(() => {
            if (!this.disposed && this.pendingWake.has(agentId) && !this.sessions.get(agentId)?.running) {
              void this.wakeAgent(agentId)
            }
          })
        }
      }
    }
  }

  /**
   * 手动停止某个子 agent：中断其正在执行的回合，标记为 killed，
   * 并把它名下未完成的任务标记为 done（认领者已完成/被叫停）。
   * 用于子 agent 陷入"等待 peers 回复"死循环或长时间不返回的情况。
   */
  stopAgent(agentId: AgentId): boolean {
    const a = this.agents.get(agentId)
    if (!a) return false
    // 中断在途回合（不提前清除 session.running，等待 runAgentSession.finally 释放防消息竞态）
    this.agentAborts.get(agentId)?.abort()
    if (a.status !== 'killed' && a.status !== 'completed' && a.status !== 'failed') {
      a.status = 'killed'
      this.deps.emitAgentStatus(agentId, 'killed', '已被用户手动停止')
    }
    // 其名下"进行中/待领取/阻塞"的任务标记完成，释放下游依赖
    for (const t of this.taskboard.list()) {
      if (t.ownerId === agentId && t.status !== 'done' && t.status !== 'failed') {
        this.taskboard.setStatus(t.taskId, 'done')
      }
    }
    this.mailbox.send({
      from: agentId,
      to: 'main',
      type: 'message',
      summary: `成员「${a.name}」已被用户手动停止`,
    })
    return true
  }

  /** fork：只读继承父上下文，快速调查类任务 */
  async forkAgent(config: SubAgentConfig): Promise<string> {
    return this.spawnSubAgent({ ...config, readOnly: true })
  }

  sendMessage(params: {
    from: AgentId
    to: AgentId | '*'
    summary: string
    body?: unknown
    type?: MailboxMessage['type']
  }): MailboxMessage {
    // Leader 按名字发消息时解析 name → agentId 并唤醒目标，避免掉进死信箱
    const resolved = this.resolveTarget(params.to) ?? params.to
    const msg = this.mailbox.send({
      from: params.from,
      to: resolved,
      type: resolved === '*' ? 'broadcast' : params.type,
      summary: params.summary,
      body: params.body,
      broadcastTargets: this.broadcastTargets(),
    })
    if (!this.disposed) {
      if (resolved === '*') {
        for (const id of this.agents.keys()) {
          if (id !== params.from) this.scheduleWake(id, msg)
        }
      } else if (resolved !== 'main' && resolved !== params.from) {
        this.scheduleWake(resolved, msg)
      }
    }
    return msg
  }

  listAgents(): Array<{ agentId: AgentId; name: string; status: AgentStatus }> {
    return [...this.agents.entries()].map(([agentId, a]) => ({
      agentId,
      name: a.name,
      status: a.status,
    }))
  }

  /** 解析名字/id → agentId（含 main） */
  private resolveTarget(to: string): AgentId | '*' | undefined {
    if (to === '*') return '*'
    if (to === 'main' || to === 'team-lead') return 'main'
    // 精确 id
    if (this.agents.has(to)) return to
    // 按名字匹配
    for (const [id, a] of this.agents) {
      if (a.name === to) return id
    }
    return undefined
  }

  /**
   * 成员间发消息：发送者自身 id。用于子 agent 的 SendMessage 工具。
   * 成功广播为 mailbox 事件（画布渲染 from→to 虚线动画）。
   *
   * 收件人若当前不在运行（completed / failed / killed / 未启动），消息不能
   * 永远躺在收件箱里——这里自动为它起一个新回合（带上未读消息作为输入），
   * 让它能回复询问方。同一收件人多条消息只安排一次唤醒（防抖）。
   */
  sendFromPeer(fromId: AgentId, to: string, message: string): boolean {
    const target = this.resolveTarget(to)
    if (!target) return false
    const msg = this.mailbox.send({
      from: fromId,
      to: target,
      type: target === '*' ? 'broadcast' : 'message',
      summary: message.slice(0, 140),
      body: message,
      broadcastTargets: this.broadcastTargets(),
    })
    if (target !== '*') this.scheduleWake(target, msg)
    return true
  }

  /**
   * 安排被消息击中的成员自动唤醒：
   *   - 运行中：置 pendingWake，回合结束后若还有未读会再起一轮（不打断当前回合）
   *   - 非运行：置 pendingWake 并（若还没排期）异步起一轮回复
   *   - killed：被永久停用（用户强制停止）的成员不自动复活，消息留在箱中
   */
  private scheduleWake(agentId: AgentId, _msg?: unknown): void {
    const a = this.agents.get(agentId)
    const session = this.sessions.get(agentId)
    if (!a || !session) return
    if (a.status === 'killed') return // 被强制停止的成员不再自动复活
    // 无论是否正在运行都先登记：运行中则由 wakeAgent 在回合收尾的 finally 里接手，
    // 避免消息在“正在运行的成员”收件箱里躺到无人唤醒。
    this.pendingWake.add(agentId)
    if (session.running) return
    if (this.wakeScheduled.has(agentId)) return
    this.wakeScheduled.add(agentId)
    // 延后一个微任务再起回合，让同一 tick 里连续发送的消息合并成一次唤醒
    queueMicrotask(() => {
      this.wakeScheduled.delete(agentId)
      if (!this.pendingWake.has(agentId)) return
      void this.wakeAgent(agentId)
    })
  }

  /** 实际唤醒：把收件箱里的未读消息交给成员，起一轮回合；结束后若又有新消息会再次唤醒 */
  private async wakeAgent(agentId: AgentId): Promise<void> {
    if (this.disposed) return
    const session = this.sessions.get(agentId)
    const a = this.agents.get(agentId)
    if (!session || !a) return
    if (session.running) return // 已被别的路径（sendToAgent 等）启动
    if (!this.pendingWake.has(agentId)) return
    this.pendingWake.delete(agentId)
    if (a.status === 'killed') return
    const unread = this.readInbox(agentId)
    if (unread.length === 0) return
    const wakeText = unread.map(m => `来自 ${m.from}: ${m.text}`).join('\n')
    session.messages.push({
      role: 'user',
      content: [{ type: 'text', text: `[收到成员消息，请回复]\n${wakeText}` }],
    })
    this.deps.emitAgentMessage({ agentId, kind: 'user', text: `[收到成员消息]\n${wakeText}` })
    session.running = true
    session.turnToken = ++this.nextTurnToken
    a.status = 'running'
    this.deps.emitAgentStatus(agentId, 'running')
    try {
      await this.trackTurn(agentId, () => this.runAgentSession(agentId))
    } finally {
      // 回合期间若又收到新消息，且之后没人再触发，补一次唤醒
      if (!this.disposed && this.pendingWake.has(agentId) && !session.running) {
        queueMicrotask(() => {
          if (!this.disposed && this.pendingWake.has(agentId)) void this.wakeAgent(agentId)
        })
      }
    }
  }

  // ---- 团队组建计划（TeamPlan）----

  private emitPlan(p: TeamPlanView): void {
    this.deps.emitPlanChanged?.({
      planId: p.planId,
      teamName: p.teamName,
      revision: p.revision,
      state: p.state,
      members: p.members,
      tasks: p.tasks,
    })
  }

  /** 创建一个待审阅的团队计划（leader 提交 → review_pending） */
  createPlan(input: {
    teamName: string
    members: Array<{ name: string; agentType?: string }>
    tasks: Array<{ subject: string; assignee?: string }>
  }): TeamPlanView {
    // 同名团队的计划复用 planId（驳回后重提交只更新同一张卡，revision 递增），避免卡片越堆越多。
    // 仅复用"已取消"的旧计划；已 approved/running 的不复用，避免新计划继承旧状态。
    const existing = [...this.plans.values()].find(p => p.teamName === input.teamName && p.state === 'cancelled')
    const planId = existing?.planId ?? randomUUID()
    const revision = existing ? existing.revision + 1 : 1
    const view: TeamPlanView = {
      planId,
      teamName: input.teamName,
      revision,
      state: 'review_pending',
      members: input.members.map((m, i) => ({ id: `m${i + 1}`, name: m.name, agentType: m.agentType ?? 'general-purpose' })),
      tasks: input.tasks.map((t, i) => ({ id: `t${i + 1}`, subject: t.subject, assignee: t.assignee })),
    }
    this.plans.set(planId, view)
    this.emitPlan(view)
    return view
  }

  /**
   * 提交计划并挂起等待用户审阅（真实闸门）。
   * SubmitTeamPlan 工具 await 本方法；approvePlan/rejectPlan 会 resolve 它。
   * 关键：必须有取消路径（signal 中断 / 超时），否则点"停止"会把会话永久锁死。
   */
  submitPlanForApproval(
    input: {
      teamName: string
      members: Array<{ name: string; agentType?: string }>
      tasks: Array<{ subject: string; assignee?: string }>
    },
    signal?: AbortSignal,
    timeoutMs = 30 * 60_000, // 与 requestPlanApproval（ExitPlanMode）对齐 30 分钟
  ): Promise<{ approved: boolean; feedback?: string }> {
    const view = this.createPlan(input)
    return new Promise(resolve => {
      const done = (r: { approved: boolean; feedback?: string }) => {
        clearTimeout(timer)
        signal?.removeEventListener('abort', onAbort)
        this.pendingPlans.delete(view.planId)
        resolve(r)
      }
      const timer = setTimeout(() => {
        // 超时：标记取消并 resolve，避免永久挂起
        if (this.plans.get(view.planId)?.state === 'review_pending') this.cancelPlan(view.planId, '计划审批超时')
        done({ approved: false, feedback: '计划审批超时，已自动取消' })
      }, timeoutMs)
      const onAbort = () => {
        if (this.plans.get(view.planId)?.state === 'review_pending') this.cancelPlan(view.planId, '用户中止')
        done({ approved: false, feedback: '用户中止了计划审批' })
      }
      if (signal?.aborted) return onAbort()
      signal?.addEventListener('abort', onAbort, { once: true })
      // 存 resolve 供 approvePlan/rejectPlan 直接调用
      this.pendingPlans.set(view.planId, r => done(r))
    })
  }

  /** 取消所有挂起中的计划审批（中断/删除会话时调用，避免 promise 泄漏 + 会话锁死） */
  cancelPendingPlans(reason = '已取消'): void {
    for (const planId of [...this.pendingPlans.keys()]) {
      if (this.plans.get(planId)?.state === 'review_pending') this.cancelPlan(planId, reason)
      const r = this.pendingPlans.get(planId)
      this.pendingPlans.delete(planId)
      r?.({ approved: false, feedback: reason })
    }
  }

  /** 内部：把计划置为 cancelled 并广播（不 resolve，由调用方处理） */
  private cancelPlan(planId: string, feedback: string): void {
    const p = this.plans.get(planId)
    if (!p || p.state !== 'review_pending') return
    p.state = 'cancelled'
    p.revision += 1
    p.feedback = feedback
    this.emitPlan(p)
  }

  /** 批准计划：状态 → approved，resolve 挂起的 SubmitTeamPlan */
  approvePlan(planId: string, feedback?: string): boolean {
    const p = this.plans.get(planId)
    if (!p || p.state !== 'review_pending') return false
    p.state = 'approved'
    p.revision += 1
    if (feedback) p.feedback = feedback
    this.emitPlan(p)
    this.pendingPlans.get(planId)?.({ approved: true, feedback })
    this.pendingPlans.delete(planId)
    return true
  }

  /** 驳回计划：状态 → cancelled，resolve 挂起的 SubmitTeamPlan 并回报反馈 */
  rejectPlan(planId: string, feedback?: string): boolean {
    const p = this.plans.get(planId)
    if (!p || p.state !== 'review_pending') return false
    p.state = 'cancelled'
    p.revision += 1
    p.feedback = feedback
    this.emitPlan(p)
    this.pendingPlans.get(planId)?.({ approved: false, feedback })
    this.pendingPlans.delete(planId)
    return true
  }

  /** 读取（认领）某成员收到的未读消息，返回其内容 */
  readInbox(agentId: AgentId): Array<{ from: AgentId; text: string }> {
    const nameOf = (id: AgentId): string => this.agents.get(id)?.name ?? id
    return this.mailbox.claimUnread(agentId).map(m => ({
      from: nameOf(m.from),
      text: typeof m.body === 'string' ? m.body : m.summary,
    }))
  }

  async dispose(): Promise<void> {
    this.disposed = true
    this.cancelPendingPlans('会话已关闭')
    // 先中止在途回合并等待收敛，再删除 worktree（避免后台回合继续写已删目录）
    for (const ac of this.agentAborts.values()) ac.abort()
    const pending = [...this.turnPromises.values()]
    if (pending.length > 0) {
      await Promise.race([
        Promise.allSettled(pending),
        new Promise<void>(resolve => setTimeout(resolve, 5000)),
      ])
    }
    for (const agentId of this.agents.keys()) {
      await this.worktrees?.remove(agentId, true)
    }
    this.agentAborts.clear()
    this.turnPromises.clear()
    this.agents.clear()
    this.sessions.clear()
    this.lastText.clear()
    this.spawningNames.clear()
    this.pendingWake.clear()
    this.wakeScheduled.clear()
    this.plans.clear() // 清空计划，避免同名团队复用到上一场已结束的 planId
  }
}
