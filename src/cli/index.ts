/**
 * Mutark CLI 统一入口（支持 `mutark` 与短别名 `mtk`）
 *
 * 两种启动方式：
 *   1. 打包态：`mutark-runtime.exe --cli [args...]`（由 ~/.mutark/bin/mutark.cmd/.ps1 调起）
 *   2. 开发态：`bun run src/cli/index.ts [args...]`（或 `./bin/mutark` / `./bin/mtk`）
 *
 * 快速路径（--version / --help）不初始化数据库、MCP 或代理重模块，毫秒级返回。
 */

import { applyProxyEnv } from '../runtime/persist/runtimeSettings.js'
import { formatCliHelp, parseCliArgs } from './args.js'

const CLI_VERSION = '0.1.0'

export async function runMutarkCli(rawArgs: readonly string[]): Promise<number> {
  let parsed
  try {
    parsed = parseCliArgs(rawArgs)
  } catch (err) {
    process.stderr.write(`错误：${(err as Error).message}\n`)
    return 1
  }

  if (parsed.kind === 'version') {
    console.log(`Mutark CLI v${CLI_VERSION} (${process.platform}/${process.arch})`)
    return 0
  }

  if (parsed.kind === 'help') {
    console.log(formatCliHelp(CLI_VERSION))
    return 0
  }

  // 自动生效桌面端保存的代理配置（含 Windows 系统代理探测）
  try {
    applyProxyEnv()
  } catch {
    /* ignore */
  }

  try {
    if (parsed.kind === 'subcommand' && parsed.subcommand) {
      const { runCliSubcommand } = await import('./subcommands.js')
      return await runCliSubcommand(parsed.subcommand, parsed.subcommandArgs, CLI_VERSION)
    }

    if (parsed.print || (!process.stdin.isTTY && !parsed.continueSession && !parsed.resume)) {
      const { runPrintMode } = await import('./printMode.js')
      return await runPrintMode(parsed)
    }

    const { runInteractiveRepl } = await import('./repl.js')
    return await runInteractiveRepl(parsed)
  } catch (err) {
    process.stderr.write(`错误：${(err as Error).message}\n`)
    return 1
  }
}

if (import.meta.main) {
  const code = await runMutarkCli(process.argv.slice(2))
  process.exit(code)
}
