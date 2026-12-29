/**
 * Provider 预设 —— 参考 cc-haha src/server/config/providerPresets
 *
 * 每个预设给出：id、显示名、默认 baseURL、apiFormat、可选模型提示。
 * 用户选择预设后自动填 baseURL，并可从该供应商拉取模型列表。
 */

export interface ProviderPreset {
  id: string
  name: string
  baseURL: string
  apiFormat: 'anthropic' | 'openai-compat'
  /** 离线兜底模型候选（拉取失败时展示） */
  suggestedModels: string[]
  needsApiKey: boolean
  websiteUrl?: string
  /** 该预设建议的模型上下文窗口（token），用于已知表未覆盖时的兜底 */
  contextWindow?: number
  /** 各建议模型的具体窗口覆盖（优先于 contextWindow） */
  modelContextWindows?: Record<string, number>
}

export const PROVIDER_PRESETS: ProviderPreset[] = [
  {
    id: 'anthropic',
    name: 'Claude 官方',
    baseURL: '',
    apiFormat: 'anthropic',
    suggestedModels: [
      'claude-opus-5-5',
      'claude-sonnet-5-5',
      'claude-haiku-4-5',
    ],
    needsApiKey: true,
    websiteUrl: 'https://console.anthropic.com',
  },
  {
    id: 'deepseek',
    name: 'DeepSeek',
    baseURL: 'https://api.deepseek.com/anthropic',
    apiFormat: 'anthropic',
    suggestedModels: ['deepseek-chat', 'deepseek-reasoner'],
    needsApiKey: true,
    websiteUrl: 'https://platform.deepseek.com',
  },
  {
    id: 'zhipu',
    name: '智谱 GLM',
    baseURL: 'https://open.bigmodel.cn/api/anthropic',
    apiFormat: 'anthropic',
    suggestedModels: ['glm-5.3', 'glm-5.3-flash', 'glm-4.7'],
    needsApiKey: true,
    websiteUrl: 'https://open.bigmodel.cn',
    // GLM 各代窗口差异较大：4.5/4.6 = 128k，4.7/5.x = 200k
    contextWindow: 128_000,
    modelContextWindows: {
      'glm-5.3': 200_000,
      'glm-5.3-flash': 200_000,
      'glm-5': 200_000,
      'glm-4.7': 200_000,
      'glm-4.6': 200_000,
      'glm-4.5': 128_000,
    },
  },
  {
    id: 'kimi',
    name: 'Kimi (Moonshot)',
    baseURL: 'https://api.moonshot.cn/anthropic',
    apiFormat: 'anthropic',
    suggestedModels: ['kimi-k2-turbo-preview', 'moonshot-v1-128k'],
    needsApiKey: true,
    websiteUrl: 'https://platform.moonshot.cn',
  },
  {
    id: 'meta-muse',
    name: 'Meta Muse',
    baseURL: 'https://api.meta.ai/v1',
    apiFormat: 'openai-compat',
    suggestedModels: ['muse-wonder-1.0', 'muse-spark-1.3', 'muse-ember-1.1'],
    needsApiKey: true,
    websiteUrl: 'https://dev.meta.ai',
    contextWindow: 1_048_576,
    modelContextWindows: {
      'muse-wonder-1.0': 1_048_576,
      'muse-spark-1.3': 1_048_576,
      'muse-ember-1.1': 1_048_576,
    },
  },
  {
    id: 'openai-compat',
    name: 'OpenAI 兼容端点',
    baseURL: 'https://api.openai.com/v1',
    apiFormat: 'openai-compat',
    suggestedModels: ['gpt-4o', 'gpt-4o-mini'],
    needsApiKey: true,
    websiteUrl: 'https://platform.openai.com',
  },
  {
    id: 'custom',
    name: '自定义',
    baseURL: '',
    apiFormat: 'anthropic',
    suggestedModels: [],
    needsApiKey: true,
  },
]

export function getPreset(id: string): ProviderPreset | undefined {
  return PROVIDER_PRESETS.find(p => p.id === id)
}
