/**
 * BrowserUse —— 内置浏览器操控工具（基于原生 CDP）
 *
 * 读取 ~/.mutark/browser-use.json 的开关与安全策略：
 *   - 未启用（enabled=false）时立即拒绝并提示到「设置 → 浏览器操控」或 + 菜单开启
 *   - 导航自动校验域名白名单 / 黑名单
 *   - requireApproval=true 且有 requestPermission 时，执行交互操作前先请求用户审批
 *   - screenshot 结果通过 ToolResult.images 回传给多模态模型
 */

import { z } from 'zod'
import { loadBrowserUseConfig } from '../browser/config.js'
import {
  browserClick,
  browserEval,
  browserGetElements,
  browserGetText,
  browserListTabs,
  browserNavigate,
  browserScreenshot,
  browserType,
  closeManagedBrowser,
} from '../browser/controller.js'
import type { Tool, ToolResult } from './Tool.js'

export const BrowserUseInputSchema = z.object({
  action: z
    .enum([
      'open_url',
      'list_tabs',
      'get_text',
      'get_elements',
      'click',
      'type',
      'evaluate',
      'screenshot',
      'close',
    ])
    .describe('要执行的浏览器操作'),
  url: z.string().optional().describe('要打开的网址（open_url 用）'),
  selector: z.string().optional().describe('CSS 选择器（click / type 用）'),
  text: z.string().optional().describe('要输入的文本（type 用）'),
  script: z.string().optional().describe('要执行的 JS 表达式（evaluate 用）'),
})

export type BrowserUseInput = z.infer<typeof BrowserUseInputSchema>

function displayAction(input: BrowserUseInput): string {
  switch (input.action) {
    case 'open_url': return `操控浏览器 · 打开 ${input.url ?? ''}`
    case 'list_tabs': return '操控浏览器 · 列出标签页'
    case 'get_text': return '操控浏览器 · 读取页面正文'
    case 'get_elements': return '操控浏览器 · 获取可交互元素'
    case 'click': return `操控浏览器 · 点击 ${input.selector ?? ''}`
    case 'type': return `操控浏览器 · 输入到 ${input.selector ?? ''}`
    case 'evaluate': return '操控浏览器 · 执行页面脚本'
    case 'screenshot': return '操控浏览器 · 网页截屏'
    case 'close': return '操控浏览器 · 关闭托管浏览器'
  }
}

export const BrowserUseTool: Tool<BrowserUseInput> = {
  name: 'BrowserUse',
  description:
    '操控本机 Edge / Chrome 浏览器（基于 CDP）：打开网页、读取正文、列出可交互元素、点击按钮、输入文本、执行 JS 脚本与网页截屏。需用户在「设置 → 浏览器操控」或输入框 + 菜单中开启后方可使用。',
  category: 'shell',
  isReadOnly: false,
  isFence: true,
  inputSchema: BrowserUseInputSchema,
  displayName: displayAction,
  async execute(input, ctx): Promise<ToolResult> {
    const config = loadBrowserUseConfig()
    if (!config.enabled) {
      return {
        isError: true,
        content: '浏览器操控功能当前未启用，请先在「设置 → 浏览器操控」或输入框左下角 + 菜单中开启「浏览器操控」。',
      }
    }

    const needsApproval =
      !ctx.alreadyApproved &&
      config.requireApproval &&
      ctx.requestPermission &&
      ['open_url', 'click', 'type', 'evaluate', 'close'].includes(input.action)

    if (needsApproval && ctx.requestPermission) {
      const perm = await ctx.requestPermission({
        toolName: 'BrowserUse',
        toolUseId: ctx.toolUseId,
        displayName: displayAction(input),
        input: input as Record<string, unknown>,
        agentId: ctx.agentId,
      })
      if (!perm.allowed) {
        return { isError: true, content: perm.denyMessage || '用户拒绝了本次浏览器操作。' }
      }
    }

    switch (input.action) {
      case 'open_url': {
        if (!input.url) return { isError: true, content: 'open_url 需要提供 url 参数。' }
        const res = await browserNavigate(input.url, config)
        return { isError: false, content: `已打开页面：${res.title || '(无标题)'}\nURL: ${res.url}` }
      }
      case 'list_tabs': {
        const tabs = await browserListTabs(config)
        return {
          isError: false,
          content: tabs.length ? JSON.stringify(tabs.map(t => ({ id: t.id, title: t.title, url: t.url })), null, 2) : '当前没有打开的标签页。',
        }
      }
      case 'get_text': {
        const res = await browserGetText(config)
        return {
          isError: false,
          content: `标题：${res.title}\nURL：${res.url}\n\n${res.text}`,
        }
      }
      case 'get_elements': {
        const els = await browserGetElements(config)
        return { isError: false, content: JSON.stringify(els, null, 2) }
      }
      case 'click': {
        if (!input.selector) return { isError: true, content: 'click 需要提供 selector 参数。' }
        const label = await browserClick(input.selector, config)
        return { isError: false, content: `已点击元素：${label}` }
      }
      case 'type': {
        if (!input.selector) return { isError: true, content: 'type 需要提供 selector 参数。' }
        await browserType(input.selector, input.text ?? '', config)
        return { isError: false, content: `已向 ${input.selector} 输入 ${(input.text ?? '').length} 个字符。` }
      }
      case 'evaluate': {
        if (!input.script) return { isError: true, content: 'evaluate 需要提供 script 参数。' }
        const val = await browserEval(input.script, config)
        return { isError: false, content: typeof val === 'string' ? val : JSON.stringify(val, null, 2) }
      }
      case 'screenshot': {
        const shot = await browserScreenshot(config)
        return {
          isError: false,
          content: `已截取当前网页（${shot.title || shot.url}）。`,
          images: [{ name: 'browser-screenshot.png', mediaType: 'image/png', data: shot.dataBase64 }],
        }
      }
      case 'close': {
        const closed = await closeManagedBrowser()
        return { isError: false, content: closed ? '已关闭 Mutark 托管的浏览器实例。' : '当前没有 Mutark 托管运行的浏览器实例。' }
      }
    }
  },
}
