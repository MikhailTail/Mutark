/**
 * Provider 探测 —— 拉取模型列表 + 测试连通性
 *
 * 参考 cc-haha src/server/services/providerModelCatalog 与 diagnosticsService：
 *   - getModels: 尝试 GET {baseURL}/v1/models 或 {baseURL}/models，解析 data[].id
 *   - testConnection: 发一个最小 messages 请求，判断鉴权 + 网络是否可用
 *
 * 两类协议分别处理：
 *   - anthropic: 用 x-api-key + anthropic-version 头，POST {base}/v1/messages
 *   - openai-compat: 用 Authorization: Bearer，GET {base}/models、POST {base}/chat/completions
 */

import type { ApiFormat } from './provider.js'
import { resolveChatEndpoint, resolveModelsCandidates } from './urlUtils.js'

export type { ApiFormat }

export interface ProbeConfig {
  apiFormat: ApiFormat
  baseURL?: string
  apiKey: string
  model?: string
}

export interface ModelsResult {
  ok: boolean
  models: string[]
  error?: string
  endpointTried?: string
  /** 模型 id → 上下文窗口（仅收集到有效数值的模型） */
  contextWindows?: Record<string, number>
}

export interface TestResult {
  ok: boolean
  latencyMs?: number
  error?: string
  /** 成功时返回模型实际回显，便于确认 */
  sample?: string
}

/** /models 返回的单个模型条目（兼容各网关顶层与嵌套字段名） */
interface ModelEntry {
  id?: string
  slug?: string
  [key: string]: unknown
}

function modelEntryId(e: ModelEntry | null | undefined): string | undefined {
  if (!e || typeof e !== 'object') return undefined
  if (typeof e.id === 'string' && e.id) return e.id
  if (typeof e.slug === 'string' && e.slug) return e.slug
  return undefined
}

function toPositiveInt(v: unknown): number | undefined {
  if (typeof v === 'number' && Number.isFinite(v) && v > 0) return Math.round(v)
  if (typeof v === 'string' && /^\d+$/.test(v.trim())) {
    const n = Number(v.trim())
    if (Number.isFinite(n) && n > 0) return n
  }
  return undefined
}

const CONTEXT_WINDOW_KEYS = [
  'context_length',
  'context_window',
  'max_context_length',
  'max_context_tokens',
  'max_context_window_tokens',
  'max_model_len',
  'max_input_tokens',
  'input_token_limit',
  'contextLength',
  'contextWindow',
  'maxContextLength',
  'maxContextTokens',
  'maxContextWindowTokens',
  'maxModelLen',
  'maxInputTokens',
  'inputTokenLimit',
]

function extractWindowFromObject(obj: unknown): number | undefined {
  if (!obj || typeof obj !== 'object') return undefined
  const rec = obj as Record<string, unknown>
  for (const k of CONTEXT_WINDOW_KEYS) {
    const v = toPositiveInt(rec[k])
    if (v && v >= 4096) return v
  }
  return undefined
}

/** 从模型条目里提取上下文窗口（兼容顶层、camelCase 及嵌套元数据对象） */
function collectContextWindows(entries: ModelEntry[]): Record<string, number> | undefined {
  const out: Record<string, number> = {}
  let any = false
  for (const e of entries) {
    const id = modelEntryId(e)
    if (!id) continue
    const nestedLimits = (e.limits as Record<string, unknown> | undefined)
    const capLimits = ((e.capabilities as Record<string, unknown> | undefined)?.limits as Record<string, unknown> | undefined)
    const w =
      extractWindowFromObject(e) ??
      extractWindowFromObject(nestedLimits) ??
      toPositiveInt(nestedLimits?.context) ??
      toPositiveInt(nestedLimits?.input) ??
      extractWindowFromObject(capLimits) ??
      extractWindowFromObject(e.top_provider) ??
      extractWindowFromObject(e.architecture) ??
      extractWindowFromObject(e.meta) ??
      extractWindowFromObject(e.metadata) ??
      extractWindowFromObject(e.parameters) ??
      extractWindowFromObject(e.config) ??
      extractWindowFromObject(e.model_info)
    if (w && w >= 4096) {
      out[id] = w
      any = true
    }
  }
  return any ? out : undefined
}

/** 在 /models 返回的窗口表中按精确 / 忽略大小写 / 去前缀匹配模型名 */
export function findContextWindowForModel(
  map: Record<string, number> | undefined,
  model: string,
): number | undefined {
  if (!map || !model) return undefined
  const direct = map[model]
  if (direct && direct > 0) return direct
  const lower = model.toLowerCase()
  const tail = lower.includes('/') ? lower.split('/').pop()! : lower
  for (const [k, v] of Object.entries(map)) {
    if (!v || v <= 0) continue
    const kl = k.toLowerCase()
    if (kl === lower) return v
    const kTail = kl.includes('/') ? kl.split('/').pop()! : kl
    if (kTail === tail) return v
  }
  return undefined
}

function authHeaders(cfg: ProbeConfig): Record<string, string> {
  if (cfg.apiFormat === 'anthropic') {
    return {
      'x-api-key': cfg.apiKey,
      'anthropic-version': '2023-06-01',
      'content-type': 'application/json',
    }
  }
  return {
    authorization: `Bearer ${cfg.apiKey}`,
    'content-type': 'application/json',
  }
}

/** 拉取模型列表 */
export async function fetchModels(cfg: ProbeConfig, signal?: AbortSignal): Promise<ModelsResult> {
  const candidates = resolveModelsCandidates(cfg.baseURL, cfg.apiFormat)
  let lastError = ''
  for (const endpoint of candidates) {
    try {
      const res = await fetch(endpoint, {
        method: 'GET',
        headers: authHeaders(cfg),
        signal,
      })
      if (!res.ok) {
        lastError = `HTTP ${res.status}: ${(await res.text()).slice(0, 200)}`
        continue
      }
      const text = await res.text()
      // 跳过返回 HTML 的端点（多为前端路由兜底，不是 API）
      if (/^\s*</.test(text)) {
        lastError = '该端点返回网页而非 API（多为网关/代理不支持 /models）'
        continue
      }
      let data: { data?: ModelEntry[]; models?: ModelEntry[] } | ModelEntry[]
      try {
        data = JSON.parse(text)
      } catch {
        lastError = '返回内容不是 JSON'
        continue
      }
      const entries = Array.isArray(data)
        ? data
        : Array.isArray(data.data)
          ? data.data
          : Array.isArray(data.models)
            ? data.models
            : []
      const models = entries
        .map(m => modelEntryId(m))
        .filter((id): id is string => Boolean(id))
      if (models.length > 0) {
        return { ok: true, models, endpointTried: endpoint, contextWindows: collectContextWindows(entries) }
      }
      lastError = '返回为空'
    } catch (err) {
      lastError = err instanceof Error ? err.message : String(err)
    }
  }
  return { ok: false, models: [], error: lastError || '无法获取模型列表' }
}

/** 测试连通性：发一个最小请求 */
export async function testConnection(cfg: ProbeConfig, signal?: AbortSignal): Promise<TestResult> {
  const start = Date.now()
  const model = cfg.model?.trim()
  if (!model) return { ok: false, error: '请先选择或填写模型' }

  try {
    const url = resolveChatEndpoint(cfg.baseURL, cfg.apiFormat)
    if (cfg.apiFormat === 'anthropic') {
      const res = await fetch(url, {
        method: 'POST',
        headers: authHeaders(cfg),
        signal,
        body: JSON.stringify({
          model,
          max_tokens: 16,
          messages: [{ role: 'user', content: 'ping' }],
        }),
      })
      const latencyMs = Date.now() - start
      if (!res.ok) {
        return { ok: false, latencyMs, error: `HTTP ${res.status}: ${(await res.text()).slice(0, 300)}` }
      }
      const data = (await res.json()) as { content?: Array<{ text?: string }> }
      const sample = data.content?.map(c => c.text).filter(Boolean).join('') ?? ''
      return { ok: true, latencyMs, sample }
    } else {
      const res = await fetch(url, {
        method: 'POST',
        headers: authHeaders(cfg),
        signal,
        body: JSON.stringify({
          model,
          max_tokens: 16,
          messages: [{ role: 'user', content: 'ping' }],
        }),
      })
      const latencyMs = Date.now() - start
      if (!res.ok) {
        return { ok: false, latencyMs, error: `HTTP ${res.status}: ${(await res.text()).slice(0, 300)}` }
      }
      const data = (await res.json()) as {
        choices?: Array<{ message?: { content?: string } }>
      }
      const sample = data.choices?.[0]?.message?.content ?? ''
      return { ok: true, latencyMs, sample }
    }
  } catch (err) {
    return {
      ok: false,
      latencyMs: Date.now() - start,
      error: err instanceof Error ? err.message : String(err),
    }
  }
}

/**
 * 降级探测上下文窗口：/models 无元数据时，发一个明显超限的最小请求，
 * 从错误信息里解析 "context length is N / maximum context length N / max_tokens N"。
 * 任何失败都静默忽略，返回 undefined（不阻塞主流程）。
 */
export async function discoverContextWindow(
  cfg: ProbeConfig,
  signal?: AbortSignal,
): Promise<number | undefined> {
  const model = cfg.model?.trim()
  if (!model) return undefined
  try {
    const body = JSON.stringify({ model, max_tokens: 2_000_000, messages: [{ role: 'user', content: 'hi' }] })
    const url = resolveChatEndpoint(cfg.baseURL, cfg.apiFormat)
    const res = await fetch(url, { method: 'POST', headers: authHeaders(cfg), signal, body })
    if (res.ok) {
      await res.body?.cancel().catch(() => {})
      return undefined // 意外成功（宽松网关），拿不到信息
    }
    const text = await res.text()
    return parseContextWindowFromError(text)
  } catch {
    return undefined
  }
}

/**
 * 从错误文本解析上下文窗口数字。
 * 严格限定为“上下文长度/输入窗口”语义，避免把 max_tokens（单次输出上限）误当成整个上下文窗口！
 */
export function parseContextWindowFromError(text: string): number | undefined {
  const strictPatterns = [
    /(?:maximum\s+)?context\s+(?:length|window)(?:\s+is|\s*[:=])?\s*(\d[\d,_]*)/i,
    /max(?:imum)?[_ ]?(?:context|model|prompt)[_ ]?(?:len(?:gth)?|window|tokens?)(?:\s+is|\s*[:=])?\s*(\d[\d,_]*)/i,
    /input[_ ]?token[_ ]?limit(?:\s+is|\s*[:=])?\s*(\d[\d,_]*)/i,
    /context\s+limit(?:\s+is|\s*[:=])?\s*(\d[\d,_]*)/i,
  ]
  const pick = (patterns: RegExp[]): number | undefined => {
    for (const re of patterns) {
      const m = text.match(re)
      if (m) {
        const n = Number(m[1]!.replace(/[,_]/g, ''))
        // 过滤过小数值及探测请求自身携带的 2,000,000 回显
        if (Number.isFinite(n) && n >= 4096 && n !== 2_000_000) return n
      }
    }
    return undefined
  }
  const strict = pick(strictPatterns)
  if (strict !== undefined) return strict

  // 宽泛模式仅在明确谈论 context/input/prompt 且未指向 max_tokens/output/completion 输出上限时启用
  const mentionsOutputCap = /\b(?:max_tokens|max_output_tokens|max_completion_tokens|output\s+tokens?|completion\s+tokens?)\b/i.test(text)
  const mentionsContext = /\b(?:context|input|prompt)\b/i.test(text)
  if (!mentionsOutputCap && mentionsContext) {
    return pick([/(?:up to|at most|exceeds(?:\s+the)?\s+maximum\s+of)\s+(\d[\d,_]*)\s+tokens/i])
  }
  return undefined
}
