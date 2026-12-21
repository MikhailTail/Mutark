/**
 * 技能注册表 —— 扫描/解析/去重/启停
 *
 * 目录优先级（高→低）：
 *   mutark-user(~/.mutark/skills) > mutark-project(<cwd 逐级向上>/.mutark/skills)
 *   > claude-user(~/.claude/skills) > agents-user(~/.agents/skills)
 *   > claude-project(<cwd 逐级向上>/.claude/skills) > agents-project(<cwd 逐级向上>/.agents/skills)
 *
 * 同名技能取优先级最高的一个，其余记 shadowedBy（仅展示）。
 * 启停配置存 <baseDir>/skill-settings.json，只记录被禁用的技能名。
 */

import { readdirSync, readFileSync, writeFileSync, existsSync, mkdirSync, renameSync } from 'node:fs'
import { join, dirname, basename } from 'node:path'
import { homedir } from 'node:os'
import { parseSkillFile } from './frontmatter.js'
import type { SkillRecord, SkillSettingsFile, SkillSource } from './types.js'
import { loadAllPlugins, loadPluginSkillSettings } from '../plugins/registry.js'
import { getEffectiveSkillsDir, shouldIncludeExternalSkills } from '../persist/storagePaths.js'

export interface DiscoverOptions {
  /** 会话工作目录（项目级技能向上查找的起点） */
  cwd: string
  /** 覆盖 home 目录（测试用） */
  homeDir?: string
}

interface DirSpec {
  dir: string
  source: SkillSource
  /** 来源插件名（source='plugin' 时存在，技能名变成 pluginName:dir） */
  pluginName?: string
  /** 插件整体是否启用（false 时技能全禁） */
  pluginEnabled?: boolean
}

/** 生成所有候选目录（按优先级顺序），去重（同一绝对路径只保留最先出现的） */
export function discoverDirs(opts: DiscoverOptions): DirSpec[] {
  const home = opts.homeDir ?? homedir()
  const specs: DirSpec[] = []
  const seen = new Set<string>()
  const push = (dir: string, source: SkillSource, pluginName?: string, pluginEnabled?: boolean) => {
    const key = dir.replace(/\\/g, '/').replace(/\/+$/, '')
    if (seen.has(key)) return
    seen.add(key)
    specs.push({ dir, source, pluginName, pluginEnabled })
  }

  // 1) mutark-user（独立目录，可在设置中自定义，默认 ~/.mutark/skills）
  push(getEffectiveSkillsDir(home), 'mutark-user')
  // 2) mutark-project：cwd 逐级向上到 home（仅扫描 Mutark 自有的 .mutark/skills）
  for (const anc of ancestors(opts.cwd, home)) push(join(anc, '.mutark', 'skills'), 'mutark-project')
  // 3-4) 外部 ~/.claude/skills 与 ~/.agents/skills 默认关闭，需在设置中显式开启
  if (shouldIncludeExternalSkills(home)) {
    push(join(home, '.claude', 'skills'), 'claude-user')
    push(join(home, '.agents', 'skills'), 'agents-user')
    for (const anc of ancestors(opts.cwd, home)) {
      push(join(anc, '.claude', 'skills'), 'claude-project')
      push(join(anc, '.agents', 'skills'), 'agents-project')
    }
  }
  // 5) 插件携带技能（含内置插件 builtin-plugins/<name>/skills 与已安装插件，禁用插件也扫，注入靠 enabled 控制）
  try {
    for (const plugin of loadAllPlugins({ homeDir: home })) {
      push(join(plugin.dir, 'skills'), 'plugin', plugin.name, plugin.enabled)
    }
  } catch {
    /* 插件目录不可用时忽略 */
  }
  return specs
}

/** 从 start 逐级向上（含自身）直到 home（含），近→远 */
function ancestors(start: string, home: string): string[] {
  const out: string[] = []
  let cur = start
  const normHome = home.replace(/\\/g, '/').replace(/\/+$/, '')
  for (let guard = 0; guard < 64; guard++) {
    out.push(cur)
    const norm = cur.replace(/\\/g, '/').replace(/\/+$/, '')
    if (norm === normHome) break
    const parent = dirname(cur)
    if (parent === cur) break
    cur = parent
  }
  return out
}

function toArr(v: unknown): string[] | undefined {
  if (Array.isArray(v)) return v.map(String).filter(Boolean)
  if (typeof v === 'string' && v.trim()) return v.split(',').map(s => s.trim()).filter(Boolean)
  return undefined
}

function toBool(v: unknown, def: boolean): boolean {
  if (v == null || v === '') return def
  if (typeof v === 'boolean') return v
  return String(v).toLowerCase() !== 'false'
}

/** 读取一个目录下的技能（不递归子目录） */
function scanDir(spec: DirSpec): SkillRecord[] {
  if (!existsSync(spec.dir)) return []
  let entries: string[]
  try {
    entries = readdirSync(spec.dir, { withFileTypes: true })
      .filter(d => d.isDirectory())
      .map(d => d.name)
  } catch {
    return []
  }
  const out: SkillRecord[] = []
  for (const name of entries) {
    const dir = join(spec.dir, name)
    const file = join(dir, 'SKILL.md')
    if (!existsSync(file)) continue
    let raw: string
    try {
      raw = readFileSync(file, 'utf-8')
    } catch {
      continue
    }
    const { frontmatter, body } = parseSkillFile(raw, name)
    // 插件技能强制命名空间 pluginName:dir（忽略 SKILL.md frontmatter 的 name，避免跨插件冲突）
    const skillName = spec.pluginName ? `${spec.pluginName}:${name}` : String(frontmatter.name ?? name)
    out.push({
      name: skillName,
      description: String(frontmatter.description ?? ''),
      whenToUse: frontmatter.when_to_use ? String(frontmatter.when_to_use) : undefined,
      version: frontmatter.version ? String(frontmatter.version) : undefined,
      userInvocable: toBool(frontmatter['user-invocable'], true),
      disableModelInvocation: toBool(frontmatter['disable-model-invocation'], false),
      argumentHint: frontmatter['argument-hint'] ? String(frontmatter['argument-hint']) : undefined,
      context: frontmatter.context === 'fork' ? 'fork' : frontmatter.context === 'inline' ? 'inline' : undefined,
      model: frontmatter.model ? String(frontmatter.model) : undefined,
      effort: frontmatter.effort ? String(frontmatter.effort) : undefined,
      allowedTools: toArr(frontmatter['allowed-tools']),
      paths: toArr(frontmatter.paths),
      dir,
      file,
      source: spec.source,
      enabled: true,
      estTokens: Math.ceil(body.length / 4),
      pluginName: spec.pluginName,
    })
  }
  return out
}

// ── 启停配置 ──────────────────────────────────────────────
function settingsPath(baseDir: string): string {
  return join(baseDir, 'skill-settings.json')
}

export function loadSettings(baseDir: string): SkillSettingsFile {
  try {
    const raw = readFileSync(settingsPath(baseDir), 'utf-8')
    const parsed = JSON.parse(raw) as Partial<SkillSettingsFile>
    return { version: 1, disabled: Array.isArray(parsed.disabled) ? parsed.disabled.filter(x => typeof x === 'string') : [] }
  } catch {
    return { version: 1, disabled: [] }
  }
}

export function saveSettings(baseDir: string, file: SkillSettingsFile): void {
  try {
    if (!existsSync(baseDir)) mkdirSync(baseDir, { recursive: true })
    const target = settingsPath(baseDir)
    const tmp = `${target}.tmp`
    writeFileSync(tmp, JSON.stringify(file, null, 2) + '\n', 'utf-8')
    renameSync(tmp, target)
  } catch {
    /* 忽略写入失败（只读盘等） */
  }
}

// ── 缓存（技能目录较小，直接每次扫描，保留 invalidate 供将来加缓存） ──
export function invalidate(): void {
  /* no-op */
}

/**
 * 加载并合并所有技能（同名取优先级最高者）。
 * @param baseDir ~/.mutark（读启停配置）
 */
export function loadAll(opts: DiscoverOptions & { baseDir: string }): SkillRecord[] {
  const disabledSet = new Set(loadSettings(opts.baseDir).disabled)
  const specs = discoverDirs(opts)
  // 插件内技能的独立禁用集（per-plugin .mutark-plugin-skills.json）
  const pluginDisabled = new Map<string, Set<string>>()
  for (const spec of specs) {
    if (spec.source === 'plugin' && spec.pluginName) {
      pluginDisabled.set(spec.pluginName, new Set(loadPluginSkillSettings(dirname(spec.dir)).disabled))
    }
  }
  const byName = new Map<string, SkillRecord>()
  for (const spec of specs) {
    for (const rec of scanDir(spec)) {
      // 全局禁用 ∪ 插件整体禁用 ∪ 插件内该技能禁用
      let enabled = !disabledSet.has(rec.name)
      if (spec.pluginEnabled === false) enabled = false
      if (spec.pluginName && pluginDisabled.get(spec.pluginName)?.has(basename(rec.dir))) enabled = false
      rec.enabled = enabled
      const existing = byName.get(rec.name)
      if (!existing) {
        byName.set(rec.name, rec)
      } else if (!existing.shadowedBy) {
        existing.shadowedBy = rec.source
      }
    }
  }
  return [...byName.values()].sort((a, b) => a.name.localeCompare(b.name))
}

export function getByName(opts: DiscoverOptions & { baseDir: string }, name: string): SkillRecord | undefined {
  return loadAll(opts).find(s => s.name === name)
}

/** 设置技能启用/禁用，写配置并 invalidate 缓存 */
export function setEnabled(baseDir: string, name: string, enabled: boolean): SkillSettingsFile {
  const file = loadSettings(baseDir)
  const set = new Set(file.disabled)
  if (enabled) set.delete(name)
  else set.add(name)
  const next: SkillSettingsFile = { version: 1, disabled: [...set] }
  saveSettings(baseDir, next)
  invalidate()
  return next
}
