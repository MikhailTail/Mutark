/**
 * Mutark 自定义存储路径配置 —— 持久化到 ~/.mutark/storage-paths.json
 *
 * 允许用户在设置中指定 Mutark 独立的：
 *   - skillsDir（默认 ~/.mutark/skills）
 *   - pluginsDir（默认 ~/.mutark/plugins）
 *   - mcpConfigPath（默认 ~/.mutark/mcp.json）
 *   - includeExternalSkills（默认 false，与 ~/.claude/skills、~/.agents/skills 彻底隔离）
 */

import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join, resolve } from 'node:path'

export interface StoragePathsConfig {
  /** 自定义 Mutark 技能目录（绝对路径；为空使用默认 ~/.mutark/skills） */
  skillsDir?: string
  /** 自定义 Mutark 插件目录（绝对路径；为空使用默认 ~/.mutark/plugins） */
  pluginsDir?: string
  /** 自定义 Mutark MCP 配置文件路径（绝对路径；为空使用默认 ~/.mutark/mcp.json） */
  mcpConfigPath?: string
  /** 是否同时扫描外部 ~/.claude/skills 与 ~/.agents/skills（默认 false） */
  includeExternalSkills?: boolean
}

export interface ResolvedStoragePaths {
  skillsDir: string
  pluginsDir: string
  mcpConfigPath: string
  includeExternalSkills: boolean
  configFile: string
  defaults: {
    skillsDir: string
    pluginsDir: string
    mcpConfigPath: string
    includeExternalSkills: false
  }
}

export function getStoragePathsConfigFile(homeDir = homedir()): string {
  return join(homeDir, '.mutark', 'storage-paths.json')
}

export function getDefaultStoragePaths(homeDir = homedir()) {
  const base = join(homeDir, '.mutark')
  return {
    skillsDir: join(base, 'skills'),
    pluginsDir: join(base, 'plugins'),
    mcpConfigPath: join(base, 'mcp.json'),
    includeExternalSkills: false as const,
  }
}

function normalizeOptionalPath(raw: unknown): string | undefined {
  if (typeof raw !== 'string') return undefined
  const trimmed = raw.trim()
  if (!trimmed) return undefined
  return resolve(trimmed)
}

export function loadStoragePaths(homeDir = homedir()): ResolvedStoragePaths {
  const defaults = getDefaultStoragePaths(homeDir)
  const configFile = getStoragePathsConfigFile(homeDir)
  let raw: StoragePathsConfig = {}
  try {
    if (existsSync(configFile)) {
      const parsed = JSON.parse(readFileSync(configFile, 'utf-8'))
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        raw = parsed as StoragePathsConfig
      }
    }
  } catch {
    raw = {}
  }
  return {
    skillsDir: normalizeOptionalPath(raw.skillsDir) ?? defaults.skillsDir,
    pluginsDir: normalizeOptionalPath(raw.pluginsDir) ?? defaults.pluginsDir,
    mcpConfigPath: normalizeOptionalPath(raw.mcpConfigPath) ?? defaults.mcpConfigPath,
    includeExternalSkills: raw.includeExternalSkills === true,
    configFile,
    defaults,
  }
}

export function saveStoragePaths(patch: StoragePathsConfig, homeDir = homedir()): ResolvedStoragePaths {
  const configFile = getStoragePathsConfigFile(homeDir)
  const defaults = getDefaultStoragePaths(homeDir)
  const current = loadStoragePaths(homeDir)

  const nextSkills =
    patch.skillsDir === undefined
      ? current.skillsDir === defaults.skillsDir ? undefined : current.skillsDir
      : normalizeOptionalPath(patch.skillsDir)
  const nextPlugins =
    patch.pluginsDir === undefined
      ? current.pluginsDir === defaults.pluginsDir ? undefined : current.pluginsDir
      : normalizeOptionalPath(patch.pluginsDir)
  const nextMcp =
    patch.mcpConfigPath === undefined
      ? current.mcpConfigPath === defaults.mcpConfigPath ? undefined : current.mcpConfigPath
      : normalizeOptionalPath(patch.mcpConfigPath)
  const nextExternal =
    patch.includeExternalSkills === undefined
      ? current.includeExternalSkills
      : patch.includeExternalSkills === true

  const data: StoragePathsConfig = {
    ...(nextSkills ? { skillsDir: nextSkills } : {}),
    ...(nextPlugins ? { pluginsDir: nextPlugins } : {}),
    ...(nextMcp ? { mcpConfigPath: nextMcp } : {}),
    ...(nextExternal ? { includeExternalSkills: true } : {}),
  }

  mkdirSync(dirname(configFile), { recursive: true })
  const tmp = `${configFile}.tmp`
  writeFileSync(tmp, JSON.stringify(data, null, 2) + '\n', 'utf-8')
  renameSync(tmp, configFile)

  // 自动确保自定义目录存在，减少用户手动建目录的摩擦
  const resolved = loadStoragePaths(homeDir)
  try {
    mkdirSync(resolved.skillsDir, { recursive: true })
    mkdirSync(resolved.pluginsDir, { recursive: true })
    mkdirSync(dirname(resolved.mcpConfigPath), { recursive: true })
  } catch {
    /* 路径不可写时不阻断保存，由前端提示 */
  }
  return resolved
}

export function getEffectiveSkillsDir(homeDir = homedir()): string {
  return loadStoragePaths(homeDir).skillsDir
}

export function getEffectivePluginsDir(homeDir = homedir()): string {
  return loadStoragePaths(homeDir).pluginsDir
}

export function getEffectiveMcpConfigPath(homeDir = homedir()): string {
  return loadStoragePaths(homeDir).mcpConfigPath
}

export function shouldIncludeExternalSkills(homeDir = homedir()): boolean {
  return loadStoragePaths(homeDir).includeExternalSkills
}
