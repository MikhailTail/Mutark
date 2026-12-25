/**
 * Mutark 运行时全局设置 —— 持久化到 ~/.mutark/runtime-settings.json
 *
 * 包含：
 *   - 代理设置（direct / system / manual + proxyUrl）
 *   - AI 请求超时时间（requestTimeoutSec，默认 120s，范围 15..600s）
 *   - WebSearch 搜索设置（auto / anthropic / tavily / brave / deepseek / duckduckgo / disabled + 各供应商 API Key）
 */

import { randomUUID } from 'node:crypto'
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
  // system：恢复进程启动时的原始代理环境变量
  for (const [k, v] of Object.entries(ORIGINAL_PROXY_ENV)) {
    if (v === undefined) delete process.env[k]
    else process.env[k] = v
  }
}

export function getAiRequestTimeoutMs(): number {
  return loadRuntimeSettings().requestTimeoutSec * 1000
}
