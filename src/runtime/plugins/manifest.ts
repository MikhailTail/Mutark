/**
 * 插件清单解析 —— 照搬 cc-haha 语义：白名单字段保留，未知字段静默剥离；
 * plugin.json 缺失/缺 name 时返回 null（调用方决定跳过或按 strict 降级）。
 */

import { existsSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import type { MarketplaceEntry, MarketplaceFile, PluginManifest, PluginMcpServerSpec } from './types.js'

function asString(v: unknown): string | undefined {
  return typeof v === 'string' && v.trim() ? v.trim() : undefined
}

function asStringMap(v: unknown): Record<string, string> | undefined {
  if (!v || typeof v !== 'object' || Array.isArray(v)) return undefined
  const out: Record<string, string> = {}
  for (const [k, val] of Object.entries(v as Record<string, unknown>)) {
    if (k.trim() && val != null) out[k.trim()] = String(val)
  }
  return Object.keys(out).length > 0 ? out : undefined
}

function parseMcpServerSpec(raw: unknown): PluginMcpServerSpec | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const o = raw as Record<string, unknown>
  const command = asString(o.command)
  const url = asString(o.url)
  if (!command && !url) return null
  const transport: 'stdio' | 'http' = o.transport === 'http' || (!command && !!url) ? 'http' : 'stdio'
  const args = Array.isArray(o.args) ? o.args.map(String) : undefined
  const cwd = asString(o.cwd)
  const env = asStringMap(o.env)
  const headers = asStringMap(o.headers)
  const timeoutSeconds = typeof o.timeoutSeconds === 'number' && Number.isFinite(o.timeoutSeconds) && o.timeoutSeconds > 0
    ? o.timeoutSeconds
    : undefined
  const description = asString(o.description)
  return {
    transport,
    ...(command ? { command } : {}),
    ...(args && args.length > 0 ? { args } : {}),
    ...(cwd ? { cwd } : {}),
    ...(env ? { env } : {}),
    ...(url ? { url } : {}),
    ...(headers ? { headers } : {}),
    ...(timeoutSeconds ? { timeoutSeconds } : {}),
    ...(description ? { description } : {}),
  }
}

export function parseMcpServersMap(raw: unknown): Record<string, PluginMcpServerSpec> | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined
  const obj = raw as Record<string, unknown>
  const container =
    obj.mcpServers && typeof obj.mcpServers === 'object' && !Array.isArray(obj.mcpServers)
      ? (obj.mcpServers as Record<string, unknown>)
      : obj
  const out: Record<string, PluginMcpServerSpec> = {}
  for (const [k, v] of Object.entries(container)) {
    const key = k.trim()
    if (!key) continue
    const spec = parseMcpServerSpec(v)
    if (spec) out[key] = spec
  }
  return Object.keys(out).length > 0 ? out : undefined
}

/** 解析 plugin.json 原文；缺 name → null */
export function parsePluginManifest(raw: string): PluginManifest | null {
  let obj: Record<string, unknown>
  try {
    obj = JSON.parse(raw) as Record<string, unknown>
  } catch {
    return null
  }
  const name = asString(obj.name)
  if (!name) return null
  const manifest: PluginManifest = { name }
  const displayName = asString(obj.displayName)
  if (displayName) manifest.displayName = displayName
  const version = asString(obj.version)
  if (version) manifest.version = version
  const description = asString(obj.description)
  if (description) manifest.description = description
  if (typeof obj.author === 'string' || (obj.author && typeof obj.author === 'object')) {
    manifest.author = obj.author as PluginManifest['author']
  }
  if (Array.isArray(obj.keywords)) {
    const kw = obj.keywords.filter((k): k is string => typeof k === 'string')
    if (kw.length > 0) manifest.keywords = kw
  }
  if (Array.isArray(obj.skills)) {
    const sk = obj.skills.filter((s): s is string => typeof s === 'string')
    if (sk.length > 0) manifest.skills = sk
  } else if (typeof obj.skills === 'string') {
    manifest.skills = [obj.skills]
  }
  if (Array.isArray(obj.rules)) {
    const r = obj.rules.filter((s): s is string => typeof s === 'string')
    if (r.length > 0) manifest.rules = r
  } else if (typeof obj.rules === 'string') {
    manifest.rules = [obj.rules]
  }
  const mcpServers = parseMcpServersMap(obj.mcpServers)
  if (mcpServers) manifest.mcpServers = mcpServers
  return manifest
}

/** 读 <dir>/.claude-plugin/plugin.json 或 <dir>/plugin.json；不存在/非法 → null */
export function readManifest(dir: string): PluginManifest | null {
  const candidates = [
    join(dir, '.claude-plugin', 'plugin.json'),
    join(dir, 'plugin.json'),
  ]
  for (const file of candidates) {
    if (!existsSync(file)) continue
    try {
      const m = parsePluginManifest(readFileSync(file, 'utf-8'))
      if (m) return m
    } catch {
      /* continue */
    }
  }
  return null
}

/** 读 <dir>/mcp_config.json（或 manifest 内联 mcpServers） */
export function readPluginMcpConfig(dir: string, manifest?: PluginManifest | null): Record<string, PluginMcpServerSpec> {
  const out: Record<string, PluginMcpServerSpec> = { ...(manifest?.mcpServers ?? {}) }
  const mcpFile = join(dir, 'mcp_config.json')
  if (existsSync(mcpFile)) {
    try {
      const parsed = parseMcpServersMap(JSON.parse(readFileSync(mcpFile, 'utf-8')))
      if (parsed) Object.assign(out, parsed)
    } catch {
      /* ignore invalid mcp_config.json */
    }
  }
  return out
}

/** 读 <dir>/.claude-plugin/marketplace.json；不存在/非法 → null */
export function readMarketplaceFile(dir: string): MarketplaceFile | null {
  const file = join(dir, '.claude-plugin', 'marketplace.json')
  if (!existsSync(file)) return null
  try {
    const obj = JSON.parse(readFileSync(file, 'utf-8')) as Record<string, unknown>
    const name = asString(obj.name)
    if (!name || !Array.isArray(obj.plugins)) return null
    const plugins: MarketplaceEntry[] = []
    for (const e of obj.plugins) {
      if (!e || typeof e !== 'object') continue
      const entry = e as Record<string, unknown>
      const en = asString(entry.name)
      const src = asString(entry.source)
      if (!en || !src) continue
      const out: MarketplaceEntry = { name: en, source: src }
      const d = asString(entry.description)
      if (d) out.description = d
      const c = asString(entry.category)
      if (c) out.category = c
      if (Array.isArray(entry.tags)) {
        const tags = entry.tags.filter((t): t is string => typeof t === 'string')
        if (tags.length > 0) out.tags = tags
      }
      if (typeof entry.strict === 'boolean') out.strict = entry.strict
      plugins.push(out)
    }
    return { name, ownerName: asString(obj.ownerName), plugins }
  } catch {
    return null
  }
}
