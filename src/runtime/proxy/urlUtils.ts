/**
 * Provider URL 规范化与端点构造工具
 *
 * 统一处理 Anthropic / OpenAI 兼容端点的默认基址、尾部斜杠与 `/vN` 版本路径拼接，
 * 避免 probe.ts 与 openaiClient.ts 重复维护相同规则。
 */

import type { ApiFormat } from './provider.js'

export function trimSlash(u: string): string {
  return u.replace(/\/+$/, '')
}

export function defaultBaseUrl(apiFormat: ApiFormat): string {
  return apiFormat === 'anthropic' ? 'https://api.anthropic.com' : 'https://api.openai.com/v1'
}

/** 构造对话补全端点 URL（/messages 或 /chat/completions） */
export function resolveChatEndpoint(baseURL: string | undefined, apiFormat: ApiFormat): string {
  const base = trimSlash(baseURL?.trim() || defaultBaseUrl(apiFormat))
  const suffix = apiFormat === 'anthropic' ? 'messages' : 'chat/completions'
  return /\/v\d+$/.test(base) ? `${base}/${suffix}` : `${base}/v1/${suffix}`
}

/** 构造可能的 /models 端点候选（按优先级逐一尝试） */
export function resolveModelsCandidates(baseURL: string | undefined, apiFormat: ApiFormat): string[] {
  const base = trimSlash(baseURL?.trim() || '')
  if (!base) {
    return apiFormat === 'anthropic'
      ? ['https://api.anthropic.com/v1/models']
      : ['https://api.openai.com/v1/models']
  }
  const list: string[] = []
  const seen = new Set<string>()
  const add = (u: string) => {
    if (!seen.has(u)) {
      seen.add(u)
      list.push(u)
    }
  }
  if (/\/v\d+$/.test(base)) {
    add(`${base}/models`)
  } else {
    add(`${base}/v1/models`)
    add(`${base}/models`)
  }
  try {
    const origin = new URL(base).origin
    add(`${origin}/v1/models`)
    add(`${origin}/models`)
  } catch {
    /* 非绝对 URL 忽略 */
  }
  return list
}
