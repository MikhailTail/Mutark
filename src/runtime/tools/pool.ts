/**
 * 工具池过滤 —— 纯函数
 *
 * 参考 cc-haha src/tools/AgentTool/agentToolUtils.ts 的四层过滤，重写为无副作用纯函数。
 *
 * 四层：
 *   1. 全局禁用（所有 agent 都不能用）
 *   2. 自定义 agent 额外禁用
 *   3. async agent 白名单（仅保留白名单内的工具）
 *   4. agent 自有 tools / disallowedTools 的交集/差集
 *
 * 关键安全约束：Agent 工具（生成子 agent）永不暴露给子 agent，防递归 / 防嵌套团队。
 */

import type { Tool } from './Tool.js'

/**
 * 所有 agent 一律禁用。
 * Agent 工具禁用是硬约束：子 agent 不得再生成 agent（防递归）。
 *
 * 注意：AskUserQuestion 不在此列——子 agent / 成员需要向用户澄清需求时，
 * 通过 askUser 回调冒泡到同一用户（同步等待，无派发副作用），因此允许。
 */
export const ALL_AGENT_DISALLOWED_TOOLS = new Set<string>([
  'Agent',
  'TaskStop',
  'ExitPlanMode',
  'EnterPlanMode',
  'TaskOutput',
  'ComputerUse',
  'BrowserUse',
])

/** 异步（后台）agent 额外禁用：不能在后台直接问用户或管理任务 */
export const CUSTOM_AGENT_DISALLOWED_TOOLS = new Set<string>([])

/** 异步 agent 白名单：只有这些工具允许在后台运行 */
export const ASYNC_AGENT_ALLOWED_TOOLS = new Set<string>([
  'Read',
  'Write',
  'Edit',
  'Glob',
  'Grep',
  'Bash',
  'WebFetch',
  'WebSearch',
  'TodoWrite',
  'SendMessage',
])

export interface AgentToolSpec {
  /** ['*'] 或 undefined 表示全部允许 */
  tools?: string[]
  /** 从可用工具中减去 */
  disallowedTools?: string[]
  /** 是否为内置 agent（内置 agent 不额外应用 CUSTOM 禁用） */
  builtin?: boolean
  /** 是否异步（后台）运行 */
  async?: boolean
}

/**
 * 解析某个 agent 实际可用的工具池。
 *
 * @param allTools  当前 runtime 提供的全部工具
 * @param spec      agent 的工具规格
 * @param isSubAgent 是否为子 agent（是则强制禁用 Agent 等）
 */
export function resolveToolPool(
  allTools: Tool[],
  spec: AgentToolSpec,
  isSubAgent: boolean,
): Tool[] {
  return allTools.filter(tool => {
    const name = tool.name

    // 子 agent 硬约束：绝不能拿到 Agent 工具（防递归 / 防嵌套团队）
    if (isSubAgent && name === 'Agent') return false

    // 1. 全局禁用（仅对子 agent 强制；主 agent 需要 Agent/SendMessage 等编排工具）
    if (isSubAgent && ALL_AGENT_DISALLOWED_TOOLS.has(name)) return false

    // 2. 自定义（非内置）agent 的额外禁用
    if (!spec.builtin && CUSTOM_AGENT_DISALLOWED_TOOLS.has(name)) return false

    // 3. 异步 agent 白名单
    if (spec.async && !ASYNC_AGENT_ALLOWED_TOOLS.has(name)) return false

    // 4a. 白名单交集
    if (spec.tools && spec.tools.length > 0 && !spec.tools.includes('*')) {
      if (!spec.tools.includes(name)) return false
    }

    // 4b. 黑名单差集
    if (spec.disallowedTools && spec.disallowedTools.includes(name)) return false

    return true
  })
}
