/**
 * Skill —— 调用已注册技能，返回 SKILL.md 正文（替换 $ARGUMENTS 等）
 *
 * 只读工具。模型在系统提示的 <available_skills> 清单里看到技能后，用本工具拿正文。
 * 直接 fs 读注册表登记的文件（不走 Read 工具，避免工作目录越界限制）。
 */

import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { homedir } from 'node:os'
import { z } from 'zod'
import type { Tool, ToolResult } from './Tool.js'
import { getByName } from '../skills/registry.js'

/** 展开正文：替换 $ARGUMENTS / $1..$9 / $ARGS；无占位符则末尾追加参数 */
export function expandSkillBody(body: string, args: string): string {
  const parts = args.trim() ? args.trim().split(/\s+/) : []
  let out = body
    .replace(/\$ARGUMENTS|\$ARGS/g, args.trim())
    .replace(/\$([1-9])/g, (_, n: string) => parts[Number(n) - 1] ?? '')
  if (args.trim() && !/\$ARGUMENTS|\$ARGS|\$[1-9]/.test(body)) {
    out += `\n\n---\n参数：${args.trim()}`
  }
  return out
}

export const SkillTool: Tool<{ skill: string; args?: string }> = {
  name: 'Skill',
  description:
    '调用一个已注册技能，返回其 SKILL.md 正文（可执行说明/提示词）。可用技能见系统提示的 <available_skills> 清单。参数格式：{skill:"技能名", args:"可选参数"}。',
  category: 'read',
  isReadOnly: true,
  isConcurrencySafe: false,
  inputSchema: z.object({
    skill: z.string().describe('技能名（清单中的 name）'),
    args: z.string().optional().describe('传给技能的参数（替换 $ARGUMENTS 等）'),
  }),
  displayName: i => `Skill ${i.skill}`,
  async execute(input, ctx): Promise<ToolResult> {
    const baseDir = join(homedir(), '.mutark')
    const rec = getByName({ cwd: ctx.cwd, baseDir }, input.skill.trim())
    if (!rec) {
      return { content: `未找到技能「${input.skill}」。可在系统提示的技能清单中查看可用技能。`, isError: true }
    }
    if (!rec.enabled) {
      return { content: `技能「${rec.name}」已被禁用，请在 设置→技能 中启用后再试。`, isError: true }
    }
    if (rec.disableModelInvocation) {
      return {
        content: `技能「${rec.name}」不允许由模型自动调用（disable-model-invocation），只能由用户用 /${rec.name} 触发。`,
        isError: true,
      }
    }
    let raw: string
    try {
      raw = await readFile(rec.file, 'utf-8')
    } catch (err) {
      return { content: `读取技能文件失败：${(err as Error).message}`, isError: true }
    }
    // 去掉 frontmatter，只返回正文
    const body = raw.replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n?/, '')
    return { content: expandSkillBody(body, input.args ?? ''), isError: false }
  },
}
