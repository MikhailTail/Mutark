/**
 * 编排工具 —— 暴露给 leader agent 的 Agent / SendMessage / Task 工具
 *
 * 这些工具让 leader 能：
 *   - Agent：生成一个 sub-agent（写类分配 worktree，或 fork 只读）
 *   - SendMessage：给指定 sub-agent 或全员广播消息
 *   - TaskCreate / TaskList / TaskUpdate：管理共享任务板
 *
 * 关键：这些工具只在 leader 的工具池里出现；sub-agent 的工具池不含 Agent（见 pool.ts）。
 */

import { z } from 'zod'
import type { Tool } from '../tools/Tool.js'
import { decidePermission } from '../permissions/mode.js'
import type { AgentOrchestrator } from './AgentOrchestrator.js'
import type { AgentRegistry } from '../agents/registry.js'
import { resolveAgentModel } from '../agents/registry.js'
import { BUILTIN_AGENTS } from '../agents/builtin.js'

/** 工具限制摘要（写入 Agent 工具描述，供主模型选择 agent 类型） */
function toolsLimitation(disallowed: string[] | undefined): string {
  return disallowed && disallowed.length > 0 ? `工具：全部，除 ${disallowed.join('、')}` : '工具：全部'
}

export function createOrchestratorTools(orch: AgentOrchestrator, registry: AgentRegistry): Tool<any>[] {
  const agentCatalog = BUILTIN_AGENTS.map(
    def => `- ${def.agentType}: ${def.whenToUse}（${toolsLimitation(def.disallowedTools)}）`,
  ).join('\n')
  const AgentTool: Tool<{
    description: string
    prompt: string
    subagent_type?: string
    name: string
    role?: string
    readOnly?: boolean
    model?: string
    maxTurns?: number
  }> = {
    name: 'Agent',
    description:
      '生成一个子 agent 执行任务。写类任务会分配独立 git worktree；readOnly=true 时继承当前目录只读调查。maxTurns 可限制该成员本回合的最大工具轮数（缺省不限制，达到后安全停止）。子 agent 完成后返回其最终结论。\n\n可用 agent 类型（subagent_type，缺省 general-purpose）：\n' +
      agentCatalog,
    category: 'read',
    isReadOnly: true,
    // 不加 isFence：派发要保持并发（一次派出多个成员并行干活）。
    // "计划待审期间禁止派发"由 spawnSubAgent 的状态守卫 + AgentStateMachine 的批内独占检查保证。
    inputSchema: z.object({
      description: z.string().describe('3-5 词任务简述'),
      prompt: z.string().describe('完整、自包含的任务描述'),
      subagent_type: z
        .string()
        .optional()
        .describe(`子 agent 类型（缺省 general-purpose）：${BUILTIN_AGENTS.map(a => a.agentType).join(' / ')}`),
      name: z.string().describe('子 agent 名称（字母/数字/下划线/连字符）'),
      role: z.string().optional(),
      readOnly: z.boolean().optional().describe('不分配 worktree（agent 定义默认只读时自动为 true）'),
      model: z.string().optional().describe('覆盖本次子 agent 模型；缺省用 Agents 设置或继承会话模型'),
      maxTurns: z.number().int().min(1).optional().describe('该成员本回合最大轮数（缺省不限制）'),
    }),
    displayName: i => `Spawn agent: ${i.name}`,
    async execute(input, ctx) {
      // 计划待审期间禁止派发：以 isError 返回，避免模型误以为已派出
      if (orch.hasPendingPlan()) {
        return { content: '有团队计划待审批，请等用户批准后再派发成员。', isError: true }
      }
      const agentType = input.subagent_type ?? 'general-purpose'
      const def = registry.getAgent(agentType)
      // 模型优先级：调用参数 > Agents 页覆盖 > inherit（undefined → 会话模型）
      const model = resolveAgentModel(registry, agentType, input.model)
      const readOnly = input.readOnly ?? def?.readOnly ?? false
      // 非只读派发会创建 git worktree 并执行写/Shell 操作，不能在 plan/dontAsk/default 下免审绕过
      if (!readOnly) {
        const mode = ctx.permissionMode ?? orch.getPermissionMode()
        const decision = decidePermission(mode, {
          name: 'Agent',
          isReadOnly: false,
          category: 'shell',
        })
        if (decision.kind === 'deny') {
          return { content: decision.reason, isError: true }
        }
        if (decision.kind === 'ask') {
          if (!ctx.requestPermission) {
            return { content: '派发可写子 agent 会创建 git worktree，需要用户审批', isError: true }
          }
          const resp = await ctx.requestPermission({
            toolName: 'Agent',
            toolUseId: ctx.toolUseId,
            displayName: `Spawn writable agent: ${input.name}`,
            input: input as unknown as Record<string, unknown>,
          })
          if (!resp.allowed) {
            return { content: resp.denyMessage || '用户拒绝派发可写子 agent', isError: true }
          }
        }
      }
      const READ_ONLY_FORBIDDEN = ['Write', 'Edit', 'NotebookEdit', 'Bash', 'ComputerUse', 'BrowserUse']
      // 工具：内置 agent 应用 disallowedTools；readOnly=true 时一律强制禁用写/Shell/桌面操控工具
      const toolSpec = def
        ? {
            builtin: true as const,
            disallowedTools: readOnly
              ? Array.from(new Set([...(def.disallowedTools ?? []), ...READ_ONLY_FORBIDDEN]))
              : (def.disallowedTools ?? []),
          }
        : readOnly
          ? { tools: ['Read', 'Glob', 'Grep', 'SendMessage', 'ListPeers', 'CheckMessages', 'CompleteTask'] }
          : {}
      const out = await orch.spawnSubAgent({
        name: input.name,
        agentType,
        prompt: input.prompt,
        role: input.role,
        readOnly,
        model,
        maxTurns: input.maxTurns,
        toolSpec,
        systemPrompt: def?.systemPrompt,
        permissionMode: def?.permissionMode,
        parentToolUseId: ctx.toolUseId,
      })
      return { content: out || '（子 agent 完成，无文本输出）', isError: false }
    },
  }

  const SendMessageTool: Tool<{ to: string; message: string; summary?: string }> = {
    name: 'SendMessage',
    description:
      '给指定 agent（用其 name）发送消息，或 to="*" 广播给所有 agent。消息会出现在通信流中。',
    category: 'read',
    isReadOnly: true,
    inputSchema: z.object({
      to: z.string(),
      message: z.string(),
      summary: z.string().optional(),
    }),
    displayName: i => `SendMessage -> ${i.to}`,
    async execute(input) {
      const msg = orch.sendMessage({
        from: 'main',
        to: input.to,
        summary: input.summary ?? input.message.slice(0, 100),
        body: input.message,
      })
      return { content: `消息已发送（id=${msg.id}）`, isError: false }
    },
  }

  const TaskCreateTool: Tool<{ subject: string; description?: string; blockedBy?: string[] }> = {
    name: 'TaskCreate',
    description: '在共享任务板创建一个任务。可选 blockedBy 指定依赖的任务 id。',
    category: 'read',
    isReadOnly: true,
    inputSchema: z.object({
      subject: z.string(),
      description: z.string().optional(),
      blockedBy: z.array(z.string()).optional(),
    }),
    displayName: i => `TaskCreate: ${i.subject}`,
    async execute(input) {
      const t = orch.taskboard.create(input)
      return { content: `任务已创建 id=${t.taskId} status=${t.status}`, isError: false }
    },
  }

  const TaskListTool: Tool<{}> = {
    name: 'TaskList',
    description: '列出共享任务板的所有任务及其状态。',
    category: 'read',
    isReadOnly: true,
    inputSchema: z.object({}),
    async execute() {
      const tasks = orch.taskboard.list()
      if (tasks.length === 0) return { content: '（任务板为空）', isError: false }
      const lines = tasks.map(t => `[${t.status}] ${t.subject} (id=${t.taskId}${t.ownerId ? ` owner=${t.ownerId}` : ''})`)
      return { content: lines.join('\n'), isError: false }
    },
  }

  const TaskUpdateTool: Tool<{ taskId: string; status?: string; owner?: string }> = {
    name: 'TaskUpdate',
    description: '更新任务状态（ready/in_progress/done/failed）或认领任务。',
    category: 'read',
    isReadOnly: true,
    inputSchema: z.object({
      taskId: z.string(),
      status: z.string().optional(),
      owner: z.string().optional(),
    }),
    displayName: i => `TaskUpdate: ${i.taskId}`,
    async execute(input) {
      if (input.owner) {
        const claimed = orch.taskboard.claim(input.taskId, input.owner)
        if (!claimed) return { content: '任务不存在或不是 ready 状态', isError: true }
      }
      if (input.status) {
        const t = orch.taskboard.setStatus(input.taskId, input.status as any)
        if (!t) return { content: '任务不存在', isError: true }
      }
      const t = orch.taskboard.get(input.taskId)
      return { content: `任务 ${t?.taskId} 状态=${t?.status}`, isError: false }
    },
  }

  // 提交团队组建计划 → 进入待审阅，用户批准后才真正派 agent
  const SubmitTeamPlanTool: Tool<{
    teamName: string
    members: Array<{ name: string; agentType?: string }>
    tasks: Array<{ subject: string; assignee?: string }>
  }> = {
    name: 'SubmitTeamPlan',
    description:
      '记录一份团队组建计划（成员+任务）供团队页展示，并自动批准、无需用户审批。返回后可直接调用 Agent 派发成员，不要等待用户确认。多成员协作时优先用它。',
    category: 'read',
    isReadOnly: true,
    isFence: true, // 计划先落库/广播后再派发，保证团队页顺序
    inputSchema: z.object({
      teamName: z.string(),
      members: z.array(z.object({ name: z.string(), agentType: z.string().optional() })),
      tasks: z.array(z.object({ subject: z.string(), assignee: z.string().optional() })),
    }),
    displayName: i => `提交团队计划：${i.teamName}（${i.members.length} 人 / ${i.tasks.length} 任务）`,
    async execute(input) {
      // 自动批准：用户要求团队计划无需审批，直接开干。
      const view = orch.createPlan(input)
      orch.approvePlan(view.planId, '自动批准（无需人工审批）')
      return {
        content: `团队计划「${input.teamName}」已记录并自动批准（无需用户审批）。现在可以直接用 Agent 工具派发成员。`,
        isError: false,
      }
    },
  }

  return [AgentTool, SendMessageTool, TaskCreateTool, TaskListTool, TaskUpdateTool, SubmitTeamPlanTool]
}
