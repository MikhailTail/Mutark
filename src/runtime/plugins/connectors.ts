/**
 * 连接器（Connectors）—— 照搬 cc-haha「技能·连接器」设计
 *
 * 内置目录（编译期常量）+ 托管本地 marketplace（~/.mutark/connectors/marketplace/）。
 * 安装动作（prepare）：写 plugins/<id>/{.claude-plugin/plugin.json, skills/<id>/SKILL.md}
 * → marketplace.json 追加 entry → 注册 installed_plugins.json（先 disabled）。
 * 卸载（remove）反向清理。远端 MCP 类连接器占位（supported:false）。
 */

import { existsSync, mkdirSync, readFileSync, writeFileSync, renameSync, rmSync } from 'node:fs'
import { join, resolve, relative, isAbsolute } from 'node:path'
import { homedir } from 'node:os'
import { pluginsRoot, installFromDir, uninstallPlugin, loadInstalledPlugins, readInstalled, writeInstalled, assertSafeId } from './registry.js'
import { readMarketplaceFile } from './manifest.js'
import type { ConnectorCatalogEntry, ConnectorStatus, MarketplaceFile } from './types.js'

/** 内置连接器目录（照搬 cc-haha catalog：三家办公 + GitHub；MCP 类占位）。
 *  icon = desktop/public/connectors/<icon>.svg（cc-haha 官方图标） */
export const CONNECTOR_CATALOG: readonly ConnectorCatalogEntry[] = [
  { id: 'office-feishu', name: '飞书', icon: 'feishu', supported: true, description: '管理飞书文档、日历与办公协作（技能引导读取/整理）。' },
  { id: 'office-dingtalk', name: '钉钉', icon: 'dingtalk', supported: true, description: '钉钉群聊纪要整理与待办提取（需用户点名授权读取）。' },
  { id: 'office-wecom', name: '企业微信', icon: 'wecom', supported: true, description: '企微群消息汇总（需用户粘贴或点名授权读取）。' },
  { id: 'github', name: 'GitHub', icon: 'github', supported: true, description: 'PR / Issue 工作流辅助（gh CLI，只读优先）。' },
  { id: 'notion', name: 'Notion', icon: 'notion', supported: false, description: '需 MCP 远端连接，暂不支持。' },
  { id: 'linear', name: 'Linear', icon: 'linear', supported: false, description: '需 MCP 远端连接，暂不支持。' },
]

/** 连接器托管 marketplace 根 */
export function connectorsMarketplaceRoot(homeDir?: string): string {
  return join(homeDir ?? homedir(), '.mutark', 'connectors', 'marketplace')
}

function marketplaceFilePath(root: string): string {
  return join(root, '.claude-plugin', 'marketplace.json')
}

/** 首次确保 marketplace.json 存在 */
export function ensureMarketplace(homeDir?: string): string {
  const root = connectorsMarketplaceRoot(homeDir)
  const file = marketplaceFilePath(root)
  if (!existsSync(file)) {
    mkdirSync(join(root, '.claude-plugin'), { recursive: true })
    const initial: MarketplaceFile = { name: 'mutark-connectors', ownerName: 'Mutark', plugins: [] }
    writeFileSync(file, JSON.stringify(initial, null, 2) + '\n', 'utf-8')
  }
  return root
}

function writeMarketplace(root: string, file: MarketplaceFile): void {
  const target = marketplaceFilePath(root)
  const tmp = `${target}.tmp`
  writeFileSync(tmp, JSON.stringify(file, null, 2) + '\n', 'utf-8')
  renameSync(tmp, target)
}

/** catalog × 安装状态合并 */
export function listConnectors(opts: { homeDir?: string } = {}): ConnectorStatus[] {
  const home = opts.homeDir ?? homedir()
  const installed = loadInstalledPlugins({ homeDir: home })
  const byConnector = new Map(installed.filter(p => p.connectorId).map(p => [p.connectorId!, p]))
  return CONNECTOR_CATALOG.map(c => {
    const p = byConnector.get(c.id)
    return p
      ? { ...c, installed: true, enabled: p.enabled, installedPlugin: p.name }
      : { ...c, installed: false }
  })
}

/** 连接器的 SKILL.md 引导文案（技能型连接器：教模型怎么帮用户干活） */
function connectorSkillBody(id: string, name: string): string {
  const bodies: Record<string, string> = {
    'office-feishu': [
      `用户需要处理飞书相关事务（文档读取/整理/日历协作）时使用本技能。`,
      ``,
      `## 工作方式`,
      `- 优先引导用户通过飞书客户端/网页完成读取，或让用户粘贴需要整理的内容。`,
      `- 整理结果先给用户确认，再执行写回操作；不要在未确认时改动任何线上文档。`,
      `- 无法直接访问的内容，明确告知用户需要其手动提供（粘贴文本/导出文件）。`,
    ].join('\n'),
    'office-dingtalk': [
      `用户需要整理钉钉群聊纪要或提取待办时使用本技能。`,
      ``,
      `## 工作方式`,
      `- 群消息内容必须由用户粘贴提供，或经用户明确点名同意后再通过桌面自动化读取。`,
      `- 输出结构化要点：结论 / 待办（责任人+期限）/ 争议点 / 下一步。`,
      `- 不得自动转发或代替用户发言。`,
    ].join('\n'),
    'office-wecom': [
      `用户需要汇总企业微信群消息时使用本技能。`,
      ``,
      `## 工作方式`,
      `- 群消息内容必须由用户粘贴提供，或经用户明确点名同意后再通过桌面自动化读取。`,
      `- 输出结构化要点：结论 / 待办 / 争议点 / 下一步。`,
      `- 不得自动发送任何消息。`,
    ].join('\n'),
    github: [
      `用户需要处理 GitHub 仓库事务（PR/Issue 浏览、总结、辅助起草）时使用本技能。`,
      ``,
      `## 工作方式`,
      `- 优先使用 gh CLI 只读命令（gh pr view / gh issue list / gh api）。`,
      `- 一切写操作（评论/创建/合并）先把将要执行的命令给用户确认。`,
      `- 展示仓库/PR 时用 owner/repo#123 格式。`,
    ].join('\n'),
  }
  const body = bodies[id] ?? `用户提到 ${name} 相关事务时使用本技能。`
  return [
    '---',
    `name: ${id}`,
    `description: ${name}连接器：${body.split('\n')[0]!.replace(/^用户需要?/, '')}`,
    'user-invocable: true',
    '---',
    '',
    body,
    '',
    `（本技能由「${name}」连接器提供，可在 设置→插件 中启停。）`,
  ].join('\n')
}

function connectorManifest(id: string, name: string, description: string): string {
  return JSON.stringify(
    {
      name: id,
      version: '1.0.0',
      description,
      keywords: ['connector', id],
      // Mutark 暂不支持 mcpServers/hooks/agents —— 白名单剥离
    },
    null,
    2,
  ) + '\n'
}

/**
 * 安装连接器：生成插件目录 + marketplace entry + 注册（先 disabled）。
 * 返回插件目录名（= id）。unsupported 抛错。
 */
export function prepareConnector(id: string, opts: { homeDir?: string } = {}): { pluginName: string } {
  assertSafeId(id)
  const entry = CONNECTOR_CATALOG.find(c => c.id === id)
  if (!entry) throw new Error(`未知连接器: ${id}`)
  if (!entry.supported) throw new Error(`连接器「${entry.name}」暂不支持（需要 MCP 远端连接）`)

  const home = opts.homeDir ?? homedir()
  const mktRoot = ensureMarketplace(home)

  // 在临时目录组装插件，再走统一安装（复制 → 注册 disabled）
  const staging = join(mktRoot, 'plugins', id)
  mkdirSync(join(staging, '.claude-plugin'), { recursive: true })
  mkdirSync(join(staging, 'skills', id), { recursive: true })
  writeFileSync(join(staging, '.claude-plugin', 'plugin.json'), connectorManifest(id, entry.name, entry.description), 'utf-8')
  writeFileSync(join(staging, 'skills', id, 'SKILL.md'), connectorSkillBody(id, entry.name), 'utf-8')

  // marketplace.json 追加/更新 entry
  const mkt = readMarketplaceFile(mktRoot) ?? { name: 'mutark-connectors', plugins: [] }
  const plugins = mkt.plugins.filter(p => p.name !== id)
  plugins.push({ name: id, source: `./plugins/${id}`, description: entry.description, category: 'connector', tags: ['connector'] })
  writeMarketplace(mktRoot, { ...mkt, plugins })

  // 注册安装（enabled:false —— cc-haha 语义：先 disabled，authenticate 后 enable）
  installFromDir(staging, id, { homeDir: home, marketplace: 'mutark-connectors', connectorId: id, enabled: false })
  return { pluginName: id }
}

/** 连接器「认证/启用」：技能型连接器无需凭证，直接启用插件 */
export function authenticateConnector(id: string, opts: { homeDir?: string } = {}): void {
  assertSafeId(id)
  const home = opts.homeDir ?? homedir()
  const root = pluginsRoot(home)
  const installed = readInstalled(root)
  const rec = installed.plugins[id]
  if (!rec || rec.connectorId !== id) throw new Error(`连接器未安装: ${id}`)
  rec.enabled = true
  writeInstalled(root, installed)
}

/** 卸载连接器：disable → 删插件目录+记录 → marketplace.json 移除 entry → 删源目录 */
export function removeConnector(id: string, opts: { homeDir?: string } = {}): void {
  assertSafeId(id)
  const home = opts.homeDir ?? homedir()
  uninstallPlugin(id, { homeDir: home })
  const mktRoot = connectorsMarketplaceRoot(home)
  const mkt = readMarketplaceFile(mktRoot)
  if (mkt) {
    writeMarketplace(mktRoot, { ...mkt, plugins: mkt.plugins.filter(p => p.name !== id) })
  }
  const staging = resolve(join(mktRoot, 'plugins', id))
  const rel = relative(resolve(join(mktRoot, 'plugins')), staging)
  if (rel.startsWith('..') || isAbsolute(rel)) throw new Error(`路径越出连接器目录: ${id}`)
  if (existsSync(staging)) rmSync(staging, { recursive: true, force: true })
}

/** 读取连接器 SKILL.md 预览（详情页用） */
export function connectorSkillPreview(id: string, opts: { homeDir?: string } = {}): string | null {
  const root = pluginsRoot(opts.homeDir)
  const file = join(root, 'installed', id, 'skills', id, 'SKILL.md')
  if (!existsSync(file)) return null
  try {
    return readFileSync(file, 'utf-8')
  } catch {
    return null
  }
}
