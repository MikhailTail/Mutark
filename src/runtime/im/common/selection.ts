/**
 * IM 分页项目选择器 & 历史会话选择器（15 分钟有效期，每页 8 条）
 */

import type { RecentProject, SessionSummary } from './httpClient.js'

const SELECTION_TTL_MS = 15 * 60_000
const PAGE_SIZE = 8

type PendingSelection =
  | { kind: 'projects'; items: RecentProject[]; page: number; createdAt: number }
  | { kind: 'sessions'; items: SessionSummary[]; page: number; createdAt: number }

export class ImSelectionState {
  private readonly pending = new Map<string, PendingSelection>()

  clear(chatId: string): void {
    this.pending.delete(chatId)
  }

  hasPending(chatId: string): boolean {
    const item = this.pending.get(chatId)
    if (!item) return false
    if (Date.now() - item.createdAt > SELECTION_TTL_MS) {
      this.pending.delete(chatId)
      return false
    }
    return true
  }

  openProjects(chatId: string, projects: RecentProject[]): string {
    if (projects.length === 0) {
      this.pending.delete(chatId)
      return '暂无可选的允许项目目录。请先在 Mutark 桌面端「设置 → IM 接入」配置默认项目目录或允许的项目根目录，或在桌面端打开过至少一个项目。'
    }
    const state: PendingSelection = {
      kind: 'projects',
      items: projects,
      page: 0,
      createdAt: Date.now(),
    }
    this.pending.set(chatId, state)
    return this.render(state)
  }

  openSessions(chatId: string, sessions: SessionSummary[]): string {
    if (sessions.length === 0) {
      this.pending.delete(chatId)
      return '暂无可恢复的历史会话。发送任意消息或 /new 即可创建新会话。'
    }
    const state: PendingSelection = {
      kind: 'sessions',
      items: sessions,
      page: 0,
      createdAt: Date.now(),
    }
    this.pending.set(chatId, state)
    return this.render(state)
  }

  /**
   * 尝试消费用户的翻页或序号回复；未命中则返回 null 交由正常对话逻辑处理
   */
  tryConsume(
    chatId: string,
    text: string,
  ):
    | { type: 'page'; message: string }
    | { type: 'project'; project: RecentProject }
    | { type: 'session'; session: SessionSummary }
    | { type: 'cancelled'; message: string }
    | null {
    if (!this.hasPending(chatId)) return null
    const state = this.pending.get(chatId)!
    const trimmed = text.trim()
    const lower = trimmed.toLowerCase()

    if (['/cancel', 'cancel', '取消', '取消选择'].includes(lower)) {
      this.pending.delete(chatId)
      return { type: 'cancelled', message: '已取消选择。' }
    }

    const totalPages = Math.max(1, Math.ceil(state.items.length / PAGE_SIZE))
    if (['next', 'n', '下一页', '/sessions next', '/projects next'].includes(lower)) {
      state.page = Math.min(totalPages - 1, state.page + 1)
      state.createdAt = Date.now()
      return { type: 'page', message: this.render(state) }
    }
    if (['prev', 'p', '上一页', '/sessions prev', '/projects prev'].includes(lower)) {
      state.page = Math.max(0, state.page - 1)
      state.createdAt = Date.now()
      return { type: 'page', message: this.render(state) }
    }

    if (/^\d+$/.test(trimmed)) {
      const idx = Number(trimmed) - 1
      if (idx >= 0 && idx < state.items.length) {
        this.pending.delete(chatId)
        if (state.kind === 'projects') {
          return { type: 'project', project: state.items[idx]! }
        }
        return { type: 'session', session: state.items[idx]! }
      }
    }

    return null
  }

  private render(state: PendingSelection): string {
    const totalPages = Math.max(1, Math.ceil(state.items.length / PAGE_SIZE))
    const start = state.page * PAGE_SIZE
    if (state.kind === 'projects') {
      const slice = state.items.slice(start, start + PAGE_SIZE)
      const lines = [
        `📁 可选项目列表（第 ${state.page + 1}/${totalPages} 页，共 ${state.items.length} 个）`,
        '',
      ]
      slice.forEach((p, i) => {
        const num = start + i + 1
        const count = p.sessionCount ? ` · ${p.sessionCount} 个会话` : ''
        lines.push(`${num}. ${p.projectName}${count}`)
        lines.push(`   ${p.projectPath}`)
      })
      lines.push('')
      lines.push(
        totalPages > 1
          ? '回复序号切换并新建会话；回复「下一页 / 上一页」翻页；回复「取消」退出。'
          : '回复序号切换并新建会话；回复「取消」退出。',
      )
      return lines.join('\n')
    }

    const slice = state.items.slice(start, start + PAGE_SIZE)
    const lines = [
      `💬 历史会话列表（第 ${state.page + 1}/${totalPages} 页，共 ${state.items.length} 个）`,
      '',
    ]
    slice.forEach((s, i) => {
      const num = start + i + 1
      const title = (s.title || '未命名会话').slice(0, 48)
      const proj = s.cwd.split(/[\\/]/).filter(Boolean).pop() || s.cwd
      const time = s.updatedAt ? new Date(s.updatedAt).toLocaleString('zh-CN', { hour12: false }) : ''
      lines.push(`${num}. ${title}`)
      lines.push(`   [${proj}]${time ? ` · ${time}` : ''}`)
    })
    lines.push('')
    lines.push(
      totalPages > 1
        ? '回复序号恢复对应会话；回复「下一页 / 上一页」翻页；回复「取消」退出。'
        : '回复序号恢复对应会话；回复「取消」退出。',
    )
    return lines.join('\n')
  }
}
