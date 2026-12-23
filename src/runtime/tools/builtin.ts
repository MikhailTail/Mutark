/**
 * 内置工具集 —— Read / Write / Edit / Glob / Grep / Bash / TodoWrite / WebFetch / WebSearch
 *
 * 自研实现，只依赖 node/bun 的基础能力，不绑定任何 agent 框架。
 * 所有路径都相对 ToolContext.cwd 解析（worktree 隔离时即 worktree 根）。
 * 写类工具（Write/Edit/Bash）由 runtime 在执行前触发权限检查。
 */

import { z } from 'zod'
import { readFile, writeFile, mkdir, realpath } from 'node:fs/promises'
import { dirname, resolve, isAbsolute, relative, sep } from 'node:path'
import { lookup } from 'node:dns/promises'
import { Glob } from 'bun'
import type { Tool, ToolResult } from './Tool.js'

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
    try {
      // 优先用系统 rg
      const proc = Bun.spawn(['rg', '--line-number', '--no-heading', '-e', input.pattern, target], {
        cwd: ctx.cwd,
        stdout: 'pipe',
        stderr: 'pipe',
      })
      const out = await new Response(proc.stdout).text()
      const code = await proc.exited
      if (code === 1) return { content: '（无匹配）', isError: false }
      if (code !== 0) {
        const err = await new Response(proc.stderr).text()
        return { content: `rg 失败: ${err}`, isError: true }
      }
      // 与 Bash 一致的输出上限，防止一次搜索撑爆上下文
      return { content: truncateOutput(out.trim() || '（无匹配）'), isError: false }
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
export function detectCwdEscape(command: string, cwd: string): string | null {
  // 粗切命令段（不处理引号内的分隔符——但 cd 只在段首才认，引号内 cd 不会在段首）
  const segments = command.split(/&&|\|\||[;|\n]/)
  for (const seg of segments) {
    const trimmed = seg.trim()
    // 段首必须是 cd 命令（允许前置 cd 后接参数）
    const m = trimmed.match(/^cd\s+("([^"]+)"|'([^']+)'|(\S+))/i)
    if (!m) continue
    const target = (m[2] ?? m[3] ?? m[4] ?? '').trim()
    if (!target) continue
    if (target === '-' || target === '~' || /^~[\\/]/.test(target)) return `cd ${target}`
    const abs = isAbsolute(target) ? target : resolve(cwd, target)
    const rel = relative(cwd, abs)
    if (rel.startsWith('..') || isAbsolute(rel)) return `cd 到工作目录之外：${target}`
  }
  return null
}

/**
 * 检测「虽不是 cd 越界、但可能读写 cwd 之外」的迹象。
 * 命中时权限层应强制弹确认（即使在 bypassPermissions 下也一样）。
 * 引号内的内容先剥离，避免 `git commit -m "fix .. bug"` 这类误报。
 */
export function detectCwdEscapeRisk(command: string, cwd: string): string | null {
  if (detectCwdEscape(command, cwd)) return null // 已被硬拦截，无需重复标记
  const stripped = command.replace(/"[^"]*"|'[^']*'/g, ' ')
  if (/(^|[\s\\/=])\.\.([\\/\s]|$)/.test(stripped)) return '命令包含 .. 路径'
  if (/\s-[Cc]\s+\S/.test(stripped)) return '命令使用了 -C 切换目录'
  if (/\b(Set-Location|Push-Location|pushd|popd)\b/i.test(stripped)) return '命令包含目录切换（Set-Location/pushd）'
  if (/\bcmd(\.exe)?\s+\/c\b/i.test(stripped)) return '命令经由 cmd /c 间接执行'
  // 绝对路径：落在 cwd 之外才算风险
  const absRe = process.platform === 'win32' ? /\b[A-Za-z]:[\\/][^\s"'|;]*/g : /(?:^|\s)(\/[^\s"'|;]*)/g
  for (const m of stripped.matchAll(absRe)) {
    const p = (m[1] ?? m[0]).trim()
    const rel = relative(resolve(cwd), resolve(p))
    if (rel.startsWith('..') || isAbsolute(rel)) return `命令引用了工作目录之外的绝对路径：${p}`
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
    // 平台感知：Windows 用原生 PowerShell 5.1（并强制 UTF-8 输出避免中文乱码）；非 Windows 用 bash。
    const psScript = IS_WIN
      ? `[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $OutputEncoding = [System.Text.Encoding]::UTF8\n${input.command}`
      : input.command
    const argv = IS_WIN
      ? ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', psScript]
      : ['bash', '-lc', input.command]
    if (ctx.signal.aborted) return { content: '已中止', isError: true }
    const proc = Bun.spawn(argv, {
      cwd: ctx.cwd,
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
      try {
        proc.kill()
      } catch {
        /* 进程可能已退出 */
      }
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

async function writeTodos(cwd: string, todos: TodoItem[]): Promise<void> {
  await writeFile(resolve(cwd, TODO_FILE), JSON.stringify(todos, null, 2) + '\n', 'utf-8')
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
    await writeTodos(ctx.cwd, input.todos)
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

/** 粗略地把 HTML 转为可读纯文本（去标签、折叠空白、截断） */
function htmlToText(html: string): string {
  // 去掉 script/style/head 块及其内容
  let text = html
    .replace(/<script[\s\S]*?<\/script>/gi, '')
    .replace(/<style[\s\S]*?<\/style>/gi, '')
    .replace(/<head[\s\S]*?<\/head>/gi, '')
  // 块级元素换行
  text = text.replace(/<\/?(p|div|h[1-6]|li|tr|br|hr)[^>]*>/gi, '\n')
  // 去掉其余标签
  text = text.replace(/<[^>]+>/g, '')
  // 解码基础 HTML 实体
  text = text
    .replace(/&amp;/g, '&')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&nbsp;/g, ' ')
    .replace(/&#(\d+);/g, (_, n) => String.fromCodePoint(Number(n)))
  // 折叠多余空白行与尾行空格
  text = text.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim()
  return text
}

type WebFetchInput = { url: string; maxChars?: number }

/** IPv4 是否为回环/私网/链路本地/保留地址（SSRF 防护） */
function isBlockedIPv4(ip: string): boolean {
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

/** IPv6 是否为回环/链路本地/唯一本地地址 */
function isBlockedIPv6(ip: string): boolean {
  const n = ip.toLowerCase()
  if (n === '::1' || n === '::') return true
  if (n.startsWith('fe80:') || n.startsWith('fc') || n.startsWith('fd')) return true
  // IPv4 映射地址（::ffff:127.0.0.1）按内嵌的 IPv4 判定
  const mapped = n.match(/^::ffff:(\d+\.\d+\.\d+\.\d+)$/)
  if (mapped) return isBlockedIPv4(mapped[1]!)
  return false
}

/**
 * 校验 URL 可被安全抓取：仅 http(s)，且解析出的所有地址都不在
 * 回环/私网/链路本地范围内。DNS 重绑定无法完全防御，但已覆盖常见 SSRF 目标。
 */
export async function assertPublicHttpUrl(rawUrl: string): Promise<URL> {
  let u: URL
  try {
    u = new URL(rawUrl)
  } catch {
    throw new Error(`非法 URL: ${rawUrl}`)
  }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') {
    throw new Error(`仅允许 http/https，拒绝 ${u.protocol} 协议`)
  }
  const host = u.hostname.replace(/^\[|\]$/g, '')
  if (host === 'localhost' || host.endsWith('.local') || host.endsWith('.internal')) {
    throw new Error(`拒绝访问本地域名: ${host}`)
  }
  const numeric = host.includes(':') ? [{ address: host }] : /^\d+\.\d+\.\d+\.\d+$/.test(host) ? [{ address: host }] : null
  const addrs = numeric ?? (await lookup(host, { all: true }).catch(() => []))
  if (addrs.length === 0) throw new Error(`域名无法解析: ${host}`)
  for (const a of addrs) {
    const blocked = a.address.includes(':') ? isBlockedIPv6(a.address) : isBlockedIPv4(a.address)
    if (blocked) throw new Error(`拒绝访问内网/保留地址: ${host} (${a.address})`)
  }
  return u
}

export const WebFetchTool: Tool<WebFetchInput> = {
  name: 'WebFetch',
  description:
    '获取指定 URL 的网页内容，将 HTML 转换为可读纯文本后返回。适合获取文档、API 参考、代码示例等。maxChars 默认 20000，最大 100000。',
  category: 'read',
  isReadOnly: true,
  inputSchema: z.object({
    url: z.string().url(),
    maxChars: z.number().int().positive().max(100_000).optional(),
  }),
  displayName: i => `WebFetch ${i.url}`,
  async execute(input, ctx): Promise<ToolResult> {
    const maxChars = Math.min(input.maxChars ?? 20_000, 100_000)
    // 手动跟随重定向（最多 5 跳），每一跳都重新做 SSRF 校验
    let current = input.url
    let resp: Response | null = null
    try {
      for (let hop = 0; hop <= 5; hop++) {
        await assertPublicHttpUrl(current)
        const r = await fetch(current, {
          signal: ctx.signal,
          headers: { 'User-Agent': 'Mutark/1.0 (+https://github.com/mutark/mutark)' },
          redirect: 'manual',
        })
        if (r.status >= 300 && r.status < 400) {
          const loc = r.headers.get('location')
          if (!loc) return { content: `HTTP ${r.status} 重定向但缺少 Location`, isError: true }
          if (hop === 5) return { content: '重定向次数过多（>5）', isError: true }
          current = new URL(loc, current).href
          continue
        }
        resp = r
        break
      }
    } catch (err: any) {
      return { content: `请求失败: ${err?.message ?? err}`, isError: true }
    }
    if (!resp || !resp.ok) {
      return { content: `HTTP ${resp?.status ?? '?'} ${resp?.statusText ?? ''}`.trim(), isError: true }
    }
    const contentType = resp.headers.get('content-type') ?? ''
    let body: string
    if (contentType.includes('text/html')) {
      const html = await resp.text()
      body = htmlToText(html)
    } else {
      body = await resp.text()
    }
    if (body.length > maxChars) {
      body = body.slice(0, maxChars) + `\n\n... [内容过长，已截断 ${body.length - maxChars} 字符]`
    }
    return { content: `URL: ${input.url}\n\n${body}`, isError: false }
  },
}

// ---------------------------------------------------------------------------
// WebSearch —— 调用 DuckDuckGo Instant Answer API 进行网页搜索
// ---------------------------------------------------------------------------

/** DDG HTML 搜索结果条目 */
interface DdgResult {
  title: string
  url: string
  snippet: string
}

/** 从 DuckDuckGo HTML 搜索页面解析前 N 条结果 */
function parseDdgHtml(html: string, maxResults: number): DdgResult[] {
  const results: DdgResult[] = []
  // 匹配 <a class="result__a" href="...">标题</a> 与其后的 snippet
  const linkRe = /<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>([\s\S]*?)<\/a>/gi
  const snippetRe = /<a[^>]+class="result__snippet"[^>]*>([\s\S]*?)<\/a>/gi
  const links: { url: string; title: string }[] = []
  let m: RegExpExecArray | null
  while ((m = linkRe.exec(html)) !== null) {
    const url = m[1] ?? ''
    const rawTitle = m[2] ?? ''
    const title = rawTitle.replace(/<[^>]+>/g, '').trim()
    if (url && title) links.push({ url, title })
    if (links.length >= maxResults * 2) break
  }
  const snippets: string[] = []
  while ((m = snippetRe.exec(html)) !== null) {
    const raw = m[1] ?? ''
    snippets.push(raw.replace(/<[^>]+>/g, '').trim())
  }
  for (let i = 0; i < Math.min(links.length, maxResults); i++) {
    const link = links[i]
    if (!link) continue
    results.push({ title: link.title, url: link.url, snippet: snippets[i] ?? '' })
  }
  return results
}

type WebSearchInput = { query: string; maxResults?: number }

import { loadRuntimeSettings } from '../persist/runtimeSettings.js'

interface SearchHit {
  title: string
  url: string
  snippet: string
}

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

async function searchWithDeepSeek(query: string, apiKey: string, n: number, signal: AbortSignal): Promise<SearchHit[]> {
  if (!query.trim() || Array.from(query).length > 128) {
    throw new Error('DeepSeek 搜索查询词长度需在 1–128 字符之间')
  }
  const resp = await fetch('https://api.deepseek.com/v1/tools/search', {
    method: 'POST',
    headers: { Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json' },
    body: JSON.stringify({ query, count: n, need_content: false }),
    signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
  })
  if (!resp.ok) {
    const reason = resp.status === 401 ? 'API Key 无效' : resp.status === 402 ? '余额不足' : resp.status === 429 ? '请求过于频繁' : '请求失败'
    throw new Error(`DeepSeek 搜索失败: HTTP ${resp.status} (${reason})`)
  }
  const body = (await resp.json()) as { results?: Array<{ title?: string; url?: string; summary?: string; snippet?: string }> }
  return (body.results ?? [])
    .filter(r => typeof r.title === 'string' && typeof r.url === 'string')
    .slice(0, n)
    .map(r => ({ title: r.title!, url: r.url!, snippet: (r.summary || r.snippet || '').slice(0, 600) }))
}

async function searchWithDuckDuckGo(query: string, n: number, signal: AbortSignal): Promise<SearchHit[]> {
  const url = `https://html.duckduckgo.com/html/?q=${encodeURIComponent(query)}`
  const resp = await fetch(url, {
    signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
    headers: { 'User-Agent': 'Mozilla/5.0 (compatible; Mutark/1.0)', Accept: 'text/html' },
    redirect: 'follow',
  })
  if (!resp.ok) throw new Error(`DuckDuckGo 搜索失败: HTTP ${resp.status}`)
  const html = await resp.text()
  return parseDdgHtml(html, n)
}

function formatSearchHits(provider: string, query: string, results: SearchHit[]): ToolResult {
  if (results.length === 0) {
    return { content: `[${provider}] 未找到与「${query}」相关的结果。`, isError: false }
  }
  const lines = results.map(
    (r, i) => `${i + 1}. **${r.title}**\n   ${r.url}\n   ${r.snippet || '（无摘要）'}`,
  )
  return {
    content: `[${provider}] 搜索「${query}」共返回 ${results.length} 条结果：\n\n${lines.join('\n\n')}`,
    isError: false,
  }
}

export const WebSearchTool: Tool<WebSearchInput> = {
  name: 'WebSearch',
  description:
    '搜索网络并返回前 N 条结果（标题、URL、摘要）。默认按「已配置的独立搜索供应商（Tavily/Brave/DeepSeek）→ 自动降级 DuckDuckGo」策略执行，可在「设置 → 会话」中配置搜索引擎与 API Key。',
  category: 'read',
  isReadOnly: true,
  inputSchema: z.object({
    query: z.string().min(1),
    maxResults: z.number().int().positive().max(20).optional(),
  }),
  displayName: i => `WebSearch: ${i.query}`,
  async execute(input, ctx): Promise<ToolResult> {
    const n = Math.min(input.maxResults ?? 8, 20)
    const ws = loadRuntimeSettings().webSearch
    const mode = ws.mode ?? 'auto'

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
        if (!ws.deepseekApiKey) return { content: '未配置 DeepSeek Search API Key，请在「设置 → 会话」中填写。', isError: true }
        return formatSearchHits('DeepSeek', input.query, await searchWithDeepSeek(input.query, ws.deepseekApiKey, n, ctx.signal))
      }
      if (mode === 'duckduckgo') {
        return formatSearchHits('DuckDuckGo', input.query, await searchWithDuckDuckGo(input.query, n, ctx.signal))
      }

      // auto / anthropic：优先尝试已配置 API Key 的供应商，均未配置或失败时自动降级到 DuckDuckGo
      const candidates: Array<{ name: string; run: () => Promise<SearchHit[]> }> = []
      if (ws.tavilyApiKey) candidates.push({ name: 'Tavily', run: () => searchWithTavily(input.query, ws.tavilyApiKey!, n, ctx.signal) })
      if (ws.braveApiKey) candidates.push({ name: 'Brave', run: () => searchWithBrave(input.query, ws.braveApiKey!, n, ctx.signal) })
      if (ws.deepseekApiKey) candidates.push({ name: 'DeepSeek', run: () => searchWithDeepSeek(input.query, ws.deepseekApiKey!, n, ctx.signal) })
      candidates.push({ name: 'DuckDuckGo', run: () => searchWithDuckDuckGo(input.query, n, ctx.signal) })

      let lastErr: unknown
      for (const c of candidates) {
        try {
          return formatSearchHits(c.name, input.query, await c.run())
        } catch (err) {
          lastErr = err
        }
      }
      return { content: `搜索请求失败: ${lastErr instanceof Error ? lastErr.message : String(lastErr)}`, isError: true }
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
