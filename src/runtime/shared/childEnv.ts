/**
 * 子进程环境变量清洗 —— 避免将 runtime 内部鉴权凭据泄漏给 Bash / MCP / 语音 / 浏览器等子进程
 */

import { existsSync } from 'node:fs'

const SENSITIVE_RUNTIME_ENV_KEYS = new Set<string>(['MUTARK_TOKEN'])

/** 返回剔除内部敏感变量后的子进程环境变量副本 */
export function sanitizedChildEnv(
  extra?: Record<string, string | undefined>,
): Record<string, string> {
  const env: Record<string, string> = {}
  for (const [key, value] of Object.entries(process.env)) {
    if (value === undefined) continue
    if (SENSITIVE_RUNTIME_ENV_KEYS.has(key)) continue
    env[key] = value
  }
  if (extra) {
    for (const [key, value] of Object.entries(extra)) {
      if (SENSITIVE_RUNTIME_ENV_KEYS.has(key)) continue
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
