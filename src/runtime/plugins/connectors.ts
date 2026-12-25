/**
 * 连接器（Connectors）—— 1:1 对齐 cc-haha 的 55 项完整市场（3 CLI + 43 远程 MCP + 9 技能工具包）
 *
 * 状态流转：
 *   available → (prepare) → needs_config / needs_auth / enabled
 *   needs_config / needs_auth → (configure apiKey) → enabled（同时自动写入 Mutark mcp.json 并触发连接）
 *   enabled ↔ disabled
 *   any → (remove) → available（清理插件目录、marketplace entry 与 mcp.json 对应项）
 */

import { existsSync, mkdirSync, readFileSync, writeFileSync, rmSync } from 'node:fs'
import { join, resolve, relative, isAbsolute } from 'node:path'
import { homedir } from 'node:os'
import { writeJsonAtomicSync } from '../persist/atomic.js'
import {
  pluginsRoot,
  installFromDir,
  uninstallPlugin,
  loadInstalledPlugins,
  readInstalled,
  writeInstalled,
  assertSafeId,
} from './registry.js'
import { readMarketplaceFile } from './manifest.js'
import { FULL_CONNECTOR_CATALOG, type FullConnectorEntry, type RemoteAuthSpec } from './catalog.js'
import { loadMcpServers, patchMcpServer, removeMcpServer, upsertMcpServer } from '../mcp/config.js'
import type { MarketplaceFile } from './types.js'

export type ConnectorRuntimeState = 'available' | 'needs_config' | 'needs_auth' | 'enabled' | 'disabled'

export interface FullConnectorStatus extends FullConnectorEntry {
  icon: string
  supported: boolean
  installed: boolean
  enabled?: boolean
  installedPlugin?: string
  runtimeState: ConnectorRuntimeState
  hasApiKey: boolean
  supportsApiKey: boolean
  supportsOAuth: boolean
  mcpConfigured: boolean
}

export function getConnectorEntry(id: string): FullConnectorEntry | undefined {
  return FULL_CONNECTOR_CATALOG.find(c => c.id === id)
}

/** 连接器托管 marketplace 根 */
export function connectorsMarketplaceRoot(homeDir?: string): string {
  return join(homeDir ?? homedir(), '.mutark', 'connectors', 'marketplace')
}

function marketplaceFilePath(root: string): string {
  return join(root, '.claude-plugin', 'marketplace.json')
}

export function ensureMarketplace(homeDir?: string): string {
  const root = connectorsMarketplaceRoot(homeDir)
  const file = marketplaceFilePath(root)
  if (!existsSync(file)) {
    mkdirSync(join(root, '.claude-plugin'), { recursive: true })
    const initial: MarketplaceFile = { name: 'mutark-connectors', ownerName: 'Mutark', plugins: [] }
    writeFileSync(file, JSON.stringify(initial, null, 2) + '\n', 'utf-8')
  }
  return root
}

function writeMarketplace(root: string, file: MarketplaceFile): void {
  writeJsonAtomicSync(marketplaceFilePath(root), file)
}

function pickApiKeySpec(entry: FullConnectorEntry): Extract<RemoteAuthSpec, { type: 'api-key' }> | null {
  if (entry.auth?.type === 'api-key') return entry.auth
  if (entry.alternateAuth?.type === 'api-key') return entry.alternateAuth
  return null
}

function supportsOAuth(entry: FullConnectorEntry): boolean {
  return entry.auth?.type === 'oauth' || entry.alternateAuth?.type === 'oauth'
}

function mcpServerIdFor(connectorId: string): string {
  return `conn-${connectorId}`
}

function resolveRuntimeState(entry: FullConnectorEntry, installed: boolean, enabled: boolean, mcpConfigured: boolean): ConnectorRuntimeState {
  if (!installed) return 'available'
  if (entry.transport === 'mcp') {
    const needsCred = entry.auth?.type !== 'none'
    if (needsCred && !mcpConfigured) {
      return entry.auth?.type === 'oauth' && !pickApiKeySpec(entry) ? 'needs_auth' : 'needs_config'
    }
  }
  return enabled ? 'enabled' : 'disabled'
}

/** 合并目录 × 安装态 × MCP 配置态 */
export function listConnectors(opts: { homeDir?: string } = {}): FullConnectorStatus[] {
  const home = opts.homeDir ?? homedir()
  const installed = loadInstalledPlugins({ homeDir: home })
  const byConnector = new Map(installed.filter(p => p.connectorId).map(p => [p.connectorId!, p]))
  const mcpList = loadMcpServers(home)
  const mcpById = new Map(mcpList.map(s => [s.id, s]))

  return FULL_CONNECTOR_CATALOG.map(entry => {
    const p = byConnector.get(entry.id)
    const mcp = mcpById.get(mcpServerIdFor(entry.id))
    const hasApiKey = !!(mcp && (Object.keys(mcp.headers ?? {}).length > 0 || (mcp.url && mcp.url.includes('?'))))
    const mcpConfigured = !!mcp
    const isInstalled = !!p
    const isEnabled = p?.enabled ?? false
    const apiKeySpec = pickApiKeySpec(entry)
    return {
      ...entry,
      icon: entry.id,
      supported: true,
      installed: isInstalled,
      ...(isInstalled ? { enabled: isEnabled, installedPlugin: p!.name } : {}),
      runtimeState: resolveRuntimeState(entry, isInstalled, isEnabled, mcpConfigured),
      hasApiKey,
      supportsApiKey: !!apiKeySpec,
      supportsOAuth: supportsOAuth(entry),
      mcpConfigured,
    }
  })
}

function buildConnectorSkillBody(entry: FullConnectorEntry): string {
  return [
    '---',
    `name: ${entry.id}`,
    `description: ${entry.name}：${entry.description}`,
    'user-invocable: true',
    '---',
    '',
    entry.description,
    '',
    '## 使用示例',
    `- ${entry.example}`,
    '',
    '## 前置要求',
    `- ${entry.requirements}`,
    ...(entry.source ? ['', `官方文档：${entry.source}`] : []),
    '',
    `（本技能由 Mutark「${entry.name}」连接器提供，可在 设置 → 插件 中管理。）`,
  ].join('\n')
}

function registerRemoteMcpServer(entry: FullConnectorEntry, apiKey: string | undefined, home: string): void {
  if (entry.transport !== 'mcp' || !entry.endpoint) return
  let url = entry.endpoint
  const headers: Record<string, string> = {}
  const keySpec = pickApiKeySpec(entry)

  if (apiKey && keySpec) {
    if (keySpec.in === 'header') {
      headers[keySpec.name] = `${keySpec.prefix ?? ''}${apiKey}`
    } else if (keySpec.in === 'query') {
      const u = new URL(url)
      u.searchParams.set(keySpec.name, apiKey)
      url = u.toString()
    }
  } else if (entry.auth?.type !== 'none') {
    // 需要认证但尚未提供 API Key 时，不写入不可用的占位连接
    return
  }

  upsertMcpServer(
    {
      id: mcpServerIdFor(entry.id),
      name: entry.name,
      transport: 'http',
      enabled: true,
      url,
      ...(Object.keys(headers).length > 0 ? { headers } : {}),
      description: `${entry.name} MCP 连接器`,
    },
    home,
  )
}

export function prepareConnector(
  id: string,
  opts: { homeDir?: string; apiKey?: string } = {},
): { pluginName: string; runtimeState: ConnectorRuntimeState } {
  assertSafeId(id)
  const entry = getConnectorEntry(id)
  if (!entry) throw new Error(`未知连接器: ${id}`)

  const home = opts.homeDir ?? homedir()
  const mktRoot = ensureMarketplace(home)

  const staging = join(mktRoot, 'plugins', id)
  mkdirSync(join(staging, '.claude-plugin'), { recursive: true })
  mkdirSync(join(staging, 'skills', id), { recursive: true })
  writeFileSync(
    join(staging, '.claude-plugin', 'plugin.json'),
    JSON.stringify(
      {
        name: id,
        displayName: entry.name,
        version: entry.version ?? '1.0.0',
        description: entry.description,
        keywords: ['connector', entry.category, entry.region, id],
      },
      null,
      2,
    ) + '\n',
    'utf-8',
  )
  writeFileSync(join(staging, 'skills', id, 'SKILL.md'), buildConnectorSkillBody(entry), 'utf-8')

  const mkt = readMarketplaceFile(mktRoot) ?? { name: 'mutark-connectors', plugins: [] }
  const plugins = mkt.plugins.filter(p => p.name !== id)
  plugins.push({ name: id, source: `./plugins/${id}`, description: entry.description, category: entry.category, tags: ['connector', entry.region] })
  writeMarketplace(mktRoot, { ...mkt, plugins })

  const apiKey = opts.apiKey?.trim() || undefined
  let shouldEnable = true
  if (entry.transport === 'mcp') {
    if (entry.auth?.type === 'none' || apiKey) {
      registerRemoteMcpServer(entry, apiKey, home)
      shouldEnable = true
    } else {
      shouldEnable = false
    }
  }

  installFromDir(staging, id, {
    homeDir: home,
    marketplace: 'mutark-connectors',
    connectorId: id,
    enabled: shouldEnable,
  })

  const status = listConnectors({ homeDir: home }).find(c => c.id === id)
  return { pluginName: id, runtimeState: status?.runtimeState ?? (shouldEnable ? 'enabled' : 'needs_config') }
}

/** 保存/更新远程 MCP 连接器的 API Key 并启用 */
export function configureConnector(
  id: string,
  opts: { homeDir?: string; apiKey?: string },
): { runtimeState: ConnectorRuntimeState } {
  assertSafeId(id)
  const entry = getConnectorEntry(id)
  if (!entry) throw new Error(`未知连接器: ${id}`)
  const home = opts.homeDir ?? homedir()
  const apiKey = opts.apiKey?.trim()
  if (entry.transport === 'mcp') {
    if (!apiKey && entry.auth?.type !== 'none') {
      throw new Error('请填写有效的 API Key / Token')
    }
    registerRemoteMcpServer(entry, apiKey, home)
  }
  const root = pluginsRoot(home)
  const installed = readInstalled(root)
  if (installed.plugins[id]) {
    installed.plugins[id]!.enabled = true
    writeInstalled(root, installed)
  } else {
    prepareConnector(id, { homeDir: home, apiKey })
  }
  const status = listConnectors({ homeDir: home }).find(c => c.id === id)
  return { runtimeState: status?.runtimeState ?? 'enabled' }
}

export function authenticateConnector(id: string, opts: { homeDir?: string } = {}): void {
  assertSafeId(id)
  const entry = getConnectorEntry(id)
  const home = opts.homeDir ?? homedir()
  const root = pluginsRoot(home)
  const installed = readInstalled(root)
  const rec = installed.plugins[id]
  if (!rec || rec.connectorId !== id) throw new Error(`连接器未安装: ${id}`)
  if (entry?.transport === 'mcp' && entry.auth?.type === 'oauth' && !pickApiKeySpec(entry)) {
    const mcpExists = loadMcpServers(home).some(s => s.id === mcpServerIdFor(id))
    if (!mcpExists) {
      throw new Error(
        `连接器「${entry.name}」仅支持 OAuth 认证，当前桌面端暂未内置交互式 OAuth 流程；请在「设置 → MCP」手动配置其远程端点与凭据后再启用。`,
      )
    }
  }
  rec.enabled = true
  writeInstalled(root, installed)
  try {
    patchMcpServer(mcpServerIdFor(id), { enabled: true }, home)
  } catch {
    /* 非 MCP 连接器忽略 */
  }
}

export function removeConnector(id: string, opts: { homeDir?: string } = {}): void {
  assertSafeId(id)
  const home = opts.homeDir ?? homedir()
  uninstallPlugin(id, { homeDir: home })
  removeMcpServer(mcpServerIdFor(id), home)
  const mktRoot = connectorsMarketplaceRoot(home)
  const mkt = readMarketplaceFile(mktRoot)
  if (mkt) {
    writeMarketplace(mktRoot, { ...mkt, plugins: mkt.plugins.filter(p => p.name !== id) })
  }
  const staging = resolve(join(mktRoot, 'plugins', id))
  const rel = relative(resolve(join(mktRoot, 'plugins')), staging)
  if (rel.startsWith('..') || isAbsolute(rel)) throw new Error(`路径越出连接器目录: ${id}`)
  if (existsSync(staging)) rmSync(staging, { recursive: true, force: true })
}

export function connectorSkillPreview(id: string, opts: { homeDir?: string } = {}): string | null {
  const root = pluginsRoot(opts.homeDir)
  const file = join(root, 'installed', id, 'skills', id, 'SKILL.md')
  if (!existsSync(file)) return null
  try {
    return readFileSync(file, 'utf-8')
  } catch {
    return null
  }
}
