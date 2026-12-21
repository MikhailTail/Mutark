/**
 * Computer Use 配置读写 —— 持久化到 ~/.mutark/computer-use.json
 */

import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'

export interface ComputerUseConfig {
  /** 总开关（默认关闭，需用户在设置或输入框 + 菜单中显式开启） */
  enabled: boolean
  /** 每次桌面操作前是否请求用户审批（默认开启） */
  requireApproval: boolean
  /** 允许截取屏幕 */
  allowScreenshot: boolean
  /** 允许鼠标移动 / 点击 / 拖拽 / 滚轮 */
  allowMouse: boolean
  /** 允许键盘输入与快捷键 */
  allowKeyboard: boolean
  /** 允许读取/写入剪贴板（预留，默认关闭） */
  allowClipboard: boolean
  /** 禁止操作的目标窗口标题关键字（不区分大小写） */
  blockedTitlePatterns: string[]
  /** 截屏最大宽度（等比缩放，控制模型 token 消耗） */
  maxScreenshotWidth: number
}

export const DEFAULT_COMPUTER_USE_CONFIG: ComputerUseConfig = {
  enabled: false,
  requireApproval: true,
  allowScreenshot: true,
  allowMouse: true,
  allowKeyboard: true,
  allowClipboard: false,
  blockedTitlePatterns: [],
  maxScreenshotWidth: 1440,
}

export function getComputerUseConfigPath(homeDir = homedir()): string {
  return join(homeDir, '.mutark', 'computer-use.json')
}

function normalizeConfig(raw: unknown): ComputerUseConfig {
  const obj = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  const maxW = Number(obj.maxScreenshotWidth)
  const clampedW = Number.isFinite(maxW) ? Math.min(3840, Math.max(640, Math.round(maxW))) : DEFAULT_COMPUTER_USE_CONFIG.maxScreenshotWidth
  const blocked = Array.isArray(obj.blockedTitlePatterns)
    ? obj.blockedTitlePatterns.filter((x): x is string => typeof x === 'string' && x.trim().length > 0).map(x => x.trim())
    : []
  return {
    enabled: typeof obj.enabled === 'boolean' ? obj.enabled : DEFAULT_COMPUTER_USE_CONFIG.enabled,
    requireApproval: typeof obj.requireApproval === 'boolean' ? obj.requireApproval : DEFAULT_COMPUTER_USE_CONFIG.requireApproval,
    allowScreenshot: typeof obj.allowScreenshot === 'boolean' ? obj.allowScreenshot : DEFAULT_COMPUTER_USE_CONFIG.allowScreenshot,
    allowMouse: typeof obj.allowMouse === 'boolean' ? obj.allowMouse : DEFAULT_COMPUTER_USE_CONFIG.allowMouse,
    allowKeyboard: typeof obj.allowKeyboard === 'boolean' ? obj.allowKeyboard : DEFAULT_COMPUTER_USE_CONFIG.allowKeyboard,
    allowClipboard: typeof obj.allowClipboard === 'boolean' ? obj.allowClipboard : DEFAULT_COMPUTER_USE_CONFIG.allowClipboard,
    blockedTitlePatterns: blocked,
    maxScreenshotWidth: clampedW,
  }
}

export function loadComputerUseConfig(homeDir = homedir()): ComputerUseConfig {
  const path = getComputerUseConfigPath(homeDir)
  try {
    if (!existsSync(path)) return { ...DEFAULT_COMPUTER_USE_CONFIG }
    const text = readFileSync(path, 'utf8')
    return normalizeConfig(JSON.parse(text))
  } catch {
    return { ...DEFAULT_COMPUTER_USE_CONFIG }
  }
}

export function saveComputerUseConfig(patch: Partial<ComputerUseConfig>, homeDir = homedir()): ComputerUseConfig {
  const current = loadComputerUseConfig(homeDir)
  const next = normalizeConfig({ ...current, ...patch })
  const path = getComputerUseConfigPath(homeDir)
  mkdirSync(dirname(path), { recursive: true })
  writeFileSync(path, JSON.stringify(next, null, 2), 'utf8')
  return next
}
