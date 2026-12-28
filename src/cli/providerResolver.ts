/**
 * Mutark CLI Provider 解析器
 *
 * 优先级：
 *   1. 若指定了 `--provider <名称或ID>` → 在桌面端同步目录 ~/.mutark/provider-catalog.json 中查找；
 *   2. 若环境变量提供了显式凭据（MUTARK_API_KEY / ANTHROPIC_API_KEY / OPENAI_API_KEY）
 *      且桌面端目录为空或设置了 MUTARK_API_KEY → 走环境变量配置；
 *   3. 默认复用桌面端已配置的供应商目录（~/.mutark/provider-catalog.json + secret.key 加密 API Key），
 *      实现与 Mutark 桌面端零重复配置共享；
 *   4. 若指定了 `--model`，覆盖默认模型。
 */

import { homedir } from 'node:os'
import { loadProviderCatalog, type CatalogProviderEntry } from '../runtime/persist/providerCatalog.js'
import type { ProviderConfig } from '../runtime/proxy/provider.js'

export interface ResolvedCliProvider {
  provider: ProviderConfig
  model: string
  label: string
  source: 'catalog' | 'env'
  catalogId?: string
}

function catalogEntryToProvider(entry: CatalogProviderEntry, modelOverride?: string): ResolvedCliProvider {
  const model = modelOverride?.trim() || entry.defaultModel
  if (!model) {
    throw new Error(`供应商 "${entry.name}" 未配置默认模型，请通过 --model 指定或在桌面端设置`)
  }
  const provider: ProviderConfig = {
    providerId: entry.providerId,
    apiFormat: entry.apiFormat,
    apiKey: entry.apiKey,
    ...(entry.baseURL ? { baseURL: entry.baseURL } : {}),
    defaultModel: model,
    ...(entry.contextWindow ? { contextWindow: entry.contextWindow, contextWindowExplicit: true } : {}),
  }
  return {
    provider,
    model,
    label: entry.name,
    source: 'catalog',
    catalogId: entry.id,
  }
}

function matchCatalogEntry(entries: CatalogProviderEntry[], selector: string): CatalogProviderEntry | null {
  const q = selector.trim().toLowerCase()
  if (!q) return null
  return (
    entries.find(e => e.id.toLowerCase() === q) ??
    entries.find(e => e.name.toLowerCase() === q) ??
    entries.find(e => e.providerId.toLowerCase() === q) ??
    entries.find(e => e.name.toLowerCase().includes(q) || e.providerId.toLowerCase().includes(q)) ??
    null
  )
}

function resolveFromEnv(
  env: NodeJS.ProcessEnv,
  modelOverride?: string,
): ResolvedCliProvider | null {
  const mutarkKey = env.MUTARK_API_KEY?.trim()
  const anthropicKey = env.ANTHROPIC_API_KEY?.trim() || env.ANTHROPIC_AUTH_TOKEN?.trim()
  const openaiKey = env.OPENAI_API_KEY?.trim()

  if (mutarkKey) {
    const apiFormat = env.MUTARK_API_FORMAT?.trim() === 'openai-compat' ? 'openai-compat' : 'anthropic'
    const baseURL = env.MUTARK_BASE_URL?.trim() || undefined
    const model =
      modelOverride?.trim() ||
      env.MUTARK_MODEL?.trim() ||
      (apiFormat === 'anthropic' ? 'claude-sonnet-4-5-20250929' : 'gpt-4o')
    return {
      provider: {
        providerId: 'env-mutark',
        apiFormat,
        apiKey: mutarkKey,
        ...(baseURL ? { baseURL } : {}),
        defaultModel: model,
      },
      model,
      label: `Env (${apiFormat})`,
      source: 'env',
    }
  }

  if (anthropicKey) {
    const baseURL = env.ANTHROPIC_BASE_URL?.trim() || undefined
    const model = modelOverride?.trim() || env.ANTHROPIC_MODEL?.trim() || 'claude-sonnet-4-5-20250929'
    return {
      provider: {
        providerId: 'anthropic',
        apiFormat: 'anthropic',
        apiKey: anthropicKey,
        ...(baseURL ? { baseURL } : {}),
        defaultModel: model,
      },
      model,
      label: 'Env (Anthropic)',
      source: 'env',
    }
  }

  if (openaiKey) {
    const baseURL = env.OPENAI_BASE_URL?.trim() || 'https://api.openai.com/v1'
    const model = modelOverride?.trim() || env.OPENAI_MODEL?.trim() || 'gpt-4o'
    return {
      provider: {
        providerId: 'openai',
        apiFormat: 'openai-compat',
        apiKey: openaiKey,
        baseURL,
        defaultModel: model,
      },
      model,
      label: 'Env (OpenAI)',
      source: 'env',
    }
  }

  return null
}

export function resolveCliProvider(options: {
  providerSelector?: string
  modelOverride?: string
  homeDir?: string
  env?: NodeJS.ProcessEnv
} = {}): ResolvedCliProvider {
  const homeDir = options.homeDir ?? homedir()
  const env = options.env ?? process.env
  const catalog = loadProviderCatalog(homeDir)

  // 1. 显式指定 --provider：优先查桌面端目录
  if (options.providerSelector) {
    const matched = matchCatalogEntry(catalog.providers, options.providerSelector)
    if (!matched) {
      const names = catalog.providers.map(p => `${p.name} (${p.id})`).join('、') || '无'
      throw new Error(`未找到供应商 "${options.providerSelector}"。当前已同步供应商：${names}`)
    }
    return catalogEntryToProvider(matched, options.modelOverride)
  }

  // 2. 显式 MUTARK_API_KEY 优先覆盖目录
  if (env.MUTARK_API_KEY?.trim()) {
    const fromMutarkEnv = resolveFromEnv(env, options.modelOverride)
    if (fromMutarkEnv) return fromMutarkEnv
  }

  // 3. 桌面端默认供应商（自动复用已加密保存的 API Key 与 Base URL）
  if (catalog.providers.length > 0) {
    const defaultEntry =
      (catalog.defaultId ? catalog.providers.find(p => p.id === catalog.defaultId) : undefined) ??
      catalog.providers[0]!
    if (defaultEntry.apiKey || defaultEntry.providerId === 'ollama' || defaultEntry.providerId === 'lmstudio') {
      return catalogEntryToProvider(defaultEntry, options.modelOverride)
    }
  }

  // 4. 回退 ANTHROPIC_API_KEY / OPENAI_API_KEY 环境变量
  const fromEnv = resolveFromEnv(env, options.modelOverride)
  if (fromEnv) return fromEnv

  // 5. 若目录里有未填 Key 的条目仍报错提示
  throw new Error(
    '尚未检测到可用的模型供应商配置。\n' +
      '请先在 Mutark 桌面端「设置 → 模型与供应商」中保存供应商（CLI 将自动共享），\n' +
      '或设置环境变量 ANTHROPIC_API_KEY / OPENAI_API_KEY / MUTARK_API_KEY 后重试。',
  )
}

export function listCatalogProviders(homeDir = homedir()) {
  return loadProviderCatalog(homeDir)
}
