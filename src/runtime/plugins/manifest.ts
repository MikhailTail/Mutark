/**
 * 插件清单解析 —— 照搬 cc-haha 语义：白名单字段保留，未知字段静默剥离；
 * plugin.json 缺失/缺 name 时返回 null（调用方决定跳过或按 strict 降级）。
 */

import { existsSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import type { MarketplaceEntry, MarketplaceFile, PluginManifest } from './types.js'

function asString(v: unknown): string | undefined {
  return typeof v === 'string' && v.trim() ? v.trim() : undefined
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
  // mcpServers / hooks / agents / lspServers / userConfig 等未知字段：静默剥离（Mutark 暂不支持）
  return manifest
}

/** 读 <dir>/.claude-plugin/plugin.json；不存在/非法 → null */
export function readManifest(dir: string): PluginManifest | null {
  const file = join(dir, '.claude-plugin', 'plugin.json')
  if (!existsSync(file)) return null
  try {
    return parsePluginManifest(readFileSync(file, 'utf-8'))
  } catch {
    return null
  }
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
