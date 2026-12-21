/**
 * 插件（Plugin）类型定义 —— 照搬 cc-haha 插件体系
 *
 * 插件 = 一个目录，含 `.claude-plugin/plugin.json` 清单与可选 `skills/` 技能目录。
 * 安装布局（~/.mutark/plugins/）：
 *   installed/<name>/    手动放置 / 连接器安装落点
 *   cache/               预留给未来 marketplace 版本化安装
 *   installed_plugins.json  安装元数据
 *   data/<pluginId>/     插件持久数据（未来用）
 */

/** 插件清单（plugin.json / .claude-plugin/plugin.json）。 */
export interface PluginManifest {
  /** kebab-case，无空格 */
  name: string
  displayName?: string
  version?: string
  description?: string
  author?: string | { name?: string; url?: string }
  keywords?: string[]
  /** 额外技能目录（相对插件根）；缺省自动发现 skills/ */
  skills?: string[]
  /** 额外规则文件/目录（相对插件根）；缺省自动发现 rules/ */
  rules?: string[]
  /** 可选的内联 mcpServers 定义（与 mcp_config.json 等价） */
  mcpServers?: Record<string, PluginMcpServerSpec>
}

/** 插件内声明的 MCP 服务器配置（支持 ${PLUGIN_ROOT} / ${PLUGIN_DATA} 模板变量） */
export interface PluginMcpServerSpec {
  command?: string
  args?: string[]
  cwd?: string
  env?: Record<string, string>
  url?: string
  headers?: Record<string, string>
  transport?: 'stdio' | 'http'
  timeoutSeconds?: number
  description?: string
}

/** marketplace.json 里的一条插件入口 */
export interface MarketplaceEntry {
  name: string
  /** 相对 marketplace 仓库根的目录，如 './plugins/office-feishu' */
  source: string
  description?: string
  category?: string
  tags?: string[]
  /** strict=false 时缺 plugin.json 也可装 */
  strict?: boolean
}

/** .claude-plugin/marketplace.json */
export interface MarketplaceFile {
  name: string
  ownerName?: string
  plugins: MarketplaceEntry[]
}

/** installed_plugins.json（V2 简化版，结构兼容未来扩展） */
export interface InstalledPluginsFile {
  version: 1
  plugins: Record<
    string,
    {
      version: string
      installedAt: string
      marketplace?: string
      enabled: boolean
      scope: 'user'
      /** 来自连接器时记录 connector id（卸载时反查清理） */
      connectorId?: string
    }
  >
  /** 内置插件的显式启停覆盖（缺省为启用） */
  builtinEnabled?: Record<string, boolean>
}

/** 运行时插件记录（扫描结果） */
export interface PluginRecord {
  name: string
  displayName?: string
  version: string
  description: string
  /** 插件目录绝对路径 */
  dir: string
  enabled: boolean
  /** 是否为随应用内置的插件（不可卸载，可启停） */
  builtin?: boolean
  marketplace?: string
  connectorId?: string
  /** 携带的技能目录名列表（技能显示名为 name:dir） */
  skills: string[]
  /** 携带的规则文件相对路径列表（如 rules/AGENTS.md） */
  rules?: string[]
  /** 携带的 MCP 服务器名称列表 */
  mcpServers?: string[]
  /** 全部技能正文字符数 / 4 的粗略 token 估算 */
  skillTokens: number
}

/** 内置连接器目录条目（「技能·连接器」浏览页数据源） */
export interface ConnectorCatalogEntry {
  id: string
  name: string
  /** 展示用 emoji 图标 */
  icon: string
  description: string
  /** false = 占位（如需 MCP 远端连接），UI 灰卡 + prepare 拒绝 */
  supported: boolean
}

/** 连接器运行时状态（catalog × 安装状态合并） */
export interface ConnectorStatus extends ConnectorCatalogEntry {
  installed: boolean
  /** 已安装插件的启用态 */
  enabled?: boolean
  /** 已安装插件名（一般 = id） */
  installedPlugin?: string
}
