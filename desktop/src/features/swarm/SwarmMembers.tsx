/**
 * SwarmMembers —— 基于 D:\swarm 的成员列表 + 右侧可拖拽实时详情抽屉
 *
 * 左侧保留 D:\swarm 清晰的成员名册与状态统计（叠加像素蜜蜂头像与实时阶段摘要），
 * 右侧复用 SwarmMemberDrawer 提供完整落盘历史、流式输出/工具预览、热切换模型、合并分支、唤醒与移除。
 */

import { useMemo, useState } from 'react'
import type { SwarmMemberView } from '../../stores/swarmStore'
import type { AgentChatItem, AgentLiveState } from '../../stores/teamStore'
import { formatAgentPhase, summarizeAgentLive } from '../chat/subagentPresentation'
import { PixelBeeAvatar } from './PixelBee'
import { SwarmMemberDrawer } from './SwarmMemberDrawer'

const STATE_ORDER: Record<string, number> = { working: 0, waiting: 1, stopped: 2, killed: 3 }

function stateLabel(state: string): string {
  return state === 'working' ? '进行中' : state === 'waiting' ? '等待' : state === 'stopped' ? '已停止' : '已 kill'
}

export function SwarmMembers({
  sessionId,
  baseUrl,
  members,
  coordinator,
  liveByMember,
  memberMessages,
  modelChoices = [],
  selected,
  onSelect,
  onOpenCoordinator,
  onMemberAction,
}: {
  sessionId: string
  baseUrl: string
  members: SwarmMemberView[]
  coordinator: SwarmMemberView | null
  liveByMember: Record<string, AgentLiveState>
  memberMessages: Record<string, AgentChatItem[]>
  modelChoices?: string[]
  selected: string | null
  onSelect: (name: string | null) => void
  onOpenCoordinator: () => void
  onMemberAction: (
    name: string,
    action: 'kill' | 'model' | 'land' | 'wake',
    opts?: { model?: string; force?: boolean },
  ) => void
}) {
  const [showKilled, setShowKilled] = useState(false)

  const sorted = useMemo(() => {
    return [...members]
      .filter(m => showKilled || m.state !== 'killed')
      .sort((a, b) => (STATE_ORDER[a.state] ?? 9) - (STATE_ORDER[b.state] ?? 9) || a.name.localeCompare(b.name))
  }, [members, showKilled])

  const killedCount = members.filter(m => m.state === 'killed').length
  const selectedMember = selected ? members.find(m => m.name === selected) ?? null : null

  return (
    <div className="swarm-members-wrap">
      <div className="swarm-members">
        {coordinator && (
          <div className="swarm-member-row coordinator">
            <PixelBeeAvatar
              name="coordinator"
              size={34}
              working={coordinator.state === 'working'}
              sleeping={coordinator.state !== 'working'}
            />
            <div className="swarm-member-main">
              <div className="swarm-member-line">
                <span className="swarm-member-name">coordinator</span>
                <span className="swarm-chip">协调者</span>
                <span className="swarm-member-model">{coordinator.model}</span>
              </div>
              <div className="swarm-member-line dim">
                <span>{stateLabel(coordinator.state)}</span>
                {coordinator.unread > 0 && <span>未读 {coordinator.unread}</span>}
                <span>读至 #{coordinator.lastReadSeq}</span>
              </div>
            </div>
            <button type="button" className="swarm-link" onClick={onOpenCoordinator}>
              打开对话
            </button>
          </div>
        )}

        {sorted.map(m => {
          const working = m.state === 'working'
          const live = working ? liveByMember[m.name] : undefined
          const msgs = memberMessages[`swarm:${m.name}`] ?? []
          const phase = working ? formatAgentPhase('running', live) : undefined
          const liveLine = working ? summarizeAgentLive(msgs, live, 'running', m.reason).text : ''
          return (
            <button
              key={m.name}
              type="button"
              className={`swarm-member-row ${m.state} ${selected === m.name ? 'selected' : ''}`}
              onClick={() => onSelect(selected === m.name ? null : m.name)}
            >
              <PixelBeeAvatar
                name={m.name}
                size={34}
                working={working}
                sleeping={m.state === 'waiting'}
                dimmed={m.state === 'stopped' || m.state === 'killed'}
              />
              <div className="swarm-member-main">
                <div className="swarm-member-line">
                  <span className="swarm-member-name">@{m.name}</span>
                  <span className="swarm-chip role">{m.role}</span>
                  <span className="swarm-member-model">{m.model}</span>
                  {phase && <span className="swarm-chip live">{phase}</span>}
                  {m.quotaBlocked && <span className="swarm-chip danger">quota</span>}
                </div>
                <div className="swarm-member-line dim">
                  <span>{stateLabel(m.state)}</span>
                  <span>{m.wakeMode === 'any' ? '任意帖唤醒' : '@ 提及唤醒'}</span>
                  {m.waitSince !== null && <span>自 #{m.waitSince} 起等待</span>}
                  {m.unread > 0 && <span>未读 {m.unread}</span>}
                  {m.channels.length > 0 && <span>#{m.channels.join(' #')}</span>}
                  {m.workspace?.mode && m.workspace.mode !== 'inherit' && (
                    <span>
                      {m.workspace.mode}
                      {m.workspace.branch ? ` · ${m.workspace.branch}` : ''}
                    </span>
                  )}
                </div>
                {liveLine && <div className="swarm-member-live-line">{liveLine}</div>}
                {m.reason && <div className="swarm-member-reason">{m.reason}</div>}
              </div>
            </button>
          )
        })}

        {killedCount > 0 && (
          <label className="swarm-show-killed">
            <input type="checkbox" checked={showKilled} onChange={e => setShowKilled(e.target.checked)} />
            显示已 kill（{killedCount}）
          </label>
        )}
      </div>

      {selectedMember && (
        <SwarmMemberDrawer
          sessionId={sessionId}
          baseUrl={baseUrl}
          member={selectedMember}
          modelChoices={modelChoices}
          onClose={() => onSelect(null)}
          onAction={(action, opts) => onMemberAction(selectedMember.name, action, opts)}
        />
      )}
    </div>
  )
}
