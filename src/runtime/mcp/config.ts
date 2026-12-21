/**
 * MCP 服务器配置读写 —— 持久化到 ~/.mutark/mcp.json
 */

import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname } from 'node:path'
import { getEffectiveMcpConfigPath } from '../persist/storagePaths.js'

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
  try {
    if (!existsSync(path)) return []
    const parsed = JSON.parse(readFileSync(path, 'utf8')) as Partial<McpConfigFile>
    if (!Array.isArray(parsed.servers)) return []
    return parsed.servers.map(normalizeMcpServer).filter((x): x is McpServerConfig => !!x)
  } catch {
    return []
  }
}

export function saveMcpServers(servers: McpServerConfig[], homeDir = homedir()): McpServerConfig[] {
  const path = getMcpConfigPath(homeDir)
  mkdirSync(dirname(path), { recursive: true })
  const data: McpConfigFile = { servers }
  writeFileSync(path, JSON.stringify(data, null, 2), 'utf8')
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
  if (idx >= 0) list[idx] = server
  else list.push(server)
  saveMcpServers(list, homeDir)
  return server
}

export function patchMcpServer(id: string, patch: Partial<McpServerConfig>, homeDir = homedir()): McpServerConfig | null {
  const list = loadMcpServers(homeDir)
  const idx = list.findIndex(s => s.id === id)
  if (idx < 0) return null
  const merged = normalizeMcpServer({ ...list[idx], ...patch, id })
  if (!merged) return null
  list[idx] = merged
  saveMcpServers(list, homeDir)
  return merged
}

export function removeMcpServer(id: string, homeDir = homedir()): boolean {
  const list = loadMcpServers(homeDir)
  const next = list.filter(s => s.id !== id)
  if (next.length === list.length) return false
  saveMcpServers(next, homeDir)
  return true
}
