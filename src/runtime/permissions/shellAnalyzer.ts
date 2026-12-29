/**
 * PowerShell / Bash 深度安全分析器 —— 对标 cc-haha 的命令解析与只读识别
 *
 * 输出统一结构 ShellAnalysis：
 *   - hardDenyReason：明确硬拒绝（cd 越界、引用 Mutark 主密钥/权限策略文件）；
 *   - isSafeReadOnly：可证明无副作用的只读命令（支持安全管道组合，如 `git status | Select-Object -First 20`）；
 *   - riskyReasons & riskLevel：识别越界路径、PowerShell Provider（env:/HKLM:/HKCU:/cert:）、
 *     重定向写入、危险删除、破坏性 Git、数据外传、Unicode 破折号绕过等；
 *   - suggestedRule：为非高危普通命令生成细粒度规则建议（如 `Bash(bun test:*)`），绝不为解释器/高危命令建议宽规则。
 */

import { isAbsolute, relative, resolve, sep } from 'node:path'
import { classifySensitiveCommandToken } from './sensitivePaths.js'

export interface ShellToken {
  value: string
  quoted: boolean
  singleQuoted: boolean
}

export interface ShellSegment {
  raw: string
  /** 与前一段之间的连接符：null（首段）| '|' | '&&' | '||' | ';' | '\n' */
  separatorBefore: string | null
  tokens: ShellToken[]
}

export interface ShellAnalysis {
  hardDenyReason: string | null
  isSafeReadOnly: boolean
  riskyReasons: string[]
  riskLevel: 'normal' | 'high'
  suggestedRule: string | null
  normalizedCommand: string
}

/** PowerShell 允许 en-dash/em-dash/horizontal-bar (U+2013..2015) 作为参数前缀 `-` */
function normalizePsFlag(token: string): string {
  return token.replace(/^[\u2013\u2014\u2015]/, '-')
}

function isRelativeEscape(rel: string): boolean {
  return rel === '..' || rel.startsWith('..' + sep) || rel.startsWith('../') || rel.startsWith('..\\') || isAbsolute(rel)
}

function isAbsolutePathOutsideCwd(rawPath: string, cwd: string): boolean {
  const p = rawPath.trim()
  if (!p) return false
  if (p.startsWith('\\\\') || p.startsWith('//')) return true // UNC 路径一律判越界
  if (process.platform === 'win32') {
    if (!/^[A-Za-z]:[\\/]/.test(p)) return false
  } else {
    if (!p.startsWith('/') || p === '/') return false
  }
  const rel = relative(resolve(cwd), resolve(p))
  return isRelativeEscape(rel)
}

/** 按未加引号的 shell 分隔符（&& / || / ; / | / 换行）拆分命令段，保留连接符信息 */
export function splitShellSegmentsWithSep(command: string): Array<{ raw: string; separatorBefore: string | null }> {
  const segments: Array<{ raw: string; separatorBefore: string | null }> = []
  let cur = ''
  let prevSep: string | null = null
  let quote: '"' | "'" | null = null
  for (let i = 0; i < command.length; i++) {
    const ch = command[i]!
    if (quote) {
      cur += ch
      // 仅对转义引号 \" 做特殊处理，避免吞掉 Windows 路径分隔符 \
      if (ch === '\\' && quote === '"' && command[i + 1] === '"') {
        cur += command[++i]!
      } else if (ch === quote) {
        quote = null
      }
      continue
    }
    if (ch === '"' || ch === "'") {
      quote = ch
      cur += ch
      continue
    }
    if (ch === '&' && command[i + 1] === '&') {
      segments.push({ raw: cur, separatorBefore: prevSep })
      cur = ''
      prevSep = '&&'
      i++
      continue
    }
    if (ch === '|' && command[i + 1] === '|') {
      segments.push({ raw: cur, separatorBefore: prevSep })
      cur = ''
      prevSep = '||'
      i++
      continue
    }
    if (ch === ';' || ch === '|' || ch === '\n' || ch === '\r') {
      segments.push({ raw: cur, separatorBefore: prevSep })
      cur = ''
      prevSep = ch === '\r' ? '\n' : ch
      continue
    }
    cur += ch
  }
  if (cur.trim()) segments.push({ raw: cur, separatorBefore: prevSep })
  return segments
}

export function splitShellSegments(command: string): string[] {
  return splitShellSegmentsWithSep(command).map(s => s.raw)
}

/** 将单个命令段按空白分词，并分离独立的重定向操作符（>、>>、2>、*>） */
export function tokenizeShellSegment(segment: string): ShellToken[] {
  const tokens: ShellToken[] = []
  let cur = ''
  let quoted = false
  let singleQuoted = false
  let inToken = false
  let quote: '"' | "'" | null = null

  const flush = () => {
    if (inToken) {
      tokens.push({ value: cur, quoted, singleQuoted })
      cur = ''
      quoted = false
      singleQuoted = false
      inToken = false
    }
  }

  for (let i = 0; i < segment.length; i++) {
    const ch = segment[i]!
    if (quote) {
      if (ch === '\\' && quote === '"' && segment[i + 1] === '"') {
        cur += segment[++i]!
      } else if (ch === quote) {
        quote = null
      } else {
        cur += ch
      }
      continue
    }
    if (ch === '"' || ch === "'") {
      quote = ch
      quoted = true
      if (ch === "'") singleQuoted = true
      inToken = true
      continue
    }
    // 识别未加引号的重定向运算符（>、>>、2>、2>>、1>、*>、2>&1）
    if (ch === '>') {
      if (inToken && /^[0-9*]$/.test(cur)) {
        let op = cur + '>'
        if (segment[i + 1] === '>') {
          op += '>'
          i++
        } else if (segment[i + 1] === '&' && segment[i + 2] && /[0-9]/.test(segment[i + 2]!)) {
          op += '&' + segment[i + 2]!
          i += 2
        }
        cur = ''
        inToken = false
        quoted = false
        singleQuoted = false
        tokens.push({ value: op, quoted: false, singleQuoted: false })
        continue
      }
      flush()
      let op = '>'
      if (segment[i + 1] === '>') {
        op = '>>'
        i++
      }
      tokens.push({ value: op, quoted: false, singleQuoted: false })
      continue
    }
    if (/\s/.test(ch)) {
      flush()
      continue
    }
    inToken = true
    cur += ch
  }
  flush()
  return tokens
}

/** 仅负责硬拦截：段首 cd / Set-Location 越出工作目录 */
export function detectCwdEscape(command: string, cwd: string): string | null {
  for (const seg of splitShellSegments(command)) {
    const tokens = tokenizeShellSegment(seg)
    if (tokens.length === 0) continue
    const idx = tokens[0]!.value === '&' ? 1 : 0
    const cmd = (tokens[idx]?.value ?? '').toLowerCase()
    const isDirCmd = cmd === 'cd' || cmd === 'set-location' || cmd === 'sl' || cmd === 'chdir'
    if (!isDirCmd) continue
    let argIdx = idx + 1
    if (argIdx < tokens.length && /^-(?:literal)?path$/i.test(normalizePsFlag(tokens[argIdx]!.value))) argIdx++
    const target = (tokens[argIdx]?.value ?? '').trim()
    if (!target) continue
    if (target === '-' || target === '~' || /^~[\\/]/.test(target)) return `${cmd} ${target}`
    const abs = isAbsolute(target) ? target : resolve(cwd, target)
    const rel = relative(cwd, abs)
    if (isRelativeEscape(rel)) return `${cmd} 到工作目录之外：${target}`
  }
  return null
}

// PowerShell 非文件系统 Provider（env: / hklm: / hkcu: / cert: / registry:: / wsman: / function: / alias:）
const PS_SENSITIVE_PROVIDER_RE =
  /^(?:[A-Za-z0-9_.]+\\)?(env|hklm|hkcu|hkcr|hku|cert|wsman|registry|function)::?/i

const REDIRECT_FILE_OP_RE = /^(?:[12*]?>{1,2})$/
const WRITE_CMDLETS = new Set(['out-file', 'set-content', 'sc', 'add-content', 'ac', 'tee-object', 'tee', 'export-csv', 'export-clixml'])
const DELETE_CMDS = new Set(['remove-item', 'rm', 'ri', 'rd', 'rmdir', 'del', 'erase'])
const LAUNCH_CMDS = new Set(['start-process', 'saps', 'start'])
const SYSTEM_DANGER_CMDS = new Set([
  'set-executionpolicy',
  'reg',
  'reg.exe',
  'icacls',
  'icacls.exe',
  'takeown',
  'takeown.exe',
  'netsh',
  'netsh.exe',
  'schtasks',
  'schtasks.exe',
  'sc.exe',
  'format',
  'format.com',
  'diskpart',
  'diskpart.exe',
  'bcdedit',
  'bcdedit.exe',
  'shutdown',
  'shutdown.exe',
])
const NETWORK_CMDS = new Set(['invoke-webrequest', 'iwr', 'invoke-restmethod', 'irm', 'curl', 'curl.exe', 'wget', 'wget.exe'])

const SAFE_READONLY_GIT_SUBS = new Set([
  'status',
  'diff',
  'log',
  'show',
  'rev-parse',
  'describe',
  'shortlog',
  'ls-files',
  'ls-tree',
  'cat-file',
  'blame',
  'grep',
  'version',
])

const SAFE_READONLY_CMDS = new Set([
  'ls',
  'dir',
  'pwd',
  'get-childitem',
  'gci',
  'get-location',
  'gl',
  'test-path',
  'get-item',
  'gi',
  'get-content',
  'gc',
  'cat',
  'type',
  'select-string',
  'sls',
  'select-object',
  'select',
  'measure-object',
  'measure',
  'sort-object',
  'sort',
  'where-object',
  'where',
  'format-table',
  'ft',
  'format-list',
  'fl',
  'out-string',
  'rg',
  'grep',
  'egrep',
  'fgrep',
  'findstr',
  'head',
  'tail',
  'wc',
  'stat',
  'file',
  'tree',
  'which',
  'where.exe',
  'get-command',
  'gcm',
  'whoami',
  'hostname',
  'uname',
  'get-date',
  'echo',
  'write-output',
  'write-host',
])

const VERSION_PROBE_BINS = new Set([
  'node',
  'node.exe',
  'bun',
  'bun.exe',
  'npm',
  'npm.cmd',
  'pnpm',
  'yarn',
  'python',
  'python3',
  'py',
  'git',
  'git.exe',
  'cargo',
  'rustc',
  'go',
  'tsc',
  'gh',
  'dotnet',
  'docker',
  'pwsh',
  'powershell',
])

const BROAD_INTERPRETERS = new Set([
  'powershell',
  'powershell.exe',
  'pwsh',
  'pwsh.exe',
  'cmd',
  'cmd.exe',
  'bash',
  'sh',
  'zsh',
  'node',
  'node.exe',
  'python',
  'python3',
  'py',
  'ruby',
  'perl',
])

const SUBCMD_RUNNERS = new Set([
  'git',
  'bun',
  'npm',
  'pnpm',
  'yarn',
  'cargo',
  'go',
  'dotnet',
  'gh',
  'docker',
  'kubectl',
])

function isSegmentReadOnly(tokens: ShellToken[]): boolean {
  if (tokens.length === 0) return true
  if (tokens[0]!.value === '&') return false
  const cmd = tokens[0]!.value.toLowerCase()
  const args = tokens.slice(1)

  // 包含文件重定向则绝非只读（仅允许 2>&1 等 fd 合并）
  for (const t of args) {
    if (!t.quoted && REDIRECT_FILE_OP_RE.test(t.value)) return false
    if (!t.singleQuoted && (t.value.includes('$(') || t.value.includes('`'))) return false
  }

  // `git` 子命令白名单
  if (cmd === 'git' || cmd === 'git.exe') {
    const sub = (args[0]?.value ?? '').toLowerCase()
    if (!sub) return false
    if (sub === '--version' || sub === '-v') return args.length === 1
    if (SAFE_READONLY_GIT_SUBS.has(sub)) {
      // git diff/log 等若带 --output= 写文件则非只读
      if (args.some(a => /^--output(?:=|$)/i.test(normalizePsFlag(a.value)))) return false
      return true
    }
    if (sub === 'branch') {
      // 只允许无参数或只读查询选项（-a/-r/-v/--list/--show-current），禁止删改建分支
      const rest = args.slice(1).map(a => normalizePsFlag(a.value))
      if (rest.length === 0) return true
      return rest.every(a => /^-(?:a|r|v|vv|l|-all|-remotes|-verbose|-list|-show-current|-no-color)$/.test(a))
    }
    if (sub === 'tag') {
      const rest = args.slice(1).map(a => normalizePsFlag(a.value))
      return rest.length === 0 || rest.includes('-l') || rest.includes('--list')
    }
    if (sub === 'remote') {
      return args.length === 1 || (args.length === 2 && normalizePsFlag(args[1]!.value) === '-v')
    }
    if (sub === 'stash') {
      return args.length >= 2 && args[1]!.value.toLowerCase() === 'list'
    }
    return false
  }

  // 版本/帮助探测（node -v、bun --version、tsc --version 等）
  if (VERSION_PROBE_BINS.has(cmd)) {
    if (args.length === 1 && /^(?:-v|-V|--version|-h|--help|version)$/i.test(normalizePsFlag(args[0]!.value))) {
      return true
    }
    return false
  }

  // Write-Host / echo 等只读输出
  if (SAFE_READONLY_CMDS.has(cmd)) {
    // Select-Object / Where-Object 若含脚本块 `{ ... }`，只允许简单属性过滤（禁止内部写/执行）
    if ((cmd === 'where-object' || cmd === 'where' || cmd === 'select-object' || cmd === 'select') &&
      args.some(a => /remove-item|set-content|out-file|iex|invoke-expression|start-process/i.test(a.value))) {
      return false
    }
    return true
  }

  return false
}

function suggestFineGrainedRule(segments: ShellSegment[], riskLevel: 'normal' | 'high'): string | null {
  if (riskLevel === 'high' || segments.length === 0) return null
  // 多段复合命令不自动生成宽前缀规则（避免 `a && b` 生成过宽的 `Bash(a:*)`）
  if (segments.length > 1) return null
  const tokens = segments[0]!.tokens
  if (tokens.length === 0) return null
  if (tokens[0]!.value === '&') return null

  const cmd = tokens[0]!.value
  const lower = cmd.toLowerCase()

  // 禁止为通用 shell/脚本解释器生成宽泛前缀规则（如 Bash(python:*) / Bash(node:*) / Bash(powershell:*)）
  if (BROAD_INTERPRETERS.has(lower)) return null

  // bun/npm/pnpm/yarn/git 等带子命令的工具：按两级或三级（如 `bun run build`）生成细粒度前缀
  if (SUBCMD_RUNNERS.has(lower)) {
    const sub = tokens[1]?.value
    if (!sub || sub.startsWith('-')) return null
    const subLower = sub.toLowerCase()
    // 禁止为 `bun -e` / `bun eval` / `bun x` / `npx` 生成宽泛前缀
    if (lower === 'bun' && (subLower === 'e' || subLower === 'eval' || subLower === 'x')) return null
    if ((lower === 'bun' || lower === 'npm' || lower === 'pnpm' || lower === 'yarn') && subLower === 'run') {
      const script = tokens[2]?.value
      if (script && !script.startsWith('-')) {
        return `Bash(${lower} run ${script}:*)`
      }
      return null
    }
    return `Bash(${lower} ${sub}:*)`
  }

  // 其他专用开发命令（tsc / pytest / vitest / jest / eslint / prettier / ruff / mypy / cmake 等）
  if (/^[a-zA-Z0-9._-]+$/.test(cmd)) {
    return `Bash(${lower}:*)`
  }
  return null
}

/**
 * 综合安全分析：同时服务于 AgentStateMachine 权限裁决、BashTool 执行前拦截与审批 UI 展示。
 */
export function analyzeShellCommand(
  command: string,
  cwd: string,
  opts: {
    allowlist?: string[]
    protectSensitivePaths?: boolean
    homeDir?: string
    appDataDir?: string
    localAppDataDir?: string
  } = {},
): ShellAnalysis {
  const normalizedCommand = command.trim().replace(/\s+/g, ' ')
  const riskyReasons: string[] = []
  let hardDenyReason: string | null = detectCwdEscape(command, cwd)
  let riskLevel: 'normal' | 'high' = 'normal'

  const rawSegments = splitShellSegmentsWithSep(command)
  const segments: ShellSegment[] = rawSegments
    .map(s => ({
      raw: s.raw,
      separatorBefore: s.separatorBefore,
      tokens: tokenizeShellSegment(s.raw),
    }))
    .filter(s => s.tokens.length > 0)

  const addRisk = (reason: string, high = false) => {
    if (!riskyReasons.includes(reason)) riskyReasons.push(reason)
    if (high) riskLevel = 'high'
  }

  let hasIwrOrCurl = false
  let hasPipeToExec = false

  for (let segIdx = 0; segIdx < segments.length; segIdx++) {
    const seg = segments[segIdx]!
    const tokens = seg.tokens
    const idx = tokens[0]!.value === '&' ? 1 : 0
    const firstRaw = tokens[idx]?.value ?? ''
    const first = firstRaw.toLowerCase()
    const second = (tokens[idx + 1]?.value ?? '').toLowerCase()

    if (seg.separatorBefore === '|' && (first === 'iex' || first === 'invoke-expression' || first === 'bash' || first === 'sh' || first === 'powershell' || first === 'pwsh')) {
      hasPipeToExec = true
      addRisk(`命令通过管道将输出直接交给 ${firstRaw} 执行`, true)
    }

    // 目录切换命令
    if (
      first === 'set-location' ||
      first === 'push-location' ||
      first === 'pushd' ||
      first === 'popd' ||
      first === 'sl' ||
      first === 'chdir'
    ) {
      addRisk(`命令包含目录切换（${firstRaw}）`)
    }

    // 间接命令执行
    if ((first === 'cmd' || first === 'cmd.exe') && tokens.some(t => /^\/[ck]$/i.test(t.value))) {
      addRisk('命令经由 cmd /c 间接执行', true)
    }
    if (first === 'iex' || first === 'invoke-expression') {
      addRisk(`命令包含动态执行（${firstRaw}）`, true)
    }
    if (
      (first === 'powershell' || first === 'powershell.exe' || first === 'pwsh' || first === 'pwsh.exe') &&
      tokens.some(t => /^-(?:enc|encodedcommand|e)$/i.test(normalizePsFlag(t.value)))
    ) {
      addRisk('命令包含 PowerShell 编码执行参数（-EncodedCommand）', true)
    }

    // Unicode 破折号参数前缀伪装（PowerShell 特性）
    if (tokens.some(t => !t.quoted && /^[\u2013\u2014\u2015]/.test(t.value))) {
      addRisk('命令包含非标准 Unicode 破折号参数前缀', true)
    }

    // 启动外部进程 / 系统高危管理工具
    if (LAUNCH_CMDS.has(first)) {
      addRisk(`命令尝试通过 ${firstRaw} 启动独立外部进程`, true)
    }
    if (SYSTEM_DANGER_CMDS.has(first)) {
      addRisk(`命令调用高危系统管理工具（${firstRaw}）`, true)
    }

    // 破坏性删除命令
    if (DELETE_CMDS.has(first)) {
      const hasRecursiveOrForce = tokens.slice(idx + 1).some(t => {
        const nf = normalizePsFlag(t.value).toLowerCase()
        return /^-(?:r|rf|fr|recurse|force)$/.test(nf) || /^\/[sqf]$/.test(nf)
      })
      if (hasRecursiveOrForce) {
        addRisk(`命令执行递归或强制删除（${firstRaw}）`, true)
      }
    }

    // 破坏性 Git 操作
    if (first === 'git' || first === 'git.exe') {
      const flags = tokens.slice(idx + 2).map(t => normalizePsFlag(t.value).toLowerCase())
      if (second === 'reset' && flags.includes('--hard')) {
        addRisk('破坏性 Git 操作：git reset --hard', true)
      } else if (second === 'push' && flags.some(f => f === '-f' || f === '--force' || f === '--force-with-lease')) {
        addRisk('破坏性 Git 操作：git push --force', true)
      } else if (second === 'clean' && flags.some(f => /^-[a-z]*f[a-z]*$/.test(f) || f === '--force')) {
        addRisk('破坏性 Git 操作：git clean -f', true)
      }
    }

    // 网络上传 / 数据外泄特征
    if (NETWORK_CMDS.has(first)) {
      hasIwrOrCurl = true
      const hasUpload = tokens.slice(idx + 1).some((t, ti, arr) => {
        const nf = normalizePsFlag(t.value).toLowerCase()
        if (/^-(?:infile|body|d|f|t|-data|-data-raw|-data-binary|-form|-upload-file)$/.test(nf)) return true
        if ((nf === '-method' || nf === '-x' || nf === '--request') && arr[ti + 1]) {
          return /^(?:post|put|patch|delete)$/i.test(arr[ti + 1]!.value)
        }
        return false
      })
      if (hasUpload) {
        addRisk(`命令包含网络上传/外发请求（${firstRaw}）`, true)
      }
    }

    const isGitMsgCmd = (first === 'git' || first === 'git.exe') && (second === 'commit' || second === 'tag' || second === 'notes')
    const isSearchCmd = first === 'rg' || first === 'grep' || first === 'egrep' || first === 'fgrep' || first === 'findstr' || first === 'select-string' || first === 'sls'
    const isWriteCmdlet = WRITE_CMDLETS.has(first)
    let skipNextAsText = false
    let nextTokenIsWriteTarget = false

    for (let i = idx + 1; i < tokens.length; i++) {
      const tok = tokens[i]!
      const val = tok.value
      const nf = normalizePsFlag(val)

      if (skipNextAsText) {
        skipNextAsText = false
        continue
      }

      if (!tok.quoted && REDIRECT_FILE_OP_RE.test(val)) {
        nextTokenIsWriteTarget = true
        continue
      }

      if (isGitMsgCmd && (nf === '-m' || nf === '--message' || nf === '-F')) {
        if (nf !== '-F') skipNextAsText = true
        continue
      }
      if (isGitMsgCmd && /^--message=/.test(nf)) continue

      // 未加引号的 -C / -c 目录切换选项
      if (!tok.quoted && /^-[Cc]$/.test(nf) && i + 1 < tokens.length) {
        addRisk('命令使用了 -C 切换目录')
      }

      // 子命令替换（非单引号的 $(...) 或反引号）
      if (!tok.singleQuoted && (val.includes('$(') || val.includes('`'))) {
        addRisk('命令包含子表达式替换')
      }

      // PowerShell 非文件系统 Provider 与 $env: 敏感变量访问
      if (PS_SENSITIVE_PROVIDER_RE.test(val)) {
        addRisk(`命令访问 PowerShell 系统 Provider（${val.slice(0, 32)}）`, true)
      }
      if (!tok.singleQuoted && /\$env:[A-Za-z0-9_]+/i.test(val)) {
        const varName = val.match(/\$env:([A-Za-z0-9_]+)/i)?.[1] ?? ''
        // 对普通 PATH/TEMP 放宽，其余环境变量读取标记风险
        if (!/^(?:PATH|TEMP|TMP|COMPUTERNAME|USERNAME|OS|LANG|TERM|NODE_ENV|CI)$/i.test(varName)) {
          addRisk(`命令读取敏感环境变量（$env:${varName}）`, true)
        }
      }

      // 对搜索命令的第一个非选项正则跳过 `..` 误报，但仍检查后续路径和敏感路径
      const skipDotDotCheck = isSearchCmd && !nf.startsWith('-') && i === idx + 1 && !isAbsolutePathOutsideCwd(val, cwd)

      const eqIdx = val.indexOf('=')
      const colonIdx = !/^[A-Za-z]:[\\/]/.test(val) ? val.indexOf(':') : -1
      const candidates = [val]
      if (eqIdx > 0) candidates.push(val.slice(eqIdx + 1))
      if (colonIdx > 0 && /^-[A-Za-z]+:/.test(nf)) candidates.push(val.slice(colonIdx + 1))

      const access: 'read' | 'write' = nextTokenIsWriteTarget || isWriteCmdlet ? 'write' : 'read'
      for (const cand of candidates) {
        const clean = cand.replace(/^["']|["']$/g, '')
        if (!clean) continue

        // 敏感路径检查（hard_deny 立即硬拒；protected 标高危）
        const sens = classifySensitiveCommandToken(clean, cwd, { ...opts, access })
        if (sens.kind === 'hard_deny') {
          if (!hardDenyReason) hardDenyReason = sens.reason
        } else if (sens.kind === 'protected') {
          addRisk(sens.reason, true)
        }

        if (!skipDotDotCheck && /(^|[\\/])\.\.([\\/]|$)/.test(clean)) {
          addRisk(nextTokenIsWriteTarget ? `重定向写入包含 .. 越界路径：${clean}` : '命令包含 .. 路径', nextTokenIsWriteTarget)
        }
        if (clean === '~' || /^~[\\/]/.test(clean)) {
          addRisk('命令引用了家目录路径', nextTokenIsWriteTarget)
        }
        if (isAbsolutePathOutsideCwd(clean, cwd)) {
          addRisk(
            nextTokenIsWriteTarget ? `重定向写入工作目录之外：${clean}` : `命令引用了工作目录之外的绝对路径：${clean}`,
            nextTokenIsWriteTarget,
          )
        }
      }
      nextTokenIsWriteTarget = false
    }
  }

  if (hasIwrOrCurl && hasPipeToExec) {
    addRisk('远程下载并直接执行脚本（curl/irm | iex/bash）', true)
  }

  // 安全只读判定：无硬拒、无风险项，且所有命令段均可证明为只读
  const isSafeReadOnly =
    hardDenyReason === null &&
    riskyReasons.length === 0 &&
    segments.length > 0 &&
    segments.every(seg => isSegmentReadOnly(seg.tokens))

  const suggestedRule = isSafeReadOnly ? null : suggestFineGrainedRule(segments, riskLevel)

  return {
    hardDenyReason,
    isSafeReadOnly,
    riskyReasons,
    riskLevel,
    suggestedRule,
    normalizedCommand,
  }
}

/** 向后兼容旧接口：返回首条风险说明或 null */
export function detectCwdEscapeRisk(command: string, cwd: string): string | null {
  if (detectCwdEscape(command, cwd)) return null
  const analysis = analyzeShellCommand(command, cwd)
  return analysis.riskyReasons[0] ?? null
}
