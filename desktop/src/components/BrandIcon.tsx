/**
 * 供应商 / 模型品牌图标
 *
 * 图标资源：desktop/public/providers/<brand>.svg（精简自 simple-icons 官方品牌 SVG；
 * 智谱取自 cc-haha 官方 logo）。
 * 推断顺序：预设 id → 供应商名/baseURL → 模型名前缀；都匹配不到时回退默认图标（IconChip）。
 */

import { IconChip } from './icons'

type Brand =
  | 'anthropic'
  | 'openai'
  | 'deepseek'
  | 'zhipu'
  | 'moonshotai'
  | 'alibabacloud'
  | 'minimax'
  | 'mistralai'
  | 'googlegemini'
  | 'openrouter'
  | 'ollama'
  | 'meta'

/** 预设 id → 品牌 */
const PRESET_BRAND: Record<string, Brand> = {
  anthropic: 'anthropic',
  deepseek: 'deepseek',
  zhipu: 'zhipu',
  kimi: 'moonshotai',
  'meta-muse': 'meta',
  'openai-compat': 'openai',
}

function matchText(text: string): Brand | null {
  const t = text.toLowerCase()
  if (!t) return null
  if (/anthropic|claude/.test(t)) return 'anthropic'
  if (/deepseek/.test(t)) return 'deepseek'
  if (/zhipu|bigmodel|glm|chatglm/.test(t)) return 'zhipu'
  if (/moonshot|kimi/.test(t)) return 'moonshotai'
  if (/alibaba|aliyun|dashscope|qwen|通义/.test(t)) return 'alibabacloud'
  if (/minimax/.test(t)) return 'minimax'
  if (/mistral|mixtral/.test(t)) return 'mistralai'
  if (/google|gemini/.test(t)) return 'googlegemini'
  if (/meta\.ai|meta[\s_-]*muse|\bmuse-(wonder|spark|ember|realtime)/.test(t)) return 'meta'
  if (/openrouter/.test(t)) return 'openrouter'
  if (/ollama/.test(t)) return 'ollama'
  if (/openai|chatgpt|\bgpt-|\bo[1-5]-/.test(t)) return 'openai'
  return null
}

/** 供应商 → 品牌（名称/baseURL 优先于预设 id：用户可把「OpenAI 兼容端点」命名为 DeepSeek 转售） */
export function providerBrand(input: { providerId?: string; name?: string; baseURL?: string }): Brand | null {
  const byText = matchText(input.name ?? '') ?? matchText(input.baseURL ?? '')
  if (byText) return byText
  if (input.providerId) return PRESET_BRAND[input.providerId] ?? null
  return null
}

/** 模型 → 品牌（看模型 id 前缀，网关下可用 `厂商/模型` 或 `厂商-模型` 形式） */
export function modelBrand(model: string): Brand | null {
  return matchText(model)
}

/**
 * 以「遮罩 + 当前文字色」渲染官方 SVG：
 * simple-icons 的 SVG 是纯黑单色，直接 <img> 在深色主题下不可见；
 * 用 mask 保留官方轮廓并跟随主题前景色（亮/暗主题与禁用态都自适应）。
 */
function iconSrc(brand: Brand, size: number, className: string) {
  const src = `url(./providers/${brand}.svg)`
  return (
    <span
      className={`brand-icon brand-icon-mask ${className}`}
      role="img"
      aria-label={brand}
      title={brand}
      style={{
        width: size,
        height: size,
        WebkitMaskImage: src,
        maskImage: src,
        WebkitMaskSize: 'contain',
        maskSize: 'contain',
        WebkitMaskRepeat: 'no-repeat',
        maskRepeat: 'no-repeat',
        WebkitMaskPosition: 'center',
        maskPosition: 'center',
      }}
    />
  )
}

/** 供应商图标；未知供应商回退默认图标。
 *  preserveColor: 部分应用会统一染色（默认保留官方品牌色） */
export function ProviderIcon({
  providerId,
  name,
  baseURL,
  size = 16,
  fallback,
  className = '',
}: {
  providerId?: string
  name?: string
  baseURL?: string
  size?: number
  /** 未知时是否回退默认图标（false 则不渲染） */
  fallback?: boolean
  className?: string
}) {
  const brand = providerBrand({ providerId, name, baseURL })
  if (brand) return iconSrc(brand, size, className)
  if (fallback === false) return null
  return (
    <span className={`brand-icon brand-icon-fallback ${className}`} style={{ width: size, height: size }}>
      <IconChip size={size} />
    </span>
  )
}

/** 模型图标：优先模型自身的品牌，其次所属供应商；未知回退默认图标 */
export function ModelIcon({
  model,
  providerId,
  providerName,
  baseURL,
  size = 16,
  className = '',
}: {
  model?: string
  providerId?: string
  providerName?: string
  baseURL?: string
  size?: number
  className?: string
}) {
  const brand = (model && modelBrand(model)) || providerBrand({ providerId, name: providerName, baseURL })
  if (brand) return iconSrc(brand, size, className)
  return (
    <span className={`brand-icon brand-icon-fallback ${className}`} style={{ width: size, height: size }}>
      <IconChip size={size} />
    </span>
  )
}
