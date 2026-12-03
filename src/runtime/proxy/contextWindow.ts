/**
 * 模型上下文窗口（最大上下文长度）解析
 *
 * 优先级：API 元数据 > 运行时探测缓存 > 已知模型表 > 默认值。
 * 已知表用于供应商 /v1/models 不返回窗口元数据的情况（多数网关都是）。
 */

export type WindowSource = 'api' | 'known' | 'default' | 'measured'

export const DEFAULT_CONTEXT_WINDOW = 200_000

/**
 * 已知模型的上下文窗口（token）。按顺序匹配，先命中先用。
 * match 用子串匹配（model 名小写后 includes），涵盖带日期后缀的变体。
 */
// 已移除硬编码已知表：上下文窗口一律通过 /models 端点自动探测；探测不到时用默认值。

/** 运行时探测到的窗口缓存（modelKey → tokens） */
const measuredCache = new Map<string, number>()

export function modelKey(apiFormat: string, baseURL: string | undefined, model: string): string {
  return `${apiFormat}|${baseURL ?? ''}|${model}`
}

export function rememberMeasuredWindow(key: string, window: number): void {
  if (window > 0) measuredCache.set(key, window)
}

export function getMeasuredWindow(key: string): number | undefined {
  return measuredCache.get(key)
}

/** 导出探测缓存（持久化到磁盘，重启后仍能恢复 1M 等探测结果） */
export function snapshotMeasuredWindows(): Record<string, number> {
  return Object.fromEntries(measuredCache)
}

/** 从磁盘恢复探测缓存 */
export function loadMeasuredWindows(entries: Record<string, unknown> | null | undefined): void {
  if (!entries || typeof entries !== 'object') return
  for (const [key, value] of Object.entries(entries)) {
    if (typeof value === 'number' && Number.isFinite(value) && value > 0) measuredCache.set(key, value)
  }
}

/** 保留接口但不再有已知表：始终返回 undefined（窗口靠探测/预设/默认值） */
export function knownContextWindow(_model: string): number | undefined {
  return undefined
}

/**
 * 解析某模型的上下文窗口上限。
 * @param model 模型名
 * @param apiHint API 元数据返回的窗口（若有）
 * @param measuredKey 探测缓存键（可选，用于 measured 来源）
 */
export function resolveContextWindow(
  model: string,
  apiHint?: number,
  measuredKey?: string,
  presetHint?: number,
  /** 上次探测到的窗口（持久化的 measured 提示，优先于 known/preset/default） */
  measuredHint?: number,
): { value: number; source: WindowSource } {
  if (apiHint && apiHint > 0) return { value: apiHint, source: 'api' }
  if (measuredKey) {
    const m = getMeasuredWindow(measuredKey)
    if (m) return { value: m, source: 'measured' }
  }
  if (measuredHint && measuredHint > 0) return { value: measuredHint, source: 'measured' }
  const k = knownContextWindow(model)
  if (k) return { value: k, source: 'known' }
  if (presetHint && presetHint > 0) return { value: presetHint, source: 'known' }
  return { value: DEFAULT_CONTEXT_WINDOW, source: 'default' }
}

/** 从预设里取某模型的窗口（先精确模型覆盖，再用预设级默认） */
export function presetContextWindow(
  preset: { contextWindow?: number; modelContextWindows?: Record<string, number> } | undefined,
  model: string,
): number | undefined {
  if (!preset) return undefined
  return preset.modelContextWindows?.[model] ?? preset.contextWindow
}

/** 格式化 token 数：12345 → "12.3k"，1200000 → "1.2M" */
export function fmtTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1).replace(/\.0$/, '')}M`
  if (n >= 1000) return `${(n / 1000).toFixed(1).replace(/\.0$/, '')}k`
  return String(Math.round(n))
}
