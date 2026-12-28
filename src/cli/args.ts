/**
 * Mutark CLI 参数解析器（零外部依赖，支持 mutark / mtk 双命令名）
 */

import type { PermissionMode } from '../runtime/permissions/mode.js'

export type OutputFormat = 'text' | 'json' | 'stream-json'

export type CliSubcommand =
  | 'sessions'
  | 'providers'
  | 'models'
  | 'skills'
  | 'plugins'
  | 'mcp'
  | 'doctor'
  | 'server'

export const CLI_SUBCOMMANDS = new Set<CliSubcommand>([
  'sessions',
  'providers',
  'models',
  'skills',
  'plugins',
  'mcp',
  'doctor',
  'server',
])

export interface ParsedCliArgs {
  kind: 'version' | 'help' | 'subcommand' | 'chat'
  subcommand?: CliSubcommand
  subcommandArgs: string[]
  prompt: string
  print: boolean
  outputFormat: OutputFormat
  continueSession: boolean
  resume: string | boolean
  forkSession: boolean
  noSessionPersistence: boolean
  model?: string
  provider?: string
  cwd?: string
  permissionMode?: PermissionMode
  dangerouslySkipPermissions: boolean
  maxTurns?: number
  systemPrompt?: string
  appendSystemPrompt?: string
  bare: boolean
  json: boolean
}

export function isCliInvocation(argv: string[], execPath = process.execPath): {
  isCli: boolean
  cliArgs: string[]
} {
  const raw = argv.slice(2)
  if (raw[0] === '--cli') {
    return { isCli: true, cliArgs: raw.slice(1) }
  }
  const base = (execPath.split(/[\\/]/).pop() ?? '').toLowerCase()
  if (base === 'mutark' || base === 'mutark.exe' || base === 'mtk' || base === 'mtk.exe') {
    return { isCli: true, cliArgs: raw }
  }
  return { isCli: false, cliArgs: raw }
}

const VALID_OUTPUT_FORMATS = new Set<OutputFormat>(['text', 'json', 'stream-json'])
const VALID_PERMISSION_MODES = new Set<PermissionMode>([
  'default',
  'plan',
  'acceptEdits',
  'bypassPermissions',
  'dontAsk',
])

export function normalizeCliPermissionMode(raw: string): PermissionMode | null {
  const trimmed = raw.trim()
  if (trimmed === 'auto') return 'bypassPermissions'
  if (trimmed === 'readonly') return 'dontAsk'
  return VALID_PERMISSION_MODES.has(trimmed as PermissionMode) ? (trimmed as PermissionMode) : null
}

export function parseCliArgs(rawArgs: readonly string[]): ParsedCliArgs {
  if (rawArgs.length === 1 && (rawArgs[0] === '-v' || rawArgs[0] === '-V' || rawArgs[0] === '--version')) {
    return makeBase('version')
  }
  if (rawArgs.length === 1 && (rawArgs[0] === '-h' || rawArgs[0] === '--help')) {
    return makeBase('help')
  }

  const first = rawArgs[0]
  if (first && CLI_SUBCOMMANDS.has(first as CliSubcommand)) {
    const out = makeBase('subcommand')
    out.subcommand = first as CliSubcommand
    out.subcommandArgs = rawArgs.slice(1)
    out.json = out.subcommandArgs.includes('--json')
    return out
  }

  const out = makeBase('chat')
  const positionals: string[] = []

  const takeValue = (index: number, flag: string, inlineVal?: string): [string, number] => {
    if (inlineVal !== undefined) return [inlineVal, index]
    const next = rawArgs[index + 1]
    if (next === undefined) {
      throw new Error(`参数 ${flag} 缺少取值`)
    }
    return [next, index + 1]
  }

  for (let i = 0; i < rawArgs.length; i += 1) {
    const arg = rawArgs[i]!
    if (arg === '--') {
      positionals.push(...rawArgs.slice(i + 1))
      break
    }
    if (arg === '-h' || arg === '--help') {
      return makeBase('help')
    }
    if (arg === '-v' || arg === '-V' || arg === '--version') {
      return makeBase('version')
    }

    const eqIdx = arg.startsWith('--') ? arg.indexOf('=') : -1
    const flag = eqIdx > 0 ? arg.slice(0, eqIdx) : arg
    const inlineVal = eqIdx > 0 ? arg.slice(eqIdx + 1) : undefined

    switch (flag) {
      case '-p':
      case '--print':
        out.print = true
        break
      case '--output-format': {
        const [val, nextI] = takeValue(i, flag, inlineVal)
        i = nextI
        if (!VALID_OUTPUT_FORMATS.has(val as OutputFormat)) {
          throw new Error(`无效的 --output-format：${val}（可选：text | json | stream-json）`)
        }
        out.outputFormat = val as OutputFormat
        break
      }
      case '-c':
      case '--continue':
        out.continueSession = true
        break
      case '-r':
      case '--resume': {
        if (inlineVal !== undefined) {
          out.resume = inlineVal || true
        } else {
          const peek = rawArgs[i + 1]
          if (peek && !peek.startsWith('-')) {
            out.resume = peek
            i += 1
          } else {
            out.resume = true
          }
        }
        break
      }
      case '--fork-session':
        out.forkSession = true
        break
      case '--no-session-persistence':
        out.noSessionPersistence = true
        break
      case '-m':
      case '--model': {
        const [val, nextI] = takeValue(i, flag, inlineVal)
        i = nextI
        out.model = val.trim()
        break
      }
      case '--provider': {
        const [val, nextI] = takeValue(i, flag, inlineVal)
        i = nextI
        out.provider = val.trim()
        break
      }
      case '--cwd':
      case '-C': {
        const [val, nextI] = takeValue(i, flag, inlineVal)
        i = nextI
        out.cwd = val.trim()
        break
      }
      case '--permission-mode': {
        const [val, nextI] = takeValue(i, flag, inlineVal)
        i = nextI
        const normalized = normalizeCliPermissionMode(val)
        if (!normalized) {
          throw new Error(
            `无效的 --permission-mode：${val}（可选：default | acceptEdits | plan | dontAsk | bypassPermissions）`,
          )
        }
        out.permissionMode = normalized
        break
      }
      case '--dangerously-skip-permissions':
        out.dangerouslySkipPermissions = true
        out.permissionMode = 'bypassPermissions'
        break
      case '--max-turns': {
        const [val, nextI] = takeValue(i, flag, inlineVal)
        i = nextI
        const n = Number.parseInt(val, 10)
        if (!Number.isInteger(n) || n <= 0) {
          throw new Error(`无效的 --max-turns：${val}（需为正整数）`)
        }
        out.maxTurns = n
        break
      }
      case '--system-prompt': {
        const [val, nextI] = takeValue(i, flag, inlineVal)
        i = nextI
        out.systemPrompt = val
        break
      }
      case '--append-system-prompt': {
        const [val, nextI] = takeValue(i, flag, inlineVal)
        i = nextI
        out.appendSystemPrompt = val
        break
      }
      case '--bare':
        out.bare = true
        break
      case '--json':
        out.json = true
        if (out.print && out.outputFormat === 'text') out.outputFormat = 'json'
        break
      default:
        if (arg.startsWith('-')) {
          throw new Error(`未知参数：${arg}（运行 mutark --help 查看可用参数）`)
        }
        positionals.push(arg)
        break
    }
  }

  out.prompt = positionals.join(' ').trim()
  return out
}

function makeBase(kind: ParsedCliArgs['kind']): ParsedCliArgs {
  return {
    kind,
    subcommandArgs: [],
    prompt: '',
    print: false,
    outputFormat: 'text',
    continueSession: false,
    resume: false,
    forkSession: false,
    noSessionPersistence: false,
    dangerouslySkipPermissions: false,
    bare: false,
    json: false,
  }
}

export function formatCliHelp(version: string): string {
  return [
    `Mutark CLI v${version}（主命令：mutark，短别名：mtk）`,
    '',
    '用法:',
    '  mutark [选项] [初始提示词]              启动交互式终端会话（与桌面端共享配置与会话）',
    '  mutark -p [选项] "<提示词>"             非交互单次执行并输出结果后退出（支持管道 stdin）',
    '  mutark <子命令> [参数]                  管理会话、供应商、Skills、Plugins、MCP 或诊断环境',
    '',
    '常用示例:',
    '  mutark                                  在当前目录开启交互式对话',
    '  mtk "分析当前仓库的目录结构"              使用短别名带需求直接进入对话',
    '  mutark -c                               继续当前目录最近一次会话（桌面端会话亦可续接）',
    '  mutark -r                               交互选择历史会话恢复',
    '  mutark -p "总结最近一次 git 提交"        单次文本输出后退出',
    '  git diff | mtk -p "审查这段变更"         通过管道输入上下文进行代码审查',
    '  mutark -p --output-format json "列出模块" 返回结构化 JSON',
    '',
    '会话与工作区选项:',
    '  -c, --continue                          继续当前工作目录最近一次会话',
    '  -r, --resume [id|关键词]                 恢复指定会话（省略参数打开交互选择器）',
    '      --fork-session                      恢复会话时分支为新会话，不修改原历史',
    '      --no-session-persistence            运行结束后不保留到桌面端会话列表',
    '  -C, --cwd <目录>                         指定工作目录（默认当前目录）',
    '',
    '非交互与输出选项:',
    '  -p, --print                             处理单次请求，输出结果并退出',
    '      --output-format <fmt>               输出格式：text（默认）| json | stream-json',
    '      --max-turns <n>                     限制单次运行的最大工具循环轮次',
    '',
    '模型、权限与上下文选项:',
    '  -m, --model <模型ID>                     覆盖本次会话使用的模型',
    '      --provider <名称或ID>                选择桌面端已配置的指定供应商',
    '      --permission-mode <mode>            权限模式：default | acceptEdits | plan | dontAsk | bypassPermissions',
    '      --dangerously-skip-permissions      跳过全部工具权限审批（仅限隔离/可信环境）',
    '      --system-prompt <文本>               替换默认系统提示词',
    '      --append-system-prompt <文本>        在默认系统提示词后追加内容',
    '      --bare                              精简模式（跳过自动记忆等隐式上下文）',
    '',
    '管理子命令:',
    '  sessions [list|show <id>|delete <id>]   查看或管理本机与桌面端共享的全部会话',
    '  providers / models                      列出桌面端已同步的供应商与默认模型',
    '  skills [list]                           查看当前生效的技能列表',
    '  plugins [list]                          查看已安装与内置插件',
    '  mcp [list|add|remove]                   查看或管理 ~/.mutark/mcp.json 中的 MCP 服务',
    '  doctor [--probe]                        检查运行环境、供应商连通性、代理、Shell 与 PATH',
    '  server [status|start]                   检查服务端状态或启动无头 Runtime Server',
    '',
    '交互模式斜杠命令:',
    '  /help  /model  /mode  /resume  /compact  /clear  /usage  /undo  /skills  /mcp  /exit',
    '',
    '其他:',
    '  -v, --version                           打印版本号',
    '  -h, --help                              显示此帮助信息',
  ].join('\n')
}
