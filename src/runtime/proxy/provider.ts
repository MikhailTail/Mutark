/**
 * Provider 配置与客户端工厂
 *
 * MVP 先支持两类：
 *   - anthropic: 官方 Messages 协议
 *   - openai-compat: 任意 OpenAI Chat Completions 兼容端点（DeepSeek/Kimi/GLM/本地）
 *
 * 结构上预留：后续可移植 cc-haha 的 src/server/proxy/transform/* 做协议互转，
 * 只要新增实现 ModelClient 的类并在这里注册即可。
 */

import { AnthropicModelClient } from './anthropicClient.js'
import { OpenAiCompatModelClient } from './openaiClient.js'
import type { ModelClient } from './types.js'

export type ApiFormat = 'anthropic' | 'openai-compat'

export interface ProviderConfig {
  providerId: string
  apiFormat: ApiFormat
  baseURL?: string
  apiKey: string
  /** 默认模型 ID */
  defaultModel: string
  /** 自定义上下文窗口上限（token）；缺省则按模型自动解析 */
  contextWindow?: number
  /**
   * contextWindow 是否为用户显式设置（持久化标记）。
   * 未标记时，历史记录里的 contextWindow 只是上次自动解析的快照，
   * 恢复会话时应重新按 measured/known/默认解析并重新探测，而不是当成用户覆盖。
   */
  contextWindowExplicit?: boolean
  /** 上次实际探测到的窗口（非用户设置），恢复会话时作为“measured”优先使用 */
  contextWindowHint?: number
  /**
   * 额外允许访问的根目录（放宽工具默认只限工作目录 cwd 的约束）。
   * 环境变量 MUTARK_ALLOWED_ROOTS（路径分隔符分隔）会与此合并。
   */
  allowedRoots?: string[]
}

export function createModelClient(provider: ProviderConfig): ModelClient {
  switch (provider.apiFormat) {
    case 'anthropic':
      return new AnthropicModelClient({ apiKey: provider.apiKey, baseURL: provider.baseURL })
    case 'openai-compat':
      return new OpenAiCompatModelClient({ apiKey: provider.apiKey, baseURL: provider.baseURL })
    default: {
      const _exhaustive: never = provider.apiFormat
      throw new Error(`未知 apiFormat: ${_exhaustive}`)
    }
  }
}
