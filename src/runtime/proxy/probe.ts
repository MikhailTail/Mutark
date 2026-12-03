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

/** /models 返回的单个模型条目（不同网关字段名不同） */
interface ModelEntry {
  id?: string
  context_length?: number
  context_window?: number
  max_model_len?: number
  max_context_length?: number
  input_token_limit?: number
}

/** 从模型条目里提取上下文窗口（任一同义字段有值即取） */
function collectContextWindows(entries: ModelEntry[]): Record<string, number> | undefined {
  const out: Record<string, number> = {}
  let any = false
  for (const e of entries) {
    if (!e.id) continue
    const w = e.context_length ?? e.context_window ?? e.max_model_len ?? e.max_context_length ?? e.input_token_limit
    if (typeof w === 'number' && w > 0) {
      out[e.id] = w
      any = true
    }
  }
  return any ? out : undefined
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
      let data: { data?: ModelEntry[] }
      try {
        data = JSON.parse(text)
      } catch {
        lastError = '返回内容不是 JSON'
        continue
      }
      const models = (data.data ?? [])
        .map(m => m.id)
        .filter((id): id is string => Boolean(id))
      if (models.length > 0) {
        return { ok: true, models, endpointTried: endpoint, contextWindows: collectContextWindows(data.data ?? []) }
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
    if (res.ok) return undefined // 意外成功（宽松网关），拿不到信息
    const text = await res.text()
    return parseContextWindowFromError(text)
  } catch {
    return undefined
  }
}

/** 从错误文本解析上下文窗口数字 */
export function parseContextWindowFromError(text: string): number | undefined {
  const patterns = [
    /(?:maximum\s+)?context\s+length(?:\s+is|\s*[:=]?)\s*(\d[\d,_]*)/i,
    /max(?:imum)?[_ ]?(?:context|model)[_ ]?len(?:gth)?(?:\s+is|\s*[:=]?)\s*(\d[\d,_]*)/i,
    /(?:up to|at most)\s+(\d[\d,_]*)\s+tokens/i,
    /max_tokens[^0-9]{0,30}(\d{4,})/i,
  ]
  for (const re of patterns) {
    const m = text.match(re)
    if (m) {
      const n = Number(m[1]!.replace(/[,_]/g, ''))
      if (Number.isFinite(n) && n >= 1000) return n
    }
  }
  return undefined
}
