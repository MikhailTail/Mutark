/**
 * 内置 Agent 定义类型（迁移自 cc-haha src/tools/AgentTool/*）
 *
 * 6 个内置 agent 默认全部生效；每个 agent 的 systemPrompt 逐字来自 cc-haha。
 * 工具过滤：只应用 disallowedTools 黑名单（用户确认），不使用 tools 白名单。
 * 模型：默认继承会话模型；设置页可覆盖（~/.mutark/agent-settings.json）。
 */

export type AgentSource = 'built-in'

export interface BuiltInAgentDefinition {
  /** 与 cc-haha agentType 一致（如 general-purpose / Explore） */
  agentType: string
  /** 何时使用（同时写入 Agent 工具描述） */
  whenToUse: string
  /** 完整系统提示（cc-haha 原文，已把工具名插值展开为字面量） */
  systemPrompt: string
  /** cc-haha 声明的默认模型，仅用于设置页展示（'inherit' | 'sonnet' | 'haiku'） */
  builtinDefaultModel: string
  /** 黑名单（只过滤实际存在的工具，不存在的名字无副作用） */
  disallowedTools?: string[]
  /** 展示色（cc-haha 的 color） */
  color?: string
  /** cc-haha 标记为后台执行；Mutark 无异步通道，仅保留元数据 */
  background?: boolean
  /** 只读 agent：不分配 worktree */
  readOnly?: boolean
  /** 子 agent 权限模式覆盖（guide 用 dontAsk） */
  permissionMode?: 'default' | 'plan' | 'acceptEdits' | 'bypassPermissions' | 'dontAsk'
  source: AgentSource
}

/** ~/.mutark/agent-settings.json */
export interface AgentSettingsFile {
  version: 1
  /** agentType -> 模型 id；缺失/空串表示继承会话模型 */
  models: Record<string, string>
}

/** 设置页列表项（REST 返回） */
export interface AgentSummary {
  agentType: string
  whenToUse: string
  source: AgentSource
  color?: string
  background?: boolean
  readOnly: boolean
  /** 展示用：override ?? 'inherit' */
  model: string
  modelOverride: string | null
  /** cc-haha 默认建议（仅展示） */
  builtinDefaultModel: string
  disallowedTools: string[]
  /** 按实际子 agent 工具全集减去黑名单后的数量 */
  toolCount: number
}

/** 子 agent 可用的工具全集（与 AgentOrchestrator.runAgentSession 实际池一致，不含全局禁用的 Agent/ExitPlanMode） */
export const SUBAGENT_TOOL_UNIVERSE = [
  'Read',
  'Write',
  'Edit',
  'Glob',
  'Grep',
  'Bash',
  'TodoWrite',
  'WebFetch',
  'WebSearch',
  'Skill',
  'AskUserQuestion',
  'ListPeers',
  'SendMessage',
  'CheckMessages',
  'CompleteTask',
] as const
