/**
 * ComputerUse —— 内置桌面操控工具
 *
 * 读取 ~/.mutark/computer-use.json 的开关与权限策略：
 *   - 未启用（enabled=false）时立即拒绝并引导到「设置 → 操作电脑」或输入框 + 菜单开启
 *   - 按动作类别检查 allowScreenshot / allowMouse / allowKeyboard
 *   - 当 requireApproval=true 且有 requestPermission 回调时，执行前先请用户审批
 *   - 截屏结果通过 ToolResult.images 回传，使多模态模型直接看到桌面画面
 */

import { z } from 'zod'
import { loadComputerUseConfig } from '../computer/config.js'
import {
  clickMouse,
  dragMouse,
  getCursorAndScreen,
  listVisibleWindows,
  moveMouse,
  pressKey,
  scrollMouse,
  takeScreenshot,
  typeUnicodeText,
} from '../computer/desktop.js'
import type { Tool, ToolResult } from './Tool.js'

export const ComputerUseInputSchema = z.object({
  action: z
    .enum([
      'screenshot',
      'list_windows',
      'get_cursor_position',
      'mouse_move',
      'left_click',
      'right_click',
      'double_click',
      'mouse_drag',
      'scroll',
      'type_text',
      'key_press',
    ])
    .describe('要执行的桌面操作类型'),
  x: z.number().optional().describe('目标屏幕横坐标（像素）'),
  y: z.number().optional().describe('目标屏幕纵坐标（像素）'),
  to_x: z.number().optional().describe('拖拽终点横坐标（像素）'),
  to_y: z.number().optional().describe('拖拽终点纵坐标（像素）'),
  direction: z.enum(['up', 'down']).optional().describe('滚轮方向'),
  amount: z.number().optional().describe('滚轮格数（默认 3）'),
  text: z.string().optional().describe('要输入的文本（支持中文 Unicode）'),
  key: z.string().optional().describe('按键或组合键，如 enter、tab、ctrl+c、alt+tab'),
})

export type ComputerUseInput = z.infer<typeof ComputerUseInputSchema>

function displayAction(input: ComputerUseInput): string {
  switch (input.action) {
    case 'screenshot': return '操作电脑 · 截屏'
    case 'list_windows': return '操作电脑 · 列出可见窗口'
    case 'get_cursor_position': return '操作电脑 · 获取光标位置'
    case 'mouse_move': return `操作电脑 · 移动鼠标 (${input.x ?? 0}, ${input.y ?? 0})`
    case 'left_click': return `操作电脑 · 左键点击 (${input.x ?? 0}, ${input.y ?? 0})`
    case 'right_click': return `操作电脑 · 右键点击 (${input.x ?? 0}, ${input.y ?? 0})`
    case 'double_click': return `操作电脑 · 双击 (${input.x ?? 0}, ${input.y ?? 0})`
    case 'mouse_drag': return `操作电脑 · 拖拽 (${input.x ?? 0}, ${input.y ?? 0}) → (${input.to_x ?? 0}, ${input.to_y ?? 0})`
    case 'scroll': return `操作电脑 · 滚轮 ${input.direction ?? 'down'}`
    case 'type_text': return `操作电脑 · 输入文本（${(input.text ?? '').slice(0, 20)}）`
    case 'key_press': return `操作电脑 · 按键 ${input.key ?? ''}`
  }
}

export const ComputerUseTool: Tool<ComputerUseInput> = {
  name: 'ComputerUse',
  description:
    '操控用户本机桌面（Windows 原生支持）：截屏、列出可见窗口、获取光标与分辨率、移动/点击/拖拽/滚轮、输入 Unicode 文本与发送快捷键。需用户在「设置 → 操作电脑」或输入框 + 菜单中开启后方可使用。',
  category: 'shell',
  isReadOnly: false,
  isFence: true,
  inputSchema: ComputerUseInputSchema,
  displayName: displayAction,
  async execute(input, ctx): Promise<ToolResult> {
    const config = loadComputerUseConfig()
    if (!config.enabled) {
      return {
        isError: true,
        content: '操作电脑功能当前未启用，请先在「设置 → 操作电脑」或输入框左下角 + 菜单中开启「操作电脑」。',
      }
    }

    // 按动作类别校验开关
    if (input.action === 'screenshot' && !config.allowScreenshot) {
      return { isError: true, content: '截屏权限已在「设置 → 操作电脑」中关闭。' }
    }
    if (
      ['mouse_move', 'left_click', 'right_click', 'double_click', 'mouse_drag', 'scroll'].includes(input.action) &&
      !config.allowMouse
    ) {
      return { isError: true, content: '鼠标操作权限已在「设置 → 操作电脑」中关闭。' }
    }
    if (['type_text', 'key_press'].includes(input.action) && !config.allowKeyboard) {
      return { isError: true, content: '键盘输入权限已在「设置 → 操作电脑」中关闭。' }
    }

    // 若调度层尚未经过用户显式审批（例如 bypassPermissions 下），则按工具级 requireApproval 发起一次审批，避免重复弹窗
    if (!ctx.alreadyApproved && config.requireApproval && ctx.requestPermission) {
      const perm = await ctx.requestPermission({
        toolName: 'ComputerUse',
        toolUseId: ctx.toolUseId,
        displayName: displayAction(input),
        input: input as Record<string, unknown>,
        agentId: ctx.agentId,
      })
      if (!perm.allowed) {
        return { isError: true, content: perm.denyMessage || '用户拒绝了本次桌面操作。' }
      }
    }

    switch (input.action) {
      case 'screenshot': {
        const shot = await takeScreenshot(config.maxScreenshotWidth, config)
        return {
          isError: false,
          content: `已截取主屏幕（原分辨率 ${shot.screenWidth}×${shot.screenHeight}，返回图片 ${shot.width}×${shot.height}）。`,
          images: [{ name: 'screenshot.png', mediaType: shot.mimeType, data: shot.dataBase64 }],
        }
      }
      case 'get_cursor_position': {
        const info = await getCursorAndScreen()
        return { isError: false, content: JSON.stringify(info, null, 2) }
      }
      case 'list_windows': {
        const wins = await listVisibleWindows()
        return {
          isError: false,
          content: wins.length ? JSON.stringify(wins, null, 2) : '未检测到带标题的可见窗口。',
        }
      }
      case 'mouse_move': {
        if (input.x == null || input.y == null) return { isError: true, content: 'mouse_move 需要提供 x 和 y 坐标。' }
        await moveMouse(input.x, input.y, config)
        return { isError: false, content: `已移动鼠标到 (${Math.round(input.x)}, ${Math.round(input.y)})。` }
      }
      case 'left_click':
      case 'right_click':
      case 'double_click': {
        if (input.x == null || input.y == null) return { isError: true, content: `${input.action} 需要提供 x 和 y 坐标。` }
        const btn = input.action === 'right_click' ? 'right' : input.action === 'double_click' ? 'double' : 'left'
        await clickMouse(input.x, input.y, btn, config)
        return { isError: false, content: `已执行 ${input.action} 于 (${Math.round(input.x)}, ${Math.round(input.y)})。` }
      }
      case 'mouse_drag': {
        if (input.x == null || input.y == null || input.to_x == null || input.to_y == null) {
          return { isError: true, content: 'mouse_drag 需要提供 x、y、to_x 和 to_y 坐标。' }
        }
        await dragMouse(input.x, input.y, input.to_x, input.to_y, config)
        return { isError: false, content: `已从 (${Math.round(input.x)}, ${Math.round(input.y)}) 拖拽至 (${Math.round(input.to_x)}, ${Math.round(input.to_y)})。` }
      }
      case 'scroll': {
        if (input.x == null || input.y == null) return { isError: true, content: 'scroll 需要提供 x 和 y 坐标。' }
        await scrollMouse(input.x, input.y, input.direction ?? 'down', input.amount ?? 3, config)
        return { isError: false, content: `已在 (${Math.round(input.x)}, ${Math.round(input.y)}) 向${input.direction === 'up' ? '上' : '下'}滚动。` }
      }
      case 'type_text': {
        if (!input.text) return { isError: true, content: 'type_text 需要提供 text 参数。' }
        await typeUnicodeText(input.text, config)
        return { isError: false, content: `已输入文本（${input.text.length} 个字符）。` }
      }
      case 'key_press': {
        if (!input.key) return { isError: true, content: 'key_press 需要提供 key 参数。' }
        await pressKey(input.key, config)
        return { isError: false, content: `已发送按键：${input.key}。` }
      }
    }
  },
}
