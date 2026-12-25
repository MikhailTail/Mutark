/**
 * ExitPlanMode —— 计划模式下的"提交计划待审批"工具（参考 cc-haha）
 *
 * 在 plan 权限模式下，模型先只读探索并写出计划，然后调用 ExitPlanMode 把计划
 * 交给用户审批。用户批准后：运行时把权限模式切出 plan（可执行），工具返回"已批准"，
 * 模型继续动手；拒绝则把反馈回给模型，继续待在计划模式修订。
 */

import { z } from 'zod'
import type { Tool, ToolResult } from './Tool.js'

export const ExitPlanModeTool: Tool<{ plan: string }> = {
  name: 'ExitPlanMode',
  description:
    '在计划模式下，当你想好完整方案后调用此工具，把计划提交给用户审批。用户批准后你将获得执行权限开始实施；被拒绝时会收到用户反馈，请据此修订计划后再次提交。',
  category: 'read',
  isReadOnly: true,
  isFence: true,
  inputSchema: z.object({
    plan: z.string().describe('完整的实施计划（Markdown），包含步骤、涉及的文件'),
  }),
  async execute(input, ctx): Promise<ToolResult> {
    if (!ctx.requestPlanApproval) {
      return { content: '当前环境不支持计划审批', isError: true }
    }
    const res = await ctx.requestPlanApproval(input.plan)
    if (res.approved) {
      return { content: '用户已批准计划。现在可以开始执行实施。', isError: false }
    }
    return {
      content: `用户未批准计划，反馈：${res.feedback || '（无具体反馈）'}。请修订计划后再次提交。`,
      isError: false,
    }
  },
}
