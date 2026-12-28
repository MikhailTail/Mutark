/**
 * 内置工具集 —— Read / Write / Edit / Glob / Grep / Bash / TodoWrite / WebFetch / WebSearch
 *
 * 自研实现，只依赖 node/bun 的基础能力，不绑定任何 agent 框架。
 * 所有路径都相对 ToolContext.cwd 解析（worktree 隔离时即 worktree 根）。
 * 写类工具（Write/Edit/Bash）由 runtime 在执行前触发权限检查。
 */

import { z } from 'zod'
import { readFile, writeFile, mkdir, realpath, stat } from 'node:fs/promises'
import { existsSync, readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join, resolve, isAbsolute, relative, sep } from 'node:path'
import { lookup } from 'node:dns/promises'
import { spawn } from 'node:child_process'
import { Glob } from 'bun'
import type { Tool, ToolContext, ToolResult } from './Tool.js'
import { sanitizedChildEnv } from '../shared/childEnv.js'

const MAX_READ_FILE_BYTES = 10 * 1024 * 1024
const MAX_GREP_BYTES = 2 * 1024 * 1024

function killProcTree(proc: { pid?: number; kill: () => void }): void {
  // Windows 下先异步触发 taskkill /F /T 清理整个子进程树（不阻塞事件循环，避免与管道满缓冲死锁），
  // 同时立即调用 proc.kill() 保证 Bun 的 proc.exited 迅速收敛
  if (process.platform === 'win32' && proc.pid) {
    try {
      const tk = spawn('taskkill', ['/F', '/T', '/PID', String(proc.pid)], {
        stdio: 'ignore',
        windowsHide: true,
      })
      tk.unref()
    } catch {
      /* fallback to proc.kill */
    }
  }
  try {
    proc.kill()
  } catch {
    /* ignore */
  }
}

function toAbs(cwd: string, p: string): string {
  return isAbsolute(p) ? p : resolve(cwd, p)
}

function isRelativeEscape(rel: string): boolean {
  return rel === '..' || rel.startsWith('..' + sep) || rel.startsWith('../') || rel.startsWith('..\\') || isAbsolute(rel)
}

/**
 * 允许访问的根目录集合：cwd + 用户额外授权的根（ToolContext.allowedRoots）。
 * 默认（不配置额外根）时等价于「仅 cwd」，行为与历史一致。
 */
function allowedRootsOf(cwd: string, extra?: string[]): string[] {
  const roots = [resolve(cwd)]
  if (extra) for (const r of extra) if (r) roots.push(resolve(r))
  return roots
}

/** 路径是否落在任一根目录内（root 本身或其后代） */
function withinAnyRoot(rootsReal: string[], targetReal: string): boolean {
  for (const root of rootsReal) {
    const rel = relative(root, targetReal)
    if (!isRelativeEscape(rel)) return true
  }
  return false
}

/** 同步词法校验：防止越出工作目录（及额外授权的根目录） */
function assertInside(cwd: string, abs: string, extraRoots?: string[]): void {
  const roots = allowedRootsOf(cwd, extraRoots).map(r => resolve(r))
  const target = resolve(abs)
  if (!withinAnyRoot(roots, target)) {
    throw new Error(`路径越界，禁止访问工作目录之外: ${abs}`)
  }
}

/**
 * 异步真实路径校验（解析符号链接，对尚不存在的新文件向上查找最近存在的祖先目录）。
 * 同时校验词法路径与真实路径都在允许根目录内。
 */
async function assertInsideReal(
  cwd: string,
  abs: string,
  extraRoots?: string[],
  permissionMode?: string,
): Promise<string> {
  // 跳过权限（bypassPermissions）模式下允许跨工作目录读写文件
  if (permissionMode === 'bypassPermissions') {
    return resolve(abs)
  }
  assertInside(cwd, abs, extraRoots)
  const rootReals = await Promise.all(allowedRootsOf(cwd, extraRoots).map(r => realpath(r).catch(() => resolve(r))))
  let probe = resolve(abs)
  const tail: string[] = []
  while (true) {
    try {
      const real = await realpath(probe)
      if (!withinAnyRoot(rootReals, real)) {
        throw new Error(`路径越界（符号链接），禁止访问工作目录之外: ${abs}`)
      }
      return tail.length ? resolve(real, ...tail.reverse()) : real
    } catch (err: any) {
      if (err?.message?.includes('路径越界')) throw err
      const parent = dirname(probe)
      if (parent === probe) break
      tail.push(probe.slice(parent.length).replace(/^[\\/]+/, ''))
      probe = parent
    }
  }
  return resolve(abs)
}

// ---------------------------------------------------------------------------
// Read
// ---------------------------------------------------------------------------

export const ReadTool: Tool<{ path: string; offset?: number; limit?: number }> = {
  name: 'Read',
  description: '读取文本文件内容，返回带行号的文本。可选 offset/limit 读取片段。',
  category: 'read',
  isReadOnly: true,
  inputSchema: z.object({
    path: z.string().describe('相对或绝对路径'),
    offset: z.number().int().nonnegative().optional(),
    limit: z.number().int().positive().optional(),
  }),
  displayName: i => `Read ${i.path}`,
  async execute(input, ctx): Promise<ToolResult> {
    const abs = await assertInsideReal(ctx.cwd, toAbs(ctx.cwd, input.path), ctx.allowedRoots, ctx.permissionMode)
    const info = await stat(abs)
    if (info.size > MAX_READ_FILE_BYTES) {
      return {
        content: `文件过大（${(info.size / (1024 * 1024)).toFixed(1)} MB，上限 ${Math.round(MAX_READ_FILE_BYTES / (1024 * 1024))} MB），请使用 Grep 搜索片段或拆解读取。`,
        isError: true,
      }
    }
    const raw = await readFile(abs, 'utf-8')
    const lines = raw.split('\n')
    const start = input.offset ?? 0
    const end = input.limit ? start + input.limit : lines.length
    const slice = lines.slice(start, end)
    const numbered = slice
      .map((line, i) => `${String(start + i + 1).padStart(5, ' ')}\t${line}`)
      .join('\n')
    return { content: numbered, isError: false }
  },
}

// ---------------------------------------------------------------------------
// Write
// ---------------------------------------------------------------------------

export const WriteTool: Tool<{ path: string; content: string }> = {
  name: 'Write',
  description: '将内容完整写入文件（覆盖）。父目录不存在时自动创建。',
  category: 'write',
  isReadOnly: false,
  inputSchema: z.object({
    path: z.string(),
    content: z.string(),
  }),
  displayName: i => `Write ${i.path}`,
  async execute(input, ctx): Promise<ToolResult> {
    const abs = await assertInsideReal(ctx.cwd, toAbs(ctx.cwd, input.path), ctx.allowedRoots, ctx.permissionMode)
    await ctx.onBeforeFileWrite?.(abs)
    await mkdir(dirname(abs), { recursive: true })
    await writeFile(abs, input.content, 'utf-8')
    return { content: `已写入 ${input.path}（${input.content.length} 字符）`, isError: false }
  },
}

// ---------------------------------------------------------------------------
// Edit —— 精确字符串替换
// ---------------------------------------------------------------------------

export const EditTool: Tool<{ path: string; oldString: string; newString: string; replaceAll?: boolean }> = {
  name: 'Edit',
  description: '在文件中把 oldString 替换为 newString。要求 oldString 在文件中唯一（除非 replaceAll）。',
  category: 'write',
  isReadOnly: false,
  inputSchema: z.object({
    path: z.string(),
    oldString: z.string(),
    newString: z.string(),
    replaceAll: z.boolean().optional(),
  }),
  displayName: i => `Edit ${i.path}`,
  async execute(input, ctx): Promise<ToolResult> {
    const abs = await assertInsideReal(ctx.cwd, toAbs(ctx.cwd, input.path), ctx.allowedRoots, ctx.permissionMode)
    const info = await stat(abs)
    if (info.size > MAX_READ_FILE_BYTES) {
      return {
        content: `文件过大（${(info.size / (1024 * 1024)).toFixed(1)} MB，上限 ${Math.round(MAX_READ_FILE_BYTES / (1024 * 1024))} MB），请使用 Grep 搜索片段或拆解读取。`,
        isError: true,
      }
    }
    const raw = await readFile(abs, 'utf-8')
    const count = raw.split(input.oldString).length - 1
    if (count === 0) {
      return { content: `未找到待替换内容: ${JSON.stringify(input.oldString.slice(0, 60))}`, isError: true }
    }
    if (count > 1 && !input.replaceAll) {
      return { content: `oldString 出现了 ${count} 次，不唯一。请提供更长的上下文或设置 replaceAll。`, isError: true }
    }
    // 不用 String.replace(old, new)：避免 newString 中的 $& / $$ / $1 被当作特殊替换符
    let next: string
    if (input.replaceAll) {
      next = raw.split(input.oldString).join(input.newString)
    } else {
      const idx = raw.indexOf(input.oldString)
      next = raw.slice(0, idx) + input.newString + raw.slice(idx + input.oldString.length)
    }
    await ctx.onBeforeFileWrite?.(abs)
    await writeFile(abs, next, 'utf-8')
    return { content: `已修改 ${input.path}（替换 ${input.replaceAll ? count : 1} 处）`, isError: false }
  },
}

// ---------------------------------------------------------------------------
// Glob
// ---------------------------------------------------------------------------

export const GlobTool: Tool<{ pattern: string }> = {
  name: 'Glob',
  description: '按 glob 模式匹配文件路径，返回匹配列表。例如 "**/*.ts"。',
  category: 'read',
  isReadOnly: true,
  inputSchema: z.object({ pattern: z.string() }),
  displayName: i => `Glob ${i.pattern}`,
  async execute(input, ctx): Promise<ToolResult> {
    if (isAbsolute(input.pattern) || /(^|[\\/])\.\.([\\/]|$)/.test(input.pattern)) {
      throw new Error(`路径越界，Glob pattern 不可超出工作目录: ${input.pattern}`)
    }
    const matches: string[] = []
    const g = new Glob(input.pattern)
    for await (const p of g.scan({ cwd: ctx.cwd })) {
      matches.push(p)
      if (matches.length >= 1000) break
    }
    return { content: matches.length ? matches.join('\n') : '（无匹配）', isError: false }
  },
}

// ---------------------------------------------------------------------------
// Grep —— 基于 ripgrep（bun 自带 grep 能力有限，这里用系统 rg，回退到简单扫描）
// ---------------------------------------------------------------------------

export const GrepTool: Tool<{ pattern: string; path?: string }> = {
  name: 'Grep',
  description: '在文件内容中搜索正则匹配的行，返回 file:line:text。',
  category: 'read',
  isReadOnly: true,
  inputSchema: z.object({
    pattern: z.string(),
    path: z.string().optional(),
  }),
  displayName: i => `Grep ${i.pattern}`,
  async execute(input, ctx): Promise<ToolResult> {
    const target = await assertInsideReal(ctx.cwd, input.path ? toAbs(ctx.cwd, input.path) : ctx.cwd, ctx.allowedRoots)
    if (ctx.signal.aborted) return { content: '已中止', isError: true }
    try {
      // 优先用系统 rg；响应 AbortSignal 并对输出施加流式字节上限防止 OOM
      const proc = Bun.spawn(['rg', '--line-number', '--no-heading', '-e', input.pattern, target], {
        cwd: ctx.cwd,
        env: sanitizedChildEnv(),
        stdout: 'pipe',
        stderr: 'pipe',
      })
      const outReader = proc.stdout.getReader()
      const errReader = proc.stderr.getReader()
      let aborted = false
      let capped = false
      const stop = () => {
        aborted = true
        killProcTree(proc)
        void outReader.cancel().catch(() => {})
        void errReader.cancel().catch(() => {})
      }
      ctx.signal.addEventListener('abort', stop, { once: true })

      const readBounded = async (reader: ReadableStreamDefaultReader<Uint8Array>, maxBytes: number): Promise<string> => {
        const decoder = new TextDecoder()
        let total = 0
        let text = ''
        try {
          for (;;) {
            const { done, value } = await reader.read()
            if (done) break
            if (!value) continue
            total += value.byteLength
            if (total > maxBytes) {
              const keep = Math.max(0, maxBytes - (total - value.byteLength))
              if (keep > 0) text += decoder.decode(value.subarray(0, keep), { stream: true })
              capped = true
              killProcTree(proc)
              await reader.cancel().catch(() => {})
              break
            }
            text += decoder.decode(value, { stream: true })
          }
          text += decoder.decode()
          return text
        } finally {
          try { reader.releaseLock() } catch { /* ignore */ }
        }
      }

      let out = ''
      let err = ''
      let code = 0
      try {
        ;[out, err, code] = await Promise.all([
          readBounded(outReader, MAX_GREP_BYTES),
          readBounded(errReader, 64 * 1024),
          proc.exited,
        ])
      } finally {
        ctx.signal.removeEventListener('abort', stop)
      }
      if (aborted || ctx.signal.aborted) return { content: '已中止', isError: true }
      if (code === 1 && !capped) return { content: '（无匹配）', isError: false }
      if (code !== 0 && !capped) {
        return { content: `rg 失败: ${err}`, isError: true }
      }
      const suffix = capped ? '\n\n... [搜索结果超过 2MB 上限已提前截断] ...' : ''
      return { content: truncateOutput((out.trim() || '（无匹配）') + suffix), isError: false }
    } catch {
      return { content: 'grep 不可用（未找到 rg）', isError: true }
    }
  },
}

// ---------------------------------------------------------------------------
// Bash —— shell 命令（独占执行，写类）
// ---------------------------------------------------------------------------

/**
 * 尽力检测命令是否会越出 cwd。
 *
 * 两层检查：
 *   1. 段首 `cd` 到工作目录之外（含 `~`、绝对路径）——直接拒绝的依据。
 *   2. 其他越界迹象（`..`、cwd 之外的绝对路径、`git -C`、`Set-Location`/`pushd`/`cmd /c`）
 *      ——返回标记，由权限层强制走用户确认，不再静默放行。
 *
 * 说明：这只是静态检查，**不构成安全边界**——任意 shell 都能构造绕过。
 * 真正的路径约束依赖平台级沙箱；读写越界路径请使用 Read/Write（它们有 realpath 校验）。
 */
/** 按未加引号的 shell 分隔符（&& / || / ; / | / 换行）拆分命令段 */
function splitShellSegments(command: string): string[] {
  const segments: string[] = []
  let cur = ''
  let quote: '"' | "'" | null = null
  for (let i = 0; i < command.length; i++) {
    const ch = command[i]!
    if (quote) {
      cur += ch
      // 仅对转义引号 \" 做特殊处理，避免吞掉 Windows 路径分隔符 \（如 "C:\Users\..."）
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
      segments.push(cur)
      cur = ''
      i++
      continue
    }
    if (ch === '|' && command[i + 1] === '|') {
      segments.push(cur)
      cur = ''
      i++
      continue
    }
    if (ch === ';' || ch === '|' || ch === '\n' || ch === '\r') {
      segments.push(cur)
      cur = ''
      continue
    }
    cur += ch
  }
  if (cur) segments.push(cur)
  return segments
}

interface ShellToken {
  value: string
  quoted: boolean
}

/** 将单个命令段按空白分词（保留引号内容并去除外层引号） */
function tokenizeShellSegment(segment: string): ShellToken[] {
  const tokens: ShellToken[] = []
  let cur = ''
  let quoted = false
  let inToken = false
  let quote: '"' | "'" | null = null
  for (let i = 0; i < segment.length; i++) {
    const ch = segment[i]!
    if (quote) {
      // 仅对转义引号 \" 做特殊处理，完整保留 Windows 路径中的反斜杠分隔符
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
      inToken = true
      continue
    }
    if (/\s/.test(ch)) {
      if (inToken) {
        tokens.push({ value: cur, quoted })
        cur = ''
        quoted = false
        inToken = false
      }
      continue
    }
    inToken = true
    cur += ch
  }
  if (inToken) tokens.push({ value: cur, quoted })
  return tokens
}

function isAbsolutePathOutsideCwd(rawPath: string, cwd: string): boolean {
  const p = rawPath.trim()
  if (!p) return false
  if (p.startsWith('\\\\') || p.startsWith('//')) return true // UNC 路径一律判为越界
  if (process.platform === 'win32') {
    if (!/^[A-Za-z]:[\\/]/.test(p)) return false
  } else {
    if (!p.startsWith('/') || p === '/') return false
  }
  const rel = relative(resolve(cwd), resolve(p))
  return isRelativeEscape(rel)
}

export function detectCwdEscape(command: string, cwd: string): string | null {
  for (const seg of splitShellSegments(command)) {
    const tokens = tokenizeShellSegment(seg)
    if (tokens.length === 0) continue
    // 跳过前置 PowerShell 调用符 `&`
    const idx = tokens[0]!.value === '&' ? 1 : 0
    const cmd = (tokens[idx]?.value ?? '').toLowerCase()
    const isDirCmd = cmd === 'cd' || cmd === 'set-location' || cmd === 'sl' || cmd === 'chdir'
    if (!isDirCmd) continue
    // 跳过 PowerShell 参数名（如 -Path / -LiteralPath）
    let argIdx = idx + 1
    if (argIdx < tokens.length && /^-(?:literal)?path$/i.test(tokens[argIdx]!.value)) argIdx++
    const target = (tokens[argIdx]?.value ?? '').trim()
    if (!target) continue
    if (target === '-' || target === '~' || /^~[\\/]/.test(target)) return `${cmd} ${target}`
    const abs = isAbsolute(target) ? target : resolve(cwd, target)
    const rel = relative(cwd, abs)
    if (isRelativeEscape(rel)) return `${cmd} 到工作目录之外：${target}`
  }
  return null
}

/**
 * 检测「虽不是 cd 越界、但可能读写 cwd 之外」的迹象。
 * 命中时权限层应强制弹确认（即使在 bypassPermissions 下也一样）。
 * 通过分词逐个检查（含带引号参数），仅对 git commit/tag -m 等消息参数豁免，防止引号绕过。
 */
export function detectCwdEscapeRisk(command: string, cwd: string): string | null {
  if (detectCwdEscape(command, cwd)) return null // 已被硬拦截，无需重复标记

  for (const seg of splitShellSegments(command)) {
    const tokens = tokenizeShellSegment(seg)
    if (tokens.length === 0) continue

    const idx = tokens[0]!.value === '&' ? 1 : 0
    const first = (tokens[idx]?.value ?? '').toLowerCase()
    const second = (tokens[idx + 1]?.value ?? '').toLowerCase()

    // 目录切换命令与别名
    if (
      first === 'set-location' ||
      first === 'push-location' ||
      first === 'pushd' ||
      first === 'popd' ||
      first === 'sl' ||
      first === 'chdir'
    ) {
      return `命令包含目录切换（${tokens[idx]!.value}）`
    }

    // 间接命令执行（cmd /c、PowerShell iex / Invoke-Expression / -EncodedCommand）
    if ((first === 'cmd' || first === 'cmd.exe') && tokens.some(t => /^\/[ck]$/i.test(t.value))) {
      return '命令经由 cmd /c 间接执行'
    }
    if (first === 'iex' || first === 'invoke-expression') {
      return `命令包含间接执行（${tokens[idx]!.value}）`
    }
    if (
      (first === 'powershell' || first === 'powershell.exe' || first === 'pwsh' || first === 'pwsh.exe') &&
      tokens.some(t => /^-(?:enc|encodedcommand|e)$/i.test(t.value))
    ) {
      return '命令包含 PowerShell 编码执行参数（-EncodedCommand）'
    }

    const isGitMsgCmd = first === 'git' && (second === 'commit' || second === 'tag' || second === 'notes')
    const isSearchCmd = first === 'rg' || first === 'grep' || first === 'egrep' || first === 'fgrep' || first === 'findstr'
    let skipNextAsText = false

    for (let i = idx + 1; i < tokens.length; i++) {
      const tok = tokens[i]!
      const val = tok.value

      if (skipNextAsText) {
        skipNextAsText = false
        continue
      }
      if (isGitMsgCmd && (val === '-m' || val === '--message' || val === '-F')) {
        if (val !== '-F') skipNextAsText = true
        continue
      }
      if (isGitMsgCmd && /^--message=/.test(val)) continue

      // 未加引号的 -C / -c 目录切换选项
      if (!tok.quoted && /^-[Cc]$/.test(val) && i + 1 < tokens.length) {
        return '命令使用了 -C 切换目录'
      }

      // 子命令替换（未加单引号的 $(...) 或反引号）
      if (!tok.quoted && (val.includes('$(') || val.includes('`'))) {
        return '命令包含子表达式替换'
      }

      // 对 rg/grep 的第一个非选项正则模式跳过 `..` 误报，但仍检查后续路径参数
      if (isSearchCmd && !val.startsWith('-') && i === idx + 1 && !isAbsolutePathOutsideCwd(val, cwd)) {
        continue
      }

      // 拆出 `--flag=value` / `-Path:value` 的值部分一并检查
      const eqIdx = val.indexOf('=')
      const candidates = eqIdx > 0 ? [val, val.slice(eqIdx + 1)] : [val]
      for (const cand of candidates) {
        const clean = cand.replace(/^["']|["']$/g, '')
        if (!clean) continue
        if (/(^|[\\/])\.\.([\\/]|$)/.test(clean)) return '命令包含 .. 路径'
        if (clean === '~' || /^~[\\/]/.test(clean)) return '命令引用了家目录路径'
        if (isAbsolutePathOutsideCwd(clean, cwd)) {
          return `命令引用了工作目录之外的绝对路径：${clean}`
        }
      }
    }
  }
  return null
}

const BASH_OUTPUT_LIMIT = 30_000
const BASH_PREVIEW_LIMIT = 6_000
const BASH_STDERR_SEPARATOR = '\n--- stderr ---\n'

/** 两路分别保留头尾，合并时再按原始长度计算省略量（含分隔符）。 */
class BashOutput {
  length = 0
  text = ''

  append(chunk: string) {
    this.length += chunk.length
    this.text += chunk
    if (this.text.length > BASH_OUTPUT_LIMIT) {
      const head = Math.floor(BASH_OUTPUT_LIMIT * 2 / 3)
      this.text = this.text.slice(0, head) + this.text.slice(head - BASH_OUTPUT_LIMIT)
    }
  }
}

function bashSnapshot(stdout: BashOutput, stderr: BashOutput, max: number): string {
  const separator = stdout.length && stderr.length ? BASH_STDERR_SEPARATOR : ''
  const text = stdout.text + separator + stderr.text
  const omitted = stdout.length + separator.length + stderr.length - max
  if (omitted <= 0) return text
  const head = Math.floor(max * 2 / 3)
  return `${text.slice(0, head)}\n\n... [输出过长，已省略 ${omitted} 字符] ...\n\n${text.slice(head - max)}`
}

async function readBashStream(reader: ReadableStreamDefaultReader<Uint8Array>, output: BashOutput) {
  const decoder = new TextDecoder()
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      output.append(decoder.decode(value, { stream: true }))
    }
    output.append(decoder.decode())
  } finally {
    reader.releaseLock()
  }
}

const IS_WIN = process.platform === 'win32'

function normalizeBashTimeoutSec(raw?: number): number {
  if (raw == null || !Number.isFinite(raw) || raw <= 0) return 120
  // 兼容模型偶尔按毫秒传 timeout（如 300000 → 300s）
  const asSec = raw > 600 ? Math.round(raw / 1000) : raw
  return Math.min(600, Math.max(1, asSec))
}

function powerShellFailureHint(stderr: string, command: string): string {
  if (!IS_WIN) return ''
  const hints: string[] = []
  if (/not a valid statement separator/i.test(stderr) || /\s(&&|\|\|)\s/.test(command)) {
    hints.push('PowerShell 5.1 不支持 && / ||，请改用 `;` 并检查 `$LASTEXITCODE` / `$?`。')
  }
  if (/is not recognized as the name of a cmdlet/i.test(stderr)) {
    if (/\b(head|tail)\b/.test(command)) {
      hints.push('PowerShell 5.1 没有 head/tail，请改用 `Select-Object -First N` / `Select-Object -Last N`。')
    }
    if (/\bgrep\b/.test(command)) {
      hints.push('PowerShell 5.1 没有 grep，请改用 `Select-String` 或优先使用 Grep 工具。')
    }
  }
  if (/Get-Date\s*:\s*Cannot bind parameter 'Date'/i.test(stderr)) {
    hints.push('PowerShell 中获取日期请用 `Get-Date -Format "yyyy-MM-dd HH:mm:ss"`，不要使用 `date +"..."`。')
  }
  if (/^\s*powershell(\.exe)?\b.*-Command\b/i.test(command)) {
    hints.push('当前 Bash 工具在 Windows 上本身就是 PowerShell 5.1，无需再嵌套 `powershell -Command`，直接写命令即可。')
  }
  return hints.length > 0 ? `\n[提示] ${hints.join(' ')}` : ''
}

/** 若 Windows 用户在「设置 → 终端与 CLI」配置了有效的 Bash 可执行路径（如 Git Bash），供 BashTool 使用 */
function readConfiguredWindowsBashPath(): string | null {
  if (!IS_WIN) return null
  try {
    const file = join(homedir(), '.mutark', 'terminal-config.json')
    if (!existsSync(file)) return null
    const parsed = JSON.parse(readFileSync(file, 'utf-8')) as { bashPath?: unknown }
    if (typeof parsed.bashPath === 'string' && parsed.bashPath.trim() && existsSync(parsed.bashPath.trim())) {
      return parsed.bashPath.trim()
    }
  } catch {
    /* ignore */
  }
  return null
}

export const BashTool: Tool<{ command: string; description?: string; timeout?: number }> = {
  name: 'Bash',
  description: IS_WIN
    ? '在工作目录直接执行 Windows PowerShell 5.1 命令，返回 stdout+stderr 与退出码。' +
      '重要规则：(1) 当前已是 PowerShell 5.1，不要再嵌套 `powershell -Command`；' +
      '(2) 不支持 `&&` / `||`，请用 `;` 并检查 `$LASTEXITCODE`；' +
      '(3) 不要用 POSIX 命令/参数（如 `head`、`tail`、`grep`、`rm -rf`、`date +"..."`），请用 `Select-Object -First/-Last`、`Select-String`、`Remove-Item -Recurse -Force`、`Get-Date -Format "yyyy-MM-dd HH:mm:ss"`；' +
      '(4) 读写搜索文件优先使用 Read/Write/Edit/Glob/Grep 工具；' +
      '(5) timeout 单位为秒（默认 120，最大 600）。'
    : '在工作目录执行 shell 命令（bash -lc），返回 stdout+stderr 与退出码。timeout 单位为秒（可选，默认 120，最大 600）。读写搜索文件优先使用 Read/Write/Edit/Glob/Grep 工具。',
  category: 'shell',
  isReadOnly: false,
  inputSchema: z.object({
    command: z.string(),
    description: z.string().optional().describe('简短说明命令用途，仅供界面展示'),
    timeout: z.number().int().positive().optional().describe('超时时间（秒），默认 120，最大 600'),
  }),
  displayName: i => `Bash: ${i.command.slice(0, 80)}`,
  async execute(input, ctx): Promise<ToolResult> {
    // 简化沙箱：拒绝明显的越界指令（cd 到工作目录之外、切到根/家目录）。
    // 注意：这是"尽力而为"的静态检查，无法完全约束任意 shell，真正的强隔离需 OS 级沙箱。
    const escape = detectCwdEscape(input.command, ctx.cwd)
    if (escape) {
      return {
        content: `已拒绝：命令试图离开工作目录（${escape}）。Bash 仅允许在 ${ctx.cwd} 内操作。`,
        isError: true,
      }
    }
    // 平台感知：Windows 若配置了 Git Bash 路径则使用该 Bash（对标 cc-haha 终端 Bash 路径设置），
    // 否则默认使用原生 PowerShell 5.1（强制 UTF-8 输出避免中文乱码）；非 Windows 用 bash。
    const configuredWinBash = readConfiguredWindowsBashPath()
    const psScript = IS_WIN && !configuredWinBash
      ? `[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $OutputEncoding = [System.Text.Encoding]::UTF8\n${input.command}`
      : input.command
    const argv = IS_WIN
      ? configuredWinBash
        ? [configuredWinBash, '-lc', input.command]
        : ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', psScript]
      : ['bash', '-lc', input.command]
    if (ctx.signal.aborted) return { content: '已中止', isError: true }
    const childEnv = sanitizedChildEnv()
    if (configuredWinBash && /\bwsl(\.exe)?\b/i.test(input.command)) {
      childEnv.MSYS2_ARG_CONV_EXCL = '*'
    }
    const proc = Bun.spawn(argv, {
      cwd: ctx.cwd,
      env: childEnv,
      stdout: 'pipe',
      stderr: 'pipe',
    })
    const timeoutSec = normalizeBashTimeoutSec(input.timeout)
    const stdout = new BashOutput()
    const stderr = new BashOutput()
    const outReader = proc.stdout.getReader()
    const errReader = proc.stderr.getReader()
    let timedOut = false
    const stop = () => {
      // Windows 上连同 PowerShell 子进程树一并回收，避免孤儿进程残留
      killProcTree(proc)
      // 子进程可能仍持有管道，不能一直等 EOF。
      void outReader.cancel().catch(() => {})
      void errReader.cancel().catch(() => {})
    }
    const timer = setTimeout(() => {
      timedOut = true
      stop()
    }, timeoutSec * 1000)
    ctx.signal.addEventListener('abort', stop, { once: true })

    let previewLength = 0
    const emitPreview = () => {
      const length = stdout.length + stderr.length
      if (!ctx.previewOutput || ctx.signal.aborted || length === previewLength) return
      previewLength = length
      try {
        ctx.previewOutput(Bun.stripANSI(bashSnapshot(stdout, stderr, BASH_PREVIEW_LIMIT)))
      } catch {
        /* UI 回调失败不影响命令 */
      }
    }
    const previewTimer = ctx.previewOutput ? setInterval(emitPreview, 150) : undefined
    let code: number
    try {
      ;[code] = await Promise.all([
        proc.exited,
        readBashStream(outReader, stdout),
        readBashStream(errReader, stderr),
      ])
    } catch (err) {
      stop()
      throw err
    } finally {
      clearTimeout(timer)
      clearInterval(previewTimer)
      ctx.signal.removeEventListener('abort', stop)
    }
    if (ctx.signal.aborted) return { content: '已中止', isError: true }
    emitPreview()
    const combined = bashSnapshot(stdout, stderr, BASH_OUTPUT_LIMIT)
    const timeoutNote = timedOut ? `\n[命令超过 ${timeoutSec}s 被终止；可传更大的 timeout（秒，最大 600）]` : ''
    const hint = code !== 0 ? powerShellFailureHint(stderr.text, input.command) : ''
    return {
      content: `exit ${code}${timeoutNote}${hint}\n${combined}`.trim(),
      isError: code !== 0,
    }
  },
}

// ---------------------------------------------------------------------------
// TodoWrite —— 结构化待办清单（写入 .mutark-todos.json）
// ---------------------------------------------------------------------------

/** 单个待办项 */
export interface TodoItem {
  id: string
  content: string
  status: 'pending' | 'in_progress' | 'completed'
  priority: 'high' | 'medium' | 'low'
}

const TODO_FILE = '.mutark-todos.json'

/** 截断超大输出（保留头尾），Bash 与 Grep 共用 */
export function truncateOutput(s: string, max = 30_000): string {
  if (s.length <= max) return s
  const head = Math.floor(max * 2 / 3)
  const omitted = s.length - max
  return `${s.slice(0, head)}\n\n... [输出过长，已省略 ${omitted} 字符] ...\n\n${s.slice(-(max - head))}`
}

/** 读取 todo 文件（文件不存在时返回空列表） */
async function readTodos(cwd: string): Promise<TodoItem[]> {
  const abs = resolve(cwd, TODO_FILE)
  try {
    const raw = await readFile(abs, 'utf-8')
    const parsed = JSON.parse(raw)
    return Array.isArray(parsed) ? parsed : []
  } catch {
    return []
  }
}

async function writeTodos(
  cwd: string,
  todos: TodoItem[],
  allowedRoots?: string[],
  permissionMode?: import('../permissions/mode.js').PermissionMode,
): Promise<void> {
  // 校验真实路径，阻止工作区内的符号链接 .mutark-todos.json 指向目录外覆写任意文件
  const abs = await assertInsideReal(cwd, resolve(cwd, TODO_FILE), allowedRoots, permissionMode)
  await writeFile(abs, JSON.stringify(todos, null, 2) + '\n', 'utf-8')
}

type TodoInput = { todos: TodoItem[] }

export const TodoWriteTool: Tool<TodoInput> = {
  name: 'TodoWrite',
  description:
    '写入结构化待办清单（覆盖式，每次传入完整列表）。用于跟踪任务进度，避免 agent 遗忘未完成的子任务。待办写在工作目录的 .mutark-todos.json 中，可被其他工具（如 Read）读取。',
  category: 'write',
  isReadOnly: false,
  inputSchema: z.object({
    todos: z.array(
      z.object({
        id: z.string(),
        content: z.string(),
        status: z.enum(['pending', 'in_progress', 'completed']),
        priority: z.enum(['high', 'medium', 'low']),
      }),
    ),
  }),
  displayName: i => `TodoWrite (${i.todos.length} 项)`,
  async execute(input, ctx): Promise<ToolResult> {
    await writeTodos(ctx.cwd, input.todos, ctx.allowedRoots, ctx.permissionMode)
    // 推给 UI 活动面板（最佳努力，失败不影响工具结果）
    try {
      ctx.emitTodo?.(input.todos)
    } catch {
      /* ignore */
    }
    const counts = { pending: 0, in_progress: 0, completed: 0 }
    for (const t of input.todos) counts[t.status]++
    const summary = `待办已更新（${input.todos.length} 项）：待处理 ${counts.pending}，进行中 ${counts.in_progress}，已完成 ${counts.completed}`
    return { content: summary, isError: false }
  },
}

// ---------------------------------------------------------------------------
// WebFetch —— 获取网页正文（转为 Markdown/纯文本）
// ---------------------------------------------------------------------------

/** 粗略地把 HTML 转为可读纯文本（去标签、折叠空白、解码实体） */
function htmlToText(html: string): string {
  let text = html
    .replace(/<script[\s\S]*?<\/script>/gi, '')
    .replace(/<style[\s\S]*?<\/style>/gi, '')
    .replace(/<head[\s\S]*?<\/head>/gi, '')
    .replace(/<svg[\s\S]*?<\/svg>/gi, '')
    .replace(/<noscript[\s\S]*?<\/noscript>/gi, '')
  text = text.replace(/<\/?(p|div|section|article|main|h[1-6]|li|tr|br|hr|blockquote|pre)[^>]*>/gi, '\n')
  text = text.replace(/<[^>]+>/g, '')
  text = text
    .replace(/&amp;/g, '&')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&apos;/g, "'")
    .replace(/&#39;/g, "'")
    .replace(/&nbsp;/g, ' ')
    .replace(/&#x([0-9a-f]+);/gi, (_, hex) => {
      const code = parseInt(hex, 16)
      return Number.isFinite(code) ? String.fromCodePoint(code) : _
    })
    .replace(/&#(\d+);/g, (_, n) => {
      const code = Number(n)
      return Number.isFinite(code) ? String.fromCodePoint(code) : _
    })
  text = text.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim()
  return text
}

const WEBFETCH_BROWSER_HEADERS: Record<string, string> = {
  'User-Agent':
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
  Accept: 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
  'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
}

function detectCharset(contentType: string, rawBytes: Uint8Array): string {
  const fromHeader = contentType.match(/charset\s*=\s*["']?([a-zA-Z0-9_-]+)/i)?.[1]
  if (fromHeader) return fromHeader.toLowerCase()
  const headAscii = new TextDecoder('latin1').decode(rawBytes.subarray(0, Math.min(2048, rawBytes.length)))
  const fromMeta =
    headAscii.match(/<meta[^>]+charset\s*=\s*["']?([a-zA-Z0-9_-]+)/i)?.[1] ??
    headAscii.match(/<meta[^>]+content\s*=\s*["'][^"']*charset=([a-zA-Z0-9_-]+)/i)?.[1]
  return fromMeta ? fromMeta.toLowerCase() : 'utf-8'
}

function decodeBoundedBytes(bytes: Uint8Array, contentType: string): string {
  const cs = detectCharset(contentType, bytes)
  const normalized = cs === 'gb2312' || cs === 'gbk' ? 'gb18030' : cs
  try {
    return new TextDecoder(normalized, { fatal: false }).decode(bytes)
  } catch {
    return new TextDecoder('utf-8', { fatal: false }).decode(bytes)
  }
}

function looksLikeJsBlockedPage(bodyText: string, rawHtml: string): boolean {
  if (/just a moment\.\.\.|checking your browser|enable javascript and cookies|cf-browser-verification|captcha/i.test(rawHtml)) {
    return bodyText.length < 1200
  }
  if (rawHtml.length > 1500 && bodyText.length < 140) return true
  return false
}

type WebFetchInput = { url: string; maxChars?: number }

const WEBFETCH_TIMEOUT_MS = 30_000
const WEBFETCH_MAX_BYTES = 5 * 1024 * 1024

/** IPv4 是否为回环/私网/链路本地/保留地址（SSRF 防护） */
export function isBlockedIPv4(ip: string): boolean {
  const p = ip.split('.').map(Number)
  if (p.length !== 4 || p.some(n => !Number.isInteger(n) || n < 0 || n > 255)) return true
  const [a, b] = p as [number, number, number, number]
  if (a === 0 || a === 127 || a === 10) return true
  if (a === 169 && b === 254) return true // 链路本地（含云元数据 169.254.169.254）
  if (a === 172 && b >= 16 && b <= 31) return true
  if (a === 192 && b === 168) return true
  if (a === 100 && b >= 64 && b <= 127) return true // CGNAT
  if (a >= 224) return true // 组播/保留
  return false
}

/** 将 IPv6 文本解析为 8 个 16-bit 段（支持 :: 压缩与尾部 IPv4 混合格式）；非法返回 null */
function parseIPv6Hextets(raw: string): number[] | null {
  const s = raw.trim().toLowerCase()
  if (!s || s.includes('%')) return null // 含 zone id（链路本地接口作用域）直接拒绝
  let headStr = s
  let v4Tail: [number, number] | null = null
  const lastColon = s.lastIndexOf(':')
  if (lastColon !== -1 && s.slice(lastColon + 1).includes('.')) {
    const v4Part = s.slice(lastColon + 1)
    const octets = v4Part.split('.').map(Number)
    if (octets.length !== 4 || octets.some(n => !Number.isInteger(n) || n < 0 || n > 255)) return null
    v4Tail = [(octets[0]! << 8) | octets[1]!, (octets[2]! << 8) | octets[3]!]
    headStr = s.slice(0, lastColon)
    if (headStr.endsWith(':')) headStr += '' // 保留 ::
    else if (!headStr) return null
  }

  const targetLen = v4Tail ? 6 : 8
  const dbl = headStr.split('::')
  if (dbl.length > 2) return null

  const parsePart = (part: string): number[] | null => {
    if (!part) return []
    const segs = part.split(':')
    const nums: number[] = []
    for (const seg of segs) {
      if (!/^[0-9a-f]{1,4}$/.test(seg)) return null
      nums.push(parseInt(seg, 16))
    }
    return nums
  }

  let hextets: number[]
  if (dbl.length === 2) {
    const left = parsePart(dbl[0]!)
    const right = parsePart(dbl[1]!)
    if (!left || !right) return null
    const missing = targetLen - (left.length + right.length)
    if (missing < 1) return null
    hextets = [...left, ...new Array<number>(missing).fill(0), ...right]
  } else {
    const all = parsePart(dbl[0]!)
    if (!all || all.length !== targetLen) return null
    hextets = all
  }
  if (v4Tail) hextets.push(v4Tail[0], v4Tail[1])
  return hextets.length === 8 ? hextets : null
}

function hextetsToIPv4(hi: number, lo: number): string {
  return `${hi >> 8}.${hi & 0xff}.${lo >> 8}.${lo & 0xff}`
}

/** IPv6 是否为回环/链路本地/唯一本地/映射内网/组播/保留地址（兼容 WHATWG 十六进制规范化） */
export function isBlockedIPv6(ip: string): boolean {
  const h = parseIPv6Hextets(ip)
  if (!h) return true // 无法解析一律 fail-closed
  const [h0, h1, h2, h3, h4, h5, h6, h7] = h as [number, number, number, number, number, number, number, number]

  // ::/128 未指定 与 ::1/128 回环
  if (h0 === 0 && h1 === 0 && h2 === 0 && h3 === 0 && h4 === 0 && h5 === 0 && h6 === 0 && (h7 === 0 || h7 === 1)) {
    return true
  }
  // ::ffff:0:0/96（IPv4 映射，同时覆盖 ::ffff:127.0.0.1 与 WHATWG 十六进制 ::ffff:7f00:1）
  if (h0 === 0 && h1 === 0 && h2 === 0 && h3 === 0 && h4 === 0 && h5 === 0xffff) {
    return isBlockedIPv4(hextetsToIPv4(h6, h7))
  }
  // ::ffff:0:0:0/96（IPv4 翻译）
  if (h0 === 0 && h1 === 0 && h2 === 0 && h3 === 0 && h4 === 0xffff && h5 === 0) {
    return isBlockedIPv4(hextetsToIPv4(h6, h7))
  }
  // ::/96（旧 IPv4 兼容）
  if (h0 === 0 && h1 === 0 && h2 === 0 && h3 === 0 && h4 === 0 && h5 === 0) {
    return isBlockedIPv4(hextetsToIPv4(h6, h7))
  }
  // 64:ff9b::/96 与 64:ff9b:1::/48（NAT64）
  if (h0 === 0x0064 && h1 === 0xff9b) {
    if (h2 === 0 && h3 === 0 && h4 === 0 && h5 === 0) return isBlockedIPv4(hextetsToIPv4(h6, h7))
    if (h2 === 0x0001) return true
  }
  // 2002::/16（6to4 隧道内嵌 IPv4）
  if (h0 === 0x2002) {
    return isBlockedIPv4(hextetsToIPv4(h1, h2))
  }
  // 100::/64（丢弃前缀）
  if (h0 === 0x0100 && h1 === 0 && h2 === 0 && h3 === 0) return true
  // fc00::/7（唯一本地 ULA）
  if ((h0 & 0xfe00) === 0xfc00) return true
  // fe80::/10（链路本地，覆盖 fe80:..febf:）与 fec0::/10（旧站点本地）
  if ((h0 & 0xffc0) === 0xfe80 || (h0 & 0xffc0) === 0xfec0) return true
  // ff00::/8（组播）
  if ((h0 & 0xff00) === 0xff00) return true
  // 2001:db8::/32（文档保留）与 2001:0::/32（Teredo 隧道）
  if (h0 === 0x2001 && (h1 === 0x0db8 || h1 === 0x0000)) return true

  return false
}

/**
 * 校验 URL 可被安全抓取：仅 http(s)，拒绝本地/保留域名与所有私网/回环/元数据 IP 字面量。
 * 未走代理时强制做本地 DNS 解析检查；当明确经由 HTTP/SOCKS 代理出网且目标为公网域名时，
 * 跳过本地 DNS 解析（避免代理环境下本机 DNS 污染或无法解析导致全部公网抓取失败）。
 */
export async function assertPublicHttpUrl(rawUrl: string, opts?: { viaProxy?: boolean }): Promise<URL> {
  let u: URL
  try {
    u = new URL(rawUrl)
  } catch {
    throw new Error(`非法 URL: ${rawUrl}`)
  }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') {
    throw new Error(`仅允许 http/https，拒绝 ${u.protocol} 协议`)
  }
  const host = u.hostname.replace(/^\[|\]$/g, '').toLowerCase()
  if (
    host === 'localhost' ||
    host.endsWith('.localhost') ||
    host.endsWith('.local') ||
    host.endsWith('.internal')
  ) {
    throw new Error(`拒绝访问本地域名: ${host}`)
  }
  const isNumeric = host.includes(':') || /^\d+\.\d+\.\d+\.\d+$/.test(host)
  if (isNumeric) {
    const blocked = host.includes(':') ? isBlockedIPv6(host) : isBlockedIPv4(host)
    if (blocked) throw new Error(`拒绝访问内网/保留地址: ${host}`)
    return u
  }
  if (opts?.viaProxy) {
    // 经由代理请求公网域名时由代理侧做 DNS 解析（数字 IP 与本地域名已在上方严格拦截）
    return u
  }
  const addrs = await lookup(host, { all: true }).catch(() => [])
  if (addrs.length === 0) throw new Error(`域名无法解析: ${host}`)
  for (const a of addrs) {
    const blocked = a.address.includes(':') ? isBlockedIPv6(a.address) : isBlockedIPv4(a.address)
    if (blocked) throw new Error(`拒绝访问内网/保留地址: ${host} (${a.address})`)
  }
  return u
}

/** 流式读取响应文本并强制限制最大字节数，防止超大响应导致 OOM，同时自动识别 GBK/GB18030 编码 */
async function readBoundedText(
  resp: Response,
  maxBytes: number,
  contentType = '',
): Promise<{ text: string; truncatedBytes: boolean }> {
  const declared = Number(resp.headers.get('content-length'))
  if (Number.isFinite(declared) && declared > maxBytes * 4) {
    await resp.body?.cancel().catch(() => {})
    throw new Error(`响应体过大（${Math.round(declared / (1024 * 1024))} MB，上限 ${Math.round(maxBytes / (1024 * 1024))} MB）`)
  }
  if (!resp.body) return { text: '', truncatedBytes: false }
  const reader = resp.body.getReader()
  const chunks: Uint8Array[] = []
  let total = 0
  let truncatedBytes = false
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      if (!value) continue
      if (total + value.byteLength > maxBytes) {
        const remain = maxBytes - total
        if (remain > 0) chunks.push(value.subarray(0, remain))
        total = maxBytes
        truncatedBytes = true
        await reader.cancel().catch(() => {})
        break
      }
      chunks.push(value)
      total += value.byteLength
    }
  } finally {
    reader.releaseLock()
  }
  const merged = new Uint8Array(total)
  let offset = 0
  for (const c of chunks) {
    merged.set(c, offset)
    offset += c.byteLength
  }
  return { text: decodeBoundedBytes(merged, contentType), truncatedBytes }
}

/** 在系统代理模式下若运行期间新开启了 Windows 系统代理，动态同步一次代理环境 */
function syncSystemProxyIfNeeded(): void {
  const rt = loadRuntimeSettings()
  if (rt.proxyMode === 'system' && !getActiveProxyUrl('https:')) {
    applyProxyEnv(rt)
  }
}

/** 公网 URL 在直连遭遇反爬 403/429/JS 壳时的安全兜底（仅对已通过 SSRF 校验的公网 URL 调用） */
async function fallbackPublicWebFetch(
  targetUrl: string,
  maxChars: number,
  ctx: ToolContext,
): Promise<{ content: string; source: string } | null> {
  // 1) 优先尝试当前会话模型的原生 web_fetch（如 Anthropic web_fetch_20250910）
  const active = ctx.getSessionProvider?.()
  if (active) {
    try {
      const nativeBody = await fetchWithAnthropicNativeWebFetch(targetUrl, active, maxChars, ctx.signal)
      if (nativeBody && nativeBody.trim().length > 40) {
        return { content: nativeBody, source: 'Anthropic 原生 WebFetch' }
      }
    } catch {
      /* 降级到下一步 */
    }
  }
  // 2) Jina Reader 渲染提取公开网页为纯净 Markdown（可穿透常见 SPA 与反爬页）
  try {
    const readerUrl = `https://r.jina.ai/${targetUrl}`
    const r = await fetch(readerUrl, {
      signal: AbortSignal.any([ctx.signal, AbortSignal.timeout(22_000)]),
      headers: {
        ...WEBFETCH_BROWSER_HEADERS,
        Accept: 'text/plain, text/markdown;q=0.9, */*;q=0.8',
      },
      redirect: 'follow',
    })
    if (r.ok) {
      const read = await readBoundedText(r, WEBFETCH_MAX_BYTES, r.headers.get('content-type') ?? '')
      if (read.text.trim().length > 60) {
        return { content: read.text.trim(), source: 'Reader 渲染提取' }
      }
    } else {
      await r.body?.cancel().catch(() => {})
    }
  } catch {
    /* 兜底失败，回吐直连原因 */
  }
  return null
}

export const WebFetchTool: Tool<WebFetchInput> = {
  name: 'WebFetch',
  description:
    '获取指定 URL 的网页内容，将 HTML 转换为可读纯文本/Markdown 返回。自动适配系统代理，遇到反爬或纯 JS 页面时自动尝试模型原生抓取或 Reader 渲染。maxChars 默认 20000，最大 100000。',
  category: 'read',
  isReadOnly: true,
  inputSchema: z.object({
    url: z.string().url(),
    maxChars: z.number().int().positive().max(100_000).optional(),
  }),
  displayName: i => `WebFetch ${i.url}`,
  async execute(input, ctx): Promise<ToolResult> {
    syncSystemProxyIfNeeded()
    const maxChars = Math.min(input.maxChars ?? 20_000, 100_000)
    // 手动跟随重定向（最多 5 跳），每一跳都重新做 SSRF 校验并施加单跳超时
    let current = input.url
    let resp: Response | null = null
    let validatedPublic = false
    let directErrMsg = ''
    try {
      for (let hop = 0; hop <= 5; hop++) {
        const parsedPreview = new URL(current)
        const viaProxy = Boolean(getActiveProxyUrl(parsedPreview.protocol === 'http:' ? 'http:' : 'https:'))
        await assertPublicHttpUrl(current, { viaProxy })
        validatedPublic = true
        const hopSignal = AbortSignal.any([ctx.signal, AbortSignal.timeout(WEBFETCH_TIMEOUT_MS)])
        const r = await fetch(current, {
          signal: hopSignal,
          headers: WEBFETCH_BROWSER_HEADERS,
          redirect: 'manual',
        })
        if (r.status >= 300 && r.status < 400) {
          const loc = r.headers.get('location')
          await r.body?.cancel().catch(() => {})
          if (!loc) return { content: `HTTP ${r.status} 重定向但缺少 Location`, isError: true }
          if (hop === 5) return { content: '重定向次数过多（>5）', isError: true }
          current = new URL(loc, current).href
          validatedPublic = false
          continue
        }
        resp = r
        break
      }
    } catch (err: any) {
      directErrMsg = err?.message ?? String(err)
      // 若尚未通过公网 URL 校验（例如非法/内网/回环地址），绝不触发任何外部兜底
      if (!validatedPublic) {
        return { content: `请求失败: ${directErrMsg}`, isError: true }
      }
    }

    if (!resp || !resp.ok) {
      const statusCode = resp?.status
      const statusText = resp?.statusText ?? ''
      await resp?.body?.cancel().catch(() => {})
      if (validatedPublic) {
        const fb = await fallbackPublicWebFetch(current, maxChars, ctx)
        if (fb) {
          let content = fb.content
          if (content.length > maxChars) {
            content = content.slice(0, maxChars) + `\n\n... [内容过长，已截断 ${content.length - maxChars} 字符]`
          }
          return { content: `URL: ${current}\n[抓取方式: ${fb.source}]\n\n${content}`, isError: false }
        }
      }
      if (directErrMsg) return { content: `请求失败: ${directErrMsg}`, isError: true }
      return { content: `HTTP ${statusCode ?? '?'} ${statusText}`.trim(), isError: true }
    }

    const contentType = resp.headers.get('content-type') ?? ''
    let rawText: string
    let truncatedBytes = false
    try {
      const read = await readBoundedText(resp, WEBFETCH_MAX_BYTES, contentType)
      rawText = read.text
      truncatedBytes = read.truncatedBytes
    } catch (err: any) {
      return { content: `读取响应失败: ${err?.message ?? err}`, isError: true }
    }
    const isHtml = contentType.includes('text/html') || /^\s*<!doctype\s+html|<html[\s>]/i.test(rawText.slice(0, 512))
    let body = isHtml ? htmlToText(rawText) : rawText
    let sourceTag = ''
    if (isHtml && looksLikeJsBlockedPage(body, rawText)) {
      const fb = await fallbackPublicWebFetch(current, maxChars, ctx)
      if (fb && fb.content.length > body.length) {
        body = fb.content
        sourceTag = `\n[抓取方式: ${fb.source}]`
      }
    }
    if (body.length > maxChars) {
      body = body.slice(0, maxChars) + `\n\n... [内容过长，已截断 ${body.length - maxChars} 字符]`
    } else if (truncatedBytes) {
      body += `\n\n... [原始响应超过 ${Math.round(WEBFETCH_MAX_BYTES / (1024 * 1024))} MB 上限，已截断]`
    }
    return { content: `URL: ${current}${sourceTag}\n\n${body}`, isError: false }
  },
}

// ---------------------------------------------------------------------------
// WebSearch —— 优先模型自带搜索 → 独立搜索 API → 免费兜底（DuckDuckGo / Bing）
// ---------------------------------------------------------------------------

type WebSearchInput = { query: string; maxResults?: number }

import { applyProxyEnv, getActiveProxyUrl, loadRuntimeSettings } from '../persist/runtimeSettings.js'
import {
  fetchWithAnthropicNativeWebFetch,
  searchWithActiveModel,
  searchWithBing,
  searchWithDeepSeekApi,
  searchWithDuckDuckGo,
  type SearchHit,
} from './webSearchProviders.js'

async function searchWithTavily(query: string, apiKey: string, n: number, signal: AbortSignal): Promise<SearchHit[]> {
  const resp = await fetch('https://api.tavily.com/search', {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${apiKey}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      query,
      max_results: n,
      search_depth: 'basic',
      include_answer: false,
    }),
    signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
  })
  if (!resp.ok) throw new Error(`Tavily 搜索失败: HTTP ${resp.status}`)
  const body = (await resp.json()) as { results?: Array<{ title?: string; url?: string; content?: string }> }
  return (body.results ?? [])
    .filter(r => typeof r.title === 'string' && typeof r.url === 'string')
    .slice(0, n)
    .map(r => ({ title: r.title!, url: r.url!, snippet: typeof r.content === 'string' ? r.content : '' }))
}

async function searchWithBrave(query: string, apiKey: string, n: number, signal: AbortSignal): Promise<SearchHit[]> {
  const u = new URL('https://api.search.brave.com/res/v1/web/search')
  u.searchParams.set('q', query)
  u.searchParams.set('count', String(n))
  const resp = await fetch(u, {
    headers: { Accept: 'application/json', 'X-Subscription-Token': apiKey },
    signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
  })
  if (!resp.ok) throw new Error(`Brave 搜索失败: HTTP ${resp.status}`)
  const body = (await resp.json()) as { web?: { results?: Array<{ title?: string; url?: string; description?: string }> } }
  return (body.web?.results ?? [])
    .filter(r => typeof r.title === 'string' && typeof r.url === 'string')
    .slice(0, n)
    .map(r => ({ title: r.title!, url: r.url!, snippet: typeof r.description === 'string' ? r.description : '' }))
}

function formatSearchHits(
  provider: string,
  query: string,
  results: SearchHit[],
  opts?: { summary?: string; fallbackNote?: string },
): ToolResult {
  const headerNote = opts?.fallbackNote ? `${opts.fallbackNote}\n\n` : ''
  const summaryBlock = opts?.summary ? `${opts.summary}\n\n` : ''
  if (results.length === 0) {
    if (opts?.summary) {
      return {
        content: `${headerNote}[${provider}] 搜索「${query}」结果：\n\n${opts.summary}`,
        isError: false,
      }
    }
    return { content: `${headerNote}[${provider}] 未找到与「${query}」相关的结果。`, isError: false }
  }
  const lines = results.map(
    (r, i) => `${i + 1}. **${r.title}**\n   ${r.url}\n   ${r.snippet || '（无摘要）'}`,
  )
  return {
    content: `${headerNote}[${provider}] 搜索「${query}」共返回 ${results.length} 条结果：\n\n${summaryBlock}${lines.join('\n\n')}`,
    isError: false,
  }
}

export const WebSearchTool: Tool<WebSearchInput> = {
  name: 'WebSearch',
  description:
    '搜索网络并返回前 N 条结果（标题、URL、摘要）。默认优先调用当前会话模型自带的联网搜索能力（Claude / GLM / Kimi / DeepSeek / OpenAI / Qwen / Gemini），不支持或失败时按「已配置的独立搜索 API（Tavily / Brave / DeepSeek）→ 免费搜索（DuckDuckGo / Bing）」顺序自动降级。',
  category: 'read',
  isReadOnly: true,
  inputSchema: z.object({
    query: z.string().min(1),
    maxResults: z.number().int().positive().max(20).optional(),
  }),
  displayName: i => `WebSearch: ${i.query}`,
  async execute(input, ctx): Promise<ToolResult> {
    syncSystemProxyIfNeeded()
    const n = Math.min(input.maxResults ?? 8, 20)
    const ws = loadRuntimeSettings().webSearch
    const mode = ws.mode ?? 'auto'
    const active = ctx.getSessionProvider?.()

    if (mode === 'disabled') {
      return { content: 'WebSearch 已在「设置 → 会话」中禁用。', isError: true }
    }

    try {
      if (mode === 'tavily') {
        if (!ws.tavilyApiKey) return { content: '未配置 Tavily API Key，请在「设置 → 会话」中填写。', isError: true }
        return formatSearchHits('Tavily', input.query, await searchWithTavily(input.query, ws.tavilyApiKey, n, ctx.signal))
      }
      if (mode === 'brave') {
        if (!ws.braveApiKey) return { content: '未配置 Brave Search API Key，请在「设置 → 会话」中填写。', isError: true }
        return formatSearchHits('Brave', input.query, await searchWithBrave(input.query, ws.braveApiKey, n, ctx.signal))
      }
      if (mode === 'deepseek') {
        const key =
          ws.deepseekApiKey ||
          (active && (active.provider.providerId === 'deepseek' || (active.provider.baseURL || '').includes('deepseek.com'))
            ? active.provider.apiKey
            : undefined)
        if (!key) return { content: '未配置 DeepSeek Search API Key，请在「设置 → 会话」中填写。', isError: true }
        return formatSearchHits('DeepSeek', input.query, await searchWithDeepSeekApi(input.query, key, n, ctx.signal))
      }
      if (mode === 'duckduckgo') {
        return formatSearchHits('DuckDuckGo', input.query, await searchWithDuckDuckGo(input.query, n, ctx.signal))
      }

      // auto / anthropic：
      // 1) 优先调用当前会话模型自带的联网搜索（Claude / GLM / Kimi / DeepSeek / OpenAI / Qwen / OpenRouter / Gemini）
      let nativeFailReason = ''
      if (active) {
        try {
          const nativeRes = await searchWithActiveModel(input.query, n, active, ctx.signal)
          if (nativeRes.hits.length > 0 || (nativeRes.summary && nativeRes.summary.length > 0)) {
            return formatSearchHits(nativeRes.providerLabel, input.query, nativeRes.hits, {
              summary: nativeRes.summary,
            })
          }
          nativeFailReason = '模型未返回搜索结果'
        } catch (err) {
          nativeFailReason = err instanceof Error ? err.message : String(err)
        }
      }

      // 2) 回退到已配置 API Key 的独立搜索供应商，再回退到免费搜索（DuckDuckGo / Bing）
      const candidates: Array<{ name: string; run: () => Promise<SearchHit[]> }> = []
      if (ws.tavilyApiKey) candidates.push({ name: 'Tavily', run: () => searchWithTavily(input.query, ws.tavilyApiKey!, n, ctx.signal) })
      if (ws.braveApiKey) candidates.push({ name: 'Brave', run: () => searchWithBrave(input.query, ws.braveApiKey!, n, ctx.signal) })
      if (ws.deepseekApiKey) {
        candidates.push({ name: 'DeepSeek', run: () => searchWithDeepSeekApi(input.query, ws.deepseekApiKey!, n, ctx.signal) })
      }
      candidates.push({ name: 'DuckDuckGo', run: () => searchWithDuckDuckGo(input.query, n, ctx.signal) })
      candidates.push({ name: 'Bing', run: () => searchWithBing(input.query, n, ctx.signal) })

      const errors: string[] = []
      let emptyProvider: string | null = null
      for (const c of candidates) {
        try {
          const hits = await c.run()
          if (hits.length === 0) {
            if (!emptyProvider) emptyProvider = c.name
            continue
          }
          const fallbackNote = nativeFailReason
            ? `[注: 模型自带搜索未生效（${nativeFailReason.slice(0, 140)}），已自动回退到 ${c.name}]`
            : undefined
          return formatSearchHits(c.name, input.query, hits, { fallbackNote })
        } catch (err) {
          errors.push(`${c.name}: ${err instanceof Error ? err.message : String(err)}`)
        }
      }
      if (emptyProvider) {
        const fallbackNote = nativeFailReason
          ? `[注: 模型自带搜索未生效（${nativeFailReason.slice(0, 140)}），已自动回退到 ${emptyProvider}]`
          : undefined
        return formatSearchHits(emptyProvider, input.query, [], { fallbackNote })
      }
      const prefix = nativeFailReason ? `模型自带搜索(${nativeFailReason}); ` : ''
      return { content: `所有搜索引擎均失败: ${prefix}${errors.join('; ')}`, isError: true }
    } catch (err: any) {
      return { content: `搜索请求失败: ${err?.message ?? err}`, isError: true }
    }
  },
}

// ---------------------------------------------------------------------------
// 导出工厂：返回全部内置工具
// ---------------------------------------------------------------------------

export function getBuiltinTools(): Tool<any>[] {
  return [ReadTool, WriteTool, EditTool, GlobTool, GrepTool, BashTool, TodoWriteTool, WebFetchTool, WebSearchTool] as Tool<any>[]
}
