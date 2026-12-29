/**
 * Agent loop 状态机 —— 自研核心
 *
 * 一次 agent 回合的生命周期：
 *   idle → building_context → model_streaming → dispatching_tools → (回到 model_streaming)
 *                                            ↘ awaiting_permission（写工具前）
 *                                            ↘ compacting（上下文压力大时）
 *   终态：done | failed | interrupted
 *
 * 设计要点：
 *   - 以 async generator 形式流式产出事件（参考 cc-haha query.ts 的生成器式状态机）
 *   - 每进入一个新状态就 emit 一个 status 事件，便于 UI 实时显示
 *   - 工具执行委托给 orchestrator（只读并行/写入串行）
 *   - 权限检查通过 ToolContext.requestPermission 注入，等待用户响应时状态切到 awaiting_permission
 *   - 上下文压缩由 compact.ts 提供，超过阈值时进入 compacting
 *
 * 注意：状态机只负责"编排一次回合"，不负责持久化与 WS 传输；这些由外层
 * SessionRunner / Server 处理（见 server/）。
 */

import { z } from 'zod'
import type { ChatMessage, ContentBlock, ModelClient, ModelRequest } from '../proxy/types.js'
import type { Tool, ToolContext } from '../tools/Tool.js'
import { orchestrateTools, type ToolCall } from '../tools/orchestrator.js'
import { resolveToolPool, type AgentToolSpec } from '../tools/pool.js'
import type { RunStatus } from '../shared/events.js'
import { isAbsolute, resolve } from 'node:path'
import { decidePermission, type PermissionMode } from '../permissions/mode.js'
import { findMatchingRule, loadPermissionRules } from '../permissions/rulesStore.js'
import { checkSensitivePathReal } from '../permissions/sensitivePaths.js'
import { analyzeShellCommand } from '../permissions/shellAnalyzer.js'

export interface AgentLoopDeps {
  beforeModelRequest?: () => void
  modelClient: ModelClient
  /** 动态读取模型客户端（跨供应商热切换后同回合下一步即可生效） */
  getModelClient?: () => ModelClient
  allTools: Tool<any>[]
  /** agent 的工具规格（决定工具池） */
  toolSpec: AgentToolSpec
  isSubAgent: boolean
  cwd: string
  /** 额外允许访问的根目录（放宽工具默认只限 cwd 的约束；见 ToolContext.allowedRoots） */
  allowedRoots?: string[]
  agentId: string
  systemPrompt: string
  /** 动态读取系统提示（热切换模型/技能后同回合下一步即可生效） */
  getSystemPrompt?: () => string
  model: string
  /** 动态读取当前模型名（热切换模型后同回合下一步即可生效） */
  getModel?: () => string
  maxTokens: number
  /** 访问/写入内部消息历史的方式（由外层持有，状态机读取并追加） */
  getMessages: () => ChatMessage[]
  appendMessages: (msgs: ChatMessage[]) => void
  /** 估算当前 token 数，用于压缩阈值判断 */
  estimateTokens: () => number
  /** 执行压缩，返回压缩结果（未压缩/失败返回 null；成功返回统计） */
  compact?: () => Promise<{ savedChars: number; summaryChars: number } | null>
  /** 等待用户权限响应 */
  requestPermission: NonNullable<ToolContext['requestPermission']>
  /** 向用户提问并等待回答（AskUserQuestion 用） */
  askUser?: NonNullable<ToolContext['askUser']>
  /** 提交计划待审批（计划模式用） */
  requestPlanApproval?: NonNullable<ToolContext['requestPlanApproval']>
  /** 待办清单更新（TodoWrite 用） */
  emitTodo?: NonNullable<ToolContext['emitTodo']>
  /** 读取当前会话的供应商与模型（供 WebSearch / WebFetch 调用模型原生搜索与抓取） */
  getSessionProvider?: ToolContext['getSessionProvider']
  /** 文件写入前检查点回调（供「撤销到此处」回滚文件改动） */
  onBeforeFileWrite?: ToolContext['onBeforeFileWrite']
  /** 执行权限模式（照搬 cc-haha），默认 default */
  permissionMode?: PermissionMode
  /** 实时读取权限模式（批准计划后同回合内即可生效）；优先于 permissionMode */
  getPermissionMode?: () => PermissionMode
  /** 本会话临时放行的细粒度权限规则（如 "Bash(bun test:*)"） */
  getSessionAllowRules?: () => ReadonlySet<string>
  /** 事件接收器 */
  emit: (event: AgentLoopEvent) => void
  /** 信号：外部中断 */
  signal: AbortSignal
  /** 压缩阈值（token），默认 40k */
  compactThreshold?: number
  /** 本回合最大迭代步数；缺省读 MUTARK_MAX_STEPS，0/未设置表示不限制 */
  maxSteps?: number
  /** 推理强度挡位 0..4（当前模型支持时生效） */
  reasoning?: number
  /** 动态读取推理强度挡位 */
  getReasoning?: () => number | undefined
}

export type AgentLoopEvent =
  | { type: 'status'; status: RunStatus; detail?: string }
  | { type: 'assistant_message'; message: ChatMessage }
  | { type: 'tool_started'; toolUseId: string; startedAt: number; updatedInput?: Record<string, unknown> }
  | { type: 'tool_preview'; toolUseId: string; snapshot: string }
  | ({ type: 'tool_result'; name: string } & import('../shared/events.js').ToolResultPayload)
  | {
      type: 'model_request'
      model: string
      durationMs: number
      status: 'ok' | 'error' | 'interrupted'
      usage?: { inputTokens: number; outputTokens: number; cacheReadTokens?: number; cacheWriteTokens?: number }
      error?: string
    }
  | { type: 'context_compacted'; savedChars: number; summaryChars: number; durationMs: number }
  /** 流式增量（仅供实时 UI，不落盘；以随后的 assistant_message 为准） */
  | { type: 'content_start'; blockIndex: number; blockType: 'text' | 'thinking' | 'tool_use' }
  | { type: 'content_delta'; blockIndex: number; blockType: 'text' | 'thinking'; delta: string }

/**
 * 一次回合的最大迭代步数（每步 = 一次模型请求 + 一批工具调用）。
 *
 * 默认**不限制**（0 / 未设置 = Infinity），大任务不会被 50 步截断；
 * 如需防止模型死循环，可设置环境变量 MUTARK_MAX_STEPS（例如 500），
 * 或通过 AgentLoopDeps.maxSteps 覆盖（0 表示不限制）。
 */
export function resolveMaxSteps(explicit?: number): number {
  const raw = explicit ?? Number(process.env.MUTARK_MAX_STEPS ?? 0)
  if (!Number.isFinite(raw) || raw <= 0) return Number.POSITIVE_INFINITY
  return Math.floor(raw)
}

/** 回合终态（terminal 为工具主动结束回合的标记，如 swarm_wait park） */
export interface AgentTurnOutcome {
  kind: 'done' | 'idle' | 'failed' | 'interrupted'
  detail?: string
  terminal?: { kind: 'wait' | 'stop'; since?: number; reason?: string }
}

/**
 * 跑一次完整回合（用户发一条消息 → assistant 可能多次调用工具 → 直到无工具调用）
 *
 * 返回回合终态；terminal 结果会让回合在工具批结束后立即停止（不再请求模型）。
 */
/**
 * 修复历史消息里的「悬空 tool_use」：Anthropic 要求每条 assistant 的 tool_use
 * 必须在其后紧跟对应的 tool_result（同一轮的两个 tool_use 要在同一条 user 消息里）。
 * 中断 / 崩溃 / restore 可能留下悬空 tool_use，直接发给 API 会 400。
 *
 * 本函数扫描全量消息，为每个没有对应 tool_result 的 tool_use 补一条中断结果
 * （追加到紧随其后的 user 消息里；若下一条不是 user，则新建一条）。
 * 返回**新数组**，不修改入参。
 */
export function sanitizeToolPairs(messages: ChatMessage[]): ChatMessage[] {
  const paired: ChatMessage[] = []
  let activeToolIds = new Set<string>()

  for (let i = 0; i < messages.length; i++) {
    const m = messages[i]!
    if (m.role === 'assistant') {
      paired.push(m)
      const toolUses = m.content.filter(
        (b): b is Extract<ContentBlock, { type: 'tool_use' }> => b.type === 'tool_use',
      )
      if (toolUses.length === 0) {
        activeToolIds = new Set()
        continue
      }
      const next = messages[i + 1]
      const answered = new Set<string>()
      const validIds = new Set(toolUses.map(tu => tu.id))
      if (next && next.role === 'user') {
        for (const b of next.content) {
          if (b.type === 'tool_result' && validIds.has(b.tool_use_id)) answered.add(b.tool_use_id)
        }
      }
      const missing = toolUses.filter(tu => !answered.has(tu.id))
      if (missing.length > 0) {
        const synthetic: ContentBlock[] = missing.map(tu => ({
          type: 'tool_result' as const,
          tool_use_id: tu.id,
          content: '会话在工具执行中被中断（未产生结果）',
          is_error: true,
        }))
        if (next && next.role === 'user') {
          const keptNext = next.content.filter(b => b.type !== 'tool_result' || validIds.has(b.tool_use_id))
          paired.push({ role: 'user', content: [...synthetic, ...keptNext] })
          i++ // 已消费 next
        } else {
          paired.push({ role: 'user', content: synthetic })
        }
        activeToolIds = new Set()
      } else {
        activeToolIds = validIds
      }
      continue
    }

    // user 消息：剥离任何无法匹配紧前 assistant tool_use 的孤立 tool_result（防止 OpenAI/DeepSeek 400）
    const cleanedContent: ContentBlock[] = []
    for (const b of m.content) {
      if (b.type === 'tool_result') {
        if (activeToolIds.has(b.tool_use_id)) {
          cleanedContent.push(b)
        }
      } else {
        cleanedContent.push(b)
      }
    }
    activeToolIds = new Set()
    if (cleanedContent.length > 0) {
      paired.push({ role: 'user', content: cleanedContent })
    }
  }

  // 合并连续的纯 user 消息（不含 tool_result），避免部分 OpenAI 兼容端点拒绝连续同角色消息
  const out: ChatMessage[] = []
  for (const m of paired) {
    const prev = out[out.length - 1]
    if (
      prev &&
      prev.role === 'user' &&
      m.role === 'user' &&
      !prev.content.some(b => b.type === 'tool_result') &&
      !m.content.some(b => b.type === 'tool_result')
    ) {
      prev.content = [...prev.content, ...m.content]
    } else {
      out.push({ role: m.role, content: [...m.content] })
    }
  }
  return out
}

export async function runAgentTurn(deps: AgentLoopDeps): Promise<AgentTurnOutcome> {
  const emitStatus = (status: RunStatus, detail?: string) =>
    deps.emit({ type: 'status', status, detail })

  const toolPool = resolveToolPool(deps.allTools, deps.toolSpec, deps.isSubAgent)
  const toolSchemas = toolPool.map(t => ({
    name: t.name,
    description: t.description,
    inputSchema: zodToJsonSchema(t),
  }))

  const compactThreshold = deps.compactThreshold ?? 40_000
  const maxSteps = resolveMaxSteps(deps.maxSteps)
  const COMPACT_COOLDOWN_STEPS = 4
  let lastCompactedStep = -Infinity

  // 判断初始状态
  emitStatus('building_context')

  for (let step = 0; step < maxSteps; step++) {
    if (deps.signal.aborted) {
      emitStatus('interrupted')
      return { kind: 'interrupted' }
    }

    deps.beforeModelRequest?.()
    // --- 压缩检查（仅在成功压缩后进入冷却，避免单次未压缩或超时永久锁死长回合） ---
    if (
      deps.compact &&
      step - lastCompactedStep >= COMPACT_COOLDOWN_STEPS &&
      deps.estimateTokens() > compactThreshold
    ) {
      emitStatus('compacting')
      const startTs = Date.now()
      const res = await deps.compact().catch(() => null)
      if (deps.signal.aborted) {
        emitStatus('interrupted')
        return { kind: 'interrupted' }
      }
      deps.beforeModelRequest?.()
      if (res) {
        lastCompactedStep = step
        deps.emit({ type: 'context_compacted', savedChars: res.savedChars, summaryChars: res.summaryChars, durationMs: Date.now() - startTs })
      }
      // 压缩失败不致命，继续
    }

    // --- 调模型（每步动态解析 model / client / systemPrompt，确保对话内热切换立即生效） ---
    emitStatus('model_streaming')
    const assistantBlocks: ContentBlock[] = []
    const toolCalls: ToolCall[] = []

    const activeModel = deps.getModel ? deps.getModel() : deps.model
    const activeSystemPrompt = deps.getSystemPrompt ? deps.getSystemPrompt() : deps.systemPrompt
    const activeModelClient = deps.getModelClient ? deps.getModelClient() : deps.modelClient
    const activeReasoning = deps.getReasoning ? deps.getReasoning() : deps.reasoning

    const req: ModelRequest = {
      model: activeModel,
      system: activeSystemPrompt,
      messages: sanitizeToolPairs(deps.getMessages()),
      tools: toolSchemas,
      maxTokens: deps.maxTokens,
      ...(activeReasoning != null ? { reasoning: activeReasoning } : {}),
      signal: deps.signal,
    }

    const reqStart = Date.now()
    let reqUsage: { inputTokens: number; outputTokens: number; cacheReadTokens?: number; cacheWriteTokens?: number } | undefined
    // 记录已发过 content_start 的块，避免重复
    const startedBlocks = new Set<string>()
    const ensureStart = (blockIndex: number, blockType: 'text' | 'thinking' | 'tool_use') => {
      const k = `${blockIndex}`
      if (!startedBlocks.has(k)) {
        startedBlocks.add(k)
        deps.emit({ type: 'content_start', blockIndex, blockType })
      }
    }
    try {
      for await (const ev of activeModelClient.stream(req)) {
        switch (ev.type) {
          case 'text_delta':
            ensureStart(ev.blockIndex, 'text')
            appendTextDelta(assistantBlocks, ev.blockIndex, ev.delta)
            deps.emit({ type: 'content_delta', blockIndex: ev.blockIndex, blockType: 'text', delta: ev.delta })
            break
          case 'thinking_delta':
            ensureStart(ev.blockIndex, 'thinking')
            appendThinkingDelta(assistantBlocks, ev.blockIndex, ev.delta)
            deps.emit({ type: 'content_delta', blockIndex: ev.blockIndex, blockType: 'thinking', delta: ev.delta })
            break
          case 'tool_use_complete': {
            assistantBlocks[ev.blockIndex] = {
              type: 'tool_use',
              id: ev.id,
              name: ev.name,
              input: ev.input,
            }
            toolCalls.push({ toolUseId: ev.id, name: ev.name, input: ev.input })
            break
          }
          case 'signature_delta': {
            const b = assistantBlocks[ev.blockIndex]
            if (b && b.type === 'thinking') b.signature = (b.signature ?? '') + ev.signature
            break
          }
          case 'redacted_thinking': {
            assistantBlocks[ev.blockIndex] = { type: 'redacted_thinking', data: ev.data }
            break
          }
          case 'message_complete':
            reqUsage = ev.usage
            break
        }
      }
      deps.emit({
        type: 'model_request',
        model: activeModel,
        durationMs: Date.now() - reqStart,
        status: 'ok',
        usage: reqUsage,
      })
    } catch (err) {
      // 用户主动中止时 signal 已 abort，不应报 failed
      if (deps.signal.aborted) {
        deps.emit({
          type: 'model_request',
          model: activeModel,
          durationMs: Date.now() - reqStart,
          status: 'interrupted',
        })
        emitStatus('interrupted')
        return { kind: 'interrupted' }
      }
      const msg = err instanceof Error ? err.message : String(err)
      deps.emit({
        type: 'model_request',
        model: activeModel,
        durationMs: Date.now() - reqStart,
        status: 'error',
        error: msg,
      })
      emitStatus('failed', msg)
      return { kind: 'failed', detail: msg }
    }

    // 记录 assistant 消息（压缩掉稀疏数组中的空槽）
    const compactedBlocks = assistantBlocks.filter((b): b is ContentBlock => Boolean(b))
    const assistantMsg: ChatMessage = { role: 'assistant', content: compactedBlocks }
    deps.appendMessages([assistantMsg])
    deps.emit({ type: 'assistant_message', message: assistantMsg })

    // 无工具调用 → 回合结束
    if (toolCalls.length === 0) {
      emitStatus('done')
      return { kind: 'done' }
    }

    // --- 权限检查 + 工具执行 ---
    // 写/shell 工具先请求权限；只读工具直接放行
    const toolMap = new Map(toolPool.map(t => [t.name, t]))
    const approvedCalls: ToolCall[] = []
    const toolResults: ContentBlock[] = []

    for (const call of toolCalls) {
      const tool = toolMap.get(call.name)
      if (!tool || deps.signal.aborted) {
        const content = deps.signal.aborted ? '已中止' : `未知工具: ${call.name}`
        toolResults.push({ type: 'tool_result', tool_use_id: call.toolUseId, content, is_error: true })
        deps.emit({ type: 'tool_result', toolUseId: call.toolUseId, name: call.name, content, isError: true, outcome: deps.signal.aborted ? 'cancelled' : 'invalid' })
        continue
      }

      // 在权限裁定与 tool.displayName 之前先校验参数合法性，避免截断 JSON / null / 缺字段引发 TypeError 崩溃或无效审批弹窗
      const rawInput = call.input
      if (!rawInput || typeof rawInput !== 'object' || Array.isArray(rawInput)) {
        const content = `工具 ${call.name} 参数必须是 JSON 对象`
        toolResults.push({ type: 'tool_result', tool_use_id: call.toolUseId, content, is_error: true })
        deps.emit({ type: 'tool_result', toolUseId: call.toolUseId, name: call.name, content, isError: true, outcome: 'invalid' })
        continue
      }
      if ((rawInput as Record<string, unknown>).__parseError === true) {
        const detail = typeof (rawInput as Record<string, unknown>).__raw === 'string'
          ? `（原始内容片段：${String((rawInput as Record<string, unknown>).__raw).slice(0, 120)}）`
          : ''
        const content = `工具 ${call.name} 的 JSON 参数不完整或解析失败${detail}，请重新生成完整参数。`
        toolResults.push({ type: 'tool_result', tool_use_id: call.toolUseId, content, is_error: true })
        deps.emit({ type: 'tool_result', toolUseId: call.toolUseId, name: call.name, content, isError: true, outcome: 'invalid' })
        continue
      }
      if (tool.inputSchema && typeof tool.inputSchema.safeParse === 'function') {
        const parsed = tool.inputSchema.safeParse(rawInput)
        if (!parsed.success) {
          const content = `参数校验失败: ${parsed.error.issues.map(i => `${i.path.join('.')}: ${i.message}`).join('; ')}`
          toolResults.push({ type: 'tool_result', tool_use_id: call.toolUseId, content, is_error: true })
          deps.emit({ type: 'tool_result', toolUseId: call.toolUseId, name: call.name, content, isError: true, outcome: 'invalid' })
          continue
        }
      }

      // 按权限模式 + 细粒度持久化规则 + 敏感路径硬保护 + PowerShell 深度分析综合裁定
      const currentMode = deps.getPermissionMode ? deps.getPermissionMode() : deps.permissionMode ?? 'default'
      const rules = loadPermissionRules()
      const rawCommand = call.name === 'Bash' && typeof (call.input as { command?: unknown }).command === 'string'
        ? (call.input as { command: string }).command
        : undefined
      const rawFilePath =
        (call.name === 'Read' || call.name === 'Write' || call.name === 'Edit' || call.name === 'Grep') &&
        typeof (call.input as { path?: unknown }).path === 'string'
          ? (call.input as { path: string }).path
          : undefined

      let hardDenyReason: string | undefined
      let risky = false
      let riskLevel: 'normal' | 'high' = 'normal'
      let riskReason: string | undefined
      let safeReadOnlyShell = false
      let suggestedRule: string | undefined

      if (rawCommand !== undefined) {
        const analysis = analyzeShellCommand(rawCommand, deps.cwd, {
          allowlist: rules.sensitivePathAllowlist,
          protectSensitivePaths: rules.protectSensitivePaths,
        })
        if (analysis.hardDenyReason) hardDenyReason = analysis.hardDenyReason
        risky = analysis.riskyReasons.length > 0
        riskLevel = analysis.riskLevel
        riskReason = analysis.riskyReasons[0]
        safeReadOnlyShell = rules.autoAllowSafeReadOnlyBash && analysis.isSafeReadOnly
        suggestedRule = analysis.suggestedRule ?? undefined
      } else if (rawFilePath) {
        const abs = isAbsolute(rawFilePath) ? resolve(rawFilePath) : resolve(deps.cwd, rawFilePath)
        const access: 'read' | 'write' = call.name === 'Write' || call.name === 'Edit' ? 'write' : 'read'
        const sens = await checkSensitivePathReal(abs, {
          access,
          allowlist: rules.sensitivePathAllowlist,
          protectSensitivePaths: rules.protectSensitivePaths,
        })
        if (sens.kind !== 'ok') hardDenyReason = sens.reason
      }

      const matchInput = {
        toolName: call.name,
        command: rawCommand,
        filePath: rawFilePath,
        cwd: deps.cwd,
      }
      const denyRule = findMatchingRule(rules.deny, matchInput)
      const askRule = !denyRule ? findMatchingRule(rules.ask, matchInput) : null
      const allowRule =
        !denyRule && !askRule
          ? (findMatchingRule(rules.allow, matchInput) ??
            (deps.getSessionAllowRules ? findMatchingRule(deps.getSessionAllowRules(), matchInput) : null))
          : null
      const matchedRule = denyRule
        ? ({ kind: 'deny', rule: denyRule } as const)
        : askRule
          ? ({ kind: 'ask', rule: askRule } as const)
          : allowRule
            ? ({ kind: 'allow', rule: allowRule } as const)
            : null

      const decision = decidePermission(currentMode, {
        name: call.name,
        isReadOnly: tool.isReadOnly,
        category: tool.category,
        risky,
        riskReason,
        hardDenyReason,
        safeReadOnlyShell,
        matchedRule,
      })

      if (decision.kind === 'deny') {
        toolResults.push({
          type: 'tool_result',
          tool_use_id: call.toolUseId,
          content: decision.reason,
          is_error: true,
        })
        deps.emit({ type: 'tool_result', toolUseId: call.toolUseId, name: call.name, content: decision.reason, isError: true, outcome: 'denied' })
        continue
      }

      if (decision.kind === 'ask') {
        emitStatus('awaiting_permission')
        let display = `${call.name}`
        if (tool.displayName) {
          try {
            display = tool.displayName(call.input as never)
          } catch {
            display = `${call.name}`
          }
        }
        const resp = await deps.requestPermission({
          toolName: call.name,
          toolUseId: call.toolUseId,
          displayName: display,
          input: call.input,
          ...(riskLevel === 'high' ? { riskLevel } : {}),
          ...(riskReason ? { riskReason } : {}),
          ...(suggestedRule ? { suggestedRule } : {}),
        })
        if (!resp.allowed) {
          toolResults.push({
            type: 'tool_result',
            tool_use_id: call.toolUseId,
            content: resp.denyMessage ?? '用户拒绝了该操作',
            is_error: true,
          })
          deps.emit({
            type: 'tool_result',
            toolUseId: call.toolUseId,
            name: call.name,
            content: resp.denyMessage ?? '用户拒绝了该操作',
            isError: true,
            outcome: deps.signal.aborted ? 'cancelled' : 'denied',
          })
          continue
        }
        if (resp.updatedInput) call.input = resp.updatedInput
        approvedCalls.push({ ...call, alreadyApproved: true })
        continue
      }
      approvedCalls.push(call)
    }

    if (!deps.signal.aborted) emitStatus('dispatching_tools')
    const outcomes = await orchestrateTools(approvedCalls, toolPool, {
      cwd: deps.cwd,
      allowedRoots: deps.allowedRoots,
      permissionMode: deps.getPermissionMode ? deps.getPermissionMode() : deps.permissionMode ?? 'default',
      agentId: deps.agentId,
      signal: deps.signal,
      requestPermission: deps.requestPermission,
      askUser: deps.askUser,
      requestPlanApproval: deps.requestPlanApproval,
      emitTodo: deps.emitTodo,
      getSessionProvider: deps.getSessionProvider,
      onBeforeFileWrite: deps.onBeforeFileWrite,
    }, {
      onStart: (call, startedAt) => deps.emit({ type: 'tool_started', toolUseId: call.toolUseId, startedAt, updatedInput: call.input }),
      onPreview: (toolUseId, snapshot) => deps.emit({ type: 'tool_preview', toolUseId, snapshot }),
      onFinish: (o, timing) => deps.emit({
        type: 'tool_result', toolUseId: o.toolUseId, name: o.name,
        content: o.result.content, isError: o.result.isError, ...timing,
        ...(o.result.images && o.result.images.length > 0 ? { images: o.result.images } : {}),
        ...(o.result.mcpMeta ? { mcpMeta: o.result.mcpMeta } : {}),
        outcome: deps.signal.aborted ? 'cancelled' : !timing ? 'invalid' : o.result.isError ? 'error' : 'success',
      }),
    })

    for (const o of outcomes) {
      toolResults.push({
        type: 'tool_result',
        tool_use_id: o.toolUseId,
        content: o.result.content,
        is_error: o.result.isError,
      })
    }

    // 工具结果作为 user 消息喂回模型
    const callOrder = new Map(toolCalls.map((call, index) => [call.toolUseId, index]))
    toolResults.sort((a, b) => (a.type === 'tool_result' ? callOrder.get(a.tool_use_id) ?? 0 : 0) - (b.type === 'tool_result' ? callOrder.get(b.tool_use_id) ?? 0 : 0))
    deps.appendMessages([{ role: 'user', content: toolResults }])

    // 工具附带图片（AskUserQuestion 的图片回答 / ComputerUse・BrowserUse 截图）：作为紧随其后的 user 消息注入。
    const hasAskImages = outcomes.some(o => o.name === 'AskUserQuestion' && (o.result.images?.length ?? 0) > 0)
    const toolImages = outcomes.flatMap(o => o.result.images ?? [])
    if (toolImages.length > 0) {
      const blocks: ContentBlock[] = [
        { type: 'text', text: hasAskImages ? '用户随上面的回答上传了以下图片：' : '上面的工具执行返回了以下截图：' },
        ...toolImages.map(img => ({
          type: 'image' as const,
          source: { type: 'base64' as const, media_type: img.mediaType, data: img.data },
        })),
      ]
      deps.appendMessages([{ role: 'user', content: blocks }])
    }

    // --- 终局工具（terminal）检查 ---
    // 先按协议完整回填本批全部 tool_result，再决定是否提前结束回合。
    // swarm_wait 无新帖时返回 terminal:wait，成员进入等待（park），不再请求模型。
    const terminal = outcomes.find(o => o.result.terminal)?.result.terminal
    if (terminal) {
      emitStatus(terminal.kind === 'wait' ? 'idle' : 'done', terminal.reason)
      return { kind: terminal.kind === 'wait' ? 'idle' : 'done', terminal }
    }
  }

  // 仅当显式设置了有限上限时才会到达这里。对齐 cc-haha 的 maxTurns 语义：
  // 达到轮数上限是“安全停止”，不是失败——保留已完成的结果，用户可继续发消息让模型接着做。
  emitStatus('done', `已达到本回合最大轮数 ${maxSteps}，已安全停止；发送新消息可继续`)
  return { kind: 'done', detail: `已达到本回合最大轮数 ${maxSteps}` }
}

// ---------------------------------------------------------------------------
// 辅助：把流式增量拼进 assistant 块
// ---------------------------------------------------------------------------

function appendTextDelta(blocks: ContentBlock[], idx: number, delta: string): void {
  let block = blocks[idx]
  if (!block || block.type !== 'text') {
    block = { type: 'text', text: '' }
    blocks[idx] = block
  }
  block.text += delta
}

function appendThinkingDelta(blocks: ContentBlock[], idx: number, delta: string): void {
  let block = blocks[idx]
  if (!block || block.type !== 'thinking') {
    block = { type: 'thinking', thinking: '' }
    blocks[idx] = block
  }
  block.thinking += delta
}

function zodToJsonSchema(tool: Tool<any>): Record<string, unknown> {
  if (tool.jsonSchema) return tool.jsonSchema
  // zod v4 内置 toJSONSchema
  try {
    return z.toJSONSchema(tool.inputSchema) as Record<string, unknown>
  } catch {
    return { type: 'object', additionalProperties: true }
  }
}
