/**
 * 插件注册表 —— 安装/扫描/启停（照搬 cc-haha 语义，裁剪远端 marketplace）
 *
 * 安装布局（~/.mutark/plugins/）：
 *   installed/<name>/            手动放置 / 连接器安装落点
 *   cache/{mkt}/{plugin}/{ver}/  预留给未来 marketplace 版本化安装
 *   installed_plugins.json       安装元数据（enabled 状态权威来源）
 *   data/<pluginId>/             插件持久数据（未来用）
 *
 * 连接器托管 marketplace：~/.mutark/connectors/marketplace/
 *   .claude-plugin/marketplace.json + plugins/<id>/
 */

import { existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync, renameSync, rmSync, cpSync } from 'node:fs'
import { join, dirname, resolve, relative, isAbsolute, sep } from 'node:path'
import { homedir } from 'node:os'
import { readManifest, readPluginMcpConfig } from './manifest.js'
import { getEffectivePluginsDir } from '../persist/storagePaths.js'
import { readJsonSafeSync, writeJsonAtomicSync } from '../persist/atomic.js'
import { patchMcpServer } from '../mcp/config.js'
import type { InstalledPluginsFile, PluginMcpServerSpec, PluginRecord } from './types.js'

/** 插件根目录：默认 ~/.mutark/plugins，可在设置中自定义 */
export function pluginsRoot(homeDir?: string): string {
  return getEffectivePluginsDir(homeDir)
}

/** 插件持久化数据目录：~/.mutark/plugins/data/<pluginName> */
export function pluginDataDir(pluginName: string, homeDir?: string): string {
  const safe = assertSafeId(pluginName)
  return join(pluginsRoot(homeDir), 'data', safe)
}

/**
 * 发现随应用内置的插件根目录（builtin-plugins/）：
 *   1. MUTARK_BUILTIN_PLUGINS_DIR 环境变量显式指定
 *   2. 打包后 mutark-runtime.exe 同级 builtin-plugins/（Electron extraResources）
 *   3. 开发态仓库根 <repoRoot>/builtin-plugins/
 *   4. process.cwd()/builtin-plugins/
 */
export function builtinPluginsRoot(): string | null {
  const candidates: string[] = []
  if (process.env.MUTARK_BUILTIN_PLUGINS_DIR?.trim()) {
    candidates.push(process.env.MUTARK_BUILTIN_PLUGINS_DIR.trim())
  }
  try {
    // 编译成 mutark-runtime.exe 后 execPath 位于 <resources>/mutark-runtime.exe
    candidates.push(join(dirname(process.execPath), 'builtin-plugins'))
  } catch {
    /* ignore */
  }
  try {
    // 源码位于 src/runtime/plugins/registry.ts → 向上 3 级是仓库根
    candidates.push(resolve(import.meta.dir, '..', '..', '..', 'builtin-plugins'))
  } catch {
    /* ignore */
  }
  candidates.push(join(process.cwd(), 'builtin-plugins'))

  for (const dir of candidates) {
    if (existsSync(dir)) return resolve(dir)
  }
  return null
}

/**
 * 校验插件/连接器标识：只允许安全字符，拒绝 `.`/`..` 与路径分隔符。
 * 这些标识会直接拼进文件系统路径并参与 rmSync，必须严格收敛。
 */
export function assertSafeId(name: string): string {
  if (!/^[a-zA-Z0-9._-]{1,64}$/.test(name) || name === '.' || name === '..') {
    throw new Error(`非法的插件标识: ${JSON.stringify(name)}`)
  }
  return name
}

/** 校验目标路径确实落在 root 之内（防御 join 被穿越后的 rmSync/写入） */
function assertInsideRoot(root: string, target: string): string {
  const absRoot = resolve(root)
  const absTarget = resolve(target)
  const rel = relative(absRoot, absTarget)
  if (rel === '' || rel === '..' || rel.startsWith('..' + sep) || isAbsolute(rel)) {
    throw new Error(`路径越出插件根目录: ${target}`)
  }
  return absTarget
}

function installedPath(root: string): string {
  return join(root, 'installed_plugins.json')
}

export function readInstalled(root: string): InstalledPluginsFile {
  try {
    const raw = readFileSync(installedPath(root), 'utf-8')
    const parsed = JSON.parse(raw) as Partial<InstalledPluginsFile>
    return {
      version: 1,
      plugins: parsed.plugins && typeof parsed.plugins === 'object' ? (parsed.plugins as InstalledPluginsFile['plugins']) : {},
      ...(parsed.builtinEnabled && typeof parsed.builtinEnabled === 'object'
        ? { builtinEnabled: parsed.builtinEnabled as Record<string, boolean> }
        : {}),
    }
  } catch {
    return { version: 1, plugins: {} }
  }
}

export function writeInstalled(root: string, file: InstalledPluginsFile): void {
  if (!existsSync(root)) mkdirSync(root, { recursive: true })
  const target = installedPath(root)
  const tmp = `${target}.tmp`
  writeFileSync(tmp, JSON.stringify(file, null, 2) + '\n', 'utf-8')
  renameSync(tmp, target)
}

/** 扫描插件内 rules/ 与 manifest.rules 声明的规则文件（返回相对插件根的路径） */
function discoverPluginRuleFiles(dir: string, extraRules?: string[]): string[] {
  const rels = new Set<string>()
  const pushRuleDir = (absDir: string) => {
    if (!existsSync(absDir)) return
    try {
      const entries = readdirSync(absDir, { withFileTypes: true })
      // AGENTS.md / GEMINI.md 优先，其余按字典序
      const mdFiles = entries
        .filter(e => e.isFile() && /\.md$/i.test(e.name))
        .map(e => e.name)
        .sort((a, b) => {
          const score = (n: string) => (/^(AGENTS|GEMINI)\.md$/i.test(n) ? 0 : 1)
          return score(a) - score(b) || a.localeCompare(b)
        })
      for (const name of mdFiles) {
        rels.add(relative(dir, join(absDir, name)).replace(/\\/g, '/'))
      }
    } catch {
      /* ignore */
    }
  }

  pushRuleDir(join(dir, 'rules'))
  for (const r of extraRules ?? []) {
    const abs = resolve(dir, r)
    if (!existsSync(abs)) continue
    try {
      const rel = relative(dir, abs).replace(/\\/g, '/')
      if (rel.startsWith('..') || isAbsolute(rel)) continue
      if (/\.md$/i.test(abs)) rels.add(rel)
      else pushRuleDir(abs)
    } catch {
      /* ignore */
    }
  }
  return [...rels]
}

/** 扫描单个插件目录：读 manifest + 枚举技能/规则/MCP + token 估算 */
function scanPluginDir(
  dir: string,
  meta: { enabled: boolean; builtin?: boolean; marketplace?: string; connectorId?: string },
): PluginRecord | null {
  const manifest = readManifest(dir)
  if (!manifest) return null
  // 技能目录：manifest.skills 额外路径 + 标准 skills/（每个子目录需含 SKILL.md）
  const skillDirs: string[] = []
  const stdSkills = join(dir, 'skills')
  if (existsSync(stdSkills)) {
    try {
      for (const d of readdirSync(stdSkills, { withFileTypes: true })) {
        if (d.isDirectory() && existsSync(join(stdSkills, d.name, 'SKILL.md'))) skillDirs.push(d.name)
      }
    } catch {
      /* 忽略不可读 */
    }
  }
  for (const extra of manifest.skills ?? []) {
    const abs = join(dir, extra)
    if (existsSync(join(abs, 'SKILL.md'))) skillDirs.push(extra)
  }
  let tokens = 0
  for (const s of skillDirs) {
    try {
      const raw = readFileSync(join(dir, 'skills', s, 'SKILL.md'), 'utf-8')
      tokens += Math.ceil(raw.length / 4)
    } catch {
      /* 忽略 */
    }
  }
  const rules = discoverPluginRuleFiles(dir, manifest.rules)
  const mcpMap = readPluginMcpConfig(dir, manifest)
  const mcpServers = Object.keys(mcpMap)
  return {
    name: manifest.name,
    ...(manifest.displayName ? { displayName: manifest.displayName } : {}),
    version: manifest.version ?? '0.0.0',
    description: manifest.description ?? '',
    dir,
    enabled: meta.enabled,
    ...(meta.builtin ? { builtin: true } : {}),
    marketplace: meta.marketplace,
    connectorId: meta.connectorId,
    skills: skillDirs,
    ...(rules.length > 0 ? { rules } : {}),
    ...(mcpServers.length > 0 ? { mcpServers } : {}),
    skillTokens: tokens,
  }
}

/** 展开插件 MCP 配置中的 ${PLUGIN_ROOT} 和 ${PLUGIN_DATA} 变量 */
function expandPluginVars(input: string, vars: { pluginRoot: string; pluginData: string }): string {
  return input
    .replace(/\$\{PLUGIN_ROOT\}/g, vars.pluginRoot)
    .replace(/\$\{PLUGIN_DATA\}/g, vars.pluginData)
}

/** 加载随应用内置的插件（默认启用，可通过 installed_plugins.json 的 builtinEnabled 覆盖） */
export function loadBuiltinPlugins(opts: { homeDir?: string; builtinDir?: string | null } = {}): PluginRecord[] {
  const bRoot = opts.builtinDir !== undefined ? opts.builtinDir : builtinPluginsRoot()
  if (!bRoot || !existsSync(bRoot)) return []
  const installed = readInstalled(pluginsRoot(opts.homeDir))
  const overrides = installed.builtinEnabled ?? {}
  const out: PluginRecord[] = []
  try {
    for (const entry of readdirSync(bRoot, { withFileTypes: true })) {
      if (!entry.isDirectory() || entry.name.startsWith('_') || entry.name.startsWith('.')) continue
      const dir = join(bRoot, entry.name)
      const manifest = readManifest(dir)
      if (!manifest) continue
      const enabled =
        overrides[manifest.name] !== undefined
          ? overrides[manifest.name]!
          : overrides[entry.name] !== undefined
            ? overrides[entry.name]!
            : true
      const rec = scanPluginDir(dir, { enabled, builtin: true })
      if (rec) out.push(rec)
    }
  } catch {
    /* ignore */
  }
  return out
}

/**
 * 加载全部已安装用户插件。
 *  - installed/<name>/：installed_plugins.json 有记录才认（防止误扫杂物目录）
 */
export function loadInstalledPlugins(opts: { homeDir?: string }): PluginRecord[] {
  const root = pluginsRoot(opts.homeDir)
  const installed = readInstalled(root)
  const out: PluginRecord[] = []
  const scanRoot = join(root, 'installed')
  if (existsSync(scanRoot)) {
    for (const name of readdirSync(scanRoot, { withFileTypes: true }).filter(d => d.isDirectory()).map(d => d.name)) {
      const rec = installed.plugins[name]
      if (!rec) continue // 未注册的目录不认
      const p = scanPluginDir(join(scanRoot, name), { enabled: rec.enabled, marketplace: rec.marketplace, connectorId: rec.connectorId })
      // 目录内 manifest.name 与目录名不一致时以 manifest 为准（installed_plugins.json 键为目录名）
      if (p) out.push(p)
    }
  }
  return out
}

/** 加载全部插件（用户安装优先覆盖同名内置插件） */
export function loadAllPlugins(opts: { homeDir?: string; builtinDir?: string | null } = {}): PluginRecord[] {
  const installed = loadInstalledPlugins(opts)
  const installedNames = new Set(installed.map(p => p.name))
  const builtins = loadBuiltinPlugins(opts).filter(p => !installedNames.has(p.name))
  return [...builtins, ...installed]
}

export interface PluginRuleEntry {
  pluginName: string
  file: string
  content: string
}

/** 读取所有已启用插件的规则文件内容（rules/AGENTS.md 等） */
export function loadPluginRules(opts: { homeDir?: string; builtinDir?: string | null } = {}): PluginRuleEntry[] {
  const out: PluginRuleEntry[] = []
  for (const plugin of loadAllPlugins(opts)) {
    if (!plugin.enabled || !plugin.rules?.length) continue
    for (const rel of plugin.rules) {
      const abs = join(plugin.dir, rel)
      try {
        const content = readFileSync(abs, 'utf-8').trim()
        if (content) out.push({ pluginName: plugin.name, file: rel, content })
      } catch {
        /* ignore unreadable rule */
      }
    }
  }
  return out
}

export interface ResolvedPluginMcpServer {
  /** 唯一标识：优先使用 mcp_config.json key（已规范化） */
  id: string
  name: string
  pluginName: string
  transport: 'stdio' | 'http'
  command?: string
  args?: string[]
  cwd?: string
  env?: Record<string, string>
  url?: string
  headers?: Record<string, string>
  timeoutSeconds?: number
  description?: string
  /** 插件目录（${PLUGIN_ROOT}） */
  pluginRoot: string
  /** 插件数据目录（${PLUGIN_DATA}） */
  pluginData: string
  /** 是否来自应用随包内置插件（区别于用户安装的第三方插件） */
  builtin?: boolean
}

/** 展开并解析所有已启用插件声明的 MCP 服务器 */
export function loadPluginMcpServers(opts: { homeDir?: string; builtinDir?: string | null } = {}): ResolvedPluginMcpServer[] {
  const out: ResolvedPluginMcpServer[] = []
  for (const plugin of loadAllPlugins(opts)) {
    if (!plugin.enabled) continue
    const manifest = readManifest(plugin.dir)
    const map: Record<string, PluginMcpServerSpec> = readPluginMcpConfig(plugin.dir, manifest)
    const entries = Object.entries(map)
    if (entries.length === 0) continue

    const dataDir = pluginDataDir(plugin.name, opts.homeDir)
    const vars = { pluginRoot: plugin.dir, pluginData: dataDir }
    try {
      mkdirSync(dataDir, { recursive: true })
    } catch {
      /* ignore mkdir error */
    }

    for (const [serverKey, spec] of entries) {
      const safeId = serverKey.toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^-|-$/g, '') || plugin.name
      const expandMap = (m?: Record<string, string>) => {
        if (!m) return undefined
        const res: Record<string, string> = {}
        for (const [k, v] of Object.entries(m)) {
          res[k] = expandPluginVars(v, vars)
        }
        return res
      }
      out.push({
        id: safeId,
        name: serverKey,
        pluginName: plugin.name,
        transport: spec.transport ?? (spec.url && !spec.command ? 'http' : 'stdio'),
        ...(spec.command ? { command: expandPluginVars(spec.command, vars) } : {}),
        ...(spec.args ? { args: spec.args.map(a => expandPluginVars(a, vars)) } : {}),
        ...(spec.cwd ? { cwd: expandPluginVars(spec.cwd, vars) } : {}),
        ...(spec.env ? { env: expandMap(spec.env) } : {}),
        ...(spec.url ? { url: expandPluginVars(spec.url, vars) } : {}),
        ...(spec.headers ? { headers: expandMap(spec.headers) } : {}),
        ...(spec.timeoutSeconds ? { timeoutSeconds: spec.timeoutSeconds } : {}),
        ...(spec.description ? { description: spec.description } : {}),
        pluginRoot: plugin.dir,
        pluginData: dataDir,
        ...(plugin.builtin ? { builtin: true } : {}),
      })
    }
  }
  return out
}

/** 从源目录复制安装一个插件（先校验源目录清单，避免损坏包删掉旧版后失败） */
export function installFromDir(src: string, dirName: string, opts: { homeDir?: string; marketplace?: string; connectorId?: string; enabled?: boolean }): PluginRecord {
  assertSafeId(dirName)
  const srcManifest = readManifest(src)
  if (!srcManifest) {
    throw new Error(`源插件目录清单无效或缺失: ${src}`)
  }
  const root = pluginsRoot(opts.homeDir)
  const dest = assertInsideRoot(join(root, 'installed'), join(root, 'installed', dirName))
  mkdirSync(dirname(dest), { recursive: true })
  const staging = `${dest}.staging-${Date.now()}`
  if (existsSync(staging)) rmSync(staging, { recursive: true, force: true })
  try {
    cpSync(src, staging, { recursive: true })
    if (!readManifest(staging)) {
      throw new Error(`暂存插件清单校验失败: ${src}`)
    }
    if (existsSync(dest)) rmSync(dest, { recursive: true, force: true })
    renameSync(staging, dest)
  } catch (err) {
    try { rmSync(staging, { recursive: true, force: true }) } catch { /* ignore */ }
    throw err
  }
  const installed = readInstalled(root)
  installed.plugins[dirName] = {
    version: readManifest(dest)?.version ?? '0.0.0',
    installedAt: new Date().toISOString(),
    marketplace: opts.marketplace,
    enabled: opts.enabled ?? false,
    scope: 'user',
    connectorId: opts.connectorId,
  }
  writeInstalled(root, installed)
  const rec = scanPluginDir(dest, { enabled: installed.plugins[dirName]!.enabled, marketplace: opts.marketplace, connectorId: opts.connectorId })
  if (!rec) throw new Error(`安装后清单无效: ${dest}`)
  return rec
}

/** 卸载：删目录 + 删记录 */
export function uninstallPlugin(dirName: string, opts: { homeDir?: string }): void {
  assertSafeId(dirName)
  const root = pluginsRoot(opts.homeDir)
  const dest = assertInsideRoot(join(root, 'installed'), join(root, 'installed', dirName))
  if (existsSync(dest)) rmSync(dest, { recursive: true, force: true })
  const installed = readInstalled(root)
  delete installed.plugins[dirName]
  writeInstalled(root, installed)
}

/** 启用/禁用插件（写 installed_plugins.json；同时联动连接器对应的 mcp.json 条目并支持内置插件覆盖） */
export function setPluginEnabled(dirName: string, enabled: boolean, opts: { homeDir?: string }): void {
  assertSafeId(dirName)
  const root = pluginsRoot(opts.homeDir)
  const installed = readInstalled(root)
  const rec = installed.plugins[dirName]
  if (rec) {
    rec.enabled = enabled
    writeInstalled(root, installed)
    if (rec.connectorId) {
      try {
        patchMcpServer(`conn-${rec.connectorId}`, { enabled }, opts.homeDir)
      } catch {
        /* 非 MCP 连接器或尚未配置时忽略 */
      }
    }
    return
  }
  const builtin = loadBuiltinPlugins({ homeDir: opts.homeDir }).find(p => p.name === dirName)
  if (!builtin) throw new Error(`插件未安装: ${dirName}`)
  installed.builtinEnabled = { ...(installed.builtinEnabled ?? {}), [dirName]: enabled }
  writeInstalled(root, installed)
}

// ── 插件内技能的启停（集中存放于用户可写目录，避免向只读安装目录写入失败） ──────────
function centralizedPluginSkillSettingsPath(homeDir?: string): string {
  return join(pluginsRoot(homeDir), 'plugin-skill-settings.json')
}

function legacyPluginSkillsSettingsPath(pluginDir: string): string {
  return join(pluginDir, '.mutark-plugin-skills.json')
}

function normalizePluginKey(pluginDir: string): string {
  const abs = resolve(pluginDir)
  return process.platform === 'win32' ? abs.toLowerCase() : abs
}

export function loadPluginSkillSettings(pluginDir: string, homeDir?: string): { version: 1; disabled: string[] } {
  const key = normalizePluginKey(pluginDir)
  const central = readJsonSafeSync<{ version?: number; byPlugin?: Record<string, string[]> }>(
    centralizedPluginSkillSettingsPath(homeDir),
  )
  if (central.ok && central.data?.byPlugin && Array.isArray(central.data.byPlugin[key])) {
    return {
      version: 1,
      disabled: central.data.byPlugin[key]!.filter((x): x is string => typeof x === 'string'),
    }
  }
  // 兼容旧版插件目录内 .mutark-plugin-skills.json 只读迁移
  try {
    const parsed = JSON.parse(readFileSync(legacyPluginSkillsSettingsPath(pluginDir), 'utf-8')) as { disabled?: unknown }
    return { version: 1, disabled: Array.isArray(parsed.disabled) ? parsed.disabled.filter((x): x is string => typeof x === 'string') : [] }
  } catch {
    return { version: 1, disabled: [] }
  }
}

export function setPluginSkillEnabled(pluginDir: string, skillDir: string, enabled: boolean, homeDir?: string): void {
  const file = loadPluginSkillSettings(pluginDir, homeDir)
  const set = new Set(file.disabled)
  if (enabled) set.delete(skillDir)
  else set.add(skillDir)
  const path = centralizedPluginSkillSettingsPath(homeDir)
  const existing = readJsonSafeSync<{ version?: number; byPlugin?: Record<string, string[]> }>(path)
  const byPlugin: Record<string, string[]> =
    existing.ok && existing.data?.byPlugin && typeof existing.data.byPlugin === 'object'
      ? { ...existing.data.byPlugin }
      : {}
  const key = normalizePluginKey(pluginDir)
  if (set.size > 0) byPlugin[key] = [...set]
  else delete byPlugin[key]
  writeJsonAtomicSync(path, { version: 1, byPlugin })
}
