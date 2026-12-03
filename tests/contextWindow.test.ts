import { describe, test, expect } from 'bun:test'
import {
  knownContextWindow,
  resolveContextWindow,
  rememberMeasuredWindow,
  modelKey,
  DEFAULT_CONTEXT_WINDOW,
  fmtTokens,
  presetContextWindow,
  snapshotMeasuredWindows,
  loadMeasuredWindows,
} from '../src/runtime/proxy/contextWindow.ts'

describe('knownContextWindow（已知表已移除）', () => {
  test('任何模型都返回 undefined（窗口靠自动探测/预设/默认）', () => {
    expect(knownContextWindow('claude-sonnet-4-20250514')).toBeUndefined()
    expect(knownContextWindow('gpt-5')).toBeUndefined()
    expect(knownContextWindow('deepseek-v3')).toBeUndefined()
    expect(knownContextWindow('some-random-model')).toBeUndefined()
  })
})

describe('resolveContextWindow 优先级', () => {
  test('apiHint 优先', () => {
    expect(resolveContextWindow('claude-sonnet-4-20250514', 920_653)).toEqual({ value: 920_653, source: 'api' })
  })
  test('无 apiHint、无预设 → 默认值', () => {
    expect(resolveContextWindow('deepseek-v3')).toEqual({ value: DEFAULT_CONTEXT_WINDOW, source: 'default' })
  })
  test('都没有用默认', () => {
    expect(resolveContextWindow('mystery-model')).toEqual({ value: DEFAULT_CONTEXT_WINDOW, source: 'default' })
  })
  test('measured 缓存优先于默认', () => {
    const key = modelKey('anthropic', 'http://x', 'mystery-model')
    rememberMeasuredWindow(key, 64_000)
    expect(resolveContextWindow('mystery-model', undefined, key)).toEqual({ value: 64_000, source: 'measured' })
  })
})

describe('presetContextWindow', () => {
  test('模型覆盖优先于预设默认', () => {
    const preset = { contextWindow: 128_000, modelContextWindows: { 'glm-5.3': 200_000 } }
    expect(presetContextWindow(preset, 'glm-5.3')).toBe(200_000)
    expect(presetContextWindow(preset, 'glm-4.5')).toBe(128_000)
    expect(presetContextWindow(undefined, 'x')).toBeUndefined()
  })
  test('无 known 表：预设值生效', () => {
    // 已知表已移除 → 预设值直接采用
    expect(resolveContextWindow('mystery-model', undefined, undefined, 256_000)).toEqual({ value: 256_000, source: 'known' })
    expect(resolveContextWindow('deepseek-v3', undefined, undefined, 999_000)).toEqual({ value: 999_000, source: 'known' })
  })
})

describe('measured 缓存持久化', () => {
  test('snapshot 可导出、load 可恢复（重启后仍能拿到 1M）', () => {
    const key = modelKey('anthropic', 'http://relay', 'deepseek-flash')
    rememberMeasuredWindow(key, 1_000_000)
    const snapshot = snapshotMeasuredWindows()
    expect(snapshot[key]).toBe(1_000_000)
    expect(resolveContextWindow('deepseek-flash', undefined, key)).toEqual({ value: 1_000_000, source: 'measured' })

    const key2 = modelKey('anthropic', 'http://relay', 'mystery-persist')
    loadMeasuredWindows({ [key2]: 777_000 })
    expect(resolveContextWindow('mystery-persist', undefined, key2)).toEqual({ value: 777_000, source: 'measured' })
  })

  test('持久化 hint 优先于 known/默认（重开后不再退回 200k）', () => {
    expect(resolveContextWindow('deepseek-flash', undefined, undefined, undefined, 1_000_000)).toEqual({
      value: 1_000_000,
      source: 'measured',
    })
    // apiHint 仍然最高
    expect(resolveContextWindow('deepseek-flash', 999_000, undefined, undefined, 1_000_000)).toEqual({
      value: 999_000,
      source: 'api',
    })
  })
})

describe('fmtTokens', () => {
  test('格式化', () => {
    expect(fmtTokens(920)).toBe('920')
    expect(fmtTokens(12_345)).toBe('12.3k')
    expect(fmtTokens(1_200_000)).toBe('1.2M')
    expect(fmtTokens(200_000)).toBe('200k')
  })
})
