/**
 * MCP 服务器配置读写 —— 持久化到 ~/.mutark/mcp.json
 */

import { randomUUID } from 'node:crypto'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { getEffectiveMcpConfigPath } from '../persist/storagePaths.js'
import { decryptSecret, encryptSecret } from '../persist/secret.js'
import { readJsonSafeSync, writeJsonAtomicSync } from '../persist/atomic.js'

/** 返回给前端时的脱敏占位符；编辑回传保持该值时自动沿用磁盘已保存的真实密钥 */
export const MCP_SECRET_MASK = '••••••••'

const SENSITIVE_KEY_RE = /key|token|secret|pass|pwd|auth|cookie|cred|bearer|private|pat|sig/i
const SENSITIVE_VAL_RE = /^(?:Bearer\s+|Basic\s+|sk-|gh[pousr]_|xox[baprs]-|AIza|AKIA)/i
const NON_SECRET_HEADERS = new Set(['accept', 'content-type', 'user-agent', 'accept-language', 'cache-control'])

function mcpSecretDir(homeDir = homedir()): string {
  return join(homeDir, '.mutark')
}

function isSensitiveEnvEntry(key: string, val: string): boolean {
  return SENSITIVE_KEY_RE.test(key) || SENSITIVE_VAL_RE.test(val.trim())
}

function isSensitiveHeaderKey(key: string): boolean {
  return !NON_SECRET_HEADERS.has(key.trim().toLowerCase())
}

function transformUrlSecrets(
  rawUrl: string,
  fn: (key: string, val: string) => string,
): string {
  try {
    const u = new URL(rawUrl)
    let changed = false
    for (const [k, v] of [...u.searchParams.entries()]) {
      if (SENSITIVE_KEY_RE.test(k) && v) {
        const next = fn(k, v)
        if (next !== v) {
          u.searchParams.set(k, next)
          changed = true
        }
      }
    }
    return changed ? u.toString() : rawUrl
  } catch {
    return rawUrl
  }
}

function encryptMcpServerForDisk(s: McpServerConfig, secDir: string): McpServerConfig {
  const next: McpServerConfig = { ...s }
  if (s.env) {
    const env: Record<string, string> = {}
    for (const [k, v] of Object.entries(s.env)) {
      env[k] = isSensitiveEnvEntry(k, v) ? encryptSecret(v, secDir) : v
    }
    next.env = env
  }
  if (s.headers) {
    const headers: Record<string, string> = {}
    for (const [k, v] of Object.entries(s.headers)) {
      headers[k] = isSensitiveHeaderKey(k) ? encryptSecret(v, secDir) : v
    }
    next.headers = headers
  }
  if (s.url) {
    next.url = transformUrlSecrets(s.url, (_k, v) => encryptSecret(v, secDir))
  }
  return next
}

function decryptMcpServerFromDisk(s: McpServerConfig, secDir: string): McpServerConfig {
  const safeDec = (v: string) => {
    try {
      return decryptSecret(v, secDir)
    } catch {
      return ''
    }
  }
  const next: McpServerConfig = { ...s }
  if (s.env) {
    const env: Record<string, string> = {}
    for (const [k, v] of Object.entries(s.env)) env[k] = safeDec(v)
    next.env = env
  }
  if (s.headers) {
    const headers: Record<string, string> = {}
    for (const [k, v] of Object.entries(s.headers)) headers[k] = safeDec(v)
    next.headers = headers
  }
  if (s.url) {
    next.url = transformUrlSecrets(s.url, (_k, v) => safeDec(v))
  }
  return next
}

/** 面向 REST API 响应对 MCP 配置中的敏感 env / headers / URL 鉴权参数做脱敏 */
export function maskMcpServerSecrets<T extends Partial<McpServerConfig>>(s: T): T {
  const next: T = { ...s }
  if (s.env) {
    const env: Record<string, string> = {}
    for (const [k, v] of Object.entries(s.env)) {
      env[k] = isSensitiveEnvEntry(k, v) && v ? MCP_SECRET_MASK : v
    }
    next.env = env
  }
  if (s.headers) {
    const headers: Record<string, string> = {}
    for (const [k, v] of Object.entries(s.headers)) {
      headers[k] = isSensitiveHeaderKey(k) && v ? MCP_SECRET_MASK : v
    }
    next.headers = headers
  }
  if (s.url) {
    next.url = transformUrlSecrets(s.url, () => MCP_SECRET_MASK)
  }
  return next
}

/** 当客户端编辑表单回传脱敏占位符时，保留磁盘上原有的真实密钥 */
function restoreMaskedSecrets(incoming: McpServerConfig, existing?: McpServerConfig): McpServerConfig {
  if (!existing) return incoming
  const next: McpServerConfig = { ...incoming }
  if (incoming.env && existing.env) {
    const env: Record<string, string> = {}
    for (const [k, v] of Object.entries(incoming.env)) {
      env[k] = v === MCP_SECRET_MASK && existing.env[k] !== undefined ? existing.env[k]! : v
    }
    next.env = env
  }
  if (incoming.headers && existing.headers) {
    const headers: Record<string, string> = {}
    for (const [k, v] of Object.entries(incoming.headers)) {
      headers[k] = v === MCP_SECRET_MASK && existing.headers[k] !== undefined ? existing.headers[k]! : v
    }
    next.headers = headers
  }
  if (incoming.url && existing.url) {
    try {
      const prevUrl = new URL(existing.url)
      next.url = transformUrlSecrets(incoming.url, (k, v) => {
        if (v === MCP_SECRET_MASK) {
          const prevVal = prevUrl.searchParams.get(k)
          if (prevVal) return prevVal
        }
        return v
      })
    } catch {
      /* ignore */
    }
  }
  return next
}

export type McpTransport = 'stdio' | 'http'

export interface McpServerConfig {
  id: string
  name: string
  transport: McpTransport
  enabled: boolean
  /** stdio: 可执行命令（例如 npx / node / python） */
  command?: string
  /** stdio: 命令参数列表 */
  args?: string[]
  /** stdio: 环境变量 */
  env?: Record<string, string>
  /** http: MCP 端点 URL */
  url?: string
  /** http: 自定义请求头 */
  headers?: Record<string, string>
  /** 可选说明 */
  description?: string
}

interface McpConfigFile {
  servers: McpServerConfig[]
}

export function getMcpConfigPath(homeDir = homedir()): string {
  return getEffectiveMcpConfigPath(homeDir)
}

function sanitizeStringMap(raw: unknown): Record<string, string> | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined
  const out: Record<string, string> = {}
  for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
    if (k.trim() && v != null) out[k.trim()] = String(v)
  }
  return Object.keys(out).length > 0 ? out : undefined
}

export function normalizeMcpServer(raw: unknown): McpServerConfig | null {
  if (!raw || typeof raw !== 'object') return null
  const o = raw as Record<string, unknown>
  const name = typeof o.name === 'string' ? o.name.trim() : ''
  const id = typeof o.id === 'string' && o.id.trim() ? o.id.trim() : name.toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^-|-$/g, '')
  if (!id || !name) return null
  const transport: McpTransport = o.transport === 'http' ? 'http' : 'stdio'
  const args = Array.isArray(o.args) ? o.args.map(String) : undefined
  return {
    id,
    name,
    transport,
    enabled: typeof o.enabled === 'boolean' ? o.enabled : true,
    ...(transport === 'stdio'
      ? {
          command: typeof o.command === 'string' ? o.command.trim() : '',
          ...(args && args.length > 0 ? { args } : {}),
          ...(sanitizeStringMap(o.env) ? { env: sanitizeStringMap(o.env) } : {}),
        }
      : {
          url: typeof o.url === 'string' ? o.url.trim() : '',
          ...(sanitizeStringMap(o.headers) ? { headers: sanitizeStringMap(o.headers) } : {}),
        }),
    ...(typeof o.description === 'string' && o.description.trim() ? { description: o.description.trim() } : {}),
  }
}

export function loadMcpServers(homeDir = homedir()): McpServerConfig[] {
  const path = getMcpConfigPath(homeDir)
  const res = readJsonSafeSync<Partial<McpConfigFile>>(path)
  if (!res.ok) return []
  const parsed = res.data
  if (!parsed || !Array.isArray(parsed.servers)) return []
  const secDir = mcpSecretDir(homeDir)
  return parsed.servers
    .map(normalizeMcpServer)
    .filter((x): x is McpServerConfig => !!x)
    .map(s => decryptMcpServerFromDisk(s, secDir))
}

export function saveMcpServers(servers: McpServerConfig[], homeDir = homedir()): McpServerConfig[] {
  const path = getMcpConfigPath(homeDir)
  const secDir = mcpSecretDir(homeDir)
  const data: McpConfigFile = { servers: servers.map(s => encryptMcpServerForDisk(s, secDir)) }
  writeJsonAtomicSync(path, data)
  return servers
}

export function upsertMcpServer(input: unknown, homeDir = homedir()): McpServerConfig {
  const server = normalizeMcpServer(input)
  if (!server) throw new Error('MCP 服务器配置无效（至少需要名称）')
  if (server.transport === 'stdio' && !server.command) {
    throw new Error('stdio 类型需要填写命令（command）')
  }
  if (server.transport === 'http' && !server.url) {
    throw new Error('http 类型需要填写端点 URL')
  }
  const list = loadMcpServers(homeDir)
  const idx = list.findIndex(s => s.id === server.id)
  const resolved = idx >= 0 ? restoreMaskedSecrets(server, list[idx]) : server
  if (idx >= 0) list[idx] = resolved
  else list.push(resolved)
  saveMcpServers(list, homeDir)
  return resolved
}

export function patchMcpServer(id: string, patch: Partial<McpServerConfig>, homeDir = homedir()): McpServerConfig | null {
  const list = loadMcpServers(homeDir)
  const idx = list.findIndex(s => s.id === id)
  if (idx < 0) return null
  const merged = normalizeMcpServer({ ...list[idx], ...patch, id })
  if (!merged) return null
  const resolved = restoreMaskedSecrets(merged, list[idx])
  list[idx] = resolved
  saveMcpServers(list, homeDir)
  return resolved
}

export function removeMcpServer(id: string, homeDir = homedir()): boolean {
  const list = loadMcpServers(homeDir)
  const next = list.filter(s => s.id !== id)
  if (next.length === list.length) return false
  saveMcpServers(next, homeDir)
  return true
}
