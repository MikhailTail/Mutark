/**
 * Mutark Electron 主进程交互式终端服务（基于 node-pty）
 *
 * 架构与安全边界完整对标 cc-haha `desktop/electron/services/terminal.ts`：
 *   - 在 Electron 主进程加载 node-pty（配合 asarUnpack + userData SHA-256 完整性缓存）
 *   - 会话严格绑定 owner WebContents，拒绝跨帧写/改尺寸/杀死
 *   - 监听 `destroyed` 与 `did-navigate` 双事件，窗口关闭或渲染进程重载立即清理全部 PTY
 *   - `before-quit` 全量回收；Windows 额外清理 ConPTY 子进程树防安装目录被锁
 *   - 支持 `requestId` 首帧输出/秒退关联，彻底消除 spawn 竞态
 *   - 自动把 ~/.mutark/bin 前置注入到子 Shell PATH，内嵌终端零配置直接运行 mutark / mtk
 *   - 支持启动普通 Shell（system / pwsh / powershell / cmd / git-bash / custom）或直启 Mutark CLI 模式
 */

import { execFileSync, spawnSync } from 'node:child_process'
import { createHash, randomUUID } from 'node:crypto'
import fs from 'node:fs'
import { createRequire } from 'node:module'
import os from 'node:os'
import path from 'node:path'
import process from 'node:process'
import { getCliBinDir, prependCliBinToEnv, type CliTargetSpec } from './cliShim'

const TERMINAL_CONFIG_FILE = 'terminal-config.json'
const NODE_PTY_MANIFEST_FILE = '.mutark-node-pty-manifest.json'
const MIN_TERMINAL_COLS = 20
const MIN_TERMINAL_ROWS = 8
const MACOS_DOWNLOAD_XATTRS = ['com.apple.quarantine', 'com.apple.provenance']

export const TERMINAL_EVENT_CHANNELS = {
  output: 'mutark:terminal-output',
  exit: 'mutark:terminal-exit',
} as const

export type StartupShellKind = 'system' | 'pwsh' | 'powershell' | 'cmd' | 'git-bash' | 'custom'

export interface TerminalConfig {
  startupShell: StartupShellKind
  customShellPath: string
  bashPath: string | null
  fontFamily: string
  fontSize: number
}

export type TerminalConfigPatch = Partial<TerminalConfig>

export interface DetectedShellProfile {
  id: StartupShellKind
  label: string
  path: string | null
  available: boolean
}

export interface TerminalSpawnInput {
  requestId?: string
  cols?: number
  rows?: number
  cwd?: string
  /** 可选覆盖本次终端的启动 Shell，不传则按设置中的 startupShell 解析 */
  profile?: StartupShellKind
  /** 可选模式：'cli' 直接在 PTY 内启动 Mutark CLI 交互会话 */
  mode?: 'shell' | 'cli'
  /** mode === 'cli' 时传给 Mutark CLI 的附加参数（例如 ['--resume', sessionId]） */
  cliArgs?: string[]
}

export interface TerminalSpawnResult {
  sessionId: number
  shell: string
  cwd: string
  mode: 'shell' | 'cli'
}

export interface TerminalOutputPayload {
  requestId?: string
  sessionId: number
  data: string
}

export interface TerminalExitPayload {
  requestId?: string
  sessionId: number
  code: number
  signal: string | null
}

export interface TerminalPtyProcess {
  pid?: number
  process?: string
  write(data: string): void
  resize(cols: number, rows: number): void
  kill(): void
  onData(handler: (data: string) => void): unknown
  onExit(handler: (event: { exitCode: number; signal?: number | string | null }) => void): unknown
}

export interface TerminalPtySpawnOptions {
  name: string
  cols: number
  rows: number
  cwd: string
  env: Record<string, string>
}

export interface TerminalPtyFactory {
  spawn(shell: string, args: string[], options: TerminalPtySpawnOptions): TerminalPtyProcess
}

export interface TerminalWebContentsLike {
  send(channel: string, payload: unknown): void
  isDestroyed(): boolean
  once(event: 'destroyed', listener: () => void): unknown
  removeListener(event: 'destroyed', listener: () => void): unknown
  on(event: 'did-navigate', listener: () => void): unknown
  off(event: 'did-navigate', listener: () => void): unknown
}

export interface ElectronTerminalServiceOptions {
  homeDir?: string
  env?: NodeJS.ProcessEnv
  platform?: NodeJS.Platform
  ptyFactory?: TerminalPtyFactory | (() => Promise<TerminalPtyFactory>)
  nodePtySourceDir?: string
  nodePtyCacheDir?: string
  cliTarget?: CliTargetSpec
  fileExists?: (filePath: string) => boolean
  isFile?: (filePath: string) => boolean
  cwd?: () => string
}

interface TerminalSession {
  pty: TerminalPtyProcess
  owner: TerminalWebContentsLike
  onOwnerDestroyed: () => void
  onOwnerNavigated: () => void
}

const VALID_STARTUP_SHELLS = new Set<StartupShellKind>([
  'system',
  'pwsh',
  'powershell',
  'cmd',
  'git-bash',
  'custom',
])

const DEFAULT_TERMINAL_CONFIG: TerminalConfig = {
  startupShell: 'system',
  customShellPath: '',
  bashPath: null,
  fontFamily: '',
  fontSize: 13,
}

const preparedNodePtyDirs = new Set<string>()

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

export function normalizeFontSize(value: unknown): number {
  if (typeof value !== 'number' || !Number.isFinite(value)) return DEFAULT_TERMINAL_CONFIG.fontSize
  return Math.round(Math.min(32, Math.max(8, value)))
}

export function getTerminalConfigPath(homeDir = os.homedir()): string {
  return path.join(homeDir, '.mutark', TERMINAL_CONFIG_FILE)
}

export function loadTerminalConfig(homeDir = os.homedir()): TerminalConfig {
  const file = getTerminalConfigPath(homeDir)
  try {
    if (!fs.existsSync(file)) return { ...DEFAULT_TERMINAL_CONFIG }
    const parsed = JSON.parse(fs.readFileSync(file, 'utf8')) as unknown
    if (!isRecord(parsed)) return { ...DEFAULT_TERMINAL_CONFIG }
    const startupShell =
      typeof parsed.startupShell === 'string' && VALID_STARTUP_SHELLS.has(parsed.startupShell as StartupShellKind)
        ? (parsed.startupShell as StartupShellKind)
        : 'system'
    const customShellPath = typeof parsed.customShellPath === 'string' ? parsed.customShellPath.trim() : ''
    const bashPath = typeof parsed.bashPath === 'string' && parsed.bashPath.trim() ? parsed.bashPath.trim() : null
    const fontFamily = typeof parsed.fontFamily === 'string' ? parsed.fontFamily.trim() : ''
    const fontSize = normalizeFontSize(parsed.fontSize)
    return {
      startupShell,
      customShellPath,
      bashPath,
      fontFamily,
      fontSize,
    }
  } catch {
    return { ...DEFAULT_TERMINAL_CONFIG }
  }
}

export function saveTerminalConfig(
  patch: TerminalConfigPatch,
  options: {
    homeDir?: string
    isFile?: (filePath: string) => boolean
  } = {},
): TerminalConfig {
  const homeDir = options.homeDir ?? os.homedir()
  const isFile = options.isFile ?? (p => {
    try { return fs.statSync(p).isFile() } catch { return false }
  })
  const current = loadTerminalConfig(homeDir)

  const startupShell: StartupShellKind =
    patch.startupShell !== undefined && VALID_STARTUP_SHELLS.has(patch.startupShell)
      ? patch.startupShell
      : current.startupShell

  const customShellPath =
    patch.customShellPath !== undefined
      ? (typeof patch.customShellPath === 'string' ? patch.customShellPath.trim() : '')
      : current.customShellPath

  if (startupShell === 'custom') {
    if (!customShellPath) throw new Error('请填写自定义 Shell 可执行文件路径')
    if (!path.isAbsolute(customShellPath)) throw new Error('自定义 Shell 路径必须是绝对路径')
    if (!isFile(customShellPath)) throw new Error(`自定义 Shell 路径不存在：${customShellPath}`)
  }

  let bashPath = current.bashPath
  if (patch.bashPath !== undefined) {
    const trimmed = typeof patch.bashPath === 'string' ? patch.bashPath.trim() : ''
    if (!trimmed) {
      bashPath = null
    } else {
      if (!isFile(trimmed)) throw new Error(`Bash 路径不存在：${trimmed}`)
      bashPath = trimmed
    }
  }

  const fontFamily =
    patch.fontFamily !== undefined
      ? (typeof patch.fontFamily === 'string' ? patch.fontFamily.trim() : '')
      : current.fontFamily
  const fontSize = patch.fontSize !== undefined ? normalizeFontSize(patch.fontSize) : current.fontSize

  const next: TerminalConfig = {
    startupShell,
    customShellPath,
    bashPath,
    fontFamily,
    fontSize,
  }

  const file = getTerminalConfigPath(homeDir)
  fs.mkdirSync(path.dirname(file), { recursive: true })
  const tmp = `${file}.${randomUUID()}.tmp`
  try {
    fs.writeFileSync(tmp, JSON.stringify(next, null, 2) + '\n', 'utf8')
    fs.renameSync(tmp, file)
  } finally {
    try { fs.rmSync(tmp, { force: true }) } catch { /* ignore */ }
  }
  return next
}

// ---------------------------------------------------------------------------
// Shell 探测与解析
// ---------------------------------------------------------------------------

function findFirstExisting(candidates: Array<string | undefined | null>, fileExists: (p: string) => boolean): string | null {
  for (const c of candidates) {
    const t = c?.trim()
    if (t && fileExists(t)) return t
  }
  return null
}

function findExecutableOnPath(
  names: string[],
  env: NodeJS.ProcessEnv,
  platform: NodeJS.Platform,
  fileExists: (p: string) => boolean,
): string | null {
  const pathKey = platform === 'win32'
    ? Object.keys(env).find(k => k.toLowerCase() === 'path') ?? 'Path'
    : 'PATH'
  const raw = env[pathKey] ?? ''
  const delim = platform === 'win32' ? ';' : ':'
  for (const dir of raw.split(delim)) {
    const clean = dir.trim().replace(/^"+|"+$/g, '')
    if (!clean) continue
    for (const name of names) {
      const candidate = path.join(clean, name)
      if (fileExists(candidate)) return candidate
    }
  }
  return null
}

export function detectGitBashPath(
  env: NodeJS.ProcessEnv = process.env,
  fileExists: (p: string) => boolean = fs.existsSync,
): string | null {
  const programFiles = env.ProgramFiles || 'C:\\Program Files'
  const programFilesX86 = env['ProgramFiles(x86)'] || 'C:\\Program Files (x86)'
  const localAppData = env.LOCALAPPDATA || ''
  return findFirstExisting(
    [
      path.join(programFiles, 'Git', 'bin', 'bash.exe'),
      path.join(programFiles, 'Git', 'usr', 'bin', 'bash.exe'),
      path.join(programFilesX86, 'Git', 'bin', 'bash.exe'),
      localAppData ? path.join(localAppData, 'Programs', 'Git', 'bin', 'bash.exe') : null,
      findExecutableOnPath(['bash.exe'], env, 'win32', fileExists),
    ],
    fileExists,
  )
}

export function detectPwshPath(
  env: NodeJS.ProcessEnv = process.env,
  fileExists: (p: string) => boolean = fs.existsSync,
): string | null {
  const programFiles = env.ProgramFiles || 'C:\\Program Files'
  return findFirstExisting(
    [
      findExecutableOnPath(['pwsh.exe'], env, 'win32', fileExists),
      path.join(programFiles, 'PowerShell', '7', 'pwsh.exe'),
      path.join(programFiles, 'PowerShell', '7-preview', 'pwsh.exe'),
    ],
    fileExists,
  )
}

export function detectAvailableShells(
  platform: NodeJS.Platform = process.platform,
  env: NodeJS.ProcessEnv = process.env,
  config: TerminalConfig = DEFAULT_TERMINAL_CONFIG,
  fileExists: (p: string) => boolean = fs.existsSync,
): DetectedShellProfile[] {
  if (platform !== 'win32') {
    const sys = env.SHELL || (fileExists('/bin/zsh') ? '/bin/zsh' : '/bin/bash')
    return [
      { id: 'system', label: `系统默认 (${path.basename(sys)})`, path: sys, available: true },
      { id: 'custom', label: '自定义可执行文件', path: config.customShellPath || null, available: Boolean(config.customShellPath && fileExists(config.customShellPath)) },
    ]
  }
  const pwsh = detectPwshPath(env, fileExists)
  const gitBash = (config.bashPath && fileExists(config.bashPath) ? config.bashPath : null) ?? detectGitBashPath(env, fileExists)
  const sysDefault = (config.bashPath && fileExists(config.bashPath) ? config.bashPath : null) || env.COMSPEC || 'powershell.exe'
  return [
    { id: 'system', label: '系统默认', path: sysDefault, available: true },
    { id: 'pwsh', label: 'PowerShell 7 (pwsh)', path: pwsh, available: Boolean(pwsh) },
    { id: 'powershell', label: 'Windows PowerShell', path: 'powershell.exe', available: true },
    { id: 'cmd', label: '命令提示符 (CMD)', path: env.COMSPEC || 'cmd.exe', available: true },
    { id: 'git-bash', label: 'Git Bash', path: gitBash, available: Boolean(gitBash) },
    {
      id: 'custom',
      label: '自定义可执行文件',
      path: config.customShellPath || null,
      available: Boolean(config.customShellPath && fileExists(config.customShellPath)),
    },
  ]
}

export function resolveTerminalShell(
  platform: NodeJS.Platform,
  env: NodeJS.ProcessEnv,
  config: TerminalConfig,
  overrideProfile: StartupShellKind | undefined,
  fileExists: (p: string) => boolean = fs.existsSync,
): { shell: string; args: string[] } {
  const chosen = overrideProfile ?? config.startupShell
  if (platform !== 'win32') {
    if (chosen === 'custom') {
      if (!config.customShellPath) throw new Error('自定义 Shell 路径为空')
      return { shell: config.customShellPath, args: [] }
    }
    const shell = env.SHELL || (fileExists('/bin/zsh') ? '/bin/zsh' : '/bin/bash')
    return { shell, args: ['-l'] }
  }

  switch (chosen) {
    case 'pwsh': {
      const pwsh = detectPwshPath(env, fileExists)
      return { shell: pwsh ?? 'pwsh.exe', args: ['-NoLogo'] }
    }
    case 'powershell':
      return { shell: 'powershell.exe', args: ['-NoLogo'] }
    case 'cmd':
      return { shell: env.COMSPEC || 'cmd.exe', args: [] }
    case 'git-bash': {
      const bash = (config.bashPath && fileExists(config.bashPath) ? config.bashPath : null) ?? detectGitBashPath(env, fileExists)
      if (!bash) throw new Error('未检测到 Git Bash，请在「设置 → 终端与 CLI」中配置 Bash 路径')
      return { shell: bash, args: ['--login', '-i'] }
    }
    case 'custom': {
      const custom = config.customShellPath.trim()
      if (!custom) throw new Error('自定义 Shell 路径为空')
      if (!fileExists(custom)) throw new Error(`自定义 Shell 不存在：${custom}`)
      return { shell: custom, args: [] }
    }
    case 'system':
    default: {
      // 对齐 cc-haha：Windows 下配置了有效的 Bash 路径时系统默认优先使用它，否则使用 COMSPEC / powershell.exe
      if (config.bashPath && fileExists(config.bashPath)) {
        return { shell: config.bashPath, args: ['--login', '-i'] }
      }
      return { shell: env.COMSPEC || 'powershell.exe', args: [] }
    }
  }
}

export function ensureUtf8Locale(
  env: Record<string, string>,
  platform: NodeJS.Platform = process.platform,
): Record<string, string> {
  if (platform === 'win32') {
    env.PYTHONIOENCODING ||= 'utf-8'
    return env
  }
  const fallback = platform === 'darwin' ? 'en_US.UTF-8' : 'C.UTF-8'
  for (const key of ['LANG', 'LC_CTYPE', 'LC_ALL']) {
    const value = env[key]
    if (!value || !value.trim().toLowerCase().replace(/-/g, '').includes('utf8')) {
      env[key] = fallback
    }
  }
  return env
}

function parseEnvBlock(buffer: Buffer): Record<string, string> {
  const env: Record<string, string> = {}
  for (const entry of buffer.toString('utf8').split('\0')) {
    if (!entry) continue
    const eq = entry.indexOf('=')
    if (eq <= 0) continue
    env[entry.slice(0, eq)] = entry.slice(eq + 1)
  }
  return env
}

function loginShellEnvironment(shell: string, platform: NodeJS.Platform): Record<string, string> {
  if (platform === 'win32') return {}
  try {
    const stdout = execFileSync(shell, ['-l', '-c', 'env -0'], {
      encoding: 'buffer',
      stdio: ['ignore', 'pipe', 'ignore'],
      timeout: 2000,
    })
    return parseEnvBlock(stdout)
  } catch {
    return {}
  }
}

export function buildTerminalEnvironment(
  shell: string,
  platform: NodeJS.Platform,
  baseEnv: NodeJS.ProcessEnv,
  homeDir: string,
): Record<string, string> {
  const merged: Record<string, string> = {}
  for (const [k, v] of Object.entries(baseEnv)) {
    if (typeof v !== 'string') continue
    // 绝不把桌面端本地鉴权令牌透传给用户交互终端
    if (k === 'MUTARK_TOKEN') continue
    merged[k] = v
  }
  Object.assign(merged, loginShellEnvironment(shell, platform))
  const withCli = prependCliBinToEnv(merged, getCliBinDir(homeDir), platform)
  return {
    ...ensureUtf8Locale(withCli, platform),
    TERM: 'xterm-256color',
    COLORTERM: 'truecolor',
  }
}

export function resolveTerminalCwd(
  cwd: string | undefined,
  env: NodeJS.ProcessEnv = process.env,
  homeDir = os.homedir(),
  currentDirectory: () => string = process.cwd,
): string {
  const candidates = [cwd?.trim(), homeDir, env.USERPROFILE, env.HOME, currentDirectory()]
  for (const candidate of candidates) {
    if (!candidate) continue
    try {
      if (fs.statSync(candidate).isDirectory()) return candidate
    } catch {
      /* try next */
    }
  }
  throw new Error(`终端工作目录不存在：${cwd ?? ''}`)
}

// ---------------------------------------------------------------------------
// node-pty 打包态完整性缓存（对标 cc-haha prepareNodePtyRuntime）
// ---------------------------------------------------------------------------

interface NodePtyIntegrityManifest {
  version: 1
  files: Array<{ path: string; sha256: string }>
}

function walkFiles(rootDir: string): string[] {
  const results: string[] = []
  const stack = [rootDir]
  while (stack.length > 0) {
    const current = stack.pop()
    if (!current) continue
    let entries: fs.Dirent[] = []
    try {
      entries = fs.readdirSync(current, { withFileTypes: true })
    } catch {
      continue
    }
    for (const entry of entries) {
      const fullPath = path.join(current, entry.name)
      if (entry.isDirectory()) stack.push(fullPath)
      else if (entry.isFile() && entry.name !== NODE_PTY_MANIFEST_FILE) results.push(fullPath)
    }
  }
  return results.sort()
}

function buildManifest(moduleDir: string): NodePtyIntegrityManifest {
  return {
    version: 1,
    files: walkFiles(moduleDir).map(filePath => ({
      path: path.relative(moduleDir, filePath).replaceAll(path.sep, '/'),
      sha256: createHash('sha256').update(fs.readFileSync(filePath)).digest('hex'),
    })),
  }
}

function readManifest(moduleDir: string): NodePtyIntegrityManifest | null {
  try {
    const parsed = JSON.parse(fs.readFileSync(path.join(moduleDir, NODE_PTY_MANIFEST_FILE), 'utf8')) as NodePtyIntegrityManifest
    if (parsed.version !== 1 || !Array.isArray(parsed.files)) return null
    return parsed
  } catch {
    return null
  }
}

function ensureHelpersExecutable(moduleDir: string): void {
  if (process.platform === 'win32') return
  const prebuildsDir = path.join(moduleDir, 'prebuilds')
  if (!fs.existsSync(prebuildsDir)) return
  for (const platformDir of fs.readdirSync(prebuildsDir)) {
    const helperPath = path.join(prebuildsDir, platformDir, 'spawn-helper')
    if (!fs.existsSync(helperPath)) continue
    try {
      if (fs.statSync(helperPath).isFile()) fs.chmodSync(helperPath, 0o500)
    } catch {
      /* ignore */
    }
  }
}

function stripMacosDownloadAttrs(moduleDir: string): void {
  if (process.platform !== 'darwin') return
  for (const attr of MACOS_DOWNLOAD_XATTRS) {
    try { execFileSync('/usr/bin/xattr', ['-dr', attr, moduleDir], { stdio: 'ignore' }) } catch { /* ignore */ }
  }
}

export function prepareNodePtyRuntime(sourceDir: string, cacheDir: string): string {
  if (!fs.existsSync(path.join(sourceDir, 'package.json'))) {
    throw new Error(`node-pty 源目录缺失：${sourceDir}`)
  }
  const sourceManifest = buildManifest(sourceDir)
  const sourceJson = JSON.stringify(sourceManifest)
  const cacheManifest = readManifest(cacheDir)
  if (cacheManifest && JSON.stringify(cacheManifest) === sourceJson) {
    try {
      if (JSON.stringify(buildManifest(cacheDir)) === sourceJson) {
        stripMacosDownloadAttrs(cacheDir)
        preparedNodePtyDirs.add(cacheDir)
        return cacheDir
      }
    } catch {
      /* rebuild */
    }
  }

  fs.rmSync(cacheDir, { recursive: true, force: true })
  fs.mkdirSync(path.dirname(cacheDir), { recursive: true })
  fs.mkdirSync(cacheDir, { recursive: true })
  fs.cpSync(sourceDir, cacheDir, { recursive: true })
  stripMacosDownloadAttrs(cacheDir)
  ensureHelpersExecutable(cacheDir)
  if (JSON.stringify(buildManifest(cacheDir)) !== sourceJson) {
    throw new Error('node-pty 运行时缓存完整性校验失败')
  }
  fs.writeFileSync(path.join(cacheDir, NODE_PTY_MANIFEST_FILE), JSON.stringify(sourceManifest, null, 2))
  preparedNodePtyDirs.add(cacheDir)
  return cacheDir
}

async function loadNodePtyFactory(sourceDir?: string, cacheDir?: string): Promise<TerminalPtyFactory> {
  if (sourceDir && cacheDir) {
    const moduleDir = prepareNodePtyRuntime(sourceDir, cacheDir)
    const req = createRequire(path.join(moduleDir, 'package.json'))
    return req(moduleDir) as TerminalPtyFactory
  }
  const req = createRequire(path.join(process.cwd(), 'package.json'))
  try {
    return req('node-pty') as TerminalPtyFactory
  } catch {
    return (await import('node-pty')) as unknown as TerminalPtyFactory
  }
}

function sendTerminalEvent(
  webContents: TerminalWebContentsLike,
  channel: string,
  payload: TerminalOutputPayload | TerminalExitPayload,
): void {
  if (webContents.isDestroyed()) return
  try {
    webContents.send(channel, payload)
  } catch (err) {
    if (err instanceof Error && err.message === 'Object has been destroyed') return
    throw err
  }
}

function killPtyTree(pty: TerminalPtyProcess, platform: NodeJS.Platform): void {
  const pid = pty.pid
  try {
    pty.kill()
  } catch {
    /* ignore */
  }
  if (platform === 'win32' && typeof pid === 'number' && pid > 0) {
    try {
      spawnSync('taskkill', ['/pid', String(pid), '/T', '/F'], {
        stdio: 'ignore',
        timeout: 2500,
        windowsHide: true,
      })
    } catch {
      /* ignore */
    }
  }
}

// ---------------------------------------------------------------------------
// ElectronTerminalService
// ---------------------------------------------------------------------------

export class ElectronTerminalService {
  private readonly homeDir: string
  private readonly env: NodeJS.ProcessEnv
  private readonly platform: NodeJS.Platform
  private readonly ptyFactory?: TerminalPtyFactory | (() => Promise<TerminalPtyFactory>)
  private readonly nodePtySourceDir?: string
  private readonly nodePtyCacheDir?: string
  private readonly cliTarget?: CliTargetSpec
  private readonly fileExists: (filePath: string) => boolean
  private readonly isFile: (filePath: string) => boolean
  private readonly cwd: () => string
  private nextSessionId = 1
  private readonly sessions = new Map<number, TerminalSession>()

  constructor(options: ElectronTerminalServiceOptions = {}) {
    this.homeDir = options.homeDir ?? os.homedir()
    this.env = options.env ?? process.env
    this.platform = options.platform ?? process.platform
    this.ptyFactory = options.ptyFactory
    this.nodePtySourceDir = options.nodePtySourceDir
    this.nodePtyCacheDir = options.nodePtyCacheDir
    this.cliTarget = options.cliTarget
    this.fileExists = options.fileExists ?? fs.existsSync
    this.isFile = options.isFile ?? (p => {
      try { return fs.statSync(p).isFile() } catch { return false }
    })
    this.cwd = options.cwd ?? process.cwd
  }

  getConfig(): TerminalConfig {
    return loadTerminalConfig(this.homeDir)
  }

  setConfig(patch: TerminalConfigPatch): TerminalConfig {
    return saveTerminalConfig(patch, { homeDir: this.homeDir, isFile: this.isFile })
  }

  getAvailableShells(): DetectedShellProfile[] {
    return detectAvailableShells(this.platform, this.env, this.getConfig(), this.fileExists)
  }

  async spawn(input: TerminalSpawnInput, webContents: TerminalWebContentsLike): Promise<TerminalSpawnResult> {
    const correlation = typeof input.requestId === 'string' && input.requestId.length > 0
      ? { requestId: input.requestId }
      : {}
    const cols = Math.max(MIN_TERMINAL_COLS, Math.floor(input.cols ?? 80))
    const rows = Math.max(MIN_TERMINAL_ROWS, Math.floor(input.rows ?? 24))
    const cwd = resolveTerminalCwd(input.cwd, this.env, this.homeDir, this.cwd)
    const mode: 'shell' | 'cli' = input.mode === 'cli' ? 'cli' : 'shell'

    let executable: string
    let args: string[]
    let displayShell: string

    if (mode === 'cli') {
      if (!this.cliTarget) throw new Error('Mutark CLI 目标未初始化')
      executable = this.cliTarget.executable
      const extraArgs = Array.isArray(input.cliArgs)
        ? input.cliArgs.filter((a): a is string => typeof a === 'string')
        : []
      args = [...this.cliTarget.prefixArgs, ...extraArgs]
      displayShell = 'Mutark CLI'
    } else {
      const config = this.getConfig()
      const resolved = resolveTerminalShell(this.platform, this.env, config, input.profile, this.fileExists)
      executable = resolved.shell
      args = resolved.args
      displayShell = path.basename(executable)
    }

    let rendererDestroyed = webContents.isDestroyed()
    if (rendererDestroyed) throw new Error('终端所属窗口已销毁')

    let sessionId: number | null = null
    let pty: TerminalPtyProcess | null = null
    let disposed = false

    const disposePty = () => {
      if (!pty || disposed) return
      disposed = true
      killPtyTree(pty, this.platform)
    }

    const onOwnerDestroyed = () => {
      rendererDestroyed = true
      if (sessionId === null || !pty) return
      const active = this.sessions.get(sessionId)
      if (active?.pty !== pty) return
      this.sessions.delete(sessionId)
      this.detachOwnerListeners(active)
      disposePty()
    }

    const onOwnerNavigated = () => {
      onOwnerDestroyed()
    }

    webContents.once('destroyed', onOwnerDestroyed)
    webContents.on('did-navigate', onOwnerNavigated)

    try {
      const factory = !this.ptyFactory
        ? await loadNodePtyFactory(this.nodePtySourceDir, this.nodePtyCacheDir)
        : typeof this.ptyFactory === 'function'
          ? await this.ptyFactory()
          : this.ptyFactory

      if (rendererDestroyed || webContents.isDestroyed()) {
        throw new Error('终端所属窗口已销毁')
      }

      sessionId = this.nextSessionId++
      const env = buildTerminalEnvironment(executable, this.platform, this.env, this.homeDir)
      pty = factory.spawn(executable, args, {
        name: 'xterm-256color',
        cols,
        rows,
        cwd,
        env,
      })

      if (rendererDestroyed || webContents.isDestroyed()) {
        disposePty()
        throw new Error('终端所属窗口已销毁')
      }

      const activeSessionId = sessionId
      const activePty = pty
      this.sessions.set(activeSessionId, {
        pty: activePty,
        owner: webContents,
        onOwnerDestroyed,
        onOwnerNavigated,
      })

      activePty.onData(data => {
        if (this.sessions.get(activeSessionId)?.pty !== activePty) return
        sendTerminalEvent(webContents, TERMINAL_EVENT_CHANNELS.output, {
          ...correlation,
          sessionId: activeSessionId,
          data,
        })
      })

      activePty.onExit(({ exitCode, signal }) => {
        const active = this.removeSession(activeSessionId, activePty)
        if (!active) return
        sendTerminalEvent(webContents, TERMINAL_EVENT_CHANNELS.exit, {
          ...correlation,
          sessionId: activeSessionId,
          code: exitCode,
          signal: signal == null ? null : String(signal),
        })
      })

      if (rendererDestroyed || webContents.isDestroyed()) {
        const active = this.removeSession(activeSessionId, activePty)
        if (active) disposePty()
        throw new Error('终端所属窗口已销毁')
      }

      return {
        sessionId: activeSessionId,
        shell: displayShell,
        cwd,
        mode,
      }
    } catch (err) {
      if (sessionId !== null && pty) {
        const active = this.removeSession(sessionId, pty)
        if (active) disposePty()
      }
      webContents.removeListener('destroyed', onOwnerDestroyed)
      webContents.off('did-navigate', onOwnerNavigated)
      throw err
    }
  }

  write(sessionId: number, data: string, owner: TerminalWebContentsLike): void {
    this.getSession(sessionId, owner).pty.write(data)
  }

  resize(sessionId: number, cols: number, rows: number, owner: TerminalWebContentsLike): void {
    this.getSession(sessionId, owner).pty.resize(
      Math.max(MIN_TERMINAL_COLS, Math.floor(cols)),
      Math.max(MIN_TERMINAL_ROWS, Math.floor(rows)),
    )
  }

  kill(sessionId: number, owner: TerminalWebContentsLike): void {
    const session = this.sessions.get(sessionId)
    if (!session) return
    this.assertOwner(session, owner)
    this.stopSession(sessionId, session)
  }

  killAll(): void {
    for (const [id, session] of Array.from(this.sessions.entries())) {
      this.stopSession(id, session)
    }
  }

  private getSession(sessionId: number, owner: TerminalWebContentsLike): TerminalSession {
    const session = this.sessions.get(sessionId)
    if (!session) throw new Error('终端会话未运行')
    this.assertOwner(session, owner)
    return session
  }

  private assertOwner(session: TerminalSession, owner: TerminalWebContentsLike): void {
    if (session.owner !== owner) {
      throw new Error('无权访问其他窗口的终端会话')
    }
  }

  private detachOwnerListeners(session: TerminalSession): void {
    session.owner.removeListener('destroyed', session.onOwnerDestroyed)
    session.owner.off('did-navigate', session.onOwnerNavigated)
  }

  private removeSession(sessionId: number, expectedPty: TerminalPtyProcess): TerminalSession | null {
    const session = this.sessions.get(sessionId)
    if (!session || session.pty !== expectedPty) return null
    this.sessions.delete(sessionId)
    this.detachOwnerListeners(session)
    return session
  }

  private stopSession(sessionId: number, session: TerminalSession): void {
    if (!this.removeSession(sessionId, session.pty)) return
    killPtyTree(session.pty, this.platform)
  }
}
