/**
 * 技能（Skill）类型定义
 *
 * 技能 = <name>/SKILL.md（YAML frontmatter + 正文）。来源分 Mutark 自有目录与
 * cc-haha 兼容目录（.claude / .agents），Mutark 优先。
 */

export type SkillSource =
  | 'mutark-user'
  | 'mutark-project'
  | 'claude-user'
  | 'agents-user'
  | 'claude-project'
  | 'agents-project'
  | 'plugin'

export const SOURCE_LABEL: Record<SkillSource, string> = {
  'mutark-user': 'Mutark · 用户',
  'mutark-project': 'Mutark · 项目',
  'claude-user': 'Claude · 用户',
  'agents-user': 'Agents · 用户',
  'claude-project': 'Claude · 项目',
  'agents-project': 'Agents · 项目',
  plugin: '插件',
}

/** SKILL.md frontmatter 解析结果（元数据） */
export interface SkillMeta {
  name: string
  description: string
  whenToUse?: string
  version?: string
  userInvocable: boolean
  disableModelInvocation: boolean
  argumentHint?: string
  context?: 'inline' | 'fork'
  model?: string
  effort?: string
  allowedTools?: string[]
  paths?: string[]
}

/** 注册表里的一条生效技能 */
export interface SkillRecord extends SkillMeta {
  /** 技能目录绝对路径 */
  dir: string
  /** SKILL.md 绝对路径（仅后端读文件用） */
  file: string
  source: SkillSource
  enabled: boolean
  /** 正文（去 frontmatter）字符数 / 4 的粗略 token 估算 */
  estTokens: number
  /** 被更高优先级同名技能覆盖时的来源（仅展示提示） */
  shadowedBy?: SkillSource
  /** 来源插件名（source = 'plugin' 时存在，技能显示名为 pluginName:dir） */
  pluginName?: string
}

/** 启停配置（只存被禁用的技能名；默认全启用） */
export interface SkillSettingsFile {
  version: 1
  disabled: string[]
}
