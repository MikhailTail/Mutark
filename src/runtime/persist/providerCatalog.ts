/**
 * 服务端供应商目录（供手机端/远程客户端脱敏读取 & 服务端本地解析真实 API Key）
 *
 * 桌面端通过本地受信任通道 `PUT /api/providers/sync` 把已保存的供应商列表同步到此，
 * API Key 经 `~/.mutark/secret.key` 加密落盘；对手机/远程客户端只暴露 `PublicProviderEntry`
 *（`apiKey: ''` + `hasApiKey: boolean`），手机端创建会话或热切模型时仅传 `providerCardId`，
 * 由服务端在本地查表注入真实 API Key，密钥永不离开本机。
 */

import { randomUUID } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import type { ProviderConfig } from '../proxy/provider.js'
import { decryptSecret, encryptSecret } from './secret.js'

export interface CatalogProviderEntry {
  id: string
  name: string
  providerId: string
  apiFormat: 'anthropic' | 'openai-compat'
  apiKey: string
  baseURL?: string
  defaultModel: string
  models?: string[]
  contextWindow?: number
}

export interface PublicProviderEntry {
  id: string
  name: string
  providerId: string
  apiFormat: 'anthropic' | 'openai-compat'
  apiKey: ''
  hasApiKey: boolean
  baseURL?: string
  defaultModel: string
  models?: string[]
  contextWindow?: number
}

interface StoredCatalog {
  version: 1
  defaultId: string | null
  providers: CatalogProviderEntry[]
}

export function getProviderCatalogPath(homeDir = homedir()): string {
  return join(homeDir, '.mutark', 'provider-catalog.json')
}

function sanitizeEntry(raw: unknown): CatalogProviderEntry | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const r = raw as Record<string, unknown>
  const id = typeof r.id === 'string' ? r.id.trim() : ''
  const name = typeof r.name === 'string' ? r.name.trim() : ''
  const providerId = typeof r.providerId === 'string' ? r.providerId.trim() : ''
  const apiFormat = r.apiFormat === 'openai-compat' ? 'openai-compat' : r.apiFormat === 'anthropic' ? 'anthropic' : null
  const defaultModel = typeof r.defaultModel === 'string' ? r.defaultModel.trim() : ''
  if (!id || !providerId || !apiFormat) return null
  const baseURL = typeof r.baseURL === 'string' && r.baseURL.trim() ? r.baseURL.trim() : undefined
  const models = Array.isArray(r.models)
    ? r.models.filter((m): m is string => typeof m === 'string' && m.trim().length > 0).map(m => m.trim())
    : undefined
  const contextWindow =
    typeof r.contextWindow === 'number' && Number.isFinite(r.contextWindow) && r.contextWindow > 0
      ? Math.round(r.contextWindow)
      : undefined
  const apiKey = typeof r.apiKey === 'string' ? r.apiKey : ''
  return {
    id,
    name: name || providerId,
    providerId,
    apiFormat,
    apiKey,
    ...(baseURL ? { baseURL } : {}),
    defaultModel,
    ...(models && models.length > 0 ? { models } : {}),
    ...(contextWindow ? { contextWindow } : {}),
  }
}

export function loadProviderCatalog(homeDir = homedir()): StoredCatalog {
  const file = getProviderCatalogPath(homeDir)
  if (!existsSync(file)) return { version: 1, defaultId: null, providers: [] }
  try {
    const raw = JSON.parse(readFileSync(file, 'utf-8')) as Record<string, unknown>
    const secretDir = dirname(file)
    const list = Array.isArray(raw.providers) ? raw.providers : []
    const providers: CatalogProviderEntry[] = []
    for (const item of list) {
      const clean = sanitizeEntry(item)
      if (!clean) continue
      let decryptedKey = ''
      if (clean.apiKey) {
        try {
          decryptedKey = decryptSecret(clean.apiKey, secretDir)
        } catch {
          decryptedKey = ''
        }
      }
      providers.push({ ...clean, apiKey: decryptedKey })
    }
    const defaultId =
      typeof raw.defaultId === 'string' && providers.some(p => p.id === raw.defaultId)
        ? raw.defaultId
        : (providers[0]?.id ?? null)
    return { version: 1, defaultId, providers }
  } catch {
    return { version: 1, defaultId: null, providers: [] }
  }
}

/** 桌面端同步供应商列表（加密持久化 API Key）；若某条目 apiKey 为空且已存有旧 key，可选保留 */
export function syncProviderCatalog(
  input: {
    providers: unknown[]
    defaultId?: string | null
  },
  homeDir = homedir(),
): { providers: PublicProviderEntry[]; defaultId: string | null } {
  const existing = loadProviderCatalog(homeDir)
  const existingById = new Map(existing.providers.map(p => [p.id, p]))
  const cleaned: CatalogProviderEntry[] = []
  const seen = new Set<string>()
  for (const raw of Array.isArray(input.providers) ? input.providers : []) {
    const entry = sanitizeEntry(raw)
    if (!entry || seen.has(entry.id)) continue
    seen.add(entry.id)
    const rawObj = raw as Record<string, unknown>
    // 桌面端在 safeStorage 尚未回填时避免意外清空已存的 apiKey
    const keepKey = !entry.apiKey && rawObj.preserveApiKey === true
    const prev = existingById.get(entry.id)
    cleaned.push({
      ...entry,
      apiKey: keepKey && prev ? prev.apiKey : entry.apiKey,
    })
  }
  const defaultId =
    typeof input.defaultId === 'string' && cleaned.some(p => p.id === input.defaultId)
      ? input.defaultId
      : (cleaned[0]?.id ?? null)

  const file = getProviderCatalogPath(homeDir)
  const secretDir = dirname(file)
  mkdirSync(secretDir, { recursive: true })
  const onDisk: StoredCatalog = {
    version: 1,
    defaultId,
    providers: cleaned.map(p => ({
      ...p,
      apiKey: p.apiKey ? encryptSecret(p.apiKey, secretDir) : '',
    })),
  }
  const tmp = `${file}.${randomUUID()}.tmp`
  try {
    writeFileSync(tmp, JSON.stringify(onDisk, null, 2) + '\n', { encoding: 'utf-8', mode: 0o600 })
    renameSync(tmp, file)
  } finally {
    try { rmSync(tmp, { force: true }) } catch { /* ignore */ }
  }
  return toPublicCatalog({ version: 1, defaultId, providers: cleaned })
}

function toPublicCatalog(catalog: StoredCatalog): { providers: PublicProviderEntry[]; defaultId: string | null } {
  return {
    defaultId: catalog.defaultId,
    providers: catalog.providers.map(p => ({
      id: p.id,
      name: p.name,
      providerId: p.providerId,
      apiFormat: p.apiFormat,
      apiKey: '',
      hasApiKey: p.apiKey.length > 0,
      ...(p.baseURL ? { baseURL: p.baseURL } : {}),
      defaultModel: p.defaultModel,
      ...(p.models && p.models.length > 0 ? { models: p.models } : {}),
      ...(p.contextWindow ? { contextWindow: p.contextWindow } : {}),
    })),
  }
}

/** 对手机/远程客户端返回的脱敏供应商列表（永不含明文 apiKey） */
export function getPublicProviderCatalog(homeDir = homedir()): {
  providers: PublicProviderEntry[]
  defaultId: string | null
} {
  return toPublicCatalog(loadProviderCatalog(homeDir))
}

/** 服务端本地按 providerCardId（或缺省默认卡片）解析完整 ProviderConfig（含真实 apiKey） */
export function resolveProviderByCardId(
  cardId?: string | null,
  modelOverride?: string,
  homeDir = homedir(),
): ProviderConfig | null {
  const catalog = loadProviderCatalog(homeDir)
  const target =
    (cardId ? catalog.providers.find(p => p.id === cardId) : undefined) ??
    (catalog.defaultId ? catalog.providers.find(p => p.id === catalog.defaultId) : undefined) ??
    catalog.providers[0]
  if (!target) return null
  return {
    providerId: target.providerId,
    apiFormat: target.apiFormat,
    apiKey: target.apiKey,
    ...(target.baseURL ? { baseURL: target.baseURL } : {}),
    defaultModel: (modelOverride && modelOverride.trim()) || target.defaultModel,
    ...(target.contextWindow ? { contextWindow: target.contextWindow } : {}),
  }
}
