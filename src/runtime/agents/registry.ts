/**
 * Agent 注册表 —— 内置 6 个 agent 的列表 / 模型覆盖（~/.mutark/agent-settings.json）
 *
 * - 无启用开关：6 个默认全部生效（用户确认照搬 cc-haha）。
 * - 模型：override > inherit（继承会话模型）；override 存在 agent-settings.json。
 * - 工具：只应用 disallowedTools 黑名单（用户确认），toolCount 仅用于展示。
 */

import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { BUILTIN_AGENTS, getBuiltinAgent } from './builtin.js'
import { SUBAGENT_TOOL_UNIVERSE, type AgentSettingsFile, type AgentSummary, type BuiltInAgentDefinition } from './types.js'

export function loadAgentSettings(baseDir: string): AgentSettingsFile {
  try {
    const raw = readFileSync(settingsPath(baseDir), 'utf-8')
    const parsed = JSON.parse(raw) as Partial<AgentSettingsFile>
    const models: Record<string, string> = {}
    if (parsed.models && typeof parsed.models === 'object') {
      for (const [k, v] of Object.entries(parsed.models)) {
        if (typeof v === 'string') models[k] = v
      }
    }
    return { version: 1, models }
  } catch {
    return { version: 1, models: {} }
  }
}

export function saveAgentSettings(baseDir: string, file: AgentSettingsFile): void {
  if (!existsSync(baseDir)) mkdirSync(baseDir, { recursive: true })
  const target = settingsPath(baseDir)
  const tmp = `${target}.tmp`
  writeFileSync(tmp, JSON.stringify(file, null, 2) + '\n', 'utf-8')
  renameSync(tmp, target)
}

function settingsPath(baseDir: string): string {
  return join(baseDir, 'agent-settings.json')
}

/** 按实际子 agent 工具全集减去黑名单后的数量 */
export function toolCountOf(def: BuiltInAgentDefinition): number {
  const disallowed = new Set(def.disallowedTools ?? [])
  return SUBAGENT_TOOL_UNIVERSE.filter(n => !disallowed.has(n)).length
}

/** 纯函数：调用参数 > 设置覆盖 > undefined（继承会话模型） */
export function resolveAgentModel(
  registry: Pick<AgentRegistry, 'getModelOverride'>,
  agentType: string,
  callModel?: string,
): string | undefined {
  const call = callModel?.trim()
  if (call) return call
  const override = registry.getModelOverride(agentType)
  return override || undefined
}

export class AgentRegistry {
  constructor(private readonly baseDir: string) {}

  listAgents(): AgentSummary[] {
    const settings = loadAgentSettings(this.baseDir)
    return BUILTIN_AGENTS.map(def => {
      const override = settings.models[def.agentType]?.trim() || null
      return {
        agentType: def.agentType,
        whenToUse: def.whenToUse,
        source: def.source,
        color: def.color,
        background: def.background,
        readOnly: Boolean(def.readOnly),
        model: override ?? 'inherit',
        modelOverride: override,
        builtinDefaultModel: def.builtinDefaultModel,
        disallowedTools: def.disallowedTools ?? [],
        toolCount: toolCountOf(def),
      }
    })
  }

  getAgent(agentType: string): BuiltInAgentDefinition | undefined {
    return getBuiltinAgent(agentType)
  }

  getModelOverride(agentType: string): string | undefined {
    const v = loadAgentSettings(this.baseDir).models[agentType]?.trim()
    return v || undefined
  }

  /** model 为 null/空串 → 删除覆盖；返回 false 表示 agentType 不存在 */
  setAgentModel(agentType: string, model: string | null): boolean {
    if (!getBuiltinAgent(agentType)) return false
    const file = loadAgentSettings(this.baseDir)
    const next = model?.trim()
    if (next) file.models[agentType] = next
    else delete file.models[agentType]
    saveAgentSettings(this.baseDir, file)
    return true
  }
}
