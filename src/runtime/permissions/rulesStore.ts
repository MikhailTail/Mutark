/**
 * 细粒度持久化权限规则库（~/.mutark/permission-rules.json）
 *
 * 规则语法（对齐 cc-haha）：
 *   - `Tool`                 ：匹配该工具的任意调用（对 Bash 仍永不绕过 high/risky 防线）
 *   - `Tool(prefix:*)`       ：Bash 命令前缀匹配（等于 prefix 或以 `prefix ` 开头）
 *   - `Tool(exact-or-glob)`  ：Bash 精确命令匹配，或 Read/Write/Edit/Grep 路径 glob 匹配（支持 * / ** / ? / ~）
 *
 * 严格裁决顺序：
 *   1. 硬禁（hardDeny）           → deny
 *   2. 用户 deny 规则             → deny
 *   3. risky / high 高危命令      → 强制 ask（dontAsk 下 deny），绝不被 allow / bypassPermissions 穿透
 *   4. 用户 ask 规则              → ask
 *   5. 只读安全 Bash 免审 / allow 规则（持久化 + 本会话） → allow
 *   6. 回落 PermissionMode 默认裁定
 */

import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { randomUUID } from 'node:crypto'
import { homedir } from 'node:os'
import { dirname, isAbsolute, join, relative, resolve } from 'node:path'

export interface PermissionRulesConfig {
  version: 1
  /** 可证明无副作用的只读 Bash 命令自动免审（默认 true） */
  autoAllowSafeReadOnlyBash: boolean
  /** 高敏凭据路径保护（默认 true；~/.mutark/secret.key 等绝对硬禁不受此开关影响） */
  protectSensitivePaths: boolean
  /** 允许放行的工具/命令规则，如 "Bash(bun test:*)"、"Write(src/**)" */
  allow: string[]
  /** 明确拒绝规则（压过 allow 与 bypassPermissions） */
  deny: string[]
  /** 强制每次弹窗确认的规则（压过 allow 与 acceptEdits） */
  ask: string[]
  /** 高敏路径例外清单（仅对 protected 路径生效，对 hard_deny 无效） */
  sensitivePathAllowlist: string[]
  /** 额外需要从子进程剥离的环境变量名 */
  extraStrippedEnvKeys: string[]
  /** 显式允许透传给子进程的环境变量白名单（永不放行 MUTARK_TOKEN） */
  envPassthroughAllowlist: string[]
}

export const DEFAULT_PERMISSION_RULES: PermissionRulesConfig = {
  version: 1,
  autoAllowSafeReadOnlyBash: true,
  protectSensitivePaths: true,
  allow: [],
  deny: [],
  ask: [],
  sensitivePathAllowlist: [],
  extraStrippedEnvKeys: [],
  envPassthroughAllowlist: [],
}

const NEVER_PASSTHROUGH_ENV = new Set(['MUTARK_TOKEN'])
const IS_WIN = process.platform === 'win32'

export function getPermissionRulesPath(homeDir = homedir()): string {
  return join(homeDir, '.mutark', 'permission-rules.json')
}

function dedupeStrings(list: unknown, opts: { max?: number; reject?: Set<string> } = {}): string[] {
  if (!Array.isArray(list)) return []
  const max = opts.max ?? 200
  const out: string[] = []
  const seen = new Set<string>()
  for (const item of list) {
    if (typeof item !== 'string') continue
    const clean = item.trim()
    if (!clean || clean.length > 300) continue
    if (opts.reject && opts.reject.has(clean.toUpperCase())) continue
    const key = IS_WIN ? clean.toLowerCase() : clean
    if (seen.has(key)) continue
    seen.add(key)
    out.push(clean)
    if (out.length >= max) break
  }
  return out
}

export function normalizePermissionRulesConfig(raw: unknown): PermissionRulesConfig {
  const obj = raw && typeof raw === 'object' && !Array.isArray(raw) ? (raw as Record<string, unknown>) : {}
  return {
    version: 1,
    autoAllowSafeReadOnlyBash:
      typeof obj.autoAllowSafeReadOnlyBash === 'boolean'
        ? obj.autoAllowSafeReadOnlyBash
        : DEFAULT_PERMISSION_RULES.autoAllowSafeReadOnlyBash,
    protectSensitivePaths:
      typeof obj.protectSensitivePaths === 'boolean'
        ? obj.protectSensitivePaths
        : DEFAULT_PERMISSION_RULES.protectSensitivePaths,
    allow: dedupeStrings(obj.allow),
    deny: dedupeStrings(obj.deny),
    ask: dedupeStrings(obj.ask),
    sensitivePathAllowlist: dedupeStrings(obj.sensitivePathAllowlist),
    extraStrippedEnvKeys: dedupeStrings(obj.extraStrippedEnvKeys),
    envPassthroughAllowlist: dedupeStrings(obj.envPassthroughAllowlist, { reject: NEVER_PASSTHROUGH_ENV }),
  }
}

// 按文件路径缓存，基于 mtimeMs 失效（避免热路径每次工具调用重复读盘）
const cacheByPath = new Map<string, { mtimeMs: number; config: PermissionRulesConfig }>()

export function clearPermissionRulesCache(): void {
  cacheByPath.clear()
}

export function loadPermissionRules(homeDir = homedir()): PermissionRulesConfig {
  const file = getPermissionRulesPath(homeDir)
  try {
    if (!existsSync(file)) {
      cacheByPath.delete(file)
      return { ...DEFAULT_PERMISSION_RULES, allow: [], deny: [], ask: [], sensitivePathAllowlist: [], extraStrippedEnvKeys: [], envPassthroughAllowlist: [] }
    }
    const st = statSync(file)
    const cached = cacheByPath.get(file)
    if (cached && cached.mtimeMs === st.mtimeMs) {
      return cached.config
    }
    const parsed = JSON.parse(readFileSync(file, 'utf-8')) as unknown
    const cfg = normalizePermissionRulesConfig(parsed)
    cacheByPath.set(file, { mtimeMs: st.mtimeMs, config: cfg })
    return cfg
  } catch {
    return { ...DEFAULT_PERMISSION_RULES, allow: [], deny: [], ask: [], sensitivePathAllowlist: [], extraStrippedEnvKeys: [], envPassthroughAllowlist: [] }
  }
}

export function savePermissionRules(
  patch: Partial<PermissionRulesConfig>,
  homeDir = homedir(),
): PermissionRulesConfig {
  const current = loadPermissionRules(homeDir)
  const merged = normalizePermissionRulesConfig({ ...current, ...patch, version: 1 })
  const file = getPermissionRulesPath(homeDir)
  mkdirSync(dirname(file), { recursive: true })
  const tmp = `${file}.${randomUUID()}.tmp`
  try {
    writeFileSync(tmp, JSON.stringify(merged, null, 2) + '\n', { encoding: 'utf-8', mode: 0o600 })
    renameSync(tmp, file)
  } finally {
    try {
      rmSync(tmp, { force: true })
    } catch {
      /* ignore */
    }
  }
  try {
    const st = statSync(file)
    cacheByPath.set(file, { mtimeMs: st.mtimeMs, config: merged })
  } catch {
    cacheByPath.delete(file)
  }
  return merged
}

export function addPersistentPermissionRule(
  bucket: 'allow' | 'deny' | 'ask',
  rule: string,
  homeDir = homedir(),
): PermissionRulesConfig {
  const clean = rule.trim()
  if (!clean || !parsePermissionRule(clean)) {
    throw new Error(`无效的权限规则格式：${rule}`)
  }
  const current = loadPermissionRules(homeDir)
  const nextList = dedupeStrings([...current[bucket], clean])
  return savePermissionRules({ [bucket]: nextList }, homeDir)
}

export function removePersistentPermissionRule(
  bucket: 'allow' | 'deny' | 'ask',
  rule: string,
  homeDir = homedir(),
): PermissionRulesConfig {
  const clean = rule.trim()
  const key = IS_WIN ? clean.toLowerCase() : clean
  const current = loadPermissionRules(homeDir)
  const nextList = current[bucket].filter(r => (IS_WIN ? r.toLowerCase() : r) !== key)
  return savePermissionRules({ [bucket]: nextList }, homeDir)
}

// ---------------------------------------------------------------------------
// 规则解析与匹配引擎
// ---------------------------------------------------------------------------

export interface ParsedPermissionRule {
  raw: string
  toolName: string
  /** 括号内规则内容（省略括号时为 undefined，表示匹配该工具全部调用） */
  pattern?: string
  /** 是否为 `prefix:*` 前缀匹配 */
  isPrefix: boolean
  prefix?: string
}

export function parsePermissionRule(raw: string): ParsedPermissionRule | null {
  const trimmed = raw.trim()
  if (!trimmed) return null
  const parenMatch = /^([A-Za-z0-9_.:-]+)\(([\s\S]+)\)$/.exec(trimmed)
  if (parenMatch) {
    const toolName = parenMatch[1]!
    const pattern = parenMatch[2]!.trim()
    if (!pattern) return null
    if (pattern.endsWith(':*') && pattern.length > 2) {
      return {
        raw: trimmed,
        toolName,
        pattern,
        isPrefix: true,
        prefix: pattern.slice(0, -2).trim(),
      }
    }
    return { raw: trimmed, toolName, pattern, isPrefix: false }
  }
  if (/^[A-Za-z0-9_.:-]+$/.test(trimmed)) {
    return { raw: trimmed, toolName: trimmed, isPrefix: false }
  }
  return null
}

function globToRegExp(glob: string): RegExp {
  const norm = glob.replace(/\\/g, '/')
  let re = '^'
  for (let i = 0; i < norm.length; i++) {
    const ch = norm[i]!
    if (ch === '*' && norm[i + 1] === '*') {
      if (norm[i + 2] === '/') {
        re += '(?:.*/)?'
        i += 2
      } else {
        re += '.*'
        i += 1
      }
    } else if (ch === '*') {
      re += '[^/]*'
    } else if (ch === '?') {
      re += '[^/]'
    } else if (/[.+^${}()|[\]\\]/.test(ch)) {
      re += '\\' + ch
    } else {
      re += ch
    }
  }
  re += '$'
  return new RegExp(re, IS_WIN ? 'i' : '')
}

function normalizeSlash(p: string): string {
  return p.replace(/\\/g, '/').replace(/\/+$/, '')
}

function matchFilePattern(pattern: string, targetPath: string, cwd: string, homeDir = homedir()): boolean {
  const absTarget = normalizeSlash(isAbsolute(targetPath) ? resolve(targetPath) : resolve(cwd, targetPath))
  const relTarget = normalizeSlash(relative(resolve(cwd), absTarget))

  let normPat = pattern.trim()
  if (normPat === '~' || normPat.startsWith('~/') || normPat.startsWith('~\\')) {
    normPat = normalizeSlash(resolve(homeDir, normPat.slice(2)))
    return globToRegExp(normPat).test(absTarget)
  }
  if (isAbsolute(normPat) || /^[A-Za-z]:[\\/]/.test(normPat)) {
    return globToRegExp(normalizeSlash(normPat)).test(absTarget)
  }
  const re = globToRegExp(normalizeSlash(normPat))
  return re.test(relTarget) || re.test(absTarget)
}

function matchBashPattern(rule: ParsedPermissionRule, command: string): boolean {
  const normCmd = command.trim().replace(/\s+/g, ' ')
  if (!rule.pattern) return true
  if (rule.isPrefix && rule.prefix) {
    const pref = rule.prefix.replace(/\s+/g, ' ')
    const a = IS_WIN ? normCmd.toLowerCase() : normCmd
    const b = IS_WIN ? pref.toLowerCase() : pref
    return a === b || a.startsWith(`${b} `)
  }
  if (rule.pattern.includes('*') || rule.pattern.includes('?')) {
    const pat = rule.pattern.replace(/\s+/g, ' ')
    const re = new RegExp(
      '^' +
        pat
          .replace(/[.+^${}()|[\]\\]/g, '\\$&')
          .replace(/\*/g, '.*')
          .replace(/\?/g, '.') +
        '$',
      IS_WIN ? 'i' : '',
    )
    return re.test(normCmd)
  }
  const exact = rule.pattern.replace(/\s+/g, ' ')
  return IS_WIN ? normCmd.toLowerCase() === exact.toLowerCase() : normCmd === exact
}

export interface RuleMatchInput {
  toolName: string
  command?: string
  filePath?: string
  cwd: string
  homeDir?: string
}

export function matchPermissionRule(ruleStr: string, input: RuleMatchInput): boolean {
  const parsed = parsePermissionRule(ruleStr)
  if (!parsed) return false
  if (parsed.toolName.toLowerCase() !== input.toolName.toLowerCase()) return false
  if (!parsed.pattern) return true

  if (input.toolName === 'Bash') {
    if (!input.command) return false
    return matchBashPattern(parsed, input.command)
  }
  if (input.filePath) {
    return matchFilePattern(parsed.pattern, input.filePath, input.cwd, input.homeDir)
  }
  return false
}

export function findMatchingRule(rules: Iterable<string>, input: RuleMatchInput): string | null {
  for (const r of rules) {
    if (matchPermissionRule(r, input)) return r
  }
  return null
}
