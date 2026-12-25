/**
 * SwarmMembers —— 严格对齐 Antigravity Members 成员页
 *
 * - 顶部 Search members 搜索框
 * - 活跃成员列表（Coordinator + 活跃成员）：44×44 像素蜜蜂头像、@name + 角色/任务简述、右侧 model · #lastSeq、正文摘要
 * - 可折叠 RETIRED 分区（stopped / killed 成员）
 * - 点击任意成员立即在右侧打开实时详情抽屉（支持流式工具输出、切模型、合并分支、唤醒与移除）
 */

import { useMemo, useState } from 'react'
import type { SwarmBoardPost, SwarmMemberView } from '../../stores/swarmStore'
import type { AgentChatItem, AgentLiveState } from '../../stores/teamStore'
import { formatAgentPhase, summarizeAgentLive } from '../chat/subagentPresentation'
import { PixelBeeAvatar } from './PixelBee'

export function SwarmMembers({
  coordinator,
  members,
  posts,
  liveByMember,
  memberMessages,
  selectedMember,
  onSelectMember,
  onOpenCoordinator,
}: {
  coordinator: SwarmMemberView | null
  members: SwarmMemberView[]
  posts: SwarmBoardPost[]
  liveByMember: Record<string, AgentLiveState>
  memberMessages: Record<string, AgentChatItem[]>
  selectedMember: string | null
  onSelectMember: (name: string) => void
  onOpenCoordinator: () => void
}) {
  const [query, setQuery] = useState('')
  const [retiredOpen, setRetiredOpen] = useState(true)

  const lastPostByAgent = useMemo(() => {
    const map = new Map<string, SwarmBoardPost>()
    for (const p of posts) {
      if (!p.control && p.kind !== 'system') map.set(p.agent, p)
    }
    return map
  }, [posts])

  const briefByAgent = useMemo(() => {
    const map = new Map<string, string>()
    for (const p of posts) {
      if (p.kind === 'brief' && p.mentions && p.mentions.length > 0) {
        const clean = p.text.replace(/^@[A-Za-z0-9_-]+\s*/i, '').split('\n')[0] ?? ''
        const primary = p.mentions[0]!.toLowerCase()
        if (!map.has(primary)) map.set(primary, clean)
      }
    }
    return map
  }, [posts])

  const q = query.trim().toLowerCase()
  const activeMembers = useMemo(
    () =>
      members
        .filter(m => m.state !== 'killed' && m.state !== 'stopped')
        .filter(m => !q || m.name.toLowerCase().includes(q) || m.role.toLowerCase().includes(q) || m.model.toLowerCase().includes(q))
        .sort((a, b) => (a.state === 'working' ? 0 : 1) - (b.state === 'working' ? 0 : 1) || a.name.localeCompare(b.name)),
    [members, q],
  )
  const retiredMembers = useMemo(
    () =>
      members
        .filter(m => m.state === 'killed' || m.state === 'stopped')
        .filter(m => !q || m.name.toLowerCase().includes(q) || m.role.toLowerCase().includes(q) || m.model.toLowerCase().includes(q))
        .sort((a, b) => a.name.localeCompare(b.name)),
    [members, q],
  )

  const showCoordinator =
    coordinator &&
    (!q || 'coordinator'.includes(q) || coordinator.model.toLowerCase().includes(q))

  return (
    <div className="ag-members">
      <div className="ag-search-row">
        <div className="ag-search-box">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
            <circle cx="11" cy="11" r="7" />
            <path d="M20 20l-3.5-3.5" />
          </svg>
          <input
            value={query}
            onChange={e => setQuery(e.target.value)}
            placeholder="Search members"
            aria-label="搜索成员"
          />
          {query && (
            <button type="button" className="ag-clear-btn" onClick={() => setQuery('')} aria-label="清空">
              ✕
            </button>
          )}
        </div>
      </div>

      <div className="ag-members-list">
        {showCoordinator && coordinator && (
          <button
            type="button"
            className="ag-member-row"
            onClick={onOpenCoordinator}
            title="打开与协调者的主对话"
          >
            <PixelBeeAvatar
              name="coordinator"
              size={46}
              sleeping={coordinator.state !== 'working'}
              working={coordinator.state === 'working'}
            />
            <div className="ag-member-main">
              <div className="ag-member-top">
                <strong className="ag-member-name">@coordinator</strong>
                <span className="ag-member-sub">Coordinator</span>
                <span className="ag-member-spacer" />
                <span className="ag-member-meta">
                  {coordinator.model}
                  {coordinator.lastPostSeq != null ? ` · #${coordinator.lastPostSeq}` : ''}
                </span>
              </div>
              <p className="ag-member-snippet">
                {lastPostByAgent.get('coordinator')?.text || '负责拆解目标、调度成员与收口交付。'}
              </p>
            </div>
          </button>
        )}

        {activeMembers.map(m => {
          const working = m.state === 'working'
          const live = working ? liveByMember[m.name] : undefined
          const msgs = memberMessages[`swarm:${m.name}`] ?? []
          const phase = working ? formatAgentPhase('running', live) : undefined
          const brief = briefByAgent.get(m.name.toLowerCase()) || m.role
          const snippet = working
            ? summarizeAgentLive(msgs, live, 'running', m.reason).text
            : m.reason || lastPostByAgent.get(m.name)?.text || '待命中（被 @ 提及后自动唤醒）'
          const selected = selectedMember === m.name

          return (
            <button
              key={m.name}
              type="button"
              className={`ag-member-row ${selected ? 'selected' : ''}`}
              onClick={() => onSelectMember(m.name)}
            >
              <PixelBeeAvatar
                name={m.name}
                size={46}
                sleeping={m.state === 'waiting'}
                working={working}
              />
              <div className="ag-member-main">
                <div className="ag-member-top">
                  <strong className="ag-member-name">@{m.name}</strong>
                  <span className="ag-member-sub" title={brief}>
                    {brief}
                  </span>
                  {phase && <span className="ag-live-chip">{phase}</span>}
                  {m.quotaBlocked && <span className="ag-alert-chip">quota</span>}
                  <span className="ag-member-spacer" />
                  <span className="ag-member-meta">
                    {m.model}
                    {m.lastPostSeq != null ? ` · #${m.lastPostSeq}` : ''}
                  </span>
                </div>
                <p className="ag-member-snippet">{snippet}</p>
              </div>
            </button>
          )
        })}

        {retiredMembers.length > 0 && (
          <div className="ag-retired-section">
            <button
              type="button"
              className="ag-retired-head"
              onClick={() => setRetiredOpen(v => !v)}
              aria-expanded={retiredOpen}
            >
              <span>RETIRED</span>
              <span className="ag-retired-count">{retiredMembers.length}</span>
              <span className="ag-retired-spacer" />
              <span className={`ag-caret ${retiredOpen ? 'open' : ''}`}>⌄</span>
            </button>
            {retiredOpen && (
              <div className="ag-retired-list">
                {retiredMembers.map(m => {
                  const brief = briefByAgent.get(m.name.toLowerCase()) || m.role
                  const snippet = m.reason || lastPostByAgent.get(m.name)?.text || (m.state === 'killed' ? '成员已移除' : '已暂停')
                  const selected = selectedMember === m.name
                  return (
                    <button
                      key={m.name}
                      type="button"
                      className={`ag-member-row retired ${selected ? 'selected' : ''}`}
                      onClick={() => onSelectMember(m.name)}
                    >
                      <PixelBeeAvatar name={m.name} size={46} dimmed />
                      <div className="ag-member-main">
                        <div className="ag-member-top">
                          <strong className="ag-member-name">@{m.name}</strong>
                          <span className="ag-member-sub">{brief}</span>
                          <span className="ag-member-spacer" />
                          <span className="ag-member-meta">
                            {m.model}
                            {m.lastPostSeq != null ? ` · #${m.lastPostSeq}` : ''}
                          </span>
                        </div>
                        <p className="ag-member-snippet">{snippet}</p>
                      </div>
                    </button>
                  )
                })}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
