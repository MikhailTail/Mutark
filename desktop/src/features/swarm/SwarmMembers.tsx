/**
 * Members —— 成员状态列表 + 只读对话抽屉
 */

import { useMemo, useState } from 'react'
import { MarkdownContent } from '../chat/MarkdownContent'
import { useDrawerResize } from './useDrawerResize'
import type { SwarmMemberView } from '../../stores/swarmStore'

const STATE_ORDER: Record<string, number> = { working: 0, waiting: 1, stopped: 2, killed: 3 }

function stateLabel(state: string): string {
  return state === 'working' ? '进行中' : state === 'waiting' ? '等待' : state === 'stopped' ? '已停止' : '已 kill'
}

export function SwarmMembers({
  members,
  coordinator,
  memberMessages,
  selected,
  onSelect,
  onOpenCoordinator,
}: {
  members: SwarmMemberView[]
  coordinator: SwarmMemberView | null
  memberMessages: Record<string, Array<Record<string, unknown>>>
  selected: string | null
  onSelect: (name: string | null) => void
  onOpenCoordinator: () => void
}) {
  const [showKilled, setShowKilled] = useState(false)
  const { width: drawerWidth, onResizeStart } = useDrawerResize()
  const sorted = useMemo(() => {
    return [...members]
      .filter(m => showKilled || m.state !== 'killed')
      .sort((a, b) => (STATE_ORDER[a.state] ?? 9) - (STATE_ORDER[b.state] ?? 9) || a.name.localeCompare(b.name))
  }, [members, showKilled])
  const killedCount = members.filter(m => m.state === 'killed').length
  const selectedMember = selected ? members.find(m => m.name === selected) : null
  const messages = selected ? memberMessages[`swarm:${selected}`] ?? [] : []

  return (
    <div className="swarm-members-wrap">
      <div className="swarm-members">
        {coordinator && (
          <div className="swarm-member-row coordinator">
            <span className={`swarm-dot ${coordinator.state}`} />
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
            <button className="swarm-link" onClick={onOpenCoordinator}>
              打开对话
            </button>
          </div>
        )}
        {sorted.map(m => (
          <button
            key={m.name}
            className={`swarm-member-row ${m.state} ${selected === m.name ? 'selected' : ''}`}
            onClick={() => onSelect(selected === m.name ? null : m.name)}
          >
            <span className={`swarm-dot ${m.state}`} />
            <div className="swarm-member-main">
              <div className="swarm-member-line">
                <span className="swarm-member-name">@{m.name}</span>
                <span className="swarm-chip role">{m.role}</span>
                <span className="swarm-member-model">{m.model}</span>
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
              {m.reason && <div className="swarm-member-reason">{m.reason}</div>}
            </div>
          </button>
        ))}
        {killedCount > 0 && (
          <label className="swarm-show-killed">
            <input type="checkbox" checked={showKilled} onChange={e => setShowKilled(e.target.checked)} />
            显示已 kill（{killedCount}）
          </label>
        )}
      </div>

      {selected && selectedMember && (
        <>
          <div
            className="swarm-drawer-resizer"
            onMouseDown={onResizeStart}
            title="拖动调整宽度（向左拉可加宽对话区）"
          />
        <aside className="swarm-member-drawer" style={{ ["--drawer-w" as string]: `${drawerWidth}px` }}>
          <div className="swarm-drawer-head">
            <span>@{selectedMember.name} 的会话</span>
            <button className="swarm-link" onClick={() => onSelect(null)}>
              关闭
            </button>
          </div>
          <div className="swarm-drawer-meta">
            {selectedMember.state === 'stopped'
              ? '重启后上下文已丢失；被 @ 时用 brief + 板面历史重建。'
              : selectedMember.state === 'killed'
                ? '成员已被 kill（永久）。'
                : '只读视图：用户只与协调者对话。'}
          </div>
          <div className="swarm-drawer-body">
            {messages.length === 0 && <div className="swarm-dim">暂无记录</div>}
            {messages.map((item, i) => {
              const kind = String(item.kind ?? '')
              const text = typeof item.text === 'string' ? item.text : ''
              if (kind === 'tool_call') {
                return (
                  <div key={i} className="swarm-drawer-tool">
                    <span className="swarm-drawer-toolname">{String(item.toolName ?? 'tool')}</span>
                    <code>{text}</code>
                  </div>
                )
              }
              if (kind === 'tool_result') {
                return (
                  <pre key={i} className={`swarm-drawer-result ${item.isError ? 'err' : ''}`}>
                    {text.slice(0, 1500)}
                  </pre>
                )
              }
              if (kind === 'assistant_text') {
                return (
                  <div key={i} className="swarm-drawer-assistant">
                    <MarkdownContent content={text} />
                  </div>
                )
              }
              return (
                <div key={i} className="swarm-drawer-user">
                  {text.slice(0, 4000)}
                </div>
              )
            })}
          </div>
        </aside>
        </>
      )}
    </div>
  )
}
