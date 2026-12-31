export type Lang = 'zh' | 'en'

export type LocalizedText = {
  zh: string
  en: string
}

export type TopTabId = 'start' | 'features' | 'cli' | 'channels' | 'security' | 'changelog'

export interface NavItem {
  id: string
  label: LocalizedText
  topTab: TopTabId
  badge?: LocalizedText
}

export interface NavGroup {
  title: LocalizedText
  items: NavItem[]
}

export interface TocItem {
  id: string
  label: string
  level?: 2 | 3
}

export type DiagramId = 'system-overview' | 'agent-loop' | 'terminal-cli' | 'mobile-connect' | 'im-muse'

export type DocBlock =
  | { type: 'p'; text: LocalizedText }
  | { type: 'callout'; tone: 'info' | 'warn' | 'tip'; title: LocalizedText; text: LocalizedText }
  | { type: 'code'; lang?: string; filename?: string; code: string }
  | { type: 'diagram'; id: DiagramId; title: LocalizedText; caption: LocalizedText; mermaid: string }
  | { type: 'list'; ordered?: boolean; items: LocalizedText[] }
  | {
      type: 'table'
      headers: LocalizedText[]
      rows: Array<Array<LocalizedText | { code: string }>>
    }
  | {
      type: 'cards'
      columns?: 2 | 3
      items: Array<{
        title: LocalizedText
        desc: LocalizedText
        tag?: LocalizedText
        to?: string
        href?: string
      }>
    }
  | {
      type: 'steps'
      items: Array<{
        title: LocalizedText
        desc: LocalizedText
        code?: string
      }>
    }

export interface DocSection {
  id: string
  title: LocalizedText
  blocks: DocBlock[]
}

export interface DocPageData {
  id: string
  topTab: TopTabId
  breadcrumb: LocalizedText
  title: LocalizedText
  lead: LocalizedText
  sections: DocSection[]
}
