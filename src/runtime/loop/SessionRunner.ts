/**
 * SessionRunner —— 单个会话的运行时编排
 *
 * 职责：
 *   - 持有会话的消息历史（真相在内存，落盘到 jsonl）
 *   - 调 runAgentTurn 跑回合
 *   - 把 loop 事件转成 MutarkEvent（带 seq）并广播给订阅者
 *   - 管理权限请求：生成 requestId、等待 UI 响应（可超时自动拒绝）
 *   - 落盘事件到 EventLog、更新 SQLite 索引
 *
 * 与 Server 解耦：SessionRunner 通过回调（emitEvent / subscribe）对外，
 * Server 负责把事件推给 WS 客户端。
 */

import { randomUUID } from 'node:crypto'
import type { ChatMessage, ContentBlock, ModelClient } from '../proxy/types.js'
import type { Tool } from '../tools/Tool.js'
import type { AgentToolSpec } from '../tools/pool.js'
import { runAgentTurn, sanitizeToolPairs, type AgentLoopEvent, type AgentTurnOutcome } from './AgentStateMachine.js'
import { estimateTokens, compactHistory } from '../context/compact.js'
import type { EventLog } from '../persist/jsonl.js'
import type {
  MutarkEvent,
  PermissionRequestPayload,
  PermissionResponsePayload,
  AskUserRequestPayload,
  UserAttachment,
} from '../shared/events.js'

/** AskUserQuestion 图片回答（已从 data URL 解出 base64） */
export interface AskImage {
  name?: string
  mediaType: string
  data: string
}

/** 解析 data URL 前缀，返回 mimeType 与 base64 载荷；非 base64 data URL 返回 null */
function parseDataUrl(dataUrl: string): { mimeType: string; data: string } | null {
  const m = /^data:([^;,]+);base64,([A-Za-z0-9+/=\s]+)$/i.exec(dataUrl)
  if (!m) return null
  const data = (m[2] ?? '').replace(/\s+/g, '')
  if (!data) return null
  return { mimeType: (m[1] ?? '').toLowerCase(), data }
}

/**
 * 把用户文本 + 附件组装成内部 content blocks（Anthropic 形状）：
 *   - 文本 / 代码文件（data:text/* 或 text/ 前缀）：解码后以「文件标题 + 内容」并入文本块；
 *   - 图片（image/*）：image block；
 *   - PDF（application/pdf）：document block。
 * 附件上限 8 个，单文件 base64 超 20MB 跳过（避免撑爆请求体）。
 */
export function buildUserContentBlocks(text: string, attachments?: UserAttachment[]): ContentBlock[] {
  const textParts: string[] = []
  if (text) textParts.push(text)
  const mediaBlocks: ContentBlock[] = []
  if (attachments) {
    for (const att of attachments.slice(0, 8)) {
      if (!att || typeof att.dataUrl !== 'string') continue
      const parsed = parseDataUrl(att.dataUrl)
      if (!parsed) continue
      if (parsed.data.length > 20 * 1024 * 1024) continue
      const mt = parsed.mimeType
      if (mt.startsWith('image/')) {
        mediaBlocks.push({ type: 'image', source: { type: 'base64', media_type: mt, data: parsed.data } })
      } else if (mt === 'application/pdf') {
        mediaBlocks.push({ type: 'document', source: { type: 'base64', media_type: mt, data: parsed.data }, title: att.name })
      } else if (mt.startsWith('text/') || /json|xml|javascript|typescript|yaml|csv|markdown|x-sh|svg/.test(mt)) {
        // 文本/代码：解码后作为文本附上（便于模型直接阅读，无需再调 Read）
        try {
          const content = Buffer.from(parsed.data, 'base64').toString('utf-8')
          textParts.push(`【文件：${att.name ?? '未命名'}】\n${content}`)
        } catch {
          /* 解码失败则忽略该附件 */
        }
      }
    }
  }
  const blocks: ContentBlock[] = []
  const joined = textParts.join('\n\n')
  if (joined) blocks.push({ type: 'text', text: joined })
  blocks.push(...mediaBlocks)
  // 兜底：至少一个块，避免空内容导致协议错误
  if (blocks.length === 0) blocks.push({ type: 'text', text: text || '（空消息）' })
  return blocks
}

export interface SessionRunnerOptions {
  sessionId: string
  cwd: string
  modelClient: ModelClient
  tools: Tool<any>[]
  toolSpec: AgentToolSpec
  systemPrompt: string
  model: string
  maxTokens: number
  /** 执行权限模式 */
  permissionMode?: import('../permissions/mode.js').PermissionMode
  /** 额外允许访问的根目录（放宽工具默认只限 cwd）；缺省仅 cwd */
  allowedRoots?: string[]
  eventLog: EventLog
  /** 事件广播（Server 注入，推给 WS） */
  onEvent: (event: MutarkEvent) => void
  /**
   * 瞬态广播（只推 WS、不写事件日志）——用于 content_delta 这类高频流式增量，
   * 避免把成千上万条增量写进 jsonl。重连回放只会看到最终的 assistant_message。
   */
  onTransient?: (type: MutarkEvent['type'], payload: unknown) => void
  /** 压缩用的摘要函数 */
  summarize?: (msgs: ChatMessage[]) => Promise<string>
  /** 模型上下文窗口（token），用于用量显示与压缩阈值 */
  contextWindow: number
  /** 窗口来源（用于 UI 展示） */
  contextSource?: 'api' | 'known' | 'default' | 'measured'
  /** 权限请求自动拒绝超时（ms），默认 5 分钟 */
  permissionTimeoutMs?: number
  /** 外部中断信号（与编排器子 agent 共享）：中断主回合时一并中断子 agent */
  externalSignal?: AbortSignal
}

export class SessionRunner {
  private messages: ChatMessage[] = []
  private abortController: AbortController | null = null
  private running = false
  /** 本回合是否已发过 interrupted 状态（避免 interrupt() 与状态机重复落盘） */
  private interruptedEmittedThisTurn = false
  /** 串行化的事件发射链，保证 seq 顺序与落盘完成 */
  private emitChain: Promise<void> = Promise.resolve()
  private pendingPermissions = new Map<
    string,
    {
      resolve: (r: { allowed: boolean; updatedInput?: Record<string, unknown>; denyMessage?: string }) => void
      timer: ReturnType<typeof setTimeout>
      /** 自动拒绝截止时间（ms 时间戳） */
      deadline: number
      /** 原始请求载荷（重连快照用） */
      request: PermissionRequestPayload
    }
  >()
  /** 用户在上下文恢复前点"拒绝"时，记录已拒绝的 requestId（避免恢复逻辑复活它） */
  private declinedRequests = new Set<string>()
  /** 挂起的用户提问（AskUserQuestion） */
  private pendingQuestions = new Map<
    string,
    {
      resolve: (r: {
        answers: Array<{ question: string; answer: string }>
        cancelled?: boolean
        images?: AskImage[]
      }) => void
      timer: ReturnType<typeof setTimeout>
      /** 原始问题载荷（重连快照用） */
      request: AskUserRequestPayload
    }
  >()
  /** 挂起的计划审批（ExitPlanMode） */
  private pendingPlans = new Map<
    string,
    {
      resolve: (r: { approved: boolean; feedback?: string }) => void
      timer: ReturnType<typeof setTimeout>
    }
  >()

  /** Swarm 注入/用户输入队列（仅 swarm 模式使用；legacy 仍走 sendUserMessage 的互斥语义） */
  private inputQueue: Array<{
    text: string
    attachments?: UserAttachment[]
    skill?: { name: string }
    displayText?: string
    injected?: 'swarm'
    boardSeq?: number
    marker?: string
  }> = []
  private pumping = false
  private closed = false
  private currentTurn: Promise<void> | null = null
  /** 回合结束钩子（SwarmManager 用来把 coordinator 置为 waiting） */
  private turnEndHooks = new Set<(outcome: AgentTurnOutcome) => void>()

  /** 当前权限模式（可变，运行时切换即时生效） */
  private permissionMode: import('../permissions/mode.js').PermissionMode
  /** 当前模型（可变，运行时热切换） */
  private model: string
  /** 上下文窗口（可变，运行时调整） */
  private contextWindow: number
  /** 最近一次模型请求的真实输入 token（作为用量基准，比字符粗估准） */
  private lastInputTokens = 0
  /** 发出最近一次请求时的字符粗估快照（用于计算后续增量） */
  private lastEstimateAtRequest = 0

  constructor(private opts: SessionRunnerOptions) {
    this.permissionMode = opts.permissionMode ?? 'default'
    this.model = opts.model
    this.contextWindow = opts.contextWindow
  }

  /** 运行时调整上下文窗口上限（下一轮压缩阈值与用量显示即更新） */
  setContextLimit(contextWindow: number): void {
    if (contextWindow > 0) {
      this.contextWindow = contextWindow
      this.opts.contextWindow = contextWindow
      this.emitContextUsage()
    }
  }

  /** 恢复会话后刷新一次窗口用量，避免 UI 重连时显示历史事件里的旧窗口（如 200k） */
  async refreshContextUsage(): Promise<void> {
    this.emitContextUsage()
    await this.emitChain
  }

  /** 当前窗口 / 阈值 / 用量快照 */
  private contextSnapshot(): { usedTokens: number; windowTokens: number; thresholdTokens: number } {
    const full = this.estimateUsedTokens()
    const used =
      this.lastInputTokens <= 0
        ? full
        : Math.max(full, this.lastInputTokens + Math.max(0, full - this.lastEstimateAtRequest))
    return {
      usedTokens: used,
      windowTokens: this.contextWindow,
      thresholdTokens: Math.round(this.contextWindow * 0.8),
    }
  }

  /** 估算当前上下文 token：字符粗估 与 上次真实输入+增量 取大 */
  private estimateUsedTokens(): number {
    return estimateTokens(this.messages)
  }

  /** 推送上下文用量事件 */
  private emitContextUsage(): void {
    const s = this.contextSnapshot()
    this.enqueueEmit('context_usage', { ...s, source: this.opts.contextSource ?? 'default' })
  }

  /** 运行时切换权限模式 */
  setPermissionMode(mode: import('../permissions/mode.js').PermissionMode): void {
    this.permissionMode = mode
  }

  /** 运行时热切换模型（下一轮请求即使用新模型） */
  setModel(model: string): void {
    this.model = model
  }

  /** 热切换底层模型客户端（切换供应商时用；下一轮请求即生效） */
  setModelClient(client: ModelClient): void {
    this.opts.modelClient = client
  }

  /** 当前推理强度挡位（0..4 / null=不启用） */
  private reasoning: number | null = null
  /** 运行时设置推理强度（0..4；null 关闭） */
  setReasoning(level: number | null): void {
    this.reasoning = level == null ? null : Math.min(4, Math.max(0, Math.round(level)))
  }

  /**
   * 载入历史消息（从 jsonl 回放）
   *
   * 关键：凡是用户可见、影响后续推理的内容都必须回放——
   *   user_message（用户说的话）、assistant_message、tool_result（工具结果，喂回模型）。
   * 事件顺序本就是对话顺序，按序重建即可。
   */
  async restore(): Promise<void> {
    const events = await this.opts.eventLog.readAll()
    // 连续出现的 tool_result 合并为一条 user 消息（与 runAgentTurn 喂回形状一致）
    let pendingToolResults: ContentBlock[] = []
    const flushToolResults = () => {
      if (pendingToolResults.length > 0) {
        this.messages.push({ role: 'user', content: pendingToolResults })
        pendingToolResults = []
      }
    }

    for (const e of events) {
      if (e.type === 'user_message') {
        flushToolResults()
        const p = e.payload as { text?: string; attachments?: UserAttachment[] }
        if (typeof p.text === 'string') {
          this.messages.push({ role: 'user', content: buildUserContentBlocks(p.text, p.attachments) })
        }
      } else if (e.type === 'assistant_message') {
        flushToolResults()
        const p = e.payload as { message?: ChatMessage }
        if (p.message) this.messages.push(p.message)
      } else if (e.type === 'tool_result') {
        const p = e.payload as { toolUseId: string; content: string; isError: boolean }
        if (p.toolUseId) {
          pendingToolResults.push({ type: 'tool_result', tool_use_id: p.toolUseId, content: p.content, is_error: p.isError })
        }
      }
    }
    flushToolResults()

    // 全量修复悬空 tool_use（中断/崩溃可能在任意位置留下），否则下一轮请求会 400。
    this.messages = sanitizeToolPairs(this.messages)
  }

  /** 当前是否有回合在跑 */
  get busy(): boolean {
    return this.running
  }

  /** 注册回合结束钩子（Swarm 协调者状态同步） */
  onTurnEnd(fn: (outcome: AgentTurnOutcome) => void): () => void {
    this.turnEndHooks.add(fn)
    return () => this.turnEndHooks.delete(fn)
  }

  /** 用户发来一条消息，触发一个回合（legacy 同步语义：运行中直接抛错） */
  async sendUserMessage(text: string, attachments?: UserAttachment[], skill?: { name: string }, displayText?: string): Promise<void> {
    if (this.running) {
      throw new Error('会话正在运行中')
    }
    if (this.closed) throw new Error('会话已关闭')
    await this.runTurnTracked({ text, attachments, skill, displayText })
  }

  /** 会话关闭：拒绝新输入、中断当前回合并等待其收敛（最多 5s） */
  async shutdown(): Promise<void> {
    if (this.closed) return
    this.closed = true
    this.inputQueue.length = 0
    this.interrupt()
    const current = this.currentTurn
    if (current) {
      await Promise.race([current.catch(() => {}), new Promise<void>(r => setTimeout(r, 5000))])
    }
    await this.emitChain.catch(() => {})
  }

  /** 消息当前历史快照（fork:"coordinator" 用；深拷贝，避免外部改动） */
  getMessagesSnapshot(): ChatMessage[] {
    return structuredClone(this.messages)
  }

  /** 切换协调者工具与系统提示（进入/退出 swarm 模式） */
  setToolsAndPrompt(tools: Tool<any>[], systemPrompt: string): void {
    this.opts.tools = tools
    this.opts.systemPrompt = systemPrompt
  }

  /** 当前工具与提示（退出 swarm 时恢复用） */
  getToolsAndPrompt(): { tools: Tool<any>[]; systemPrompt: string } {
    return { tools: this.opts.tools, systemPrompt: this.opts.systemPrompt }
  }

  /**
   * 入队一条输入（swarm 模式）：
   *   - 空闲：立即开始；busy：排队，不丢（板唤醒与用户消息共用同一队列）
   * 返回是否已开始执行。
   */
  enqueueInput(
    text: string,
    meta?: { attachments?: UserAttachment[]; skill?: { name: string }; displayText?: string; injected?: 'swarm'; boardSeq?: number; marker?: string },
  ): 'started' | 'queued' | 'rejected' {
    if (this.closed) return 'rejected'
    this.inputQueue.push({ text, ...meta })
    if (this.running) return 'queued'
    void this.pumpQueue()
    return 'started'
  }

  /** 清空尚未开始的排队输入（swarm_stop / 中断时使用） */
  clearInputQueue(): number {
    const n = this.inputQueue.length
    this.inputQueue.length = 0
    return n
  }

  private async pumpQueue(): Promise<void> {
    if (this.pumping) return
    this.pumping = true
    try {
      while (!this.closed && !this.running && this.inputQueue.length > 0) {
        const next = this.inputQueue.shift()!
        await this.runTurnTracked(next).catch(err => {
          // 兜底：runTurn 内部已处理模型异常，这里只防止队列永久停摆
          console.error('[mutark] swarm 输入回合异常:', err)
        })
      }
    } finally {
      this.pumping = false
    }
  }

  private runTurnTracked(input: { text: string; attachments?: UserAttachment[]; skill?: { name: string }; displayText?: string; injected?: 'swarm'; boardSeq?: number; marker?: string }): Promise<void> {
    const p = this.runTurn(input)
    this.currentTurn = p
    p.then(
      () => {
        if (this.currentTurn === p) this.currentTurn = null
      },
      () => {
        if (this.currentTurn === p) this.currentTurn = null
      },
    )
    return p
  }

  /** 跑一个回合（统一入口：用户消息 / 板注入） */
  private async runTurn(input: { text: string; attachments?: UserAttachment[]; skill?: { name: string }; displayText?: string; injected?: 'swarm'; boardSeq?: number; marker?: string }): Promise<void> {
    const { text } = input
    this.running = true
    this.interruptedEmittedThisTurn = false
    this.abortController = new AbortController()
    // 与外部信号联动：外部中断时一并中断本回合（finally 中移除，避免长会话累积监听）
    const onExternalAbort = () => this.abortController?.abort()
    if (this.opts.externalSignal) {
      if (this.opts.externalSignal.aborted) this.abortController.abort()
      else this.opts.externalSignal.addEventListener('abort', onExternalAbort, { once: true })
    }

    const userBlocks = buildUserContentBlocks(text, input.attachments)
    this.messages.push({ role: 'user', content: userBlocks })
    // 用户消息也作为事件落盘。斜杠技能：气泡显示 /名称 参数，模型上下文用完整正文。
    this.enqueueEmit('user_message', {
      text: input.displayText ?? text,
      ...(input.attachments && input.attachments.length > 0 ? { attachments: input.attachments } : {}),
      ...(input.skill ? { skill: input.skill } : {}),
      ...(input.injected ? { injected: input.injected } : {}),
      ...(input.boardSeq !== undefined ? { boardSeq: input.boardSeq } : {}),
      ...(input.marker ? { marker: input.marker } : {}),
    })
    this.emitContextUsage()

    let turnOutcome: AgentTurnOutcome = { kind: 'done' }
    try {
      turnOutcome = await runAgentTurn({
        modelClient: this.opts.modelClient,
        allTools: this.opts.tools,
        toolSpec: this.opts.toolSpec,
        isSubAgent: false,
        cwd: this.opts.cwd,
        allowedRoots: this.opts.allowedRoots,
        agentId: 'main',
        systemPrompt: this.opts.systemPrompt,
        model: this.model,
        maxTokens: this.opts.maxTokens,
        reasoning: this.reasoning ?? undefined,
        getMessages: () => this.messages,
        appendMessages: m => {
          this.messages.push(...m)
          for (const msg of m) {
            if (msg.role === 'assistant') {
              this.enqueueEmit('assistant_message', { message: msg })
            }
          }
        },
        compactThreshold: Math.round(this.contextWindow * 0.8),
        // 以真实输入 token 为基准，叠加随后新增消息的字符粗估（避免把已有历史重复计入）
        estimateTokens: () => {
          const full = this.estimateUsedTokens()
          if (this.lastInputTokens <= 0) return full
          return Math.max(full, this.lastInputTokens + Math.max(0, full - this.lastEstimateAtRequest))
        },
        compact: this.opts.summarize
          ? async () => {
              // 摘要消息自身也占用上下文：旧的摘要（若有）并入本轮待摘要内容，避免摘要套摘要
              const before = this.estimateUsedTokens()
              const res = await compactHistory(this.messages, this.opts.summarize!)
              if (!res.changed) return null
              const after = estimateTokens(res.messages)
              // 若压缩后反而没变小（摘要过长），放弃这次压缩
              if (after >= before) return null
              this.messages = res.messages
              this.lastInputTokens = 0
              this.lastEstimateAtRequest = 0
              const summaryChars = res.messages[0]?.content.reduce((n, b) => n + (b.type === 'text' ? b.text.length : 0), 0) ?? 0
              this.emitContextUsage()
              return { savedChars: res.savedChars, summaryChars }
            }
          : undefined,
        requestPermission: req => this.requestPermission(req),
        askUser: req => this.requestAskUser(req),
        requestPlanApproval: plan => this.requestPlanApproval(plan),
        emitTodo: todos => this.enqueueEmit('todo_updated', { todos }),
        permissionMode: this.permissionMode,
        getPermissionMode: () => this.permissionMode,
        emit: e => this.handleLoopEvent(e),
        signal: this.abortController.signal,
      })
    } catch (err) {
      turnOutcome = { kind: 'failed', detail: (err as Error).message }
      console.error('[mutark] 回合执行异常:', err)
    } finally {
      this.opts.externalSignal?.removeEventListener('abort', onExternalAbort)
      // 等待所有排队的事件落盘完成，保证 sendUserMessage 返回时事件已写全
      await this.emitChain
      this.running = false
      this.interruptedEmittedThisTurn = false
      this.abortController = null
      for (const fn of this.turnEndHooks) {
        try {
          fn(turnOutcome)
        } catch (err) {
          console.error('[mutark] turnEnd hook 异常:', err)
        }
      }
    }
  }

  /** 中断当前回合 */
  interrupt(): void {
    this.abortController?.abort()
    // 释放所有挂起的权限请求（否则 loop 卡在 await 里无法感知中断）
    for (const [id, pending] of this.pendingPermissions) {
      clearTimeout(pending.timer)
      pending.resolve({ allowed: false, denyMessage: '用户中止了任务' })
      this.pendingPermissions.delete(id)
      this.enqueueEmit('permission_resolved', { requestId: id, allowed: false })
    }
    // 释放挂起的用户提问
    for (const [id, pending] of this.pendingQuestions) {
      clearTimeout(pending.timer)
      pending.resolve({ answers: [], cancelled: true })
      this.pendingQuestions.delete(id)
    }
    // 释放挂起的计划审批
    for (const [id, pending] of this.pendingPlans) {
      clearTimeout(pending.timer)
      pending.resolve({ approved: false, feedback: '用户中止' })
      this.pendingPlans.delete(id)
    }
    // 兜底：若 loop 未能及时上报 interrupted，立即补发一次让 UI 复位（并用标志去重）
    if (!this.interruptedEmittedThisTurn) {
      if (this.running) this.interruptedEmittedThisTurn = true
      this.enqueueEmit('status', { status: 'interrupted' })
    }
  }

  /** UI 回传权限响应 */
  resolvePermission(resp: PermissionResponsePayload): void {
    // 非本 runner 当前等待的请求（如重放出的历史请求、或已超时被清理）：
    // 记录用户的拒绝决定，并照常落一条 resolved，避免再次出现。
    if (resp.allowed === false) this.declinedRequests.add(resp.requestId)
    const pending = this.pendingPermissions.get(resp.requestId)
    if (!pending) {
      this.enqueueEmit('permission_resolved', { requestId: resp.requestId, allowed: resp.allowed })
      return
    }
    clearTimeout(pending.timer)
    this.pendingPermissions.delete(resp.requestId)
    pending.resolve({
      allowed: resp.allowed,
      updatedInput: resp.updatedInput,
      denyMessage: resp.denyMessage,
    })
    this.enqueueEmit('permission_resolved', {
      requestId: resp.requestId,
      allowed: resp.allowed,
    })
  }

  /** 当前未决的权限请求（用于重连快照） */
  getPendingPermissionRequests(): PermissionRequestPayload[] {
    return [...this.pendingPermissions.entries()].map(([requestId, p]) => ({
      ...p.request,
      requestId,
      autoDenyDeadline: p.deadline,
    }))
  }

  /**
   * 取消某个 agent 的未决权限请求（kill/停止成员时调用）。
   * 返回取消数量；每个取消都会落一条 permission_resolved，避免回放留下僵尸弹窗。
   */
  cancelPermissionsForAgent(agentId: string): number {
    let count = 0
    for (const [id, pending] of [...this.pendingPermissions.entries()]) {
      if ((pending.request.agentId ?? 'main') !== agentId) continue
      clearTimeout(pending.timer)
      this.pendingPermissions.delete(id)
      pending.resolve({ allowed: false, denyMessage: '成员已被停止' })
      this.enqueueEmit('permission_resolved', { requestId: id, allowed: false })
      count++
    }
    return count
  }

  /** 请求用户批准一次工具调用（主会话与子 agent 共用同一套审批/事件/超时逻辑） */
  requestPermission(req: {
    toolName: string
    displayName: string
    input: Record<string, unknown>
    agentId?: string
  }): Promise<{ allowed: boolean; updatedInput?: Record<string, unknown>; denyMessage?: string }> {
    const requestId = randomUUID()
    const timeout = this.opts.permissionTimeoutMs ?? 5 * 60_000
    const deadline = Date.now() + timeout
    const payload: PermissionRequestPayload = {
      requestId,
      toolUseId: '',
      toolName: req.toolName,
      displayName: req.displayName,
      input: req.input,
      // 标明发起者（子 agent 冒泡审批时用户能看到是哪个成员）
      agentId: req.agentId,
      autoDenyDeadline: deadline,
    }

    return new Promise(resolve => {
      const timer = setTimeout(() => {
        this.pendingPermissions.delete(requestId)
        resolve({ allowed: false, denyMessage: '权限请求超时，已自动拒绝' })
        // 超时也要落一条 resolved，避免重放里留下永远未决的请求
        this.enqueueEmit('permission_resolved', { requestId, allowed: false })
      }, timeout)

      this.pendingPermissions.set(requestId, { resolve, timer, deadline, request: payload })

      this.enqueueEmit('permission_request', payload)
    })
  }

  /** 向用户提问并挂起等待回答（AskUserQuestion） */
  requestAskUser(req: {
    questions: Array<{ question: string; header?: string; options?: Array<{ label: string; description?: string }>; multiSelect?: boolean }>
  }): Promise<{ answers: Array<{ question: string; answer: string }>; cancelled?: boolean; images?: AskImage[] }> {
    const requestId = randomUUID()
    const timeout = 10 * 60_000
    return new Promise(resolve => {
      const timer = setTimeout(() => {
        this.pendingQuestions.delete(requestId)
        resolve({ answers: [], cancelled: true })
      }, timeout)
      const payload: AskUserRequestPayload = { requestId, questions: req.questions }
      this.pendingQuestions.set(requestId, { resolve, timer, request: payload })
      this.enqueueEmit('ask_user_request', payload)
    })
  }

  /** 子 agent / 成员发起提问：冒泡到同一用户（与主会话共用挂起/超时/快照逻辑） */
  requestAskUserFromAgent(req: {
    questions: Array<{ question: string; header?: string; options?: Array<{ label: string; description?: string }>; multiSelect?: boolean }>
  }): ReturnType<SessionRunner['requestAskUser']> {
    return this.requestAskUser(req)
  }

  /** 当前未决的用户提问（用于重连快照，避免卡片在重连后丢失） */
  getPendingQuestions(): AskUserRequestPayload[] {
    return [...this.pendingQuestions.values()].map(p => p.request)
  }

  /** UI 回传用户对提问的回答（可附图片） */
  resolveAskUser(resp: {
    requestId: string
    answers: Array<{ question: string; answer: string }>
    cancelled?: boolean
    attachments?: Array<{ name?: string; mimeType?: string; dataUrl: string }>
  }): void {
    const pending = this.pendingQuestions.get(resp.requestId)
    if (!pending) return
    clearTimeout(pending.timer)
    this.pendingQuestions.delete(resp.requestId)
    pending.resolve({
      answers: resp.answers,
      cancelled: resp.cancelled,
      images: resp.cancelled ? undefined : this.parseAskImages(resp.attachments),
    })
    this.enqueueEmit('ask_user_resolved', { requestId: resp.requestId })
  }

  /** data URL → base64 图片；限制 4 张、单张 base64 ≤10MB、仅 image/* */
  private parseAskImages(
    attachments?: Array<{ name?: string; mimeType?: string; dataUrl: string }>,
  ): AskImage[] {
    if (!attachments || attachments.length === 0) return []
    const out: AskImage[] = []
    for (const att of attachments.slice(0, 4)) {
      if (!att || typeof att.dataUrl !== 'string') continue
      const m = /^data:(image\/[a-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$/i.exec(att.dataUrl)
      if (!m) continue
      const mediaType = (att.mimeType || m[1] || '').toLowerCase()
      if (!mediaType.startsWith('image/')) continue
      const data = (m[2] ?? '').replace(/\s+/g, '')
      if (!data || data.length > 10 * 1024 * 1024) continue
      out.push({ name: att.name, mediaType, data })
    }
    return out
  }

  /** 提交计划待审批（ExitPlanMode）：挂起等待用户批复 */
  private requestPlanApproval(plan: string): Promise<{ approved: boolean; feedback?: string }> {
    const requestId = randomUUID()
    const timeout = 30 * 60_000
    return new Promise(resolve => {
      const timer = setTimeout(() => {
        this.pendingPlans.delete(requestId)
        resolve({ approved: false, feedback: '计划审批超时' })
      }, timeout)
      this.pendingPlans.set(requestId, { resolve, timer })
      this.enqueueEmit('plan_approval_request', { requestId, plan })
    })
  }

  /** UI 回传计划审批结果 */
  resolvePlanApproval(resp: { requestId: string; approved: boolean; feedback?: string }): void {
    const pending = this.pendingPlans.get(resp.requestId)
    if (!pending) return
    clearTimeout(pending.timer)
    this.pendingPlans.delete(resp.requestId)
    // 批准后：切出 plan 模式，允许执行（用 default 仍保留写操作审批，或用 acceptEdits 更顺滑）
    if (resp.approved && this.permissionMode === 'plan') {
      this.permissionMode = 'acceptEdits'
    }
    pending.resolve({ approved: resp.approved, feedback: resp.feedback })
    this.enqueueEmit('plan_approval_resolved', { requestId: resp.requestId, approved: resp.approved })
  }

  private handleLoopEvent(e: AgentLoopEvent): void {
    switch (e.type) {
      case 'status':
        if (e.status === 'interrupted') {
          if (this.interruptedEmittedThisTurn) break
          this.interruptedEmittedThisTurn = true
        }
        this.enqueueEmit('status', { status: e.status, detail: e.detail })
        break
      case 'tool_result':
        this.enqueueEmit('tool_result', {
          toolUseId: e.toolUseId,
          isError: e.isError,
          content: e.content,
        })
        break
      case 'assistant_message':
        // 已在 appendMessages 中处理（落盘 + 广播；前端据此把流式临时项定稿）
        break
      case 'content_start':
      case 'content_delta':
        // 流式增量：只瞬态广播给 UI，不落盘（以最终 assistant_message 为准）
        // blockType 必须始终带上——前端靠它区分 text/thinking
        this.opts.onTransient?.(e.type, {
          blockIndex: e.blockIndex,
          blockType: e.blockType,
          ...(e.type === 'content_delta' ? { delta: e.delta } : {}),
        })
        break
      case 'model_request': {
        if (e.usage?.inputTokens) {
          // 以真实输入 token 作为上下文用量基准（含历史 + 系统 + 工具 schema）
          this.lastInputTokens = e.usage.inputTokens
          this.lastEstimateAtRequest = this.estimateUsedTokens()
        }
        this.enqueueEmit('model_request', {
          model: e.model,
          durationMs: e.durationMs,
          status: e.status,
          usage: e.usage,
          error: e.error,
        })
        if (e.usage?.inputTokens) this.emitContextUsage()
        break
      }
      case 'context_compacted':
        this.enqueueEmit('context_compacted', {
          savedChars: e.savedChars,
          summaryChars: e.summaryChars,
          durationMs: e.durationMs,
        })
        break
    }
  }

  /** 把一次事件发射追加到串行链，保证 seq 顺序与落盘完成 */
  private enqueueEmit(type: MutarkEvent['type'], payload: unknown): void {
    this.emitChain = this.emitChain.then(async () => {
      const event = await this.opts.eventLog.append(type, payload)
      this.opts.onEvent(event)
    })
  }
}
