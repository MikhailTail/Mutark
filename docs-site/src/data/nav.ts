import type { Lang, LocalizedText, NavGroup, TopTabId } from '../types'

export const BASE_PATH = '/mutark/docs'

export const GITHUB_REPO = 'https://github.com/MikhailTail/Mutark'
export const GITHUB_RELEASES = 'https://github.com/MikhailTail/Mutark/releases'

export function t(text: LocalizedText, lang: Lang): string {
  return lang === 'zh' ? text.zh : text.en
}

export const TOP_TABS: Array<{ id: TopTabId; label: LocalizedText; defaultPage: string }> = [
  { id: 'start', label: { zh: '快速入门', en: 'Get Started' }, defaultPage: 'overview' },
  { id: 'features', label: { zh: '核心功能', en: 'Features' }, defaultPage: 'features' },
  { id: 'cli', label: { zh: 'CLI 与命令', en: 'CLI & Commands' }, defaultPage: 'cli-terminal' },
  { id: 'channels', label: { zh: '网页与 IM 接入', en: 'Web & IM' }, defaultPage: 'mobile' },
  { id: 'security', label: { zh: '安全与架构', en: 'Security & Arch' }, defaultPage: 'security' },
  { id: 'changelog', label: { zh: '更新日志', en: 'Changelog' }, defaultPage: 'changelog' },
]

export const NAV_GROUPS: NavGroup[] = [
  {
    title: { zh: '从这里开始', en: 'Getting Started' },
    items: [
      { id: 'overview', label: { zh: '概览', en: 'Overview' }, topTab: 'start' },
      { id: 'getting-started', label: { zh: '快速入门', en: 'Quickstart' }, topTab: 'start' },
      { id: 'install', label: { zh: '安装与打包', en: 'Install & Build' }, topTab: 'start' },
      { id: 'models', label: { zh: '模型与供应商', en: 'Models & Providers' }, topTab: 'start' },
    ],
  },
  {
    title: { zh: '核心功能与协作', en: 'Core Capabilities' },
    items: [
      { id: 'features', label: { zh: '桌面端工作台', en: 'Desktop Workbench' }, topTab: 'features' },
      {
        id: 'swarm',
        label: { zh: 'Subagents 与 Swarm', en: 'Subagents & Swarm' },
        topTab: 'features',
        badge: { zh: '蜂巢', en: 'Hive' },
      },
      { id: 'mcp-plugins', label: { zh: 'MCP、Skills 与插件', en: 'MCP, Skills & Plugins' }, topTab: 'features' },
    ],
  },
  {
    title: { zh: '终端、CLI 与命令', en: 'CLI & Commands' },
    items: [
      { id: 'cli-terminal', label: { zh: 'PTY 终端与 CLI', en: 'PTY Terminal & CLI' }, topTab: 'cli' },
      { id: 'commands', label: { zh: '/ 命令与 @ 引用', en: 'Slash & @ Mentions' }, topTab: 'cli' },
    ],
  },
  {
    title: { zh: '远程网页与消息接入', en: 'Remote Web & Messaging' },
    items: [
      { id: 'mobile', label: { zh: '手机网页远程连接', en: 'Mobile Web Remote' }, topTab: 'channels' },
      { id: 'im', label: { zh: 'IM 平台接入', en: 'IM Platforms & Muse' }, topTab: 'channels' },
    ],
  },
  {
    title: { zh: '安全、架构与运维', en: 'Security & Ops' },
    items: [
      { id: 'security', label: { zh: '安全与权限规则', en: 'Security & Permissions' }, topTab: 'security' },
      { id: 'architecture', label: { zh: '技术架构与目录', en: 'Architecture & Layout' }, topTab: 'security' },
      { id: 'troubleshooting', label: { zh: '诊断中心与排错', en: 'Diagnostics & Doctor' }, topTab: 'security' },
      { id: 'changelog', label: { zh: '更新日志', en: 'Changelog' }, topTab: 'changelog' },
    ],
  },
]

export const FLAT_NAV_ITEMS = NAV_GROUPS.flatMap((g) => g.items)

export const UI_STRINGS = {
  bannerTag: { zh: '新特性', en: 'New' },
  bannerText: {
    zh: 'Mutark 现已支持细粒度权限规则、内嵌 PTY 终端、mutark/mtk CLI 与 Meta Muse Remote MCP',
    en: 'Mutark now ships fine-grained permission rules, built-in PTY terminal, mutark/mtk CLI, and Meta Muse Remote MCP',
  },
  bannerLink: { zh: '查看更新日志', en: 'Read changelog' },
  searchPlaceholder: { zh: '搜索文档、命令或配置...', en: 'Search docs, commands, config...' },
  searchShort: { zh: '搜索', en: 'Search' },
  download: { zh: '下载', en: 'Download' },
  copyMd: { zh: '复制 Markdown', en: 'Copy Markdown' },
  copied: { zh: '已复制', en: 'Copied' },
  onThisPage: { zh: '本页目录', en: 'On this page' },
  prevPage: { zh: '上一篇', en: 'Previous' },
  nextPage: { zh: '下一篇', en: 'Next' },
  noResults: { zh: '未找到匹配的文档内容，试试搜索 swarm、cli、mobile 或 权限', en: 'No matching docs found. Try swarm, cli, mobile, or security.' },
  footerLeft: {
    zh: 'Mutark 开源桌面 AI Agent 工作台 · MIT 许可',
    en: 'Mutark Open-Source Desktop AI Agent Workbench · MIT License',
  },
}
