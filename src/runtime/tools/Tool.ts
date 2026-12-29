/**
 * 工具协议 —— 自研 Tool 接口
 *
 * 参考 cc-haha src/Tool.ts 的声明式设计，但去掉与 AppState/ToolUseContext 的绑定，
 * 只保留执行所需的最小契约，便于在自研 runtime 上复用。
 *
 * 工具通过 zod schema 声明输入，runtime 负责：
 *   - 用 schema 校验模型给出的 input
 *   - 按 isReadOnly / isConcurrencySafe 决定调度（见 orchestrator.ts）
 *   - 写类工具在执行前走权限检查
 */

import type { z } from 'zod'

export type ToolCategory = 'read' | 'write' | 'shell'

/** 工具执行上下文：只暴露工具真正需要的东西 */
export interface ToolContext {
  toolUseId?: string
  /** 本次调用已在调度层通过用户显式审批（避免 ComputerUse/BrowserUse 等工具二次重复弹窗） */
  alreadyApproved?: boolean
  previewOutput?: (snapshot: string) => void
  /** 当前 agent 的工作目录（worktree 隔离时为 worktree 路径） */
  cwd: string
  /**
   * 额外允许访问的根目录（来自设置/环境变量，用于放宽默认只允许 cwd 的约束）。
   * 缺省时工具只能访问 cwd；配置后 Read/Write/Edit/Grep 可访问这些根目录下的路径。
   */
  allowedRoots?: string[]
  /** 当前会话权限模式；bypassPermissions 时允许 Read/Write/Edit 跨工作目录访问 */
  permissionMode?: 'default' | 'plan' | 'acceptEdits' | 'bypassPermissions' | 'dontAsk'
  agentId: string
  signal: AbortSignal
  /** 可选的权限请求回调（由 runtime 注入） */
  requestPermission?: (req: {
    toolName: string
    toolUseId?: string
    displayName: string
    input: Record<string, unknown>
    /** 发起请求的 agent（子 agent 冒泡审批时用于标明是谁） */
    agentId?: string
    riskLevel?: 'normal' | 'high'
    riskReason?: string
    suggestedRule?: string
  }) => Promise<{ allowed: boolean; updatedInput?: Record<string, unknown>; denyMessage?: string }>
  /**
   * 向用户提问并等待回答（AskUserQuestion 用）。
   * 返回每个问题的用户选择（可能是选项 label 或自定义文本）。
   */
  askUser?: (req: {
    questions: Array<{ question: string; header?: string; options?: Array<{ label: string; description?: string }>; multiSelect?: boolean }>
  }) => Promise<{
    answers: Array<{ question: string; answer: string }>
    cancelled?: boolean
    /** 用户随回答上传的图片（base64，已校验 image/*） */
    images?: Array<{ name?: string; mediaType: string; data: string }>
  }>
  /** 提交计划给用户审批（计划模式用），返回是否批准及反馈 */
  requestPlanApproval?: (plan: string) => Promise<{ approved: boolean; feedback?: string }>
  /** 待办清单更新回调（TodoWrite 用）：把最新 todos 推给 UI 活动面板 */
  emitTodo?: (todos: Array<{ id: string; content: string; status: 'pending' | 'in_progress' | 'completed'; priority: 'high' | 'medium' | 'low' }>) => void
  /** 读取当前会话活跃的供应商配置与模型（供 WebSearch / WebFetch 优先调用模型原生搜索/抓取能力） */
  getSessionProvider?: () => { provider: import('../proxy/provider.js').ProviderConfig; model: string } | undefined
  /** 文件写入前检查点回调（Write / Edit 执行落盘前捕获原文件内容，支撑「撤销到此处」） */
  onBeforeFileWrite?: (absPath: string) => Promise<void> | void
}

export interface ToolResult {
  content: string
  isError: boolean
  /**
   * 终局标记：该工具结果会让当前回合提前结束（不再请求模型）。
   * - wait：成员进入等待（park），状态机 emit 'idle'
   * - stop：正常结束本回合（emit 'done'）
   * 典型用法：swarm_wait 在板上暂无新消息时返回 terminal=wait。
   */
  terminal?: { kind: 'wait' | 'stop'; since?: number; reason?: string }
  /**
   * 工具结果附带的图片（base64）。回合会把它们作为后续 user 消息注入模型，
   * 目前仅 AskUserQuestion 的图片回答使用。
   */
  images?: Array<{ name?: string; mediaType: string; data: string }>
  /** MCP App 元信息（如 _meta.ui.resourceUri 与 structuredContent，用于对话内嵌 UI 渲染） */
  mcpMeta?: {
    _meta?: Record<string, unknown>
    structuredContent?: Record<string, unknown>
  }
}

export interface Tool<TInput = unknown> {
  name: string
  description: string
  inputSchema: z.ZodType<TInput>
  /** 可选：原始 JSON Schema（如 MCP 工具直接透传，跳过 zod.toJSONSchema 转换） */
  jsonSchema?: Record<string, unknown>
  category: ToolCategory
  /**
   * 只读工具可并行执行；写工具作为栅栏串行。
   * shell 类默认独占，不可与其他工具并发。
   */
  isReadOnly: boolean
  /** 是否允许与其他只读工具并发（默认 = isReadOnly） */
  isConcurrencySafe?: boolean
  /**
   * 栅栏工具：即使标记只读，也绝不与其他调用并入同一并发批次，必须独占串行执行。
   * 用于有副作用的"只读"工具（如派发 agent、提交计划审批）——它们会改变全局状态。
   */
  isFence?: boolean
  /**
   * 终局工具：其结果可能带 terminal 标记来提前结束回合。
   * 标记为终局时会强制独占串行（同 isFence），避免与其它工具并发时语义不清。
   */
  isTerminal?: boolean
  /** 面向用户的展示名，权限审批时使用，如 "Write src/foo.ts" */
  displayName?: (input: TInput) => string
  /** 执行工具。抛出异常会被 runtime 捕获为 isError=true 的结果 */
  execute: (input: TInput, ctx: ToolContext) => Promise<ToolResult | string>
}

/** 帮助函数：把 execute 返回值统一成 ToolResult */
export function normalizeToolResult(r: ToolResult | string): ToolResult {
  return typeof r === 'string' ? { content: r, isError: false } : r
}
