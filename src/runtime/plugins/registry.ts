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
import { join, dirname, resolve, relative, isAbsolute } from 'node:path'
import { homedir } from 'node:os'
import { readManifest } from './manifest.js'
import type { InstalledPluginsFile, PluginRecord } from './types.js'

/** 插件根目录：~/.mutark/plugins */
export function pluginsRoot(homeDir?: string): string {
  return join(homeDir ?? homedir(), '.mutark', 'plugins')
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
  if (rel === '' || rel.startsWith('..') || isAbsolute(rel)) {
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

/** 扫描单个插件目录：读 manifest + 枚举技能子目录 + token 估算 */
function scanPluginDir(dir: string, meta: { enabled: boolean; marketplace?: string; connectorId?: string }): PluginRecord | null {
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
  return {
    name: manifest.name,
    version: manifest.version ?? '0.0.0',
    description: manifest.description ?? '',
    dir,
    enabled: meta.enabled,
    marketplace: meta.marketplace,
    connectorId: meta.connectorId,
    skills: skillDirs,
    skillTokens: tokens,
  }
}

/**
 * 加载全部已安装插件。
 *  - installed/<name>/：installed_plugins.json 有记录才认（防止误扫杂物目录）
 *  - cache/{mkt}/{plugin}/{ver}/：取每个 plugin 最高版本目录（未来 marketplace 用）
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

/** 从源目录复制安装一个插件（先 disabled，调用方自行 enable） */
export function installFromDir(src: string, dirName: string, opts: { homeDir?: string; marketplace?: string; connectorId?: string; enabled?: boolean }): PluginRecord {
  assertSafeId(dirName)
  const root = pluginsRoot(opts.homeDir)
  const dest = assertInsideRoot(join(root, 'installed'), join(root, 'installed', dirName))
  if (existsSync(dest)) rmSync(dest, { recursive: true, force: true })
  mkdirSync(dirname(dest), { recursive: true })
  cpSync(src, dest, { recursive: true })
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

/** 启用/禁用插件（写 installed_plugins.json） */
export function setPluginEnabled(dirName: string, enabled: boolean, opts: { homeDir?: string }): void {
  assertSafeId(dirName)
  const root = pluginsRoot(opts.homeDir)
  const installed = readInstalled(root)
  const rec = installed.plugins[dirName]
  if (!rec) throw new Error(`插件未安装: ${dirName}`)
  rec.enabled = enabled
  writeInstalled(root, installed)
}

// ── 插件内技能的启停（独立于全局 skill-settings.json） ──────────
function pluginSkillsSettingsPath(pluginDir: string): string {
  return join(pluginDir, '.mutark-plugin-skills.json')
}

export function loadPluginSkillSettings(pluginDir: string): { version: 1; disabled: string[] } {
  try {
    const parsed = JSON.parse(readFileSync(pluginSkillsSettingsPath(pluginDir), 'utf-8')) as { disabled?: unknown }
    return { version: 1, disabled: Array.isArray(parsed.disabled) ? parsed.disabled.filter(x => typeof x === 'string') : [] }
  } catch {
    return { version: 1, disabled: [] }
  }
}

export function setPluginSkillEnabled(pluginDir: string, skillDir: string, enabled: boolean): void {
  const file = loadPluginSkillSettings(pluginDir)
  const set = new Set(file.disabled)
  if (enabled) set.delete(skillDir)
  else set.add(skillDir)
  const target = pluginSkillsSettingsPath(pluginDir)
  const tmp = `${target}.tmp`
  writeFileSync(tmp, JSON.stringify({ version: 1, disabled: [...set] }, null, 2) + '\n', 'utf-8')
  renameSync(tmp, target)
}
