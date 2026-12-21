/**
 * Browser Use 配置读写 —— 持久化到 ~/.mutark/browser-use.json
 */

import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'

export interface BrowserUseConfig {
  /** 总开关（默认关闭，需用户在设置或输入框 + 菜单开启） */
  enabled: boolean
  /** 导航/点击/输入/执行 JS 前是否请求审批（默认开启） */
  requireApproval: boolean
  /** 无头模式（true = 后台运行；false = 显示可见浏览器窗口） */
  headless: boolean
  /** 自定义 Chrome / Edge 可执行文件路径（留空自动探测） */
  executablePath: string
  /** CDP 远程调试端口（默认 9222） */
  debugPort: number
  /** 允许访问的域名白名单（空 = 全部允许） */
  allowedDomains: string[]
  /** 禁止访问的域名黑名单 */
  blockedDomains: string[]
  /** 视口宽度 */
  viewportWidth: number
  /** 视口高度 */
  viewportHeight: number
}

export const DEFAULT_BROWSER_USE_CONFIG: BrowserUseConfig = {
  enabled: false,
  requireApproval: true,
  headless: false,
  executablePath: '',
  debugPort: 9222,
  allowedDomains: [],
  blockedDomains: [],
  viewportWidth: 1280,
  viewportHeight: 800,
}

export function getBrowserUseConfigPath(homeDir = homedir()): string {
  return join(homeDir, '.mutark', 'browser-use.json')
}

function normalizeStringList(v: unknown): string[] {
  if (!Array.isArray(v)) return []
  return v
    .filter((x): x is string => typeof x === 'string' && x.trim().length > 0)
    .map(x => x.trim().toLowerCase())
}

function normalizeConfig(raw: unknown): BrowserUseConfig {
  const obj = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  const port = Number(obj.debugPort)
  const vw = Number(obj.viewportWidth)
  const vh = Number(obj.viewportHeight)
  return {
    enabled: typeof obj.enabled === 'boolean' ? obj.enabled : DEFAULT_BROWSER_USE_CONFIG.enabled,
    requireApproval: typeof obj.requireApproval === 'boolean' ? obj.requireApproval : DEFAULT_BROWSER_USE_CONFIG.requireApproval,
    headless: typeof obj.headless === 'boolean' ? obj.headless : DEFAULT_BROWSER_USE_CONFIG.headless,
    executablePath: typeof obj.executablePath === 'string' ? obj.executablePath.trim() : '',
    debugPort: Number.isFinite(port) && port >= 1024 && port <= 65535 ? Math.round(port) : DEFAULT_BROWSER_USE_CONFIG.debugPort,
    allowedDomains: normalizeStringList(obj.allowedDomains),
    blockedDomains: normalizeStringList(obj.blockedDomains),
    viewportWidth: Number.isFinite(vw) ? Math.min(3840, Math.max(640, Math.round(vw))) : DEFAULT_BROWSER_USE_CONFIG.viewportWidth,
    viewportHeight: Number.isFinite(vh) ? Math.min(2160, Math.max(480, Math.round(vh))) : DEFAULT_BROWSER_USE_CONFIG.viewportHeight,
  }
}

export function loadBrowserUseConfig(homeDir = homedir()): BrowserUseConfig {
  const path = getBrowserUseConfigPath(homeDir)
  try {
    if (!existsSync(path)) return { ...DEFAULT_BROWSER_USE_CONFIG }
    return normalizeConfig(JSON.parse(readFileSync(path, 'utf8')))
  } catch {
    return { ...DEFAULT_BROWSER_USE_CONFIG }
  }
}

export function saveBrowserUseConfig(patch: Partial<BrowserUseConfig>, homeDir = homedir()): BrowserUseConfig {
  const current = loadBrowserUseConfig(homeDir)
  const next = normalizeConfig({ ...current, ...patch })
  const path = getBrowserUseConfigPath(homeDir)
  mkdirSync(dirname(path), { recursive: true })
  writeFileSync(path, JSON.stringify(next, null, 2), 'utf8')
  return next
}
