/**
 * 子进程环境变量清洗 —— 避免将 runtime 内部鉴权与 AI/搜索凭据泄漏给 Bash / MCP / 语音 / 浏览器等子进程
 *
 * 策略（平衡体验与安全）：
 *   - 永远剥离：MUTARK_TOKEN（绝不允许透传，防止子进程反向调用本地桌面控制面 API）；
 *   - 默认剥离：常见 AI 与搜索 API Key（ANTHROPIC_API_KEY / OPENAI_API_KEY / DEEPSEEK_API_KEY /
 *     ZHIPU_API_KEY / MOONSHOT_API_KEY / META_API_KEY / TAVILY_API_KEY / BRAVE_API_KEY 等）；
 *   - 默认保留：常规本地开发 CLI 凭据（如 GITHUB_TOKEN / GH_TOKEN / AWS_*），避免破坏开发者脚本；
 *   - 支持通过 ~/.mutark/permission-rules.json 中的 extraStrippedEnvKeys 与 envPassthroughAllowlist 细粒度覆盖。
 */

import { existsSync } from 'node:fs'
import { loadPermissionRules } from '../permissions/rulesStore.js'

/** 绝对禁止透传给任何子进程的内部变量 */
export const ALWAYS_STRIPPED_ENV_KEYS = ['MUTARK_TOKEN'] as const

/** 默认剥离的 AI / 搜索服务密钥（可在设置 → 安全与权限中按需放行或扩展） */
export const DEFAULT_STRIPPED_AI_ENV_KEYS = [
  'ANTHROPIC_API_KEY',
  'ANTHROPIC_AUTH_TOKEN',
  'OPENAI_API_KEY',
  'DEEPSEEK_API_KEY',
  'ZHIPU_API_KEY',
  'GLM_API_KEY',
  'MOONSHOT_API_KEY',
  'KIMI_API_KEY',
  'META_API_KEY',
  'MUSE_API_KEY',
  'TAVILY_API_KEY',
  'BRAVE_API_KEY',
  'GEMINI_API_KEY',
  'GOOGLE_API_KEY',
] as const

const IS_WIN = process.platform === 'win32'
const keyNorm = (k: string) => (IS_WIN ? k.toUpperCase() : k)

export interface SanitizeEnvOptions {
  /** 测试或自定义环境覆盖 homeDir */
  homeDir?: string
  /** 显式传入额外剥离与透传白名单（省略时读取 ~/.mutark/permission-rules.json） */
  extraStrippedEnvKeys?: string[]
  envPassthroughAllowlist?: string[]
  /** 显式传入源环境变量（默认 process.env） */
  sourceEnv?: Record<string, string | undefined>
}

/** 返回剔除内部与敏感 AI 凭据后的子进程环境变量副本 */
export function sanitizedChildEnv(
  extra?: Record<string, string | undefined>,
  options: SanitizeEnvOptions = {},
): Record<string, string> {
  const rules =
    options.extraStrippedEnvKeys !== undefined || options.envPassthroughAllowlist !== undefined
      ? null
      : loadPermissionRules(options.homeDir)

  const passthrough = new Set(
    (options.envPassthroughAllowlist ?? rules?.envPassthroughAllowlist ?? []).map(keyNorm),
  )
  const alwaysBlocked = new Set(ALWAYS_STRIPPED_ENV_KEYS.map(keyNorm))
  const blocked = new Set<string>([
    ...alwaysBlocked,
    ...DEFAULT_STRIPPED_AI_ENV_KEYS.map(keyNorm),
    ...(options.extraStrippedEnvKeys ?? rules?.extraStrippedEnvKeys ?? []).map(keyNorm),
  ])

  const shouldStrip = (k: string): boolean => {
    const nk = keyNorm(k)
    if (alwaysBlocked.has(nk)) return true
    if (passthrough.has(nk)) return false
    return blocked.has(nk)
  }

  const src = options.sourceEnv ?? process.env
  const env: Record<string, string> = {}
  for (const [key, value] of Object.entries(src)) {
    if (value === undefined) continue
    if (shouldStrip(key)) continue
    env[key] = value
  }
  if (extra) {
    for (const [key, value] of Object.entries(extra)) {
      if (alwaysBlocked.has(keyNorm(key))) continue
      if (value === undefined) delete env[key]
      else env[key] = value
    }
  }
  return env
}

/**
 * 解析打包态无系统 Node.js 时的 `node` 可执行文件：
 *   1. 若系统 PATH 存在 `node`，直接使用；
 *   2. 否则回退到 Electron 主进程传入的 `MUTARK_NODE_EXEC`（优先内置 node.exe，否则 Electron 可执行文件 + ELECTRON_RUN_AS_NODE=1）。
 */
export function resolveNodeCommand(
  command: string,
  env: Record<string, string>,
): { command: string; env: Record<string, string> } {
  const lower = command.trim().toLowerCase()
  if (lower !== 'node' && lower !== 'node.exe') {
    return { command, env }
  }
  const sysNode = typeof Bun !== 'undefined' && typeof Bun.which === 'function' ? Bun.which('node') : null
  if (sysNode) return { command: sysNode, env }

  const fallback = process.env.MUTARK_NODE_EXEC?.trim()
  if (fallback && existsSync(fallback)) {
    const needsElectronFlag = !/(?:^|[\\/])node(?:\.exe)?$/i.test(fallback)
    return {
      command: fallback,
      env: needsElectronFlag ? { ...env, ELECTRON_RUN_AS_NODE: '1' } : env,
    }
  }
  return { command, env }
}
