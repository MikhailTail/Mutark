/**
 * MemberRuntime —— 单个 swarm 成员的一个独立会话（消息 + 串行回合）
 *
 * 与 legacy 子 agent 的区别：
 *   - 不 await 在 leader 工具里；由 SwarmManager 后台调度
 *   - 回合结束自动 park（waiting），由板事件唤醒
 *   - 工具集包含 swarm 通信工具；角色白名单由 toolSpec 过滤
 */

import type { ChatMessage, ContentBlock, ModelClient } from '../proxy/types.js'
import type { Tool } from '../tools/Tool.js'
import type { AgentToolSpec } from '../tools/pool.js'
import { runAgentTurn, type AgentTurnOutcome } from '../loop/AgentStateMachine.js'
import { estimateTokens, compactHistory } from '../context/compact.js'
import type { PermissionMode } from '../permissions/mode.js'
import type { AgentActivityPayload, AgentMessagePayload, SwarmRole } from '../shared/events.js'

export interface MemberRuntimeDeps {
  name: string
  role: SwarmRole
  model: string
  cwd: string
  allTools: Tool<any>[]
  toolSpec: AgentToolSpec
  systemPrompt: string
  initialMessages?: ChatMessage[]
  modelClient: ModelClient
  maxTokens: number
  contextWindow: number
  /** 本成员每回合最大轮数（缺省不限制） */
  maxSteps?: number
  summarize?: (msgs: ChatMessage[]) => Promise<string>
  getSessionProvider?: () => { provider: import('../proxy/provider.js').ProviderConfig; model: string } | undefined
  requestPermission: NonNullable<import('../tools/Tool.js').ToolContext['requestPermission']>
  permissionMode?: PermissionMode
  signal: AbortSignal
  emitAgentMessage: (p: AgentMessagePayload) => void
  emitAgentActivity?: (p: AgentActivityPayload) => void
  onModelRequest?: (p: {
    model: string
    durationMs: number
    status: 'ok' | 'error' | 'interrupted'
    usage?: { inputTokens: number; outputTokens: number; cacheReadTokens?: number; cacheWriteTokens?: number }
    error?: string
  }) => void
}

export interface MemberTurnResult {
  outcome: AgentTurnOutcome
  lastText: string
  quota: boolean
}

const QUOTA_RE = /quota|insufficient_quota|resource_exhausted|429|rate.?limit|capacity/i

export class MemberRuntime {
  messages: ChatMessage[]
  private lastInputTokens = 0
  private lastEstimateAtRequest = 0
  model: string
  permissionMode: PermissionMode
  contextWindow: number

  constructor(private readonly deps: MemberRuntimeDeps) {
    this.messages = deps.initialMessages ? structuredClone(deps.initialMessages) : []
    this.model = deps.model
    this.permissionMode = deps.permissionMode ?? 'default'
    this.contextWindow = deps.contextWindow
  }

  setModel(model: string): void {
    this.model = model
  }

  setPermissionMode(mode: PermissionMode): void {
    this.permissionMode = mode
  }

  setModelClient(client: ModelClient): void {
    this.deps.modelClient = client
  }

  setContextLimit(contextWindow: number): void {
    if (contextWindow > 0) this.contextWindow = contextWindow
  }

  get name(): string {
    return this.deps.name
  }

  get role(): SwarmRole {
    return this.deps.role
  }

  /** 跑一轮：userText 为注入文本（brief/未读/唤醒原因） */
  async run(userText: string): Promise<MemberTurnResult> {
    const { deps } = this
    const agentId = `swarm:${deps.name}`
    this.messages.push({ role: 'user', content: [{ type: 'text', text: userText }] })
    deps.emitAgentMessage({ agentId, kind: 'user', text: userText, scope: 'swarm' })

    let lastText = ''
    let quota = false
    let outcome: AgentTurnOutcome = { kind: 'done' }
    try {
      outcome = await runAgentTurn({
        modelClient: deps.modelClient,
        getSessionProvider: deps.getSessionProvider,
        allTools: deps.allTools,
        toolSpec: deps.toolSpec,
        isSubAgent: true,
        cwd: deps.cwd,
        agentId,
        systemPrompt: deps.systemPrompt,
        model: this.model,
        maxTokens: deps.maxTokens,
        maxSteps: deps.maxSteps,
        getMessages: () => this.messages,
        appendMessages: m => this.messages.push(...m),
        estimateTokens: () => {
          const full = estimateTokens(this.messages)
          if (this.lastInputTokens <= 0) return full
          return Math.max(full, this.lastInputTokens + Math.max(0, full - this.lastEstimateAtRequest))
        },
        compactThreshold: Math.round(this.contextWindow * 0.8),
        compact: deps.summarize
          ? async () => {
              const before = estimateTokens(this.messages)
              const res = await compactHistory(this.messages, deps.summarize!)
              if (!res.changed) return null
              if (estimateTokens(res.messages) >= before) return null
              this.messages.splice(0, this.messages.length, ...res.messages)
              this.lastInputTokens = 0
              this.lastEstimateAtRequest = 0
              const summaryChars =
                res.messages[0]?.content.reduce((n, b) => n + (b.type === 'text' ? b.text.length : 0), 0) ?? 0
              return { savedChars: res.savedChars, summaryChars }
            }
          : undefined,
        requestPermission: req => deps.requestPermission({ ...req, agentId }),
        permissionMode: this.permissionMode,
        getPermissionMode: () => this.permissionMode,
        emit: e => {
          if (e.type === 'status') {
            deps.emitAgentActivity?.({ agentId, kind: 'phase', phase: e.status, scope: 'swarm' })
            if (e.status === 'failed' || e.status === 'interrupted') {
              outcome = { kind: e.status === 'failed' ? 'failed' : 'interrupted', detail: e.detail }
            }
          } else if (e.type === 'content_delta') {
            if (e.blockType === 'text' && e.delta) {
              deps.emitAgentActivity?.({ agentId, kind: 'text_delta', delta: e.delta, scope: 'swarm' })
            } else if (e.blockType === 'thinking' && e.delta) {
              deps.emitAgentActivity?.({ agentId, kind: 'thinking_delta', delta: e.delta, scope: 'swarm' })
            }
          } else if (e.type === 'tool_started') {
            deps.emitAgentActivity?.({
              agentId,
              kind: 'tool_started',
              toolUseId: e.toolUseId,
              startedAt: e.startedAt,
              input: e.updatedInput,
              scope: 'swarm',
            })
          } else if (e.type === 'tool_preview') {
            deps.emitAgentActivity?.({
              agentId,
              kind: 'tool_preview',
              toolUseId: e.toolUseId,
              preview: e.snapshot,
              scope: 'swarm',
            })
          } else if (e.type === 'assistant_message') {
            // 本条 assistant 消息的文本作为最终结论（最后一条覆盖）
            for (const block of e.message.content as ContentBlock[]) {
              if (block.type === 'text' && block.text) {
                lastText = block.text
                deps.emitAgentMessage({ agentId, kind: 'assistant_text', text: block.text, scope: 'swarm' })
              } else if (block.type === 'tool_use') {
                deps.emitAgentMessage({
                  agentId,
                  kind: 'tool_call',
                  toolName: block.name,
                  toolUseId: block.id,
                  input: block.input as Record<string, unknown>,
                  text: JSON.stringify(block.input).slice(0, 200),
                  scope: 'swarm',
                })
              }
            }
          } else if (e.type === 'tool_result') {
            deps.emitAgentMessage({
              agentId,
              kind: 'tool_result',
              toolUseId: e.toolUseId,
              text: e.content,
              isError: e.isError,
              scope: 'swarm',
            })
          } else if (e.type === 'model_request') {
            if (e.usage?.inputTokens) {
              this.lastInputTokens = e.usage.inputTokens
              this.lastEstimateAtRequest = estimateTokens(this.messages)
            }
            if (e.status === 'error' && e.error && QUOTA_RE.test(e.error)) quota = true
            deps.onModelRequest?.({
              model: e.model,
              durationMs: e.durationMs,
              status: e.status,
              usage: e.usage,
              error: e.error,
            })
          }
        },
        signal: deps.signal,
      })
      if (outcome.kind === 'idle' || outcome.kind === 'done') {
        // terminal 工具会覆盖 outcome（含 terminal 标记）
      } else if (!quota && outcome.kind === 'failed' && outcome.detail && QUOTA_RE.test(outcome.detail)) {
        quota = true
      }
    } catch (err) {
      const msg = (err as Error).message
      if (QUOTA_RE.test(msg)) quota = true
      outcome = { kind: 'failed', detail: msg }
    }
    return { outcome, lastText, quota }
  }
}
