/**
 * Mutark 运行时全局设置 —— 持久化到 ~/.mutark/runtime-settings.json
 *
 * 包含：
 *   - 代理设置（direct / system / manual + proxyUrl）
 *   - AI 请求超时时间（requestTimeoutSec，默认 120s，范围 15..600s）
 *   - WebSearch 搜索设置（auto / anthropic / tavily / brave / deepseek / duckduckgo / disabled + 各供应商 API Key）
 */

import { randomUUID } from 'node:crypto'
import { spawnSync } from 'node:child_process'
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { decryptSecret, encryptSecret } from './secret.js'

export type ProxyMode = 'direct' | 'system' | 'manual'
export type WebSearchMode =
  | 'auto'
  | 'anthropic'
  | 'tavily'
  | 'brave'
  | 'deepseek'
  | 'duckduckgo'
  | 'disabled'

export interface WebSearchSettings {
  mode: WebSearchMode
  tavilyApiKey?: string
  braveApiKey?: string
  deepseekApiKey?: string
}

export interface RuntimeSettings {
  proxyMode: ProxyMode
  proxyUrl?: string
  requestTimeoutSec: number
  webSearch: WebSearchSettings
}

const DEFAULT_TIMEOUT_SEC = 120
const MIN_TIMEOUT_SEC = 15
const MAX_TIMEOUT_SEC = 600

const VALID_PROXY_MODES = new Set<ProxyMode>(['direct', 'system', 'manual'])
const VALID_SEARCH_MODES = new Set<WebSearchMode>([
  'auto',
  'anthropic',
  'tavily',
  'brave',
  'deepseek',
  'duckduckgo',
  'disabled',
])

const ORIGINAL_PROXY_ENV: Record<string, string | undefined> = {
  HTTP_PROXY: process.env.HTTP_PROXY,
  HTTPS_PROXY: process.env.HTTPS_PROXY,
  ALL_PROXY: process.env.ALL_PROXY,
  NO_PROXY: process.env.NO_PROXY,
  http_proxy: process.env.http_proxy,
  https_proxy: process.env.https_proxy,
  all_proxy: process.env.all_proxy,
  no_proxy: process.env.no_proxy,
}

export function getRuntimeSettingsPath(homeDir = homedir()): string {
  return join(homeDir, '.mutark', 'runtime-settings.json')
}

function cleanStr(v: unknown): string | undefined {
  if (typeof v !== 'string') return undefined
  const t = v.trim()
  return t.length > 0 ? t : undefined
}

function clampTimeout(raw: unknown): number {
  if (typeof raw !== 'number' || !Number.isFinite(raw)) return DEFAULT_TIMEOUT_SEC
  return Math.min(MAX_TIMEOUT_SEC, Math.max(MIN_TIMEOUT_SEC, Math.round(raw)))
}

export function loadRuntimeSettings(homeDir = homedir()): RuntimeSettings {
  const file = getRuntimeSettingsPath(homeDir)
  let raw: Record<string, unknown> = {}
  try {
    if (existsSync(file)) {
      const parsed = JSON.parse(readFileSync(file, 'utf-8'))
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        raw = parsed as Record<string, unknown>
      }
    }
  } catch {
    raw = {}
  }
  const proxyMode: ProxyMode = VALID_PROXY_MODES.has(raw.proxyMode as ProxyMode)
    ? (raw.proxyMode as ProxyMode)
    : 'system'
  const wsRaw = raw.webSearch && typeof raw.webSearch === 'object' && !Array.isArray(raw.webSearch)
    ? (raw.webSearch as Record<string, unknown>)
    : {}
  const mode: WebSearchMode = VALID_SEARCH_MODES.has(wsRaw.mode as WebSearchMode)
    ? (wsRaw.mode as WebSearchMode)
    : 'auto'

  const secretDir = join(homeDir, '.mutark')
  const readKey = (rawVal: unknown): string | undefined => {
    const s = cleanStr(rawVal)
    if (!s) return undefined
    try {
      return decryptSecret(s, secretDir)
    } catch {
      return undefined
    }
  }
  const tavilyApiKey = readKey(wsRaw.tavilyApiKey)
  const braveApiKey = readKey(wsRaw.braveApiKey)
  const deepseekApiKey = readKey(wsRaw.deepseekApiKey)

  return {
    proxyMode,
    ...(cleanStr(raw.proxyUrl) ? { proxyUrl: cleanStr(raw.proxyUrl) } : {}),
    requestTimeoutSec: clampTimeout(raw.requestTimeoutSec),
    webSearch: {
      mode,
      ...(tavilyApiKey ? { tavilyApiKey } : {}),
      ...(braveApiKey ? { braveApiKey } : {}),
      ...(deepseekApiKey ? { deepseekApiKey } : {}),
    },
  }
}

export interface RuntimeSettingsPatch {
  proxyMode?: ProxyMode
  proxyUrl?: string
  requestTimeoutSec?: number
  webSearch?: {
    mode?: WebSearchMode
    tavilyApiKey?: string | null
    braveApiKey?: string | null
    deepseekApiKey?: string | null
  }
}

export function saveRuntimeSettings(patch: RuntimeSettingsPatch, homeDir = homedir()): RuntimeSettings {
  const cur = loadRuntimeSettings(homeDir)
  const proxyMode: ProxyMode =
    patch.proxyMode && VALID_PROXY_MODES.has(patch.proxyMode) ? patch.proxyMode : cur.proxyMode
  const proxyUrl = patch.proxyUrl === undefined ? cur.proxyUrl : cleanStr(patch.proxyUrl)
  const requestTimeoutSec =
    patch.requestTimeoutSec === undefined ? cur.requestTimeoutSec : clampTimeout(patch.requestTimeoutSec)

  const wsPatch = patch.webSearch ?? {}
  const mode: WebSearchMode =
    wsPatch.mode && VALID_SEARCH_MODES.has(wsPatch.mode) ? wsPatch.mode : cur.webSearch.mode
  const resolveKey = (next: string | null | undefined, existing: string | undefined): string | undefined => {
    if (next === null) return undefined
    if (next === undefined) return existing
    return cleanStr(next)
  }

  const next: RuntimeSettings = {
    proxyMode,
    ...(proxyUrl ? { proxyUrl } : {}),
    requestTimeoutSec,
    webSearch: {
      mode,
      ...(resolveKey(wsPatch.tavilyApiKey, cur.webSearch.tavilyApiKey)
        ? { tavilyApiKey: resolveKey(wsPatch.tavilyApiKey, cur.webSearch.tavilyApiKey) }
        : {}),
      ...(resolveKey(wsPatch.braveApiKey, cur.webSearch.braveApiKey)
        ? { braveApiKey: resolveKey(wsPatch.braveApiKey, cur.webSearch.braveApiKey) }
        : {}),
      ...(resolveKey(wsPatch.deepseekApiKey, cur.webSearch.deepseekApiKey)
        ? { deepseekApiKey: resolveKey(wsPatch.deepseekApiKey, cur.webSearch.deepseekApiKey) }
        : {}),
    },
  }

  const file = getRuntimeSettingsPath(homeDir)
  const secretDir = dirname(file)
  mkdirSync(secretDir, { recursive: true })
  const onDisk: RuntimeSettings = {
    ...next,
    webSearch: {
      mode: next.webSearch.mode,
      ...(next.webSearch.tavilyApiKey
        ? { tavilyApiKey: encryptSecret(next.webSearch.tavilyApiKey, secretDir) }
        : {}),
      ...(next.webSearch.braveApiKey
        ? { braveApiKey: encryptSecret(next.webSearch.braveApiKey, secretDir) }
        : {}),
      ...(next.webSearch.deepseekApiKey
        ? { deepseekApiKey: encryptSecret(next.webSearch.deepseekApiKey, secretDir) }
        : {}),
    },
  }
  const tmp = `${file}.${randomUUID()}.tmp`
  try {
    writeFileSync(tmp, JSON.stringify(onDisk, null, 2) + '\n', { encoding: 'utf-8', mode: 0o600 })
    renameSync(tmp, file)
  } finally {
    try { rmSync(tmp, { force: true }) } catch { /* ignore */ }
  }

  if (homeDir === homedir()) applyProxyEnv(next)
  return next
}

export interface ParsedWindowsProxy {
  http?: string
  https?: string
  all?: string
  bypass?: string
}

function normalizeProxyEndpoint(raw: string, defaultScheme = 'http'): string | undefined {
  const s = raw.trim()
  if (!s) return undefined
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(s)) return s
  return `${defaultScheme}://${s}`
}

/** 解析 Windows 注册表 Internet Settings 的 ProxyServer 字符串（支持单地址或 http=...;https=...;socks=... 分协议映射） */
export function parseWindowsProxyServer(raw: string): ParsedWindowsProxy {
  const s = raw.trim()
  if (!s) return {}
  if (!s.includes('=')) {
    const url = normalizeProxyEndpoint(s, 'http')
    return url ? { http: url, https: url, all: url } : {}
  }
  const out: ParsedWindowsProxy = {}
  for (const part of s.split(';')) {
    const eq = part.indexOf('=')
    if (eq <= 0) continue
    const k = part.slice(0, eq).trim().toLowerCase()
    const v = part.slice(eq + 1).trim()
    if (!v) continue
    if (k === 'http') out.http = normalizeProxyEndpoint(v, 'http')
    else if (k === 'https') out.https = normalizeProxyEndpoint(v, 'http')
    else if (k === 'socks' || k === 'socks5') out.all = normalizeProxyEndpoint(v, 'socks5')
    else if (k === 'socks4') out.all = normalizeProxyEndpoint(v, 'socks4')
  }
  if (!out.https && out.http) out.https = out.http
  if (!out.http && out.https) out.http = out.https
  if (!out.all) out.all = out.https ?? out.http
  return out
}

/** 读取 Windows 系统代理（HKCU Internet Settings）；未开启或非 Windows 返回 null */
export function detectWindowsSystemProxy(): ParsedWindowsProxy | null {
  if (process.platform !== 'win32') return null
  try {
    const res = spawnSync(
      'reg',
      ['query', 'HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings'],
      { encoding: 'utf-8', timeout: 1500, windowsHide: true },
    )
    if (res.status !== 0 || !res.stdout) return null
    const text = res.stdout
    const enableMatch = text.match(/^\s*ProxyEnable\s+REG_DWORD\s+0x([0-9a-f]+)/im)
    if (!enableMatch || parseInt(enableMatch[1]!, 16) === 0) return null
    const serverMatch = text.match(/^\s*ProxyServer\s+REG_SZ\s+(.+)$/im)
    if (!serverMatch) return null
    const parsed = parseWindowsProxyServer(serverMatch[1]!)
    if (!parsed.http && !parsed.https && !parsed.all) return null
    const overrideMatch = text.match(/^\s*ProxyOverride\s+REG_SZ\s+(.+)$/im)
    if (overrideMatch) {
      const cleaned = overrideMatch[1]!
        .split(';')
        .map(x => x.trim())
        .filter(x => x && x.toLowerCase() !== '<local>')
        // 将 Windows 风格通配符（*.local / *zhihu.com）转为 POSIX NO_PROXY 兼容后缀（.local / .zhihu.com），跳过带尾部 * 的 IP 段通配
        .map(x => (x.startsWith('*.') ? x.slice(1) : x.startsWith('*') && !x.endsWith('*') ? `.${x.slice(1)}` : x))
        .filter(x => !x.includes('*'))
        .join(',')
      if (cleaned) parsed.bypass = cleaned
    }
    return parsed
  } catch {
    return null
  }
}

/** 获取当前进程实际生效的代理地址（含系统环境变量、手动代理或自动探测到的 Windows 系统代理） */
export function getActiveProxyUrl(protocol: 'http:' | 'https:' = 'https:'): string | undefined {
  const candidates =
    protocol === 'https:'
      ? [process.env.HTTPS_PROXY, process.env.https_proxy, process.env.ALL_PROXY, process.env.all_proxy, process.env.HTTP_PROXY, process.env.http_proxy]
      : [process.env.HTTP_PROXY, process.env.http_proxy, process.env.ALL_PROXY, process.env.all_proxy, process.env.HTTPS_PROXY, process.env.https_proxy]
  for (const c of candidates) {
    if (typeof c === 'string' && c.trim()) return c.trim()
  }
  return undefined
}

/** 供设置页展示：返回当前探测到的系统代理摘要（含启动环境变量或 Windows 注册表代理） */
export function getDetectedSystemProxySummary(): string {
  const fromEnv =
    ORIGINAL_PROXY_ENV.HTTPS_PROXY ||
    ORIGINAL_PROXY_ENV.https_proxy ||
    ORIGINAL_PROXY_ENV.HTTP_PROXY ||
    ORIGINAL_PROXY_ENV.http_proxy ||
    ORIGINAL_PROXY_ENV.ALL_PROXY ||
    ORIGINAL_PROXY_ENV.all_proxy
  if (fromEnv && fromEnv.trim()) return fromEnv.trim()
  const win = detectWindowsSystemProxy()
  return win?.https || win?.http || win?.all || ''
}

/** 将代理策略应用到当前进程的环境变量（影响 Bun/Node fetch 与子进程） */
export function applyProxyEnv(settings: RuntimeSettings = loadRuntimeSettings()): void {
  const keys = ['HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy']
  if (settings.proxyMode === 'manual' && settings.proxyUrl) {
    for (const k of keys) process.env[k] = settings.proxyUrl
    process.env.NO_PROXY = '127.0.0.1,localhost,::1'
    process.env.no_proxy = '127.0.0.1,localhost,::1'
    return
  }
  if (settings.proxyMode === 'direct') {
    for (const k of keys) delete process.env[k]
    process.env.NO_PROXY = '*'
    process.env.no_proxy = '*'
    return
  }
  // system：先恢复启动环境变量；若环境变量未配置，则在 Windows 下自动读取系统代理（Clash/v2rayN/WinINET）
  for (const [k, v] of Object.entries(ORIGINAL_PROXY_ENV)) {
    if (v === undefined) delete process.env[k]
    else process.env[k] = v
  }
  const hasEnvProxy = Boolean(
    process.env.HTTP_PROXY ||
      process.env.HTTPS_PROXY ||
      process.env.ALL_PROXY ||
      process.env.http_proxy ||
      process.env.https_proxy ||
      process.env.all_proxy,
  )
  if (!hasEnvProxy) {
    const winProxy = detectWindowsSystemProxy()
    if (winProxy) {
      if (winProxy.http) {
        process.env.HTTP_PROXY = winProxy.http
        process.env.http_proxy = winProxy.http
      }
      if (winProxy.https) {
        process.env.HTTPS_PROXY = winProxy.https
        process.env.https_proxy = winProxy.https
      }
      if (winProxy.all) {
        process.env.ALL_PROXY = winProxy.all
        process.env.all_proxy = winProxy.all
      }
      const noProxy = ['127.0.0.1', 'localhost', '::1', ...(winProxy.bypass ? [winProxy.bypass] : [])].join(',')
      process.env.NO_PROXY = noProxy
      process.env.no_proxy = noProxy
    }
  }
}

export function getAiRequestTimeoutMs(): number {
  return loadRuntimeSettings().requestTimeoutSec * 1000
}
