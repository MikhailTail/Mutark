/**
 * AskUserQuestion —— 向用户提出结构化问题并等待回答（照搬 cc-haha）
 *
 * 模型用它澄清需求：每个问题带若干可选项 + 用户可以自定义回答。
 * 运行时把问题冒泡到 UI 弹窗，用户选择/输入后回传，工具返回结果供模型继续。
 */

import { z } from 'zod'
import type { Tool, ToolResult } from './Tool.js'

const optionSchema = z.object({
  label: z.string().describe('选项简短名称（1-5 词）'),
  description: z.string().optional().describe('该选项的说明'),
})

const questionSchema = z.object({
  question: z.string().describe('完整问题文本'),
  header: z.string().optional().describe('最多 12 字的短标签'),
  options: z.array(optionSchema).min(2).max(4).describe('2-4 个选项'),
  multiSelect: z.boolean().optional().describe('是否允许多选'),
})

export const AskUserQuestionTool: Tool<{ questions: Array<z.infer<typeof questionSchema>> }> = {
  name: 'AskUserQuestion',
  description:
    '向用户提出 1-4 个问题以澄清需求或获取决策。每个问题提供 2-4 个选项，用户也可自定义输入。在实施前需要确认方向时使用。',
  category: 'read',
  isReadOnly: true,
  isFence: true,
  inputSchema: z.object({
    questions: z.array(questionSchema).min(1).max(4),
  }),
  async execute(input, ctx): Promise<ToolResult> {
    if (!ctx.askUser) {
      return { content: '当前环境不支持向用户提问', isError: true }
    }
    const res = await ctx.askUser({ questions: input.questions })
    if (res.cancelled) {
      return { content: '用户取消了提问（未作答）', isError: false }
    }
    const lines = res.answers.map(a => `Q: ${a.question}\nA: ${a.answer}`)
    const images = res.images && res.images.length > 0 ? res.images : undefined
    const note = images ? `\n\n（用户随回答上传了 ${images.length} 张图片，已附在本结果后）` : ''
    return {
      content: (lines.join('\n\n') || '（用户未作答）') + note,
      isError: false,
      images,
    }
  },
}
